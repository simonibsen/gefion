#!/usr/bin/env bash
# Fail unless $PR_TITLE is a Conventional Commits subject.
#
# Squash merges use the PR title as the commit subject on main, and
# semantic-release decides whether to cut a release from that subject. A
# title it cannot parse merges cleanly and releases nothing, with no error
# anywhere — so this check is what makes that failure visible.
#
# The title arrives via the environment, never interpolated into the script,
# so a title containing shell syntax is treated as data.
set -u

if [ -z "${PR_TITLE+x}" ]; then
  echo "PR_TITLE is not set; refusing to pass an unchecked title." >&2
  exit 2
fi

types='feat|fix|docs|refactor|test|chore|perf|build|ci|style|revert'
pattern="^(${types})(\([a-z0-9._/-]+\))?!?: [^ ].*"

if [[ "$PR_TITLE" =~ $pattern ]]; then
  echo "PR title OK: $PR_TITLE"
  exit 0
fi

cat >&2 <<EOF
PR title is not a Conventional Commits subject:
  "$PR_TITLE"
Expected: type(scope): description   (scope optional, '!' marks breaking)
Types: ${types//|/, }
Squash merges use this title as the commit on main; semantic-release cuts no
release for a subject it cannot parse. Edit the PR title to fix this check.
EOF
exit 1
