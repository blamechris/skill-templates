#!/usr/bin/env bash
# Run ./scripts/build-index.test.sh to check argument handling in a synthetic tree.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(mktemp -d)"
trap 'rm -rf "$root"' EXIT
mkdir "$root/scripts" "$root/generic" "$root/bin"
cp "$here/build-index.sh" "$root/scripts/"
cd "$root"
printf 'sentinel\n' > expected
cp expected registry.json

# Record each generation step even if it would produce identical index bytes.
for tool in git mktemp python3 mv; do
  cat > "bin/$tool" <<'STUB'
#!/bin/sh
tool=${0##*/}
echo "$tool" >> "$TRACE"
case "$tool" in
  git) echo 1234567 ;;
  mktemp) echo "$PWD/temp-index" ;;
  python3) echo '{}' ;;
  mv) exit 73 ;;  # Stop before replacing the sentinel.
esac
STUB
  chmod +x "bin/$tool"
done
export TRACE="$root/calls" PATH="$root/bin:$PATH"

fail() { echo "FAIL: $*" >&2; exit 1; }

check_args() {
  local want=$1 stream=$2 rc=0
  shift 2
  : > "$TRACE"
  ./scripts/build-index.sh "$@" >out 2>err || rc=$?
  cmp -s expected registry.json || fail "[$*] changed registry.json"
  [ ! -s "$TRACE" ] || fail "[$*] ran generation steps: $(cat "$TRACE")"
  [ "$rc" -eq "$want" ] || fail "[$*] expected exit $want, got $rc"
  grep -qF 'Usage: build-index.sh' "$stream" || fail "[$*] missing usage on std$stream"
}

# Positive control: the bare command must reach the intercepted move.
rc=0
./scripts/build-index.sh >out 2>err || rc=$?
[ "$rc" -eq 73 ] || fail "bare command exited $rc before the move"
printf '%s\n' git mktemp python3 mv | cmp - "$TRACE" || fail "unexpected generation steps"

check_args 0 out -h
check_args 0 out --help
check_args 2 err --dry-run
check_args 2 err --hepl
check_args 2 err filename
check_args 2 err ''
check_args 2 err --help extra
echo "PASS: build-index argument handling"
