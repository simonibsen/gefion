"""`gefion ops-check`: does the scheduled pipeline actually produce output?

Written for the 2026-08 stall (#278): the nightly chain and weekly backup
started on schedule for two weeks, produced nothing, and nothing reported it.
Every check therefore measures OUTPUT (rows, readable dumps), never whether a
job started, and an undeterminable answer is a failure, not a pass.
"""
import datetime as dt
import json
import os
import pathlib
import shutil
import subprocess

import psycopg
import pytest
from typer.testing import CliRunner

from gefion.db import schema

D = dt.date
UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 13, 14, 0, tzinfo=UTC)


# --- backups (no database needed) ----------------------------------------------------

def _good_dump(path: pathlib.Path) -> None:
    path.write_bytes(b"PGDMP-pretend")


def _mk_backup(root, name, created, *, manifest=True, size=None, dump=True):
    d = root / name
    d.mkdir(parents=True)
    if dump:
        _good_dump(d / "db.dump")
    if manifest:
        real = (d / "db.dump").stat().st_size if dump else 0
        (d / "manifest.json").write_text(json.dumps({
            "mode": "whole_db", "dump_file": "db.dump",
            "created_at": created.replace(tzinfo=None).isoformat(),
            "total_bytes": real if size is None else size}))
    stamp = created.timestamp()
    os.utime(d, (stamp, stamp))
    return d


@pytest.fixture
def readable(monkeypatch):
    """Treat every dump as readable; readability has its own tests."""
    from gefion import ops_check
    monkeypatch.setattr(ops_check, "check_dump_readable", lambda p: None)


def _backups(root, now=NOW, **kw):
    from gefion.ops_check import check_backups
    return check_backups(root, now=now, **kw)


def test_recent_verified_backup_passes(tmp_path, readable):
    _mk_backup(tmp_path, "b1", NOW - dt.timedelta(hours=2))
    assert _backups(tmp_path).status == "ok"


def test_stale_backup_fails(tmp_path, readable):
    _mk_backup(tmp_path, "b1", NOW - dt.timedelta(days=15))
    r = _backups(tmp_path)
    assert r.status == "fail" and "15 days" in r.message


def test_missing_root_and_empty_root_fail(tmp_path, readable):
    assert _backups(tmp_path / "nope").status == "fail"
    assert _backups(tmp_path).status == "fail"


def test_incomplete_backup_newer_than_last_good_fails(tmp_path, readable):
    """The August shape: a 0-byte db.dump and no manifest, day after a good one."""
    _mk_backup(tmp_path, "good", NOW - dt.timedelta(days=5))
    _mk_backup(tmp_path, "hung", NOW - dt.timedelta(days=1), manifest=False)
    r = _backups(tmp_path)
    assert r.status == "fail" and "hung" in r.message


def test_backup_still_running_is_not_a_failure(tmp_path, readable):
    _mk_backup(tmp_path, "good", NOW - dt.timedelta(days=7))
    _mk_backup(tmp_path, "running", NOW - dt.timedelta(minutes=20), manifest=False)
    r = _backups(tmp_path)
    assert r.status == "ok" and r.details["in_progress"] == ["running"]


def test_old_incomplete_backups_are_reported_not_failed(tmp_path, readable):
    """Superseded by a later good backup: history, not a live problem."""
    _mk_backup(tmp_path, "hung", NOW - dt.timedelta(days=100), manifest=False)
    _mk_backup(tmp_path, "good", NOW - dt.timedelta(days=1))
    r = _backups(tmp_path)
    assert r.status == "ok" and r.details["older_incomplete"] == ["hung"]


def test_size_differing_from_manifest_fails(tmp_path, readable):
    _mk_backup(tmp_path, "b1", NOW - dt.timedelta(hours=2), size=999)
    r = _backups(tmp_path)
    assert r.status == "fail" and "999" in r.message


def test_unreadable_dump_fails(tmp_path, monkeypatch):
    from gefion import ops_check
    _mk_backup(tmp_path, "b1", NOW - dt.timedelta(hours=2))

    def boom(path):
        raise RuntimeError("not a valid archive")
    monkeypatch.setattr(ops_check, "check_dump_readable", boom)
    r = _backups(tmp_path)
    assert r.status == "fail" and "not a valid archive" in r.message


def test_backup_check_without_a_root_is_explicitly_skipped():
    r = _backups(None)
    assert r.status == "skipped" and "--backup-dir" in r.message


# --- database checks ------------------------------------------------------------------

BASE = D(2031, 3, 3)  # a Monday, far past other fixtures' bars


def _weekdays(n):
    out, d = [], BASE
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def _clean(cur):
    cur.execute("SELECT id FROM stocks WHERE symbol LIKE 'QOPS%'")
    ids = [r[0] for r in cur.fetchall()]
    cur.execute("DELETE FROM predictions WHERE data_id = ANY(%s)", (ids,))
    cur.execute("DELETE FROM ml_models WHERE name LIKE 'qops%'")
    cur.execute("DELETE FROM computed_features WHERE feature_id IN "
                "(SELECT id FROM feature_definitions WHERE name LIKE 'qops%')")
    cur.execute("DELETE FROM feature_definitions WHERE name LIKE 'qops%'")
    cur.execute("DELETE FROM stock_ohlcv WHERE data_id = ANY(%s)", (ids,))
    cur.execute("DELETE FROM stocks WHERE symbol LIKE 'QOPS%'")


@pytest.fixture
def world():
    """Ten stocks with bars on ten weekdays."""
    if os.getenv("ENABLE_DB_TESTS", "0") != "1":
        pytest.skip("DB tests disabled (set ENABLE_DB_TESTS=1 to enable)")
    c = psycopg.connect(schema.test_db_url(), autocommit=True)
    schema.create_stocks_table(c)
    schema.create_stock_ohlcv_table(c)
    schema.create_feature_definitions_table(c)
    schema.create_computed_features_table(c)
    schema.create_feature_functions_table(c)
    schema.create_ml_datasets_table(c)
    schema.create_ml_runs_table(c)
    schema.create_ml_models_table(c)
    schema.create_predictions_table(c)
    days = _weekdays(10)
    with c.cursor() as cur:
        _clean(cur)
        ids = []
        for i in range(10):
            cur.execute("INSERT INTO stocks (symbol, asset_type) "
                        "VALUES (%s,'Stock') RETURNING id", (f"QOPS{i}",))
            ids.append(cur.fetchone()[0])
        cur.executemany(
            "INSERT INTO stock_ohlcv (data_id,date,open,high,low,close,volume) "
            "VALUES (%s,%s,1,1,1,1,1)", [(i, d) for i in ids for d in days])
    yield c, ids, days
    with c.cursor() as cur:
        _clean(cur)
    c.close()


def test_prices_current_passes(world):
    from gefion.ops_check import check_prices
    c, _, days = world
    assert check_prices(c, expected=days[-1]).status == "ok"


def test_one_missing_weekday_is_tolerated_as_a_possible_holiday(world):
    from gefion.ops_check import check_prices
    c, _, days = world
    r = check_prices(c, expected=days[-1] + dt.timedelta(days=3))  # Fri -> Mon
    assert r.status == "ok" and r.details["weekdays_behind"] == 1


def test_stalled_prices_fail(world):
    from gefion.ops_check import check_prices
    c, _, days = world
    r = check_prices(c, expected=days[-1] + dt.timedelta(days=4))  # Fri -> Tue
    assert r.status == "fail" and "2 weekdays" in r.message


def test_no_recent_prices_fails(world):
    from gefion.ops_check import check_prices
    c, _, _ = world
    assert check_prices(c, expected=D(2033, 1, 3)).status == "fail"


def test_partial_ingest_fails_even_though_the_newest_date_looks_fresh(world):
    from gefion.ops_check import check_prices
    c, ids, days = world
    c.execute("DELETE FROM stock_ohlcv WHERE date = %s AND data_id = ANY(%s)",
              (days[-1], ids[:6]))
    r = check_prices(c, expected=days[-1])
    assert r.status == "fail" and "4 of" in r.message


def _seed_feature(c, data_id, days, name="qops_f"):
    fid = c.execute(
        "INSERT INTO feature_definitions (name,function_name,entity_table,"
        "source_table,source_column,active) VALUES (%s,'qops_fn','stocks',"
        "'stock_ohlcv','close',TRUE) RETURNING id", (name,)).fetchone()[0]
    with c.cursor() as cur:
        cur.executemany("INSERT INTO computed_features (data_id,date,feature_id,"
                        "value) VALUES (%s,%s,%s,1)",
                        [(data_id, d, fid) for d in days])


def test_features_current_and_behind(world):
    from gefion.ops_check import check_features
    c, ids, days = world
    _seed_feature(c, ids[0], days)
    assert check_features(c).status == "ok"
    c.execute("DELETE FROM computed_features WHERE data_id=%s AND date=%s",
              (ids[0], days[-1]))
    r = check_features(c)
    assert r.status == "fail" and "qops_f" in r.message


def test_feature_without_recent_values_is_named(world):
    """The check cannot judge it, so it must say so rather than skip it."""
    from gefion.ops_check import check_features
    c, ids, days = world
    _seed_feature(c, ids[0], days)
    _seed_feature(c, ids[0], [days[0] - dt.timedelta(days=200)], name="qops_old")
    r = check_features(c)
    assert r.status == "ok"
    assert "qops_old" in r.details["no_recent_values"]
    assert "qops_f" not in r.details["no_recent_values"]
    assert "qops_old" in r.message


def test_features_check_ignores_locks_on_old_chunks(world):
    """Compression locks old chunks for long stretches; that is not a stall."""
    from gefion.ops_check import check_features
    c, ids, days = world
    old = days[0] - dt.timedelta(days=400)
    _seed_feature(c, ids[0], [old] + days)
    chunk = c.execute(
        "SELECT tableoid::regclass::text FROM computed_features "
        "WHERE data_id=%s AND date=%s", (ids[0], old)).fetchone()[0]
    assert chunk != "computed_features", "expected a hypertable chunk"
    holder = psycopg.connect(schema.test_db_url())
    try:
        holder.execute(f"LOCK TABLE {chunk} IN ACCESS EXCLUSIVE MODE")
        c.execute("SET lock_timeout = '500ms'")
        assert check_features(c).status == "ok"
    finally:
        c.execute("RESET lock_timeout")
        holder.rollback()
        holder.close()


def test_features_never_computed_is_not_a_pass(world):
    from gefion.ops_check import check_features
    c, _, _ = world
    assert check_features(c).status == "unknown"


def test_predictions_current_behind_and_absent(world):
    from gefion.ops_check import check_predictions
    c, ids, days = world
    assert check_predictions(c, model_name="qops_model").status == "fail"
    mid = c.execute(
        "INSERT INTO ml_models (name, version, algorithm, hyperparams, "
        "artifact_uri) VALUES ('qops_model','v1','quantile','{}','x') "
        "RETURNING id").fetchone()[0]
    ins = ("INSERT INTO predictions (model_id,data_id,prediction_date,"
           "horizon_days,prediction_type,prediction_values) "
           "VALUES (%s,%s,%s,5,'quantile','{}')")
    c.execute(ins, (mid, ids[0], days[-2]))
    r = check_predictions(c, model_name="qops_model")
    assert r.status == "fail" and "1 session" in r.message
    c.execute(ins, (mid, ids[0], days[-1]))
    assert check_predictions(c, model_name="qops_model").status == "ok"


def test_predictions_without_a_model_is_explicitly_skipped(world):
    from gefion.ops_check import check_predictions
    r = check_predictions(world[0], model_name=None)
    assert r.status == "skipped" and "--model-name" in r.message


def test_blocked_session_is_named_with_its_blocker(world):
    """The unproven August hypothesis: one session's lock stalls every writer."""
    import threading
    import time
    from gefion.ops_check import check_stuck_sessions
    c, _, _ = world
    url = schema.test_db_url()
    holder = psycopg.connect(url)
    waiter = psycopg.connect(url)
    try:
        holder.execute("LOCK TABLE stocks IN ACCESS EXCLUSIVE MODE")
        t = threading.Thread(
            target=lambda: waiter.execute("SELECT 1 FROM stocks LIMIT 1"))
        t.start()
        blocked = []
        for _ in range(50):
            r = check_stuck_sessions(c, max_minutes=0)
            blocked = r.details["blocked"]
            if blocked:
                break
            time.sleep(0.1)
        assert r.status == "fail"
        assert any(holder.info.backend_pid in b["blocked_by"] for b in blocked)
        assert check_stuck_sessions(c, max_minutes=60).status == "ok"
    finally:
        holder.rollback()
        t.join(timeout=10)
        holder.close()
        waiter.close()


# --- whole run and CLI ----------------------------------------------------------------

def _invoke(*args):
    from gefion.cli import app
    r = CliRunner().invoke(app, ["ops-check", "--json", *args])
    return r, json.loads(r.output.strip().splitlines()[-1])


DEAD = "postgresql://nobody:x@127.0.0.1:1/none"


def test_unreachable_database_fails_and_still_checks_backups(tmp_path):
    r, p = _invoke("--db-url", DEAD, "--backup-dir", str(tmp_path))
    assert r.exit_code == 1 and p["ok"] is False
    by = {c["name"]: c["status"] for c in p["checks"]}
    assert by["database"] == "fail" and by["backups"] == "fail"


def test_exit_zero_reports_the_failure_without_failing_the_process():
    r, p = _invoke("--db-url", DEAD, "--exit-zero")
    assert r.exit_code == 0 and p["ok"] is False


def test_a_crashing_check_is_unknown_and_does_not_hide_the_others(world, monkeypatch):
    from gefion import ops_check

    def boom(*a, **k):
        raise RuntimeError("kaput")
    monkeypatch.setattr(ops_check, "check_prices", boom)
    report = ops_check.run_ops_checks(schema.test_db_url())
    by = {c["name"]: c for c in report["checks"]}
    assert report["ok"] is False
    assert by["prices"]["status"] == "unknown" and "kaput" in by["prices"]["message"]
    assert {"features", "stuck_sessions", "backups"} <= set(by)


def test_mcp_tool_exists():
    server = (pathlib.Path(__file__).parent.parent / "mcp-server"
              / "server.py").read_text()
    assert 'name="ops_check"' in server and 'name == "ops_check"' in server


# --- a dump must be readable before it counts as a backup ------------------------------

def test_check_dump_readable_rejects_empty_and_garbage(tmp_path):
    from gefion.backup import check_dump_readable
    empty = tmp_path / "empty.dump"
    empty.touch()
    with pytest.raises(RuntimeError, match="empty"):
        check_dump_readable(empty)
    if not shutil.which("pg_restore"):
        pytest.skip("pg_restore not on PATH")
    garbage = tmp_path / "garbage.dump"
    garbage.write_bytes(b"not a dump")
    with pytest.raises(RuntimeError, match="pg_restore"):
        check_dump_readable(garbage)


def test_empty_dump_writes_no_manifest(tmp_path, monkeypatch):
    """pg_dump exiting 0 with a 0-byte file must not look like a backup."""
    from gefion import backup
    monkeypatch.setattr(backup.shutil, "which", lambda n: f"/usr/bin/{n}")

    def fake_run(cmd, **kw):
        out = [a for a in cmd if str(a).startswith("--file=")][0][7:]
        pathlib.Path(out).touch()
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="empty"):
        backup.dump_whole_db("postgresql://x", str(tmp_path / "b"))
    assert not (tmp_path / "b" / "manifest.json").exists()


def test_retention_keeps_the_last_good_backup_from_before_a_gap():
    """#278: the first success after a 16-week gap would have pruned every
    earlier good backup, leaving one unproven dump."""
    from gefion.backup import select_survivors
    d = dt.datetime
    backups = [(d(2026, 7, 26), "jul26"), (d(2026, 8, 2), "aug2"),
               (d(2026, 8, 9), "aug9"), (d(2026, 11, 29), "nov29")]
    keep, prune = select_survivors(backups, now=d(2026, 11, 29, 1))
    assert [k for _, k in keep] == ["aug9", "nov29"]
    assert [k for _, k in prune] == ["jul26", "aug2"]


def test_human_output_is_one_line_per_check_and_never_ticks_a_failure():
    from gefion.cli import app
    r = CliRunner().invoke(app, ["ops-check", "--db-url", DEAD])
    assert r.exit_code == 1
    lines = r.output.strip().splitlines()
    assert any(line.startswith("FAIL") and "database" in line for line in lines)
    assert "✓" not in r.output and "details" not in r.output
