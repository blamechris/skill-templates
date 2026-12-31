#!/usr/bin/env bash
# End-to-end regression checks for fleet-bootstrap.py. Every target is under TMP.
set -uo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
REGISTRY=$(cd "$HERE/../.." && pwd)
SUT="$HERE/fleet-bootstrap.py"
PY=$(command -v python3.12 || command -v python3.11 || command -v python3.13 || command -v python3.14 || command -v python3)
"$PY" -c 'import sys; assert sys.version_info >= (3, 11)' || {
  echo 'Python 3.11+ required'
  exit 1
}
TMP=$(mktemp -d /tmp/fleet-bootstrap-test.XXXXXX)
# Canonical paths must reach restore shape checks on macOS, where /tmp is an alias.
TMP=$(cd "$TMP" && pwd -P)
trap 'rm -rf "$TMP"' EXIT
pass=0
fail=0
ok() { pass=$((pass + 1)); printf '  ok   %s\n' "$1"; }
bad() { fail=$((fail + 1)); printf '  FAIL %s\n' "$1"; [ -z "$2" ] || printf '       %s\n' "$2"; }
new_case() { mkdir -p "$TMP/$1/home"; }
run() {
  local name=$1
  shift
  out=$("$PY" "$SUT" --registry "$REGISTRY" --home "$TMP/$name/home" "$@" 2>&1)
  rc=$?
}
empty_home() { [ -z "$(ls -A "$TMP/$1/home")" ]; }
no_install() { [ ! -e "$TMP/$1/home/.fleet/AGENTS.md" ] && [ ! -e "$TMP/$1/home/.codex/AGENTS.md" ]; }

echo 'fleet-bootstrap.test.sh'

# Planning a fresh install must leave even the destination directories absent.
new_case dry
run dry
[ "$rc" -eq 0 ] && printf '%s' "$out" | grep -q 'PLAN: ' &&
  printf '%s' "$out" | grep -q 'Dry run; no files changed.' &&
  empty_home dry &&
  ok 'dry-run plans a fresh install without writing any file or directory' ||
  bad 'dry-run plans a fresh install without writing any file or directory' "rc=$rc $out"

# A late differing file must be detected before the first planned file is written.
new_case refuse
mkdir -p "$TMP/refuse/home/.gemini"
printf 'incumbent Gemini\n' > "$TMP/refuse/home/.gemini/GEMINI.md"
run refuse --apply
[ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'REFUSE: .*GEMINI.md differs' &&
  no_install refuse &&
  [ "$(cat "$TMP/refuse/home/.gemini/GEMINI.md")" = 'incumbent Gemini' ] &&
  [ ! -d "$TMP/refuse/home/.fleet/backups" ] &&
  ok 'existing-file refusal happens before any mutation or backup' ||
  bad 'existing-file refusal happens before any mutation or backup' "rc=$rc $out"

# Replacement preserves all incumbents in a private backup, retains unrelated
# TOML keys and table values, and leaves Claude untouched without live proof.
new_case replace
home="$TMP/replace/home"
mkdir -p "$home/.fleet" "$home/.gemini" "$home/.codex" "$home/.claude"
printf 'incumbent root\n' > "$home/.fleet/AGENTS.md"
printf 'incumbent Gemini\n' > "$home/.gemini/GEMINI.md"
printf 'incumbent Claude\n' > "$home/.claude/CLAUDE.md"
cat > "$home/.codex/config.toml" <<'TOML'
model = "gpt-existing"
project_doc_max_bytes = 8192
[sandbox_workspace_write]
network_access = true
TOML
run replace --replace-existing --apply
[ "$rc" -eq 0 ] && printf '%s' "$out" | grep -q '^Backups: ' &&
  ok 'replacement applies after explicit reconciliation flag' ||
  bad 'replacement applies after explicit reconciliation flag' "rc=$rc $out"
backup_paths=$(find "$home/.fleet/backups" -name paths.txt -print)
backup=$(dirname "$backup_paths")
[ -f "$backup/0-AGENTS.md" ] &&
  [ "$(cat "$backup/0-AGENTS.md")" = 'incumbent root' ] &&
  [ "$(cat "$backup/1-GEMINI.md")" = 'incumbent Gemini' ] &&
  grep -q 'project_doc_max_bytes = 8192' "$backup/2-config.toml" &&
  [ "$(wc -l < "$backup/paths.txt")" -eq 3 ] &&
  "$PY" -c 'import pathlib, stat, sys; assert stat.S_IMODE(pathlib.Path(sys.argv[1]).stat().st_mode) == 0o700' "$backup" &&
  ok 'all replaced files have private, readable backups' ||
  bad 'all replaced files have private, readable backups' "$backup_paths"
"$PY" -c 'import pathlib, sys, tomllib; d=tomllib.loads(pathlib.Path(sys.argv[1]).read_text()); assert d["project_doc_max_bytes"] == 65536; assert d["model"] == "gpt-existing"; assert d["sandbox_workspace_write"]["network_access"] is True' "$home/.codex/config.toml"
config_rc=$?
[ "$config_rc" -eq 0 ] &&
  ok 'instruction cap rises while model and table settings survive' ||
  bad 'instruction cap rises while model and table settings survive' "rc=$config_rc"
cmp -s "$home/.fleet/AGENTS.md" "$home/.codex/AGENTS.md" &&
  cmp -s "$home/.fleet/AGENTS.md" "$home/.gemini/GEMINI.md" &&
  cmp -s "$home/.fleet/AGENTS.md" "$REGISTRY/assets/AGENTS.md" &&
  ok 'provider copies equal the published root' ||
  bad 'provider copies equal the published root' 'provider copies differ'
[ "$(cat "$home/.claude/CLAUDE.md")" = 'incumbent Claude' ] &&
  printf '%s' "$out" | grep -q 'HOLD: Claude adapter unchanged' &&
  ok 'Claude stays untouched without the live import proof flag' ||
  bad 'Claude stays untouched without the live import proof flag' "$out"

# Explicit proof activates Claude. Private additions stay in Fleet and Codex;
# Gemini receives the root minus machine-local, without changing source assets.
new_case activate
home="$TMP/activate/home"
printf 'Machine-only rule: keep private notes local.\n' > "$TMP/activate/local.md"
printf 'Claude-only machine line.\n' > "$TMP/activate/claude-extra.md"
run activate --local-rules "$TMP/activate/local.md" \
  --claude-extra "$TMP/activate/claude-extra.md" \
  --claude-import-verified --apply
[ "$rc" -eq 0 ] && [ -f "$home/.claude/CLAUDE.md" ] &&
  grep -q 'Claude-only machine line.' "$home/.claude/CLAUDE.md" &&
  ok 'explicit live-proof flag activates the Claude import' ||
  bad 'explicit live-proof flag activates the Claude import' "rc=$rc $out"
cp "$REGISTRY/assets/AGENTS.md" "$TMP/gemini-root.md"
printf '\n' >> "$TMP/gemini-root.md"
grep -q '<!--default:machine-local-->' "$home/.fleet/AGENTS.md" &&
  grep -q 'Machine-only rule: keep private notes local.' "$home/.fleet/AGENTS.md" &&
  cmp -s "$home/.fleet/AGENTS.md" "$home/.codex/AGENTS.md" &&
  cmp -s "$TMP/gemini-root.md" "$home/.gemini/GEMINI.md" &&
  ok 'private additions reach Fleet and Codex while Gemini equals the root minus machine-local' ||
  bad 'private additions reach Fleet and Codex while Gemini equals the root minus machine-local' 'root copies or additions differ'

# Reapplying identical inputs needs no replacement flag and creates no backups.
run activate --local-rules "$TMP/activate/local.md" \
  --claude-extra "$TMP/activate/claude-extra.md" \
  --claude-import-verified --apply
[ "$rc" -eq 0 ] && ! printf '%s' "$out" | grep -q '^WRITE: ' &&
  [ ! -d "$home/.fleet/backups" ] &&
  ok 'a second identical apply is idempotent' ||
  bad 'a second identical apply is idempotent' "rc=$rc $out"

# Configuration parsing and override validation must fail before any install.
# Reconciliation alone cannot erase private blocks from any installed root copy.
run activate --replace-existing --apply
[ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'machine-only blocks.*machine-local' &&
  grep -q 'Machine-only rule:' "$home/.fleet/AGENTS.md" &&
  [ ! -d "$home/.fleet/backups" ] &&
  ok 'replace-existing alone refuses to drop an incumbent private block' ||
  bad 'replace-existing alone refuses to drop an incumbent private block' "rc=$rc $out"
printf 'Machine-only rule: modified text.\n' > "$TMP/activate/changed.md"
run activate --replace-existing --local-rules "$TMP/activate/changed.md" --apply
[ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'not identically re-supplied' &&
  [ ! -d "$home/.fleet/backups" ] &&
  ok 'same private ID with modified body refuses before writes' ||
  bad 'same private ID with modified body refuses before writes' "rc=$rc $out"

# Tagged additions work when the whole block is re-supplied. Gemini omits only
# machine-local and still protects all other incumbent machine-only blocks.
new_case local_blocks
home="$TMP/local_blocks/home"
cat > "$TMP/local_blocks/local.md" <<'RULES'
<!-- default:machine-local -->
# Private heading
Keep private notes local.
<!--default:my-machine-rule-->
Keep setting.
RULES
cp "$TMP/gemini-root.md" "$TMP/local_blocks/gemini.md"
printf '<!--default:my-machine-rule-->\nKeep setting.\n' >> "$TMP/local_blocks/gemini.md"
run local_blocks --local-rules "$TMP/local_blocks/local.md" --apply
[ "$rc" -eq 0 ] &&
  grep -q 'Keep private notes local.' "$home/.fleet/AGENTS.md" &&
  cmp -s "$home/.fleet/AGENTS.md" "$home/.codex/AGENTS.md" &&
  cmp -s "$TMP/local_blocks/gemini.md" "$home/.gemini/GEMINI.md" &&
  ok 'tagged private block stops at the next rule token in the Gemini copy' ||
  bad 'tagged private block stops at the next rule token in the Gemini copy' "rc=$rc $out"
printf '\n<!--default:gemini-only-local-->\nKeep a provider note.\n' >> "$home/.gemini/GEMINI.md"
run local_blocks --replace-existing --local-rules "$TMP/local_blocks/local.md" --apply
[ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'gemini-only-local' &&
  [ ! -d "$home/.fleet/backups" ] &&
  ok 'all root copies are checked for unsupplied machine-only blocks' ||
  bad 'all root copies are checked for unsupplied machine-only blocks' "rc=$rc $out"
printf '\n<!--default:gemini-only-local-->\nKeep a provider note.\n' >> "$TMP/local_blocks/local.md"
printf '\n<!--default:gemini-only-local-->\nKeep a provider note.\n' >> "$TMP/local_blocks/gemini.md"
run local_blocks --replace-existing --local-rules "$TMP/local_blocks/local.md" --apply
[ "$rc" -eq 0 ] && cmp -s "$TMP/local_blocks/gemini.md" "$home/.gemini/GEMINI.md" &&
  cmp -s "$home/.fleet/AGENTS.md" "$home/.codex/AGENTS.md" &&
  grep -q 'Keep a provider note.' "$home/.fleet/AGENTS.md" &&
  ok 're-supplied non-private provider rules reach Gemini without machine-local' ||
  bad 're-supplied non-private provider rules reach Gemini without machine-local' "rc=$rc $out"
run local_blocks --replace-existing --discard-local --apply
[ "$rc" -eq 0 ] && cmp -s "$home/.fleet/AGENTS.md" "$REGISTRY/assets/AGENTS.md" &&
  ok 'discard-local explicitly permits removing private blocks' ||
  bad 'discard-local explicitly permits removing private blocks' "rc=$rc $out"

# An older Gemini copy may contain machine-local. Removing it requires the
# replacement flag and a backup, but does not require re-supplying that block.
new_case gemini_private
home="$TMP/gemini_private/home"
mkdir -p "$home/.gemini" "$home/.fleet"
printf 'Incumbent root fixture.\n' > "$home/.fleet/AGENTS.md"
cp "$REGISTRY/assets/AGENTS.md" "$home/.gemini/GEMINI.md"
printf '\n<!--default:machine-local-->\nOld private fixture.\n' >> "$home/.gemini/GEMINI.md"
cp "$home/.gemini/GEMINI.md" "$TMP/gemini_private/incumbent.md"
run gemini_private --apply
[ "$rc" -eq 2 ] && [ ! -e "$home/.codex/AGENTS.md" ] &&
  [ "$(cat "$home/.fleet/AGENTS.md")" = 'Incumbent root fixture.' ] &&
  cmp -s "$TMP/gemini_private/incumbent.md" "$home/.gemini/GEMINI.md" &&
  ok 'removing an incumbent Gemini private block still requires replace-existing' ||
  bad 'removing an incumbent Gemini private block still requires replace-existing' "rc=$rc $out"
run gemini_private --replace-existing --apply
backup_paths=$(find "$home/.fleet/backups" -name paths.txt -print)
backup=$(dirname "$backup_paths")
[ "$rc" -eq 0 ] && cmp -s "$REGISTRY/assets/AGENTS.md" "$home/.gemini/GEMINI.md" &&
  cmp -s "$TMP/gemini_private/incumbent.md" "$backup/1-GEMINI.md" &&
  ok 'incumbent Gemini machine-local is backed up and removed without re-supply' ||
  bad 'incumbent Gemini machine-local is backed up and removed without re-supply' "rc=$rc $out"

# Gemini is the second manifest member, so refusal must also leave the earlier
# Fleet destination untouched. Check every installed/backup file's bytes and mode.
cp -pR "$home" "$TMP/gemini_private/installed"
for restore_mode in dry apply; do
  if [ "$restore_mode" = apply ]; then
    run gemini_private --restore "$backup" --apply
  else
    run gemini_private --restore "$backup"
  fi
  "$PY" - "$home" "$TMP/gemini_private/installed" <<'PY'
from pathlib import Path
import stat
import sys

def snapshot(root):
    return {p.relative_to(root): (p.read_bytes() if p.is_file() else None,
                                 stat.S_IMODE(p.stat().st_mode))
            for p in root.rglob('*')}

assert snapshot(Path(sys.argv[1])) == snapshot(Path(sys.argv[2]))
PY
  unchanged_rc=$?
  [ "$rc" -eq 2 ] && [ "$unchanged_rc" -eq 0 ] &&
    printf '%s' "$out" | grep -q 'REFUSE: .*1-GEMINI.md contains machine-local' &&
    ! printf '%s' "$out" | grep -q 'Old private fixture.' &&
    ok "restore $restore_mode refuses a Gemini private backup before changing any destination" ||
    bad "restore $restore_mode refuses a Gemini private backup before changing any destination" "rc=$rc unchanged_rc=$unchanged_rc $out"
done

new_case local_heading
run local_heading --local-rules "$TMP/local_blocks/local.md" --apply
sed 's/# Private heading/# Changed private heading/' "$TMP/local_blocks/local.md" > "$TMP/local_heading/changed.md"
run local_heading --replace-existing --local-rules "$TMP/local_heading/changed.md" --apply
[ "$rc" -eq 2 ] && [ ! -d "$TMP/local_heading/home/.fleet/backups" ] &&
  ok 'private headings are compared without drift normalization' ||
  bad 'private headings are compared without drift normalization' "rc=$rc $out"

new_case duplicate_incumbent
mkdir -p "$TMP/duplicate_incumbent/home/.fleet"
printf '<!--default:machine-local-->\nfirst\n<!--default:machine-local-->\nsecond\n' > "$TMP/duplicate_incumbent/home/.fleet/AGENTS.md"
printf 'second\n' > "$TMP/duplicate_incumbent/local.md"
run duplicate_incumbent --replace-existing --local-rules "$TMP/duplicate_incumbent/local.md" --apply
[ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'duplicate block ID' &&
  [ ! -d "$TMP/duplicate_incumbent/home/.fleet/backups" ] &&
  ok 'duplicate incumbent block IDs cannot hide private content' ||
  bad 'duplicate incumbent block IDs cannot hide private content' "rc=$rc $out"

# Atomic replacement preserves incumbents' modes; a newly installed script uses
# its source mode. Restore is a dry run by default and preserves raw backup bytes
# (including CRLF) and modes even when the current file's mode has changed.
new_case modes
home="$TMP/modes/home"
mkdir -p "$home/.fleet" "$home/.codex" "$home/.claude/scripts"
printf 'incumbent root\r\n' > "$home/.fleet/AGENTS.md"
printf 'incumbent script\r\n' > "$home/.claude/scripts/fleet-check.py"
printf 'model = "keep"\r\n' > "$home/.codex/config.toml"
chmod 640 "$home/.fleet/AGENTS.md"
chmod 751 "$home/.claude/scripts/fleet-check.py"
chmod 644 "$home/.codex/config.toml"
run modes --replace-existing --apply
"$PY" - "$home" "$REGISTRY" <<'PY'
import pathlib, stat, sys
home, registry = map(pathlib.Path, sys.argv[1:])
mode = lambda p: stat.S_IMODE(p.stat().st_mode)
assert mode(home / '.fleet/AGENTS.md') == 0o640
assert mode(home / '.claude/scripts/fleet-check.py') == 0o751
assert mode(home / '.codex/config.toml') == 0o644
assert mode(home / '.claude/scripts/session-seed.py') == mode(registry / 'assets/scripts/session-seed.py')
assert (home / '.claude/scripts/session-pulse.py').read_bytes() == (registry / 'assets/scripts/session-pulse.py').read_bytes()
assert mode(home / '.claude/scripts/session-pulse.py') == mode(registry / 'assets/scripts/session-pulse.py')
assert mode(home / '.gemini/GEMINI.md') == mode(registry / 'assets/AGENTS.md')
PY
mode_rc=$?
[ "$rc" -eq 0 ] && [ "$mode_rc" -eq 0 ] &&
  ok 'writes preserve incumbent modes and use source modes for new files' ||
  bad 'writes preserve incumbent modes and use source modes for new files' "rc=$rc mode_rc=$mode_rc $out"
backup=$(find "$home/.fleet/backups" -name paths.txt -print)
backup=$(dirname "$backup")
cp "$home/.fleet/AGENTS.md" "$TMP/modes/installed.md"
run modes --restore "$backup"
[ "$rc" -eq 0 ] && printf '%s' "$out" | grep -q '^PLAN RESTORE:' &&
  cmp -s "$home/.fleet/AGENTS.md" "$TMP/modes/installed.md" &&
  ok 'restore plans without changing installed bytes' ||
  bad 'restore plans without changing installed bytes' "rc=$rc $out"
chmod 600 "$home/.fleet/AGENTS.md" "$home/.claude/scripts/fleet-check.py" "$home/.codex/config.toml"
run modes --restore "$backup" --apply
"$PY" - "$backup" <<'PY'
import pathlib, stat, sys
backup = pathlib.Path(sys.argv[1])
for index, path in enumerate((backup / 'paths.txt').read_text().splitlines()):
    target = pathlib.Path(path)
    source = backup / f'{index}-{target.name}'
    assert target.read_bytes() == source.read_bytes(), path
    assert stat.S_IMODE(target.stat().st_mode) == stat.S_IMODE(source.stat().st_mode), path
PY
restore_rc=$?
[ "$rc" -eq 0 ] && [ "$restore_rc" -eq 0 ] &&
  ok 'restore round trip restores every incumbent byte and mode' ||
  bad 'restore round trip restores every incumbent byte and mode' "rc=$rc restore_rc=$restore_rc $out"

# Missing late backup members and redirected destinations refuse before any
# earlier manifest entry is restored.
printf 'current root\n' > "$home/.fleet/AGENTS.md"
rm "$backup/2-fleet-check.py"
run modes --restore "$backup" --apply
[ "$rc" -eq 2 ] && [ "$(cat "$home/.fleet/AGENTS.md")" = 'current root' ] &&
  ok 'restore validates every backup member before any mutation' ||
  bad 'restore validates every backup member before any mutation' "rc=$rc $out"
new_case restore_escape
mkdir -p "$TMP/restore_escape/backup"
printf '%s\n' "$TMP/restore_escape/outside.md" > "$TMP/restore_escape/backup/paths.txt"
printf 'private bytes\n' > "$TMP/restore_escape/backup/0-outside.md"
run restore_escape --restore "$TMP/restore_escape/backup" --apply
[ "$rc" -eq 2 ] && [ ! -e "$TMP/restore_escape/outside.md" ] &&
  ok 'restore refuses paths outside bootstrap destinations' ||
  bad 'restore refuses paths outside bootstrap destinations' "rc=$rc $out"

new_case restore_link
home="$TMP/restore_link/home"
mkdir -p "$TMP/restore_link/backup" "$home/.fleet" "$home/.codex"
printf 'current root\n' > "$home/.fleet/AGENTS.md"
printf 'external bytes\n' > "$TMP/restore_link/external.md"
ln -s "$TMP/restore_link/external.md" "$home/.codex/AGENTS.md"
"$PY" - "$home" "$TMP/restore_link/backup" <<'PY'
import pathlib, sys
home, backup = (pathlib.Path(p).resolve() for p in sys.argv[1:])
(backup / 'paths.txt').write_text(f'{home}/.fleet/AGENTS.md\n{home}/.codex/AGENTS.md\n')
(backup / '0-AGENTS.md').write_bytes(b'restored root\n')
(backup / '1-AGENTS.md').write_bytes(b'restored provider\n')
PY
run restore_link --restore "$TMP/restore_link/backup" --apply
[ "$rc" -eq 2 ] && [ "$(cat "$home/.fleet/AGENTS.md")" = 'current root' ] &&
  [ "$(cat "$TMP/restore_link/external.md")" = 'external bytes' ] &&
  ok 'restore refuses a late symlink destination before touching earlier paths' ||
  bad 'restore refuses a late symlink destination before touching earlier paths' "rc=$rc $out"

new_case malformed
mkdir -p "$TMP/malformed/home/.codex"
printf '[broken\n' > "$TMP/malformed/home/.codex/config.toml"
run malformed --apply
[ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'REFUSE:' &&
  no_install malformed &&
  [ "$(cat "$TMP/malformed/home/.codex/config.toml")" = '[broken' ] &&
  ok 'malformed config refuses without installing files' ||
  bad 'malformed config refuses without installing files' "rc=$rc $out"

new_case override
mkdir -p "$TMP/override/home/.codex"
printf 'shadowing instructions\n' > "$TMP/override/home/.codex/AGENTS.override.md"
run override --apply
[ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'REFUSE: .*shadows the Codex adapter' &&
  no_install override &&
  [ ! -d "$TMP/override/home/.fleet/backups" ] &&
  ok 'nonempty override refuses before mutation' ||
  bad 'nonempty override refuses before mutation' "rc=$rc $out"

# A symlink is not a regular incumbent to back up and replace.
new_case symlink
mkdir -p "$TMP/symlink/home/.codex"
printf 'external target\n' > "$TMP/symlink/target.md"
ln -s "$TMP/symlink/target.md" "$TMP/symlink/home/.codex/AGENTS.md"
run symlink --apply
[ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'REFUSE: .*is a symlink' &&
  [ -L "$TMP/symlink/home/.codex/AGENTS.md" ] &&
  [ "$(cat "$TMP/symlink/target.md")" = 'external target' ] &&
  [ ! -e "$TMP/symlink/home/.fleet/AGENTS.md" ] &&
  ok 'symlink adapter refuses without touching its target' ||
  bad 'symlink adapter refuses without touching its target' "rc=$rc $out"

# Directory symlinks can redirect an apparently regular adapter file outside
# the requested home. The whole destination path must remain within that home.
new_case symlink_parent
mkdir -p "$TMP/symlink_parent/external"
ln -s "$TMP/symlink_parent/external" "$TMP/symlink_parent/home/.codex"
run symlink_parent --apply
[ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'REFUSE: .*symlink' &&
  [ ! -e "$TMP/symlink_parent/external/AGENTS.md" ] &&
  [ ! -e "$TMP/symlink_parent/home/.fleet/AGENTS.md" ] &&
  ok 'symlinked destination directory refuses before any write' ||
  bad 'symlinked destination directory refuses before any write' "rc=$rc $out"

# Private additions must not smuggle rule tokens into installed adapters.
# fleet-check accepts whitespace around the token class, so bootstrap must too.
new_case spaced_floor
printf '<!-- floor:rogue-floor -->\nA second floor.\n' > "$TMP/spaced_floor/local.md"
run spaced_floor --local-rules "$TMP/spaced_floor/local.md" --apply
[ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'REFUSE:' &&
  no_install spaced_floor &&
  ok 'spaced floor token in local additions refuses before installation' ||
  bad 'spaced floor token in local additions refuses before installation' "rc=$rc $out"

new_case duplicate_default
printf '<!--default:rule-precedence-->\nA duplicate default.\n' > "$TMP/duplicate_default/local.md"
run duplicate_default --local-rules "$TMP/duplicate_default/local.md" --apply
[ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'REFUSE:' &&
  no_install duplicate_default &&
  ok 'duplicate default ID in local additions refuses' ||
  bad 'duplicate default ID in local additions refuses' "rc=$rc $out"

new_case claude_floor
printf '<!--floor:rogue-floor-->\nA Claude-only floor.\n' > "$TMP/claude_floor/extra.md"
run claude_floor --claude-extra "$TMP/claude_floor/extra.md" --claude-import-verified --apply
[ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'REFUSE:' &&
  no_install claude_floor &&
  [ ! -e "$TMP/claude_floor/home/.claude/CLAUDE.md" ] &&
  ok 'Claude-only floor token refuses before activation' ||
  bad 'Claude-only floor token refuses before activation' "rc=$rc $out"

new_case claude_spaced_floor
printf '<!-- floor:rogue-floor -->\nA Claude-only floor.\n' > "$TMP/claude_spaced_floor/extra.md"
run claude_spaced_floor --claude-extra "$TMP/claude_spaced_floor/extra.md" --claude-import-verified --apply
[ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q 'REFUSE:' &&
  no_install claude_spaced_floor &&
  [ ! -e "$TMP/claude_spaced_floor/home/.claude/CLAUDE.md" ] &&
  ok 'spaced Claude-only floor token refuses before activation' ||
  bad 'spaced Claude-only floor token refuses before activation' "rc=$rc $out"

new_case backup_link
mkdir -p "$TMP/backup_link/home/.fleet" "$TMP/backup_link/external"
printf 'private incumbent\n' > "$TMP/backup_link/home/.fleet/AGENTS.md"
ln -s "$TMP/backup_link/external" "$TMP/backup_link/home/.fleet/backups"
run backup_link --replace-existing --apply
[ "$rc" -eq 2 ] && [ -z "$(ls -A "$TMP/backup_link/external")" ] &&
  [ "$(cat "$TMP/backup_link/home/.fleet/AGENTS.md")" = 'private incumbent' ] &&
  [ ! -e "$TMP/backup_link/home/.codex" ] &&
  ok 'symlinked backup directory refuses before any mutation' ||
  bad 'symlinked backup directory refuses before any mutation' "rc=$rc $out"

new_case inactive_gemini
mkdir -p "$TMP/inactive_gemini/home/.gemini"
printf '{"context":{"fileName":["AGENTS.md"]}}\n' > "$TMP/inactive_gemini/home/.gemini/settings.json"
run inactive_gemini --apply
[ "$rc" -eq 2 ] && no_install inactive_gemini &&
  ok 'inactive Gemini filename refuses before installation' ||
  bad 'inactive Gemini filename refuses before installation' "rc=$rc $out"

# #409: bootstrap reads Gemini settings through the same verifier, so commented settings
# that select GEMINI.md install, and a GEMINI.md that only a comment names still refuses.
new_case commented_gemini
mkdir -p "$TMP/commented_gemini/home/.gemini"
printf '// user settings\n{"context": {/* adapter */ "fileName": "GEMINI.md"}}\n' > "$TMP/commented_gemini/home/.gemini/settings.json"
cp "$TMP/commented_gemini/home/.gemini/settings.json" "$TMP/commented_gemini/settings.before"
run commented_gemini --apply
[ "$rc" -eq 0 ] && [ -e "$TMP/commented_gemini/home/.fleet/AGENTS.md" ] &&
  [ -e "$TMP/commented_gemini/home/.gemini/GEMINI.md" ] &&
  cmp -s "$TMP/commented_gemini/settings.before" "$TMP/commented_gemini/home/.gemini/settings.json" &&
  ok 'commented Gemini settings selecting GEMINI.md install, settings untouched' ||
  bad 'commented Gemini settings selecting GEMINI.md install' "rc=$rc $out"

new_case commented_inactive_gemini
mkdir -p "$TMP/commented_inactive_gemini/home/.gemini"
printf '{"context": {"fileName": "AGENTS.md"}} // GEMINI.md\n' > "$TMP/commented_inactive_gemini/home/.gemini/settings.json"
run commented_inactive_gemini --apply
[ "$rc" -eq 2 ] && no_install commented_inactive_gemini &&
  ok 'a GEMINI.md named only in a comment still refuses before installation' ||
  bad 'a GEMINI.md named only in a comment still refuses before installation' "rc=$rc $out"

for prefix in instruction heading comment; do
  new_case "preamble_$prefix"
  case "$prefix" in
    instruction) printf 'Keep this private instruction.\n' > "$TMP/preamble_$prefix/local.md" ;;
    heading) printf '# Private heading\n' > "$TMP/preamble_$prefix/local.md" ;;
    comment) printf '<!-- Private comment -->\n' > "$TMP/preamble_$prefix/local.md" ;;
  esac
  printf '<!--default:machine-local-->\nPrivate fixture body.\n' >> "$TMP/preamble_$prefix/local.md"
  run "preamble_$prefix" --local-rules "$TMP/preamble_$prefix/local.md" --apply
  [ "$rc" -eq 2 ] && empty_home "preamble_$prefix" &&
    ok "tagged private $prefix preamble refuses before any write" ||
    bad "tagged private $prefix preamble refuses before any write" "rc=$rc $out"
done

for obstruction in parent directory script_parent; do
  new_case "obstructed_$obstruction"
  task_home="$TMP/obstructed_$obstruction/home"
  task_backup="$TMP/obstructed_$obstruction/backup"
  mkdir -p "$task_home/.fleet" "$task_backup"
  printf 'incumbent root\n' > "$task_home/.fleet/AGENTS.md"
  chmod 640 "$task_home/.fleet/AGENTS.md"
  printf 'restored root\n' > "$task_backup/0-AGENTS.md"
  case "$obstruction" in
    parent) printf 'obstruction\n' > "$task_home/.codex"; task_target="$task_home/.codex/AGENTS.md" ;;
    directory) mkdir -p "$task_home/.codex/AGENTS.md"; task_target="$task_home/.codex/AGENTS.md" ;;
    script_parent) mkdir -p "$task_home/.claude"; printf 'obstruction\n' > "$task_home/.claude/scripts"; task_target="$task_home/.claude/scripts/fleet-check.py" ;;
  esac
  printf '%s\n%s\n' "$task_home/.fleet/AGENTS.md" "$task_target" > "$task_backup/paths.txt"
  printf 'later restore\n' > "$task_backup/1-$(basename "$task_target")"
  run "obstructed_$obstruction" --restore "$task_backup" --apply
  "$PY" - "$task_home/.fleet/AGENTS.md" <<'PY'
import pathlib, stat, sys
p = pathlib.Path(sys.argv[1])
assert p.read_bytes() == b'incumbent root\n'
assert stat.S_IMODE(p.stat().st_mode) == 0o640
PY
  preserved_rc=$?
  [ "$rc" -eq 2 ] && [ "$preserved_rc" -eq 0 ] &&
    printf '%s' "$out" | grep -Eq 'not a (directory|regular-file destination)' &&
    ok "late $obstruction obstruction refuses without earlier byte or mode change" ||
    bad "late $obstruction obstruction refuses without earlier byte or mode change" "rc=$rc preserved=$preserved_rc $out"
done

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
