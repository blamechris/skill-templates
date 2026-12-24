# Usage accounting repair: staged rollout

This repository contains the candidate helpers and instructions. Merging this PR does
not install them. The existing `~/.claude` helpers, meter readings, benchmark ledger,
and paused cost breaker remain unchanged until a separately approved rollout.

## Before installation

1. Merge the small usage-pace reset-test PR (#356) first, then this PR after review.
2. Record the installed helper hashes and copy the installed files to a dated backup
   outside the transcript and ledger directories. Back up `~/.claude/CLAUDE.md` if
   installing the new global instructions later.
3. Run the repository suites and a read-only scan of a retained transcript sample.
   Compare the exact rate-card version, unpriced coverage, parent/child response
   counts, and lower/upper dollar totals. Do not infer meter percentages from dollars.
4. At a quiet session boundary, install `usage_accounting.py`, `codex_usage.py`, `usage-pace.py`,
   `usage-benchmark-row.py`, and `usage-checkpoint.py` together in
   `~/.claude/scripts/`. Copy `usage-trend.py` and `usage_accounting.py` together
   to `~/.claude/usage-history/`, the existing scheduled trend path; the sibling
   import then works without changing `PYTHONPATH`. Confirm that the schedule still
   uses that path before installation. Install the edited global
   and session-lifecycle instructions only at that same boundary.
5. First run of pace intentionally invalidates its old cache and anchors under
   `coherent-response-exact-rates-2026-09-30` and rebuilds from raw JSONL. Old
   meter readings and caps are retained, marked as incomparable until fresh
   calibration or readings are captured. The rate-card rollout introduced
   `daily-v2-*` and `weekly-v2-*` snapshots. Keep old snapshots and benchmark
   rows for audit.

## Pacific daily trend compatibility (#395)

The Pacific daily candidate records calendar days using `America/Los_Angeles` at
midnight, including daylight saving transitions. Its `daily-v3-<machine>.json`
file carries the daily basis separately from each day's rate card. Daily scans
require transcript timestamps with an explicit UTC offset or `Z` for daily totals.
Records without an eligible timestamp can still link copies by response IDs.
The stderr count reports offsetless records whose usage was excluded. A response
can still count through an eligible copy. Rescanning unchanged inputs keeps
Pacific day buckets regardless of the host timezone.

Before running daily mode, check that the history checkout and its upstream
contain only compatible daily snapshots. Daily mode exits nonzero on legacy,
incompatible, or corrupt daily snapshots from any machine. It checks the
local files before sync and checks again after a pull before scanning and
writing. The weekly readouts and Wednesday Pacific reset continue to use
the existing weekly snapshots.

Keep existing daily snapshots for audit. The old per-day aggregates cannot
safely be rebucketed, even when the host's former timezone is known. Plan a
separately approved rebuild from timestamped inputs and report gaps from pruned
data before resuming daily collection. The candidate has no migration command.

## Checkpoint use and rollback

Capture a partial checkpoint before a continuation and a final one only when the
session ends. Pass the full session ID and stable run ID. `--aggregate-dir` selects
the latest capture per run/session and globally deduplicates the retained response
identities across sessions. Its output is cumulative for those sessions, with
source checkpoint identities and selected-response time bounds. Both lower and
upper API-equivalent totals, unknown cache-lifetime tokens, and unpriced-response
coverage remain visible. Ambiguous aliases excluded from global selection are
counted as coverage gaps, and `pricing_complete` is false for any uncertainty or
partial checkpoint. When observations are excluded, the dollar fields are priced
subtotals, not complete bounds. The legacy `*_usd` fields are lower-bound aliases, not
exact prices when the bounds differ or models are unpriced. Do not compare a
cumulative aggregate with a narrower meter interval without checking that its
run IDs and response time bounds belong to the work window. Checkpoint files
contain response usage metadata and source hashes, never prompt or tool text. They do
hold local file paths (`source_coverage`, `selected_responses[].source` and
`session_project_dirs`); the `--aggregate-dir` output carries no paths (its `source_coverage` key holds
byte counts and hashes only). Store
checkpoint files with the same access controls as the transcript-derived ledgers.

The scheduled trend LaunchAgent uses `~/.claude/scripts/usage-trend.py`; on this
machine that is a symlink to `~/.claude/usage-history/usage-trend.py`. Verify the
actual LaunchAgent command and symlink target at installation, and keep the
shared `usage_accounting.py` beside the target script.

To roll back, restore the dated helper and instruction backups, and remove only
the new `pace-cache.json`/anchor state after preserving a copy for diagnosis. The
old `daily-*`, `weekly-*`, meter readings, and benchmark rows were never rewritten.
Keep `daily-v2-*`, `weekly-v2-*`, and checkpoint files for audit; do not add their
values to the old-rate series. The cost breaker remains paused throughout rollout
and rollback unless its owner independently changes that policy.
