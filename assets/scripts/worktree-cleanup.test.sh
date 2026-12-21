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
EXPECTED_TOTAL=59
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
# GH_HOOK (a shell snippet) runs during `gh`, i.e. inside apply's fresh audit: it simulates a change
# made after the plan and after the audit started.
cat > "$FAKEBIN/gh" <<'GH'
#!/bin/sh
[ -n "${GH_HOOK:-}" ] && sh -c "$GH_HOOK"
case "$1" in
  api) [ -n "${GH_API_SLEEP:-}" ] && sleep "$GH_API_SLEEP"
       case "$2" in
         repos/o/app) [ "${GH_REPO_FAIL:-}" = 1 ] && { echo "HTTP 404 Not Found" >&2; exit 1; }; echo 123 ;;
         *) [ "${GH_API_FAIL:-}" = 1 ] && { echo "boom" >&2; exit 1; }
            [ "${GH_API_404:-}" = 1 ] && { echo "HTTP 404 Not Found" >&2; exit 1; }
            echo "${GH_PROTECTED_OUT:-false}" ;;
       esac ;;
  *) echo "${GH_PR_JSON:-[]}" ;;
esac
GH
chmod +x "$FAKEBIN/gh"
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
  && echo '*.log' >> "$REPO/.git/info/exclude" )

# A: clean, head == base          -> REMOVE
git -C "$REPO" worktree add -q -b a-clean "$TMP/proj/app-a" main
git -C "$REPO" push -q origin a-clean   # a remote branch that must survive local branch deletion
A_TIP=$(git -C "$REPO" rev-parse a-clean)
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
check "A merged branch deleted locally" "! git -C $REPO rev-parse -q --verify refs/heads/a-clean >/dev/null"
check "A remote branch untouched" "git -C $TMP/bare.git rev-parse -q --verify refs/heads/a-clean >/dev/null"
check "branch note records name and tip before deletion" "grep -q \"a-clean.*$A_TIP\" $TMP/vault/*branches-deleted.md"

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
check "exactly one short archive note" "[ \$(ls $TMP/vault/*app-b* | wc -l) -eq 1 ] && [ \$(wc -l < $TMP/vault/*app-b*.md) -lt 20 ]"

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


# ---- cases from independent review ------------------------------------------------------------
apply_one() { python3 -I "$SUT" apply --plan "$PLAN" --path "$1" --archive-dir "${ARCHDIR:-$TMP/arch}" --vault-dir "$TMP/vault" "${AUD[@]}" --yes 2>&1; }
replan() { python3 -I "$SUT" plan --root "$TMP/proj" "${AUD[@]}" --out "$PLAN" >/dev/null 2>&1; }

# tracked-edit-only worktree: archive completes (needs --force) and removes
git -C "$REPO" worktree add -q -b h-tracked "$TMP/proj/app-h" main; age "$TMP/proj/app-h"
( cd "$TMP/proj/app-h" && echo t >> f.txt )
replan
check "tracked-only is ARCHIVE" "[ \"\$(act app-h action)\" = ARCHIVE ]"
apply_one "$TMP/proj/app-h" >/dev/null; rc=$?
check "tracked-only archive completes" "[ ! -d $TMP/proj/app-h ] && ls $TMP/arch/app/*app-h*/tracked.patch >/dev/null 2>&1"

# drift: lsof reports a process only AFTER the archive was written (3rd call) -> nothing removed, archive kept
git -C "$REPO" worktree add -q -b i-drift "$TMP/proj/app-i" main; age "$TMP/proj/app-i"
( cd "$TMP/proj/app-i" && echo u > untracked-i.txt )
replan
printf '#!/bin/sh\nn=$(cat "$LSOF_COUNT" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "$LSOF_COUNT"\n[ "$n" -ge 3 ] && echo "n%s"\nexit 0\n' "$TMP/proj/app-i" > "$FAKEBIN/lsof"
export LSOF_COUNT="$TMP/lsof.count"; rm -f "$LSOF_COUNT"
out=$(apply_one "$TMP/proj/app-i"); rc=$?
check "late-appearing process stops removal" "[ $rc -eq 1 ] && [ -f $TMP/proj/app-i/untracked-i.txt ] && grep -q 'process now has its cwd' <<<\"\$out\""
printf '#!/bin/sh\n[ -n "${FAKE_LSOF_FILE:-}" ] && cat "$FAKE_LSOF_FILE"\nexit 0\n' > "$FAKEBIN/lsof"; unset LSOF_COUNT

# snapshot comparison sees content drift under the same file names
drift=$(python3 -I -B - "$SUT" "$TMP/proj/app-i" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("wc", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
audit, _ = m.load_audit()
a = m.snapshot(audit, sys.argv[2])
open(sys.argv[2] + "/untracked-i.txt", "w").write("changed after archive")
b = m.snapshot(audit, sys.argv[2])
open(sys.argv[2] + "/f.txt", "a").write("tracked drift")
c = m.snapshot(audit, sys.argv[2])
print(m.same_snapshot(a, a), m.same_snapshot(a, b), m.same_snapshot(b, c))
PY
)
check "snapshot detects untracked + tracked content drift" "[ \"$drift\" = 'True False False' ]"

# submodule -> REVIEW, and apply refuses even if a stale plan said ARCHIVE
SUBSRC="$TMP/subsrc"; git init -q -b main "$SUBSRC"; ( cd "$SUBSRC" && echo s > s.txt && git add s.txt && git commit -qm s )
git -C "$REPO" worktree add -q -b j-sub "$TMP/proj/app-j" main; age "$TMP/proj/app-j"
( cd "$TMP/proj/app-j" && git -c protocol.file.allow=always submodule add -q "$SUBSRC" sub >/dev/null 2>&1 && git commit -qm addsub && echo x > top-untracked.txt )
( cd "$TMP/proj/app-j" && GIT_COMMITTER_DATE="2020-01-01T00:00:00" git commit -q --amend --no-edit --date=2020-01-01T00:00:00 )
replan
check "submodule worktree is REVIEW" "[ \"\$(act app-j action)\" = REVIEW ]"
python3 - "$PLAN" "$TMP/proj/app-j" <<'PY'
import json, sys
p = json.load(open(sys.argv[1]))
for r in p["rows"]:
    if r["path"] == sys.argv[2]: r["action"] = "ARCHIVE"
json.dump(p, open(sys.argv[1], "w"))
PY
out=$(apply_one "$TMP/proj/app-j"); rc=$?
check "submodule worktree refused by apply" "[ $rc -eq 1 ] && [ -d $TMP/proj/app-j/sub ] && grep -q submodule <<<\"\$out\""

# skip-worktree edits are invisible to status/diff -> REVIEW
git -C "$REPO" worktree add -q -b k-skip "$TMP/proj/app-k" main; age "$TMP/proj/app-k"
( cd "$TMP/proj/app-k" && git update-index --skip-worktree f.txt && echo hidden >> f.txt )
replan
check "skip-worktree worktree is REVIEW" "[ \"\$(act app-k action)\" = REVIEW ]"

# prune: exact-set only, and a detached commit is pinned before pruning
git -C "$REPO" worktree add -q -b l-gone "$TMP/proj/app-l" main
git -C "$REPO" worktree add -q --detach "$TMP/proj/app-m" main
( cd "$TMP/proj/app-m" && echo d > d.txt && git add d.txt && git commit -qm detached-work )
DET=$(git -C "$TMP/proj/app-m" rev-parse HEAD)
rm -rf "$TMP/proj/app-l" "$TMP/proj/app-m"
replan
out=$(apply_one "$TMP/proj/app-l"); rc=$?
check "prune refused when it would also drop an unselected entry" "[ $rc -eq 1 ] && git -C $REPO worktree list | grep -q app-l"
python3 -I "$SUT" apply --plan "$PLAN" --path "$TMP/proj/app-l" --path "$TMP/proj/app-m" --archive-dir "$TMP/arch" --vault-dir "$TMP/vault" "${AUD[@]}" --yes >/dev/null 2>&1; rc=$?
check "exact-set prune works" "[ $rc -eq 0 ] && ! git -C $REPO worktree list | grep -q 'app-[lm]'"
check "detached commit pinned by a ref" "git -C $REPO for-each-ref --contains $DET refs/archive/prune | grep -q ."

# output dirs inside a worktree are refused up front
ARCHDIR="$TMP/proj/app-c/arch" apply_one "$TMP/proj/app-c" >/dev/null; rc=$?
check "archive dir inside a worktree refused (exit 2)" "[ $rc -eq 2 ] && [ -d $TMP/proj/app-c ]"

# a pre-existing loose-mode plan file is replaced with a 0600 one
touch "$TMP/loose.json"; chmod 644 "$TMP/loose.json"
python3 -I "$SUT" plan --root "$TMP/proj" "${AUD[@]}" --out "$TMP/loose.json" >/dev/null 2>&1
check "plan --out replaces a loose file with mode 600" "[ \"\$(stat -c %a $TMP/loose.json 2>/dev/null || stat -f %Lp $TMP/loose.json)\" = 600 ]"

# vault note frontmatter cannot be injected from a hostile branch name
inj=$(python3 -I -B - "$SUT" "$TMP/vault" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("wc", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
f = {"path": "/x/wt", "branch": 'a`\nowner: evil', "head": "a" * 40, "needs": ["commits"]}
p = m.vault_note(sys.argv[2], f, '/r/we"ird\nrepo', {"files": {}}, "/arch", False, "2026-01-01", "abcd1234")
t = open(p).read(); print(t.count("\n---\n") , "owner: evil" in t.split("\n---\n")[0] or "\nowner: evil" in t)
PY
)
check "vault note neutralises hostile names" "[ \"$inj\" = '1 False' ]"


# ---- cases from the delta review ----------------------------------------------------------------
# a tracked edit made DURING apply's fresh audit is archived (patch written from the snapshot), not lost
git -C "$REPO" worktree add -q -b n-late "$TMP/proj/app-n" main; age "$TMP/proj/app-n"
( cd "$TMP/proj/app-n" && echo u > untracked-n.txt )
replan
GH_HOOK="echo LATE-EDIT >> $TMP/proj/app-n/f.txt" apply_one "$TMP/proj/app-n" >/dev/null; rc=$?
check "late tracked edit is archived, not lost" "[ $rc -eq 0 ] && grep -rq LATE-EDIT $TMP/arch/app/*app-n*/tracked.patch"

# a REMOVE row that gains an ignored file during apply is refused (plain remove deletes ignored files)
git -C "$REPO" worktree add -q -b o-late "$TMP/proj/app-o" main; age "$TMP/proj/app-o"
replan
check "app-o planned REMOVE" "[ \"\$(act app-o action)\" = REMOVE ]"
out=$(GH_HOOK="echo secret > $TMP/proj/app-o/late.log" apply_one "$TMP/proj/app-o"); rc=$?
check "REMOVE row that gained a file is refused" "[ $rc -eq 1 ] && [ -f $TMP/proj/app-o/late.log ]"

# prune must not drop a worktree whose directory exists but whose .git file is gone
git -C "$REPO" worktree add -q -b p-gone "$TMP/proj/app-p" main
git -C "$REPO" worktree add -q -b q-nogit "$TMP/proj/app-q" main
rm -rf "$TMP/proj/app-p"; rm -f "$TMP/proj/app-q/.git"
replan
out=$(apply_one "$TMP/proj/app-p"); rc=$?
check "prune refused when git would also drop a .git-less worktree" "[ $rc -eq 1 ] && git -C $REPO worktree list | grep -q app-q"
git -C "$REPO" worktree prune >/dev/null 2>&1

# hardlinked untracked files go to REVIEW
git -C "$REPO" worktree add -q -b r-hard "$TMP/proj/app-r" main; age "$TMP/proj/app-r"
( cd "$TMP/proj/app-r" && echo h > h1.txt && ln h1.txt h2.txt )
replan
check "hardlinked untracked files are REVIEW" "[ \"\$(act app-r action)\" = REVIEW ]"


# ---- branch deletion ------------------------------------------------------------------------------
mkwt() { git -C "$REPO" worktree add -q -b "$1" "$TMP/proj/app-$2" main; age "$TMP/proj/app-$2"; }
branch_exists() { git -C "$REPO" rev-parse -q --verify "refs/heads/$1" >/dev/null; }

# squash-merged: tip is NOT an ancestor of base, but a merged PR whose head equals the tip proves it
mkwt s-squash s; ( cd "$TMP/proj/app-s" && echo sq > sq.txt && git add sq.txt && git commit -qm sq )
( cd "$TMP/proj/app-s" && GIT_COMMITTER_DATE="2020-01-01T00:00:00" git commit -q --amend --no-edit --date=2020-01-01T00:00:00 )
S_TIP=$(git -C "$REPO" rev-parse s-squash)
export GH_PR_JSON="[{\"number\":1,\"state\":\"MERGED\",\"headRefOid\":\"$S_TIP\"}]"
replan
check "squash-merged worktree planned REMOVE" "[ \"\$(act app-s action)\" = REMOVE ]"
apply_one "$TMP/proj/app-s" >/dev/null
check "squash-merged branch deleted on PR proof" "! branch_exists s-squash && ! [ -d $TMP/proj/app-s ]"
unset GH_PR_JSON

# protected (per GitHub), unknown protection, --keep-branches, and unmerged: all keep the branch
mkwt t-prot t; mkwt u-unknown u; mkwt v-keep v
replan
GH_PROTECTED_OUT=true apply_one "$TMP/proj/app-t" >/dev/null
check "protected branch kept (worktree still removed)" "branch_exists t-prot && [ ! -d $TMP/proj/app-t ]"
GH_API_FAIL=1 apply_one "$TMP/proj/app-u" >/dev/null
check "unanswered protection check keeps the branch" "branch_exists u-unknown && [ ! -d $TMP/proj/app-u ]"
python3 -I "$SUT" apply --plan "$PLAN" --path "$TMP/proj/app-v" --archive-dir "$TMP/arch" --vault-dir "$TMP/vault" --keep-branches "${AUD[@]}" --yes >/dev/null 2>&1
check "--keep-branches keeps the branch" "branch_exists v-keep && [ ! -d $TMP/proj/app-v ]"
check "unmerged (archived) branch kept" "branch_exists b-work"

# a name-protected branch is kept even when GitHub says unprotected
git -C "$REPO" worktree add -q -b release/9 "$TMP/proj/app-w" main; age "$TMP/proj/app-w"
replan
apply_one "$TMP/proj/app-w" >/dev/null
check "release/* branch kept by name rule, worktree removed" "branch_exists release/9 && [ ! -d $TMP/proj/app-w ]"

# nothing is deleted when the record cannot be written (vault dir is a file)
mkwt x-norec x; replan
: > "$TMP/notadir"
python3 -I "$SUT" apply --plan "$PLAN" --path "$TMP/proj/app-x" --archive-dir "$TMP/arch" --vault-dir "$TMP/notadir" "${AUD[@]}" --yes >/dev/null 2>&1; rc=$?
check "unwritable record: branch not deleted, worktree already gone" "branch_exists x-norec && [ $rc -ne 0 ] && [ ! -d $TMP/proj/app-x ]"


# ---- review round for the branch feature -----------------------------------------------------------
# gh timing out in the branch proof must not lose the archive note or the success line
git -C "$REPO" worktree add -q -b y-arch "$TMP/proj/app-y" main; age "$TMP/proj/app-y"
( cd "$TMP/proj/app-y" && echo y > y.txt && git add y.txt && git commit -qm y && echo yy > untracked-y.txt )
( cd "$TMP/proj/app-y" && GIT_COMMITTER_DATE="2020-01-01T00:00:00" git commit -q --amend --no-edit --date=2020-01-01T00:00:00 )
replan
out=$(WORKTREE_CLEANUP_GH_TIMEOUT=1 GH_API_SLEEP=3 apply_one "$TMP/proj/app-y"); rc=$?
check "gh timeout: archive still reported, note kept, branch kept" "[ $rc -eq 0 ] && [ ! -d $TMP/proj/app-y ] && ls $TMP/vault/*app-y*.md >/dev/null 2>&1 && branch_exists y-arch && grep -q ARCHIVED <<<\"\$out\""

# 404 from the branch endpoint: unprotected only if the repo itself is visible to the token
mkwt p404 e1; mkwt p404b e2; replan
GH_API_404=1 apply_one "$TMP/proj/app-e1" >/dev/null
check "404 with a visible repo: branch deleted" "! branch_exists p404"
GH_API_404=1 GH_REPO_FAIL=1 apply_one "$TMP/proj/app-e2" >/dev/null
check "404 with an invisible repo: branch kept" "branch_exists p404b"

# names with characters a sanitiser would mangle are recorded exactly and restorable
git -C "$REPO" worktree add -q -b 'fix#12' "$TMP/proj/app-odd" main; age "$TMP/proj/app-odd"; replan
apply_one "$TMP/proj/app-odd" >/dev/null
ODD_TIP=$(grep -h "fix#12" $TMP/vault/*branches-deleted.md | sed -n 's/.* \([0-9a-f]\{40\}\) .*/\1/p' | head -1)
check "odd branch name deleted" "! branch_exists 'fix#12'"
bash -c "$(grep -h "fix#12" $TMP/vault/*branches-deleted.md | sed 's/   # .*//' )" 2>/dev/null
check "recorded restore command brings the odd name back" "branch_exists 'fix#12' && [ \"\$(git -C $REPO rev-parse 'fix#12')\" = \"\$ODD_TIP\" ]"

# a real merged branch WITH commits (tip != base before the merge) is deleted by the ancestor proof
git -C "$REPO" worktree add -q -b z-ff "$TMP/proj/app-z" main; age "$TMP/proj/app-z"
( cd "$TMP/proj/app-z" && echo z > z.txt && git add z.txt && git commit -qm z )
( cd "$TMP/proj/app-z" && GIT_COMMITTER_DATE="2020-01-01T00:00:00" git commit -q --amend --no-edit --date=2020-01-01T00:00:00 )
git -C "$REPO" merge -q --ff-only z-ff && git -C "$REPO" update-ref refs/remotes/origin/main main
replan
check "ff-merged worktree with commits planned REMOVE" "[ \"\$(act app-z action)\" = REMOVE ]"
zout=$(apply_one "$TMP/proj/app-z")
[ -d "$TMP/proj/app-z" ] || branch_exists z-ff && echo "DIAG apply output: $zout" && git -C "$REPO" branch -a -vv | head -20
check "ancestor-proof branch with commits deleted" "! branch_exists z-ff && [ ! -d $TMP/proj/app-z ]"

TOTAL=$((PASS+FAIL))
echo "worktree-cleanup.test: $PASS passed, $FAIL failed (of $TOTAL)"
[ "$FAIL" -eq 0 ] && [ "$TOTAL" -eq "$EXPECTED_TOTAL" ] || { [ "$TOTAL" -ne "$EXPECTED_TOTAL" ] && echo "expected $EXPECTED_TOTAL cases"; exit 1; }
