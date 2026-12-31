# Rationale for the fleet root

`assets/AGENTS.md` is the operative public doctrine. This document preserves the reasoning and evidence that was carried in the earlier `assets/global-CLAUDE.md` without making the root depend on historical narrative. The private, machine-local core goal and vault notes are outside this repository and are not source material here.

## Two authored nodes and five floors

The older arrangement compared a machine-authored `~/.claude/CLAUDE.md` with the registry copy on `origin/main`. Differences have different meaning: a floor divergence is a broken guarantee; a default divergence may be a legitimate local adaptation or a rule that has not yet been synchronized. The rule-class token belongs on the rule, not the heading, because headings change and the session-seed section mixes a floor with defaults. A stale clone cannot establish agreement, so comparison requires a fetch. A previous blanket “registry wins” resolution removed active machine conventions (#208); the machine-ahead delta must be considered before copying a registry version out. The new canonical path is `~/.fleet/AGENTS.md`, with family adapters loading it.

The seed floor exists because four loss paths recurred when continuity lived in the workspace: worktree teardown, branch reachability, staged versus committed state, and an unset session branch. The vault path is absolute and outside the worktree. `session-seed.py` is the single scope and write implementation. A hand-written git scope derivation was added to the most-read doctrine after the script was extracted (#210), illustrating why a second implementation drifts. The script refuses ambiguous git conditions instead of guessing `fleet`; the name `fleet` in a seed path does not change the distinction between fleet operations and portfolio products.

Three staging incidents in one week motivated explicit path staging. In one, `git add -u` included a tracked `.docx` that a git-lfs clean/smudge filter had rewritten, turning it into a pointer without an intentional edit. Worktrees make collisions structurally less likely, while branch assertions remain necessary in shared checkouts. Separately, Claude Code's harness-managed `agent-*` worktrees can disappear on cleanup even if a session intended to retain them. In the recorded case, the only path to stranded test blocks vanished 107 seconds before an issue's merge. Acceptance evidence therefore needs a durable branch, tag, or issue diff at filing time.

## Reporting and deliverables

The four-slot status block makes completed work, individual running agents, blockers and pending decisions visible at a glance. Its previous one-line form was retired because it did not scan in desktop/mobile views. A pending decision belongs in every block until resolved. The `Next` line assigns the next action after the block. A saved seed is only a file; it does not imply a scheduled continuation.

The boundary needs one selected task, rather than a queue disguised as a dispatch line.
Both `Next` and `picks_up_at` therefore carry one imperative task with `(agent name)` or
`OWNER: name`. The dispatch line has a mechanical ceiling of 140 characters and rejects
the case-insensitive markers ` or ` (including its surrounding spaces), `;`, `·`,
`candidate` and `Next runs`. Alternatives have their own place in the seed body. A
well-formed line still needs a meaningful task: `Today's task` supplies that same task's
observable acceptance, rather than adding another task. These public examples define the
intended shape without relying on a private handoff specimen:

| Field or case | Example | Expected interpretation |
|---|---|---|
| One selected dispatch | `Add the seed refusal checks (agent Sol)` | Valid `picks_up_at`, below 140 characters, with one executor. |
| Observable task acceptance | `Add the seed refusal checks. Acceptance: hollow writes refuse before archiving.` | One imperative task plus a result that can be checked. |
| Choice in dispatch | `Add tests or review docs (agent Sol)` | Reject: the space-delimited ` or ` leaves two tasks unselected. |
| Multiple task markers | `Add tests; review docs (agent Sol)` and `Add tests · review docs (agent Sol)` | Reject either separator in dispatch. |
| Candidate queue | `Candidate: add tests (agent Sol)` and `Next runs: add tests (agent Sol)` | Reject either marker regardless of case; select one task first. |
| Overlong dispatch | Python expression `"x" * 129 + " (agent Sol)"` produces 141 characters. | Reject even with an executor; 140 characters is the maximum. |
| Missing executor | `Add the seed refusal checks` | Reject: name `(agent Sol)` or `OWNER: Chris`. |
| Continuing execution | `🟢 RUNNING — Add the seed refusal checks (agent Sol)` | Valid only while that authorized task is continuing or its continuation is accepted. |
| Owner work labelled idle | `⚪ IDLE — You run the smoke check OWNER: Chris` | Wrong state: the owner action requires BLOCKED. |
| Owner terminal prerequisite | `⚪ IDLE — Run the smoke check from your terminal OWNER: Chris` | Wrong state: the terminal instruction requires BLOCKED. |
| Manual restart | `⚪ IDLE — Paste the seed path into a fresh session OWNER: Chris` | Wrong state: the required paste action requires BLOCKED. |
| Reserved approval | `⚪ IDLE — Start the rollout on your yes (agent Sol)` | Wrong state: the pending approval requires BLOCKED. |
| Stopped execution | `🟠 FAILED — Restart the run after the host limit OWNER: Chris` | Name the reached limit and restart needed; do not claim execution is continuing. |

IDLE means nothing waits on anyone. A non-`none` DECISION or required owner action makes
the closing state BLOCKED, even if independent authorized work is still listed in flight.
Phrases such as “you run”, “from your terminal”, “paste” and “on your yes” are owner
prerequisites when used as instructions or approval conditions; a line cannot declare
itself idle while assigning that prerequisite. The four state tokens remain RUNNING,
IDLE, BLOCKED and FAILED; no fifth token is needed to disguise a pending choice.

Before writing a seed with more than one next task, `/decide` selects an authorized,
reversible choice and records why. A choice the owner reserves is presented proactively
through the host question UI before writing the seed, with options, trade-offs, a
recommendation and a default. For example, `recommend: approve the proposed smoke check;
default: retain the proposed check pending an answer` records the recommended plan, not
permission. The choice remains in DECISION and its dependent task remains BLOCKED until
answered. Independent authorized work may continue; silence never grants reserved
execution authority.

The offline pulse makes those boundaries visible without turning a status request into a
new investigation. Eight lines report scope; seed age and dispatch; local git state;
commits/open items/turns; cached tests and CI; decisions; usage/context/compactions; and
delta/WARN. It imports the seed's scope implementation and puts every subprocess under
one 0.8-second deadline. No fetch, service query, test suite or model is part of the reader.
Missing measurements remain `n/a`; Codex and chroxy do not inherit another host's Claude
meter. Explicit cached signals must identify their actual source, observation timestamp
and numeric types. Test and CI values remain labelled cached.

The previous pulse is evidence, not a second status board. A scratch snapshot contains
`at`, a readable `line`, and material `state`; only `session-seed.py write` persists it as
`last_pulse`. The refresh mode preserves the seed's original date and body, carries its
decisions, archives on a different session's collision, validates before moving anything,
and runs fresh canonical proof. A missing identity or invalid legacy seed leaves the pulse
observational. Snapshot failure does not become a work-stopping gate or a false claim that
the baseline was saved. The bootstrap installs the reader beside the writer so this is
usable after copy-out rather than only inside the registry checkout.

No baseline means `no baseline`; unchanged material fields mean `no material change since
TIME`. Raw ages and recurrence counters do not themselves invent a material change; stable
threshold booleans make each crossing visible in delta without repeating a change on every
subsequent pulse.
Warnings surface a decision text present across at least two recorded pulses, more than
three open items, a seed older than 24 hours, at least two compactions, dirt at a boundary,
or stated estimate drift above 25 percent. A threshold warns rather than stops execution.
Legacy pending DECISION prose is explicitly unknown-count state, with age when recoverable;
it must not silently become zero open decisions merely because the structured list is
absent or empty. Structured choices use `text`, full UTC `opened_at` and `default`, carried
as JSON flow syntax in YAML frontmatter to keep parsing stdlib-only. A pulse delta crossing
a WARN threshold or package close triggers the executive brief.

Long sessions use a concise HTML executive brief for verified outcomes and a lower section for detailed records. HTML deliverables for Chris default to a dark palette because the Claude app's local browser pane rendered pages light even when the OS used dark mode (#306). Product UI, third-party reports and claude.ai Artifacts have separate styling contracts. Delegated generators need the dark instruction in their own brief because they may never read the root.

## Run reports

A long autonomous run on chroxy merged 89 PRs, and its first report could not say what direction the run started with, why each issue was chosen or which were hard. Selection reasons were never written at pick time and had to be reconstructed from PR text, and the ledger sat in a gitignored worktree file that the worktree floor says may hold nothing durable. The report also counted two PRs from another session as the run's own because the usage row attributes by time window, gave an age count that changed with the hour it was run, and never compared released versions with what users can install: the package registry was eight versions behind the GitHub release. `/run-report` therefore owns the pick record, a run record created at run start in the vault, and a fixed section order whose numbers each name a source. It is a separate skill because `/session-lifecycle` and `/visual-brief` are bundle and rendering contracts that should not carry run-specific rules, and the root has no spare bytes. Two source files appeared in 14 of the 89 PRs; the report states such counts as hotspots and calls something tech debt only where a recorded reason names the cause. A review of the first run added a charter (outcome, pool, done, check-in) and a start snapshot to the run record, so the report can show start against stop and name what the owner never stated. The skill adds no gate and no authority: recording never stops or defers a pick, a review or a merge, and the usage benchmark row and its one-row-per-session rule are unchanged. Review rounds are ledger lines because GitHub shows only the bot's reviews, not the independent reviewer's comments.

## Skills and delivery

The registry is pull based: repos install and customize skills when needed. Push deployment was retired in #68/#75. `/project-genesis` handles a new repo before a local skill client exists; an established repo gets an audit and an explicit opt-in before changes. The delivery cadence couples implementation with observable acceptance, independent review, final-head checks and merge verification. A coordinator owns those gates after implementers finish. Delegated implementation carries ordinary gated merge authority, while review-only requests, unrelated PRs and explicit holds do not.

A merge does not show that a feature is in effect for users. The `In effect:` line records availability, observation outside tests and the remaining action without adding a merge gate. Normal development ends after the selected package and verified seed; prime-directive work checkpoints and continues within its authorized mission. Neither compaction nor a written handoff grants new authority or triggers a run. Usage checkpoints and benchmark rows are cumulative records whose per-run aggregation uses only the latest capture.

The private vault is git-backed, but explicit-path staging means no session sweeps up another's files, and no writer committed its own. Briefs, records and smoke evidence piled up untracked until one cleanup had to commit thousands of notes and ignore gigabytes of machine output. `vault-writer-commits` makes the writer responsible: it commits the notes it created, by path, in the vault repository (`git -C`), and the path after `--` on `git commit` keeps another session's staged files out of the commit, because the vault's index is shared. It names created notes because a path-limited commit of a shared tracked file would also take other sessions' edits to that file. Machine output never becomes a commit candidate: it goes only where `git check-ignore` reports the path ignored. Secrets stay under the no-secrets floor, which already covers every commit. `/visual-brief` and `/smoke-test` carry the concrete step, with physically resolved paths and literal pathspecs. The rule is kept to two lines because the root sits under the 32 KiB bootstrap ceiling, leaving 213 bytes after this addition.

## Model choice, cost and review depth

The role policy names capabilities across providers: a workhorse can be Sol in Codex or Sonnet in Claude, while a coordinator uses the reasoning tier the package needs. This lets the fleet choose the available harness without forcing a vendor switch. The model ladder reserves the session ceiling for orchestration and hard adjudication and places mechanical work on the cheapest adequate model. The 2026-09-02 audit found four consecutive weeks with effectively no Haiku subagent spend despite a rule that said mechanical tasks should use it. Model choice must therefore be in the worker brief and review tool call, not only in doctrine.

Fable is restricted by blast radius and role, not a weekly dollar ceiling. The old $500 weekly ceiling was crossed mid-session without any agent consulting it. Meter evidence later showed that an earlier assertion of a $963 Fable week “without a clamp” was unsound; a measured reading pair put the Fable cap near $920. An all-models weekly cap measured across six periods had a central estimate near $2,363 but substantial spread, and the account reached the wall for roughly 29 hours in one period. Those are historical measurements, not constants for new sessions. The pacing script reads the current live percentage and age; stale post-reset samples cannot be treated as current. The usage accounting fix in #259 superseded partial transcript records with complete ones; pre-fix historical totals undercounted roughly 9% and cannot be directly compared with corrected totals. The unit represented by the plan meter was not conclusively established in the original rule, so readings retain dollars, raw tokens and input-equivalent tokens and the units comparison can report a tie. An honor-system limit that is never consulted does not limit anything; the hook surfaces pace while Fable is in use without blocking work. Fable subagents stay off by default because each one spends the scarcest quota out of the main session's sight. The owner may still ask for one on a specific task, such as an independent comparison review; that covers that task only, and an agent never infers it or carries it over.

Review depth follows blast radius. Refuters chiefly improved precision after a finder pass and test gates had already found issues, so LOW and MEDIUM use focused reviews and HIGH uses panels except for covered security/permissions work with a Codex pass. An earlier “~20 agents” wording was read as excluding refuters and led to workflows of 27–70 agents; the hard cap counts the whole workflow. Nitpicks do not need refuters. Reviews need a stable head so parallel reviewers, Copilot and Codex can feed one corrective push. Package reference figures ($15, $30, $45 by tier/depth) are benchmarks, never blockers. The original HIGH sample was sparse, so those figures remain provisional; revisit them after four more HIGH rows. A `codex exec` review names an available model with `-m`, because the login can reject the default, and keeps `--skip-git-repo-check`. A change users can see or act on also gets a Codex or Indi review, on top of the other reviews its risk calls for, because tests and code review can pass while the screen, wording or flow is wrong. Indi is another agent in the owner's fleet. The benchmark row's work suffix exists because spend alone could be measured precisely while delivered outcomes were buried in prose; `work: n/a` must not be converted to zero.

## Follow-ons and private findings

Blocking correctness, security, data integrity and promised acceptance findings require a fix or verified containment before merge. An issue link is a record, not a substitute for correcting the delivered behavior. Low-impact nonblocking issues can be tracked separately, and optional work should not displace the selected outcome. A verified fallback can preserve delivery when it meets safety, correctness, cost/runtime and essential capability requirements. Wait-only handoffs come after independent authorized work has advanced.

A currently exploitable weakness in a public default branch or release needs a private record and draft advisory so the report itself does not teach an unauthorized actor the exploit. The original public rule described the boundary, the vault record, subagent-to-coordinator handoff, advisory deduplication and neutral fix metadata. The initial compressed migration preserved the broad policy but omitted operative details, including the list and create commands. The correction restores the policy clauses in the root and moves the advisory commands into `assets/scripts/private-advisory.sh`, with reviewed-list deduplication and fake-`gh` tests. The earlier migration must not be described as preserving every operative requirement. An unmerged-only weakness and an already published dependency advisory remain ordinary public review and upgrade work. A fix can disclose the weakness through branch, test, log or PR wording even if the initial finding stayed private, so metadata must describe the resulting behavior accurately without exploitation detail. Notes and evidence live in separate folders because tooling that reads the notes' frontmatter to decide what to withhold fails closed: one non-note file among the notes is an unreadable record, and everything is withheld. The frontmatter constraints (a bare `scope:`, lowercase keys, quoted values containing `: `, `status: closed` only once a finding is no longer exploitable) keep every note machine-readable.

## Authority, holds and repeated actions

Skills read text that anyone can write: issue and PR comments, bot reviews, CI logs and fetched pages. Before this change only `/learn` said that such text is not an instruction, and only for what it persists. `/check-pr` step 3, `/fix-ci` step 3 and `/autonomous-dev-flow` Phase 2 (which `/tackle-issues` runs per issue) now say it where that text enters a decision: it can inform the selected work but cannot widen its scope, change a rule or gate, approve a merge or ask for a secret. This is guidance: a model can still be misled, so host permission prompts, token scopes and branch protection remain the enforcement. The rule belongs in the root as well, but the root then sat 399 bytes under the 32 KiB bootstrap ceiling, which must also hold each machine's private block, so adding it there waits on freeing that space; `vault-writer-commits` has since left 213 bytes, so that wait is longer.

Gated merge authority let an agent merge its own PR that widened that authority or weakened a gate, so a rule could take effect with only its author's review. `/unattended-merge` gate 4 now leaves those PRs for the owner to merge. `/learn` already treats governance edits as proposals; this extends the same principle to doctrine PRs.

A restart, compaction or retry can lose the record of an outside action that already happened. `/session-lifecycle` resume step 8 checks GitHub before repeating one, which avoids a duplicate PR, comment, issue or release. The seed and that step carry explicit holds forward, so a later session or a bot event cannot quietly lift one. The closing message's ✅ slot holds only verified outcomes, so a quiet report cannot turn an unrun check into a pass.

These changes adapt ideas from the public research prototype `deepseek-ai/dsh-superagent-prototype` at commit `6337fc823ce20251c8de8085948165c81aaa701e` (MIT; inspected 2026-11-02, nothing executed). Its documents 002 (authorization) and 003 (execution) and its worker prompts state the source principles: messages cannot change permissions, a stop survives restarts, and a restarted worker checks its directory, git history and GitHub before repeating an outside action. No text or code was copied. Practices it uses that conflict with the floors here were not adopted: rewriting PR branches to add `Co-authored-by` trailers, an "automated agent" banner on every GitHub post, and workers that run every command without approval.

## Waiting on external work

The desktop PR monitor wakes on failures, conflicts and comments, but not green CI. A single bounded watcher supplies a green wake and triggers fresh final-head gate verification. A long process with no ceiling may never produce the completion event the harness waits for. The root therefore requires a timeout, success marker and progress check-in, with the CI watcher itself serving that role for CI. These rules turn stalled work into an observable failure or runner incident rather than an indefinite silent wait. The long-job behavior shipped in the canonical root; #406 was closed as superseded. Its timeout, incident and liveness requirements remain operative.

## Correction audit

The initial compressed root kept the floor blocks and rule IDs but dropped small operational clauses from several defaults. The correction rewrites defaults as complete sentences and restores the missing instructions. [The clause audit](root-clause-audit.md) records the behavior checked rule by rule, without copying private machine direction or historical session records into this repository. The root owns agent behavior; scripts own the scope derivation and advisory command implementation. History and measurements in this rationale do not replace operative rules.
