"""Did the scheduled pipeline actually produce output?

A job that hangs looks exactly like one that is running: cron logs the start
either way and the job's own log stays silent. These checks therefore look
only at OUTPUT — price bars, features, predictions, readable backups — plus
sessions stuck on a lock, which is how a hang shows up inside the database.

Status semantics: "ok" and "skipped" (the caller did not ask for the check)
pass. "fail" and "unknown" (the answer could not be determined) do not.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any, Callable, Dict, List, Optional

import psycopg

from gefion.backup import check_dump_readable, verify_backup
from gefion.observability import create_span, set_attributes

PRICE_LOOKBACK_DAYS = 45
# Compression holds exclusive locks on old chunks while it works through them.
# Keep this well inside the policy's compress_after (set by db-tune), so the
# check reads only chunks that compression leaves alone. The window counts back
# from the newest bar, which can trail today by days.
FEATURE_LOOKBACK_DAYS = 21
# The expected-date rule does not model holidays, so one missing weekday is
# indistinguishable from a market holiday; two in a row is not.
MAX_PRICE_WEEKDAYS_BEHIND = 1
# The stock count drifts by a handful of listings a day; losing a fifth of the
# market at once means an ingest that stopped part-way.
MIN_PRICE_COVERAGE = 0.8
# Weekly backup plus a day of slack.
MAX_BACKUP_AGE_DAYS = 8
# A directory without a manifest this young may be a backup still running.
BACKUP_IN_PROGRESS_HOURS = 6
STUCK_SESSION_MINUTES = 30

# The checks must not hang on the very lock they exist to report.
_CONNECT_OPTIONS = "-c statement_timeout=120000 -c lock_timeout=10000"


@dataclass(frozen=True)
class CheckResult:
    """Outcome of one check."""

    name: str
    status: str  # ok | skipped | fail | unknown
    message: str
    details: Dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.status in ("ok", "skipped")


def _weekdays_between(after: date, through: date) -> int:
    """Weekdays in (after, through]."""
    days = (through - after).days
    return sum(1 for i in range(1, days + 1)
               if (after + timedelta(days=i)).weekday() < 5)


def check_prices(conn: psycopg.Connection, expected: date) -> CheckResult:
    """Newest price date is current, and covers the whole market."""
    rows = conn.execute(
        "SELECT date, count(*) FROM stock_ohlcv WHERE date > %s "
        "GROUP BY date ORDER BY date DESC",
        (expected - timedelta(days=PRICE_LOOKBACK_DAYS),)).fetchall()
    if not rows:
        return CheckResult(
            "prices", "fail",
            f"no price bars in the {PRICE_LOOKBACK_DAYS} days before {expected}")
    latest, latest_count = rows[0]
    behind = _weekdays_between(latest, expected)
    details: Dict[str, Any] = {
        "latest": str(latest), "expected": str(expected),
        "weekdays_behind": behind, "stocks_on_latest": latest_count}
    if behind > MAX_PRICE_WEEKDAYS_BEHIND:
        return CheckResult(
            "prices", "fail",
            f"newest price bar is {latest}, {behind} weekdays behind {expected}",
            details)
    if len(rows) > 1:
        typical = int(median(n for _, n in rows[1:]))
        details["typical_stocks"] = typical
        if latest_count < MIN_PRICE_COVERAGE * typical:
            return CheckResult(
                "prices", "fail",
                f"only {latest_count} of ~{typical} stocks have a bar on {latest}",
                details)
    return CheckResult(
        "prices", "ok", f"prices through {latest} ({latest_count} stocks)", details)


def measure_feature_freshness(conn: psycopg.Connection) -> Optional[Dict[str, Any]]:
    """Stalest active stock feature vs the newest bar, on a reference symbol.

    Stalest rather than freshest: one feature staying current must not hide
    the rest standing still. A single reference symbol and a bounded window
    keep this to an indexed lookup on recent chunks.

    A feature with no value in the window is either never computed for the
    reference symbol or stopped long ago. Those cannot be told apart here, so
    they are listed in ``no_recent_values``. If that is every feature,
    ``stalest_date`` and ``sessions_behind`` are None. Returns None if no bars
    exist.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT max(date) FROM stock_ohlcv")
        bars_latest = cur.fetchone()[0]
        if bars_latest is None:
            return None
        # A separate query: with the date inline as a subquery, the planner
        # cannot exclude chunks and scans the whole price history.
        cur.execute("SELECT min(data_id) FROM stock_ohlcv WHERE date = %s",
                    (bars_latest,))
        ref_id = cur.fetchone()[0]
        cur.execute(
            """SELECT fd.id, fd.name FROM feature_definitions fd
               WHERE fd.active AND fd.entity_table = 'stocks'
                 AND NOT EXISTS (
                     SELECT 1 FROM feature_functions ff
                     WHERE ff.name = fd.function_name
                       AND ff.scope <> 'stock')""")
        names = dict(cur.fetchall())
        cur.execute(
            """SELECT feature_id, max(date) FROM computed_features
               WHERE data_id = %s AND feature_id = ANY(%s) AND date > %s
               GROUP BY feature_id""",
            (ref_id, list(names),
             bars_latest - timedelta(days=FEATURE_LOOKBACK_DAYS)))
        latest = dict(cur.fetchall())
        no_recent = sorted(n for fid, n in names.items() if fid not in latest)
        stalest_name, stalest_date, sessions_behind = None, None, None
        if latest:
            stalest_id = min(latest, key=lambda fid: latest[fid])
            stalest_name, stalest_date = names[stalest_id], latest[stalest_id]
            cur.execute(
                "SELECT count(DISTINCT date) FROM stock_ohlcv "
                "WHERE data_id = %s AND date > %s", (ref_id, stalest_date))
            sessions_behind = cur.fetchone()[0]
        cur.execute("SELECT symbol FROM stocks WHERE id = %s", (ref_id,))
        return {
            "reference_symbol": cur.fetchone()[0],
            "bars_latest": str(bars_latest),
            "stalest_feature": stalest_name,
            "stalest_date": str(stalest_date) if stalest_date else None,
            "sessions_behind": sessions_behind,
            "no_recent_values": no_recent,
        }


def check_features(conn: psycopg.Connection) -> CheckResult:
    """Every active stock feature has caught up with the newest bar."""
    fresh = measure_feature_freshness(conn)
    if fresh is None:
        return CheckResult("features", "unknown", "no price bars to compare against")
    if fresh["stalest_date"] is None:
        return CheckResult(
            "features", "unknown",
            f"no features in the last {FEATURE_LOOKBACK_DAYS} days for "
            f"reference symbol {fresh['reference_symbol']}", fresh)
    behind = fresh["sessions_behind"]
    missing = fresh["no_recent_values"]
    note = (f"; not checked, no recent values for {fresh['reference_symbol']}: "
            f"{', '.join(missing)}" if missing else "")
    if behind:
        return CheckResult(
            "features", "fail",
            f"features are {behind} session(s) behind prices (stalest: "
            f"{fresh['stalest_feature']} at {fresh['stalest_date']}){note}", fresh)
    return CheckResult(
        "features", "ok", f"features through {fresh['stalest_date']}{note}", fresh)


def check_predictions(conn: psycopg.Connection,
                      model_name: Optional[str]) -> CheckResult:
    """The named model's predictions have caught up with the newest bar."""
    if not model_name:
        return CheckResult("predictions", "skipped", "no --model-name given")
    newest_bar = conn.execute("SELECT max(date) FROM stock_ohlcv").fetchone()[0]
    if newest_bar is None:
        return CheckResult(
            "predictions", "unknown", "no price bars to compare against")
    # Bounded: an open-ended max() reads every chunk of the predictions table.
    latest = conn.execute(
        "SELECT max(prediction_date) FROM predictions WHERE prediction_date > %s "
        "AND model_id = ANY(ARRAY(SELECT id FROM ml_models WHERE name = %s))",
        (newest_bar - timedelta(days=PRICE_LOOKBACK_DAYS), model_name)).fetchone()[0]
    if latest is None:
        return CheckResult(
            "predictions", "fail",
            f"no {model_name} predictions in the {PRICE_LOOKBACK_DAYS} days "
            f"before {newest_bar}")
    behind = conn.execute(
        "SELECT count(DISTINCT date) FROM stock_ohlcv WHERE date > %s",
        (latest,)).fetchone()[0]
    details = {"model": model_name, "latest": str(latest), "sessions_behind": behind}
    if behind:
        return CheckResult(
            "predictions", "fail",
            f"{model_name} predictions stop at {latest}, {behind} session(s) "
            "behind prices", details)
    return CheckResult(
        "predictions", "ok", f"{model_name} predictions through {latest}", details)


def check_stuck_sessions(conn: psycopg.Connection,
                         max_minutes: int = STUCK_SESSION_MINUTES) -> CheckResult:
    """No session has waited on a lock, or sat idle in a transaction, too long."""
    rows = conn.execute(
        """SELECT pid, wait_event_type = 'Lock' AS waiting,
                  extract(epoch FROM now() - CASE WHEN wait_event_type = 'Lock'
                      THEN query_start ELSE state_change END)::int / 60,
                  pg_blocking_pids(pid), left(query, 120)
           FROM pg_stat_activity
           WHERE datname = current_database() AND pid <> pg_backend_pid()
             AND ((wait_event_type = 'Lock'
                   AND query_start <= now() - make_interval(mins => %(m)s))
               OR (state LIKE 'idle in transaction%%'
                   AND state_change <= now() - make_interval(mins => %(m)s)))
           ORDER BY 3 DESC""", {"m": max_minutes}).fetchall()
    blocked = [{"pid": r[0], "minutes": r[2], "blocked_by": r[3], "query": r[4]}
               for r in rows if r[1]]
    idle = [{"pid": r[0], "minutes": r[2], "query": r[4]}
            for r in rows if not r[1]]
    details = {"blocked": blocked, "idle_in_transaction": idle}
    if not rows:
        return CheckResult("stuck_sessions", "ok", "no stuck sessions", details)
    parts = [f"pid {b['pid']} blocked {b['minutes']} min by {b['blocked_by']}"
             for b in blocked]
    parts += [f"pid {i['pid']} idle in transaction {i['minutes']} min" for i in idle]
    return CheckResult("stuck_sessions", "fail", "; ".join(parts), details)


def _verify_newest(path: Path, manifest: Dict[str, Any]) -> Optional[str]:
    """Why this backup is unusable, or None if it is fine."""
    if manifest.get("mode") != "whole_db":
        result = verify_backup(str(path))
        return None if result["valid"] else f"verification failed: {result}"
    dump = path / manifest["dump_file"]
    if not dump.exists():
        return f"{dump.name} is missing"
    size = dump.stat().st_size
    if size != manifest["total_bytes"]:
        return (f"{dump.name} is {size} bytes but its manifest says "
                f"{manifest['total_bytes']}")
    try:
        check_dump_readable(dump)
    except RuntimeError as exc:
        return str(exc)
    return None


def check_backups(root: Optional[Path], now: Optional[datetime] = None,
                  max_age_days: int = MAX_BACKUP_AGE_DAYS) -> CheckResult:
    """The newest backup under `root` is recent, complete and readable."""
    if root is None:
        return CheckResult("backups", "skipped", "no --backup-dir given")
    now = now or datetime.now(timezone.utc)
    if not root.is_dir():
        return CheckResult("backups", "fail", f"backup directory {root} does not exist")
    good, incomplete = [], []
    for child in (c for c in root.iterdir() if c.is_dir()):
        try:
            manifest = json.loads((child / "manifest.json").read_text())
            created = datetime.fromisoformat(
                manifest["created_at"].replace("Z", "+00:00"))
            if created.tzinfo is None:  # manifests are written in UTC
                created = created.replace(tzinfo=timezone.utc)
            good.append((created, child, manifest))
        except (OSError, ValueError, KeyError):
            incomplete.append((datetime.fromtimestamp(
                child.stat().st_mtime, timezone.utc), child))
    if not good:
        return CheckResult(
            "backups", "fail", f"no completed backup under {root}",
            {"incomplete": sorted(c.name for _, c in incomplete)})
    created, newest, manifest = max(good, key=lambda g: g[0])
    running_since = now - timedelta(hours=BACKUP_IN_PROGRESS_HOURS)
    newer = [(m, c) for m, c in incomplete if m > created]
    failed = sorted(c.name for m, c in newer if m <= running_since)
    age = now - created
    details = {
        "newest": newest.name, "age_days": round(age / timedelta(days=1), 1),
        "total_bytes": manifest.get("total_bytes"),
        "in_progress": sorted(c.name for m, c in newer if m > running_since),
        "failed_since": failed,
        "older_incomplete": sorted(c.name for m, c in incomplete if m <= created)}
    problems = []
    if age > timedelta(days=max_age_days):
        problems.append(f"newest backup {newest.name} is {age.days} days old")
    if failed:
        problems.append(f"backup(s) since then never completed: {', '.join(failed)}")
    broken = _verify_newest(newest, manifest)
    if broken:
        problems.append(f"{newest.name} is unusable: {broken}")
    if problems:
        return CheckResult("backups", "fail", "; ".join(problems), details)
    return CheckResult(
        "backups", "ok", f"newest backup {newest.name} is readable", details)


def _guarded(name: str, check: Callable[[], CheckResult]) -> CheckResult:
    """Run one check; a crash is an undetermined answer, never a pass."""
    try:
        return check()
    except Exception as exc:
        return CheckResult(name, "unknown", f"check could not run: {exc}".strip())


def run_ops_checks(db_url: str, backup_root: Optional[Path] = None,
                   model_name: Optional[str] = None,
                   expected: Optional[date] = None) -> Dict[str, Any]:
    """Run every check and return {"ok": bool, "checks": [...]}.

    Backups are checked even when the database is unreachable.
    """
    with create_span("ops_check.run") as span:
        results: List[CheckResult] = []
        try:
            conn = psycopg.connect(db_url, connect_timeout=10, autocommit=True,
                                   options=_CONNECT_OPTIONS)
        except psycopg.Error as exc:
            results.append(CheckResult("database", "fail", f"cannot connect: {exc}"))
        else:
            with conn:
                if expected is None:
                    from gefion.ingest.universe import _expected_market_date
                    expected = _expected_market_date()
                results += [
                    _guarded("prices", lambda: check_prices(conn, expected)),
                    _guarded("features", lambda: check_features(conn)),
                    _guarded("predictions",
                             lambda: check_predictions(conn, model_name)),
                    _guarded("stuck_sessions", lambda: check_stuck_sessions(conn)),
                ]
        results.append(_guarded("backups", lambda: check_backups(backup_root)))
        ok = all(r.passed for r in results)
        set_attributes(span, ok=ok,
                       failed=",".join(r.name for r in results if not r.passed))
        return {"ok": ok, "checks": [asdict(r) for r in results]}
