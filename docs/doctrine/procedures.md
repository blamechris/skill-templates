# Fleet procedures

Read the matching section when triggered by `assets/AGENTS.md`. Always-on policy
remains in the root; the procedures and reference details below retain their source wording.

## rule-precedence

Resolve differences without erasing active rules:

1. A floor difference stops long work. Land the machine's delta through a
   registry PR, then copy out once. Never reconcile a floor by deleting it.
2. For a machine-ahead public default, land the delta in the registry. For a
   registry-ahead default, copy out. If both moved, land the machine's public
   delta first, then copy out once. Never apply blanket “registry wins.”
3. The reserved `machine-local` block is private. Preserve it on the machine;
   exclude it from public drift counts and instructions to land content in the
   registry. Report it as INFO: “private, not for the registry.”

`fleet-check.py` requires a successful fetch. It exits 1 for floor drift, 0 for
a verified comparison reporting public default direction, and 2 when inputs or
a full instruction load cannot be verified. An incomplete check is not agreement.

## restart-triggers

At end or continuation, capture immutable cumulative `usage-checkpoint.py`
usage for parent/children with stable run ID and partial/final status. Aggregate
each run/session's latest checkpoint only. Append the historical effective-unit
`usage-benchmark-row.py` row at most once; pass `--tier` for one delivered package.
Keep emitted `· subagents:`, `· work:` and `· cost:` values, never hand-type them.
Keep existing rows and capture continuation anyway. Then write the seed through
`/session-lifecycle`, which carries full commands.

## fable-paced

Prefer it to the rescanning `usage-trend.py --week --oneline`. It reports live
`sd` seven-day/`fh` five-hour percentages, sample age, $/point, headroom and burn. Read percentages, never infer them
from spend or elapsed week, and never revive cached `NEAR CAP` verdicts. Calibrate
against this week's observed zero and movement, not a fixed or past cap.
Reject pre-period samples. Without a desktop sample, label output
`derived — no live sample` and name its statistic. Absence of an observed clamp
does not prove headroom.

Pre-2026-09-20 totals undercounted roughly 9%; identify their accounting policy
before comparison with corrected figures. Meter units are unverified; retain dollars, raw tokens and input-equivalent
tokens in readings. `--units` may report a tie
rather than guess. Record readings on any day with these runnable commands:

```bash
python3 ~/.claude/scripts/usage-pace.py --calibrate
python3 ~/.claude/scripts/usage-pace.py --record
python3 ~/.claude/scripts/usage-pace.py --units
python3 ~/.claude/scripts/usage-pace.py --caps
```

They calibrate, record pairs, compare units and report implied caps. Commands prompt when needed; use no angle placeholders in runnable commands. `meter` is an optional
machine alias, not shipped. Without desktop history, calibration fails with an explanation; other paths
use recorded/measured fallbacks.

## risk-tiered-review

`usage-benchmark-row.py` emits `· subagents: <eff>M/<count>` for weighted units and
count, `· work: <n>pr/<n>iss` for merged PRs and closed issues, and
`· cost: $<lower>–<upper>` for priced range against a passed tier's reference.
Keep the emitted values, never hand-type them. `work: n/a` means GitHub could
not be queried; it is not zero and must not be replaced with `0`.

## reference-figures

Nonblocking cost references for one delivered package are $15 for LOW or
MEDIUM, $30 for HIGH under the one-reviewer exception, and $45 for HIGH at panel
depth. Pass `usage-benchmark-row.py --tier` with `low`, `medium`, `high-single`
or `high-panel`, respectively. Explain costs above 1.5 times the reference in
the row. For multiple or partial packages, omit the tier and say so. Fix blockers
at any cost; the figures stop nothing.

The basis is the whole session's coordinator and subagents, using the script's
transcript-priced lower bound. This covers Claude only, excluding Codex; do not substitute exit-only harness totals.
The HIGH figures remain provisional; revisit them after four more HIGH rows.
