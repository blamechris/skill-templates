#!/usr/bin/env bash
# Regression tests for assets/scripts/worktree-cleanup.py.
#
# Real git repos in a temp dir (main clone + linked worktrees); the audit runs
# --offline --no-gh --no-seeds so nothing touches the network or the vault. Archive
# and vault dirs are temp dirs. Does NOT `set -e`: a failing case is reported and the
# rest still run. EXPECTED_TOTAL guards against a harness that passes over zero cases.
set -uo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
export PYTHONDONTWRITEBYTECODE=1
SUT="$HERE/worktree-cleanup.py"
EXPECTED_TOTAL=24
TMP=$(cd "$(mktemp -d "${TMPDIR:-/tmp}/worktree-cleanup-test.XXXXXX")" && pwd -P)
trap 'rm -rf "$TMP"' EXIT
export PATH="$PATH:/usr/sbin"
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null

PASS=0; FAIL=0
ok()   { PASS=$((PASS+1)); }
bad()  { FAIL=$((FAIL+1)); echo "FAIL: $1"; }
check() { if eval "$2"; then ok; else bad "$1"; fi; }

AUD=(--audit-arg=--no-seeds)
REPO="$TMP/proj/app"
mkdir -p "$TMP/proj" "$TMP/arch" "$TMP/vault"
# Fake gh (no network): every `pr list` answers "no PRs". Origin is a LOCAL bare repo reached through
# insteadOf, while the configured URL stays a github.com one so the audit derives a slug.
FAKEBIN="$TMP/fakebin"; mkdir -p "$FAKEBIN"
printf '#!/bin/sh\necho "[]"\n' > "$FAKEBIN/gh"; chmod +x "$FAKEBIN/gh"
# Fake lsof (not installed on every CI image, and a real process cannot be pinned deterministically):
# prints $FAKE_LSOF_FILE verbatim as `n<cwd>` lines; exit 0 with no output means "nothing is busy".
printf '#!/bin/sh\n[ -n "${FAKE_LSOF_FILE:-}" ] && cat "$FAKE_LSOF_FILE"\nexit 0\n' > "$FAKEBIN/lsof"; chmod +x "$FAKEBIN/lsof"
export PATH="$FAKEBIN:$PATH"
git init -q --bare -b main "$TMP/bare.git"
git init -q -b main "$REPO"
( cd "$REPO" && echo base > f.txt && git add f.txt && git commit -qm base \
  && git remote add origin https://github.com/o/app.git \
  && git config "url.$TMP/bare.git.insteadOf" https://github.com/o/app.git \
  && git push -q origin main && git fetch -q origin && git remote set-head origin main >/dev/null \
  && echo '*.log' >> "$(git rev-parse --git-common-dir)/info/exclude" )

# A: clean, head == base          -> REMOVE
git -C "$REPO" worktree add -q -b a-clean "$TMP/proj/app-a" main
# B: unmerged commit + dirty + untracked + ignored -> ARCHIVE
git -C "$REPO" worktree add -q -b b-work "$TMP/proj/app-b" main
( cd "$TMP/proj/app-b" && echo more > g.txt && git add g.txt && git commit -qm work && echo edit >> f.txt \
  && echo scratch > untracked.txt && echo evidence > run.log )
# C: same head as A                 -> duplicate tag
git -C "$REPO" worktree add -q -b c-dup "$TMP/proj/app-c" main
# D: busy (a process will hold its cwd)
git -C "$REPO" worktree add -q -b d-busy "$TMP/proj/app-d" main
# E: directory deleted by hand      -> PRUNE-REF
git -C "$REPO" worktree add -q -b e-gone "$TMP/proj/app-e" main
rm -rf "$TMP/proj/app-e"
age() { # make a worktree look old: gitdir mtime and head commit are both >14d old
  local adm; adm=$(git -C "$1" rev-parse --absolute-git-dir); touch -t 202001010000 "$adm/gitdir"; }
for w in a b c d; do age "$TMP/proj/app-$w"; done

# Make commit dates old enough for stale detection.
( cd "$TMP/proj/app-b" && GIT_COMMITTER_DATE="2020-01-01T00:00:00" git commit -q --amend --no-edit --date=2020-01-01T00:00:00 )

PLAN="$TMP/plan.json"
out=$(python3 -I "$SUT" plan --root "$TMP/proj" "${AUD[@]}" --out "$PLAN" 2>&1); rc=$?
check "plan exits 0" "[ $rc -eq 0 ]"
check "plan says dry run" "grep -q 'DRY RUN' <<<\"\$out\""
act() { python3 -I -c "import json,sys;p=json.load(open('$PLAN'));print([r for r in p['rows'] if r['path'].endswith('$1')][0]['$2'])"; }
check "A is REMOVE" "[ \"\$(act app-a action)\" = REMOVE ]"
check "B is ARCHIVE" "[ \"\$(act app-b action)\" = ARCHIVE ]"
check "E is PRUNE-REF" "[ \"\$(act app-e action)\" = PRUNE-REF ]"
check "A and C tagged duplicate" "[[ \"\$(act app-a tags)\" == *duplicate* && \"\$(act app-c tags)\" == *duplicate* ]]"
check "plan lists sizes" "[ \"\$(act app-b size_kb)\" != None ]"
check "plan changed nothing" "[ -d $TMP/proj/app-a ] && [ -d $TMP/proj/app-b ]"
check "plan file is mode 600" "[ \"\$(stat -c %a $PLAN 2>/dev/null || stat -f %Lp $PLAN)\" = 600 ]"

# apply without --yes is a dry run
python3 -I "$SUT" apply --plan "$PLAN" --path "$TMP/proj/app-a" "${AUD[@]}" >/dev/null 2>&1; rc=$?
check "apply without --yes refuses (exit 2)" "[ $rc -eq 2 ] && [ -d $TMP/proj/app-a ]"

# a path that is not in the plan is refused
python3 -I "$SUT" apply --plan "$PLAN" --path "$REPO" --archive-dir "$TMP/arch" --vault-dir "$TMP/vault" "${AUD[@]}" --yes >/dev/null 2>&1; rc=$?
check "main checkout refused" "[ $rc -eq 1 ] && [ -d $REPO/.git ]"

# a worktree some process has its cwd in is skipped (fake lsof reports it)
export FAKE_LSOF_FILE="$TMP/lsof.out"; echo "n$TMP/proj/app-d" > "$FAKE_LSOF_FILE"
python3 -I "$SUT" plan --root "$TMP/proj" "${AUD[@]}" --out "$PLAN" >/dev/null 2>&1
check "busy worktree planned KEEP" "[ \"\$(act app-d action)\" = KEEP ]"
python3 -I "$SUT" apply --plan "$PLAN" --path "$TMP/proj/app-d" --archive-dir "$TMP/arch" --vault-dir "$TMP/vault" "${AUD[@]}" --yes >/dev/null 2>&1; rc=$?
check "busy worktree refused by apply" "[ $rc -eq 1 ] && [ -d $TMP/proj/app-d ]"
rm -f "$FAKE_LSOF_FILE"; unset FAKE_LSOF_FILE

# REMOVE (A)
python3 -I "$SUT" apply --plan "$PLAN" --path "$TMP/proj/app-a" --archive-dir "$TMP/arch" --vault-dir "$TMP/vault" "${AUD[@]}" --yes >/dev/null 2>&1; rc=$?
check "A removed" "[ $rc -eq 0 ] && [ ! -d $TMP/proj/app-a ]"
check "A branch survives" "git -C $REPO rev-parse -q --verify refs/heads/a-clean >/dev/null"

# ARCHIVE (B)
bout=$(python3 -I "$SUT" apply --plan "$PLAN" --path "$TMP/proj/app-b" --archive-dir "$TMP/arch" --vault-dir "$TMP/vault" "${AUD[@]}" --yes 2>&1); rc=$?
[ $rc -eq 0 ] || echo "$bout"
check "B archived and removed" "[ $rc -eq 0 ] && [ ! -d $TMP/proj/app-b ]"
D=$(ls -d "$TMP/arch"/app/*b* 2>/dev/null | head -1)
check "B bundle verifies" "git -C $REPO bundle verify $D/head.bundle >/dev/null 2>&1"
check "B patch holds the tracked edit" "grep -q '^+edit' $D/tracked.patch"
check "B tarball has untracked + ignored" "tar tzf $D/files.tgz | grep -q untracked.txt && tar tzf $D/files.tgz | grep -q run.log"
check "B manifest hashes recorded" "grep -q head.bundle $D/manifest.json"
check "B branch survives" "git -C $REPO rev-parse -q --verify refs/heads/b-work >/dev/null"
check "exactly one short vault note" "[ \$(ls $TMP/vault | wc -l) -eq 1 ] && [ \$(wc -l < $TMP/vault/*.md) -lt 20 ]"

# PRUNE-REF (E), blocked when it would drop an unselected entry
python3 -I "$SUT" apply --plan "$PLAN" --path "$TMP/proj/app-e" --archive-dir "$TMP/arch" --vault-dir "$TMP/vault" "${AUD[@]}" --yes >/dev/null 2>&1; rc=$?
check "E pruned" "[ $rc -eq 0 ] && ! git -C $REPO worktree list | grep -q app-e"

# Cap: a too-large untracked set refuses and removes nothing
git -C "$REPO" worktree add -q -b f-big "$TMP/proj/app-f" main; age "$TMP/proj/app-f"
( cd "$TMP/proj/app-f" && echo x > a.txt && git add a.txt && git commit -qm w -q && head -c 3000000 /dev/zero > big.bin )
( cd "$TMP/proj/app-f" && GIT_COMMITTER_DATE="2020-01-01T00:00:00" git commit -q --amend --no-edit --date=2020-01-01T00:00:00 )
python3 -I "$SUT" plan --root "$TMP/proj" "${AUD[@]}" --out "$PLAN" >/dev/null 2>&1
python3 -I "$SUT" apply --plan "$PLAN" --path "$TMP/proj/app-f" --archive-dir "$TMP/arch" --vault-dir "$TMP/vault" --max-archive-mb 1 "${AUD[@]}" --yes >/dev/null 2>&1; rc=$?
check "over-cap archive refused, worktree kept" "[ $rc -eq 1 ] && [ -f $TMP/proj/app-f/big.bin ]"

TOTAL=$((PASS+FAIL))
echo "worktree-cleanup.test: $PASS passed, $FAIL failed (of $TOTAL)"
[ "$FAIL" -eq 0 ] && [ "$TOTAL" -eq "$EXPECTED_TOTAL" ] || { [ "$TOTAL" -ne "$EXPECTED_TOTAL" ] && echo "expected $EXPECTED_TOTAL cases"; exit 1; }
