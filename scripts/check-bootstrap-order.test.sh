#!/usr/bin/env bash
# check-bootstrap-order.test.sh — regression tests for scripts/check-bootstrap-order.py (#398).
#
# Run: ./scripts/check-bootstrap-order.test.sh
# Exit: 0 all pass · 1 a case failed or no case ran
#
# Every case builds a synthetic fixture tree (a template plus stub scripts) and
# asserts the exit code and, for failures, a message substring. The harness
# itself fails if PASS is 0 (a harness that reports success over zero cases is
# a known false-safety-guard class).
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CHECK="$ROOT/scripts/check-bootstrap-order.py"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

PASS=0; FAIL=0
ok()  { PASS=$((PASS+1)); echo "  ok - $1"; }
bad() { FAIL=$((FAIL+1)); echo "  NOT OK - $1"; if [ -n "${2:-}" ]; then echo "      $2"; fi; return 0; }

# run <label> <want-rc> <root> [substring ...]
run() {
  local label="$1" want="$2" root="$3"; shift 3
  local out rc
  out="$(python3 "$CHECK" --root "$root" 2>&1)"; rc=$?
  if [ "$rc" -ne "$want" ]; then bad "$label" "expected exit $want, got $rc: $out"; return 0; fi
  local s
  for s in "$@"; do
    if ! grep -qF -- "$s" <<<"$out"; then bad "$label" "expected message to contain '$s', got: $out"; return 0; fi
  done
  ok "$label"
}

# tree — fresh fixture root: two callers that import the engine, one script that
# does not, and a test file that imports it but is never installed.
tree() {
  local d; d="$(mktemp -d "$TMP/t.XXXXXX")"
  mkdir -p "$d/generic" "$d/assets/scripts"
  printf 'RATES = {}\n' > "$d/assets/scripts/usage_accounting.py"
  printf 'import os\nfrom usage_accounting import RATES\n' > "$d/assets/scripts/usage-row.py"
  printf 'import usage_accounting\n' > "$d/assets/scripts/usage-trend.py"
  printf 'import os\n' > "$d/assets/scripts/seed.py"
  printf 'import usage_accounting\n' > "$d/assets/scripts/usage_accounting_test.py"
  echo "$d"
}
tpl() { printf '%s\n' "$2" > "$1/generic/session-lifecycle.md"; }   # tpl <root> <content>

SAME='The two copies of `usage_accounting.py` must be the same file version.'
FENCE='```'
BACKSLASH='\'

GOOD="Intro.

${FENCE}bash
mkdir -p ~/.claude/scripts ~/.claude/usage-history
cp assets/scripts/usage_accounting.py ~/.claude/scripts/
cp assets/scripts/usage_accounting.py ~/.claude/usage-history/
cp assets/scripts/seed.py assets/scripts/usage-row.py \\
   assets/scripts/usage-trend.py ~/.claude/scripts/
cp assets/scripts/usage-trend.py ~/.claude/usage-history/
${FENCE}

$SAME"

echo "check-bootstrap-order:"

R=$(tree); tpl "$R" "$GOOD"
run "engine to both directories before any caller passes" 0 "$R" "OK:" "2 importer(s)"

# The shape #398 reported: callers and engine in one command, trend's engine second.
R=$(tree); tpl "$R" "${FENCE}bash
cp assets/scripts/usage-row.py assets/scripts/usage_accounting.py \\
   assets/scripts/usage-trend.py ~/.claude/scripts/
cp assets/scripts/usage-trend.py assets/scripts/usage_accounting.py ~/.claude/usage-history/
${FENCE}
$SAME"
run "the pre-#398 block (engine inside the callers' copy) fails" 1 "$R" \
  "reaches ~/.claude/scripts/ in copy command 1, not before copy command 1" \
  "reaches ~/.claude/usage-history/ in copy command 2"

# Engine first to one place, but the second engine copy comes after the callers.
# With usage-trend.py symlinked into usage-history, the callers' copy has already
# written the trend beside the old engine.
R=$(tree); tpl "$R" "${FENCE}bash
cp assets/scripts/usage_accounting.py ~/.claude/scripts/
cp assets/scripts/usage-row.py assets/scripts/usage-trend.py ~/.claude/scripts/
cp assets/scripts/usage_accounting.py ~/.claude/usage-history/
cp assets/scripts/usage-trend.py ~/.claude/usage-history/
${FENCE}
$SAME"
run "second engine copy after the callers fails" 1 "$R" \
  "reaches ~/.claude/usage-history/ in copy command 3, not before copy command 2"

R=$(tree); tpl "$R" "${FENCE}bash
cp assets/scripts/usage_accounting.py ~/.claude/scripts/
cp assets/scripts/usage-row.py assets/scripts/usage-trend.py ~/.claude/scripts/
cp assets/scripts/usage-trend.py ~/.claude/usage-history/
${FENCE}
$SAME"
run "a caller directory that never receives the engine fails" 1 "$R" \
  "a caller is copied to ~/.claude/usage-history/ but usage_accounting.py never is"

R=$(tree); tpl "$R" "${FENCE}bash
cp assets/scripts/usage_accounting.py ~/.claude/scripts/
cp assets/scripts/usage_accounting.py ~/.claude/usage-history/
cp assets/scripts/usage-row.py assets/scripts/usage-trend.py ~/.claude/scripts/
${FENCE}"
run "dropping the same-version sentence fails" 1 "$R" "must be the same file version"

# Prose that names an engine copy is not a copy.
R=$(tree); tpl "$R" "First run cp assets/scripts/usage_accounting.py ~/.claude/scripts/ by hand.

${FENCE}bash
cp assets/scripts/usage-row.py ~/.claude/scripts/
${FENCE}
$SAME"
run "an engine copy outside a code fence does not count" 1 "$R" \
  "a caller is copied to ~/.claude/scripts/ but usage_accounting.py never is"

# Importers are found structurally: a new caller is held to the rule unlisted.
R=$(tree)
printf 'from usage_accounting import RATES\n' > "$R/assets/scripts/usage-new.py"
tpl "$R" "${FENCE}bash
cp assets/scripts/usage-new.py ~/.claude/scripts/
cp assets/scripts/usage_accounting.py ~/.claude/scripts/
${FENCE}
$SAME"
run "a newly added importer is detected without a name list" 1 "$R" \
  "already copies its caller(s) usage-new.py"

# A non-importer copied first is fine, and a test file that imports the engine
# is not a caller (it is never installed).
R=$(tree); tpl "$R" "${FENCE}bash
cp assets/scripts/seed.py assets/scripts/usage_accounting_test.py ~/.claude/scripts/
cp assets/scripts/usage_accounting.py ~/.claude/scripts/
cp assets/scripts/usage-row.py ~/.claude/scripts/
${FENCE}
$SAME"
run "non-importers and test files before the engine pass" 0 "$R" "OK:"

# Imports inside a function, a try block or a comma list are still imports; a
# docstring that mentions one is not.
R=$(tree)
printf 'def f():\n    from usage_accounting import RATES\n' > "$R/assets/scripts/usage-fn.py"
printf 'try:\n    import os, usage_accounting\nexcept ImportError:\n    pass\n' > "$R/assets/scripts/usage-try.py"
printf '"""\nimport usage_accounting\n"""\n' > "$R/assets/scripts/usage-doc.py"
tpl "$R" "${FENCE}bash
cp assets/scripts/usage-doc.py ~/.claude/scripts/
cp assets/scripts/usage-fn.py assets/scripts/usage-try.py ~/.claude/scripts/
cp assets/scripts/usage_accounting.py ~/.claude/scripts/
${FENCE}
$SAME"
run "indented and comma-listed imports are callers, docstrings are not" 1 "$R" \
  "not before copy command 2, which already copies its caller(s) usage-fn.py, usage-try.py"

# A re-wrapped sentence still states the rule.
R=$(tree); tpl "$R" "${FENCE}bash
cp assets/scripts/usage_accounting.py ~/.claude/scripts/
cp assets/scripts/usage-row.py ~/.claude/scripts/
${FENCE}
The two copies of \`usage_accounting.py\` must be the
same
file version."
run "a same-version sentence wrapped across lines passes" 0 "$R" "OK:"

# \$HOME and ~ name one directory; -t names the destination; && splits commands.
R=$(tree); tpl "$R" "${FENCE}bash
cp assets/scripts/usage_accounting.py \$HOME/.claude/scripts/ && cp -t \${HOME}/.claude/usage-history assets/scripts/usage_accounting.py
cp -p assets/scripts/usage-row.py ~/.claude/scripts/; cp assets/scripts/usage-trend.py ~/.claude/usage-history/
${FENCE}
$SAME"
run "\$HOME spellings, cp -t and && / ; splits read as one directory each" 0 "$R" \
  "reaches ~/.claude/scripts/, ~/.claude/usage-history/ before"

R=$(tree); tpl "$R" "${FENCE}bash
cp assets/scripts/usage-row.py ~/.claude/scripts/ && cp assets/scripts/usage_accounting.py ~/.claude/scripts/
${FENCE}
$SAME"
run "an && chain that copies the caller first fails" 1 "$R" "in copy command 2, not before copy command 1"

# Simple prefixes, clustered target-directory flags, and the long spelling.
R=$(tree); tpl "$R" "${FENCE}bash
# Ignore full-line comments, including cp -Z#tag assets/scripts/usage-row.py.
sudo cp -pvt \$HOME/.claude/scripts/ assets/scripts/usage_accounting.py
command cp --target-directory=\${HOME}/.claude/usage-history assets/scripts/usage_accounting.py
cp -pt\"\${HOME}/.claude/scripts\" assets/scripts/usage-row.py
cp -v -- assets/scripts/usage-trend.py ~/.claude/usage-history/
${FENCE}
$SAME"
run "simple prefixes, clustered -t and long target-directory are parsed" 0 "$R" \
  "reaches ~/.claude/scripts/, ~/.claude/usage-history/ before"

# A package-relative import does not resolve the standalone engine.
R=$(tree)
printf 'from .usage_accounting import RATES\n' > "$R/assets/scripts/usage-relative.py"
tpl "$R" "${FENCE}bash
cp assets/scripts/usage-relative.py ~/.claude/scripts/
cp assets/scripts/usage_accounting.py ~/.claude/scripts/
cp assets/scripts/usage-row.py ~/.claude/scripts/
${FENCE}
$SAME"
run "a relative-only import does not make a caller" 0 "$R" "2 importer(s)"

# A generic source variable never gives the scanner an assets/scripts path.
R=$(tree); tpl "$R" "${FENCE}bash
cp \"\$SCRIPTS/usage-row.py\" ~/.claude/scripts/
${FENCE}
$GOOD"
run "a generic source variable is ignored when it does not spell assets/scripts" 0 "$R" "OK:"

# An engine copy to a directory no caller uses is irrelevant to the order.
R=$(tree); tpl "$R" "${FENCE}bash
cp assets/scripts/usage_accounting.py ~/.claude/scripts/
cp assets/scripts/usage-row.py ~/.claude/scripts/
cp assets/scripts/usage_accounting.py ~/backup/
${FENCE}
$SAME"
run "a late engine copy to a caller-free directory passes" 0 "$R" "OK:"

# Bash removes a continued newline without inserting space into the path.
R=$(tree); tpl "$R" "${FENCE}bash
cp assets/scripts/usage-${BACKSLASH}
row.py ~/stray/
${FENCE}
$GOOD"
run "a continued caller filename is checked" 1 "$R" "a caller is copied to ~/stray/"

R=$(tree); tpl "$R" "$GOOD
${FENCE}bash
env cp assets/${BACKSLASH}
scripts/usage-row.py ~/stray/
${FENCE}"
run "a continued marker still exposes an unsupported command" 2 "$R" \
  "env cp assets/scripts/usage-row.py ~/stray/"

R=$(tree); tpl "$R" "${FENCE}bash
# A comment's final backslash is literal ${BACKSLASH}
cp assets/scripts/usage-row.py ~/stray/
${FENCE}
$GOOD"
run "a full-line comment cannot hide the next copy" 1 "$R" "a caller is copied to ~/stray/"

for prefix in "" '  '; do
  R=$(tree); tpl "$R" "${FENCE}bash
$prefix$BACKSLASH
# A comment can start after a continuation with no command text $BACKSLASH
cp assets/scripts/usage-row.py ~/stray/
${FENCE}
$GOOD"
  run "a comment after a continuation with ${#prefix} spaces cannot hide the next copy" 1 "$R" \
    "a caller is copied to ~/stray/"
done

# An escaped backslash or a backslash followed by space is not a continuation.
for suffix in "$BACKSLASH$BACKSLASH" "$BACKSLASH "; do
  R=$(tree); tpl "$R" "$GOOD
${FENCE}bash
cp assets/scripts/usage-row.py ~/stray/ $suffix
${FENCE}"
  run "rejects a literal backslash suffix '$suffix'" 2 "$R" \
    "is not plain sources and one destination"
done

# Leave a dangling continuation after a plain or quoted path at both boundaries.
for end in fence EOF; do
  for source in 'assets/scripts/usage-row.py' '"assets"/scripts/usage-row.py'; do
    R=$(tree); tpl "$R" "$GOOD
${FENCE}bash
cp $source ~/stray/ $BACKSLASH"
    if [ "$end" = fence ]; then
      printf '%s\n' "$FENCE" >> "$R/generic/session-lifecycle.md"
    fi
    run "rejects a dangling continuation at $end after $source" 2 "$R" \
      "is not plain sources and one destination"
  done
done

# Separators inside a quoted string cannot deliver the engine.
for separator in ';' '&&' '||'; do
  R=$(tree); tpl "$R" "${FENCE}bash
printf \"note$separator cp assets/scripts/usage_accounting.py ~/.claude/scripts/$separator note\"
cp assets/scripts/usage-row.py ~/.claude/scripts/
${FENCE}
$SAME"
  run "rejects a quoted $separator with a phantom engine copy" 2 "$R" "printf"
done

R=$(tree); tpl "$R" "${FENCE}bash
printf \"note; cp assets\"/scripts\"/usage_accounting.py ~/.claude/scripts/; note\"
cp assets/scripts/usage-row.py ~/.claude/scripts/
${FENCE}
$SAME"
run "whole-line tokenization detects a split marker around a quoted separator" 2 "$R" "printf"

# Fail closed.
R=$(tree); tpl "$R" "${FENCE}bash
cp assets/scripts/*.py ~/.claude/scripts/
cp assets/scripts/usage_accounting.py ~/.claude/scripts/
${FENCE}
$SAME"
run "a glob copy of assets/scripts cannot be checked" 2 "$R" "is not plain sources and one destination"

# Keep a fully valid bootstrap in these fixtures so a silent skip would pass.
for copy in \
  'cp assets/scripts/usage-row.py ~/backup/{first,second}/' \
  'cp assets/scripts/usage-row.py ~/backup/$HOME/scripts/' \
  'cp -t ~/backup/script? assets/scripts/usage-row.py' \
  'cp -pt$HOME/.claude/scripts/* assets/scripts/usage-row.py' \
  'cp --target-directory=/tmp/{first,second}/ assets/scripts/usage-row.py' \
  'cp -Z#tag assets/scripts/usage-row.py ~/.claude/scripts/' \
  'echo note # comment ; cp assets/scripts/usage-row.py ~/.claude/scripts/' \
  'cp assets/scripts/{usage-row.py,usage_accounting.py} ~/stray/' \
  'cp assets/scripts/usage-row.py ~/.claude/scripts/ | cat' \
  'cp assets/scripts/usage-row.py ~/.claude/scripts/ &' \
  'cp assets/scripts/usage-row.py `printf dir`' \
  'cp -pZ assets/scripts/usage-row.py ~/.claude/scripts/' \
  'cp --suffix .bak assets/scripts/usage-row.py ~/.claude/scripts/' \
  'cp -r assets/scripts ~/.claude/scripts/' \
  'cp -R assets/scripts ~/.claude/scripts/' \
  'cp -av assets/scripts ~/.claude/scripts/' \
  'cp assets/scripts/usage-row.py ~/.claude/scripts/ -pt' \
  'cp --target-directory= assets/scripts/usage-row.py' \
  'cp -t ~/.claude/scripts/ --target-directory=~/backup assets/scripts/usage-row.py' \
  'cp "$REGISTRY/assets/scripts/usage-row.py" ~/.claude/scripts/' \
  'sudo -u other cp assets/scripts/usage-row.py ~/.claude/scripts/' \
  'ENV=value cp assets/scripts/usage-row.py ~/.claude/scripts/' \
  'env cp assets/scripts/usage-row.py ~/.claude/scripts/' \
  'time cp assets/scripts/usage-row.py ~/.claude/scripts/' \
  'install assets/scripts/usage-row.py ~/.claude/scripts/' \
  'cp "assets/scripts/usage-row.py ~/.claude/scripts/'
do
  R=$(tree); tpl "$R" "$GOOD
${FENCE}bash
$copy
${FENCE}"
  run "rejects $copy" 2 "$R" "is not plain sources and one destination" "$copy"
done

# Redirection does not make two distinct destination directories the same.
for redirect in '>/dev/null' '> /dev/null'; do
  R=$(tree); tpl "$R" "${FENCE}bash
cp assets/scripts/usage_accounting.py ~/engine-dir/ $redirect
cp assets/scripts/usage-row.py ~/caller-dir/ $redirect
${FENCE}
$SAME"
  run "rejects redirection $redirect" 2 "$R" "is not plain sources and one destination" "$redirect"
done

# Tilde in an attached option value is not a dependable home-directory spelling.
for option in '-pvt~/.claude/scripts/' '--target-directory=~/.claude/scripts/'; do
  R=$(tree); tpl "$R" "${FENCE}bash
cp $option assets/scripts/usage_accounting.py
cp assets/scripts/usage-row.py ~/.claude/scripts/
${FENCE}
$SAME"
  run "rejects attached tilde in $option" 2 "$R" "is not plain sources and one destination" "$option"
done

# A literal path can look like the caller's home directory after quote stripping.
for copy in \
  "cp -pt'\$HOME/.claude/scripts/' assets/scripts/usage_accounting.py" \
  'cp -pt\$HOME/.claude/scripts/ assets/scripts/usage_accounting.py' \
  'cp -pt"~/.claude/scripts/" assets/scripts/usage_accounting.py' \
  'cp -pt"$""HOME/.claude/scripts/" assets/scripts/usage_accounting.py' \
  'cp -pt"$HOME_OTHER/.claude/scripts/" assets/scripts/usage_accounting.py' \
  'cp assets/scripts/usage_accounting.py "~/.claude/scripts/"' \
  'cp assets/scripts/usage_accounting.py ""~/.claude/scripts/' \
  'cp assets/scripts/usage_accounting.py ~"/.claude/scripts/"'
do
  R=$(tree); tpl "$R" "${FENCE}bash
$copy
cp assets/scripts/usage-row.py ~/.claude/scripts/
${FENCE}
$SAME"
  run "rejects literal or unresolved home spelling in $copy" 2 "$R" \
    "is not plain sources and one destination" "$copy"
done

# Interactive and no-clobber copies can leave the existing engine in place.
for option in '-i' '-n' '--interactive' '--no-clobber'; do
  R=$(tree); tpl "$R" "${FENCE}bash
cp $option assets/scripts/usage_accounting.py ~/.claude/scripts/
cp assets/scripts/usage-row.py ~/.claude/scripts/
${FENCE}
$SAME"
  run "rejects conditional flag $option" 2 "$R" "is not plain sources and one destination" "$option"
done

R=$(tree)
run "a missing template cannot be checked" 2 "$R" "cannot check" "unreadable"

R=$(tree); rm "$R"/assets/scripts/usage-row.py "$R"/assets/scripts/usage-trend.py
tpl "$R" "$GOOD"
run "no importer in assets/scripts cannot be checked" 2 "$R" "no script in assets/scripts imports"

R=$(tree); tpl "$R" "${FENCE}bash
cp assets/scripts/seed.py ~/.claude/scripts/
${FENCE}
$SAME"
run "a block that copies no importer cannot be checked" 2 "$R" "no fenced \`cp\`"

R=$(tree); rm -r "$R/assets/scripts"; tpl "$R" "$GOOD"
run "a missing assets/scripts cannot be checked" 2 "$R" "assets/scripts/ is missing"

# The registry's own template.
run "this repository's session-lifecycle template passes" 0 "$ROOT" "OK:"

echo
echo "check-bootstrap-order: $PASS passed, $FAIL failed"
if [ "$PASS" -eq 0 ]; then echo "  NOT OK - no case ran"; exit 1; fi
[ "$FAIL" -eq 0 ]
