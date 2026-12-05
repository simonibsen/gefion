"""The PR-title check that gates squash-merge subjects on main.

Releases are cut by semantic-release from the commit subject on main, and
squash merges use the PR title as that subject. A non-Conventional title
therefore merges cleanly but silently produces no release, so the check
must reject it rather than let it through.
"""
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_pr_title.sh"


def _run(title: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env={"PR_TITLE": title, "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("title", [
    "fix(features): split-adjust the dispatcher's price source",
    "feat: add universe export",
    "feat(ml)!: drop the legacy dataset format",
    "docs(deploy): describe tag-only releases",
    "chore: bump deps",
    "refactor(cli): extract stale-fundamentals query",
    "test: pin the PR-title rule",
    "perf(features): batch writer inserts",
    "build: pin setuptools-scm",
    "ci: add PR-title check",
    "revert: feat(ml): add x",
    "style: reformat",
])
def test_conventional_titles_pass(title: str) -> None:
    result = _run(title)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("title", [
    "automated change by 007 field agent",  # the subject that skipped a release
    "Fix the dispatcher",
    "fix:no space after colon",
    "fix: ",
    "fixes(features): wrong type",
    "fix(Features Area): spaces in scope",
    "",
])
def test_non_conventional_titles_fail(title: str) -> None:
    result = _run(title)
    assert result.returncode != 0
    assert "Conventional Commits" in result.stderr


def test_missing_title_fails() -> None:
    """An absent title is not a pass (blocking branch on unreadable input)."""
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
