#!/usr/bin/env python3
"""Emit a markdown row for the vault usage benchmark.

# Canonical copy (skill-templates). Bootstrap: cp assets/scripts/usage-benchmark-row.py ~/.claude/scripts/

Usage:
  python3 ~/.claude/scripts/usage-benchmark-row.py [--tier TIER] [--] [session-id-or-jsonl-path]
  python3 ~/.claude/scripts/usage-benchmark-row.py --figures

With no session argument, targets $CLAUDE_CODE_SESSION_ID's transcript — the
session actually running this. There is no other resolution path. `--tier` goes
before or after the session argument, or as `--tier=TIER`; a delivery package
names its risk tier (see the `· cost:` paragraph below). `--figures` prints the
reference table and exits before any transcript is resolved.

WHAT IT REFUSES TO GUESS (a REFUSE prints `REFUSE: ...` on stderr and exits 1;
nothing is emitted, so nothing wrong can be appended):
  - no argument and $CLAUDE_CODE_SESSION_ID unset — there used to be a
    newest-mtime fallback here, and it is wrong whenever two sessions overlap,
    which is the normal case on this machine: it globbed EVERY project and took
    the newest mtime, so a session ending at the moment another wrote a tool
    result got the OTHER session's transcript. It mispicked three times in the
    week of 2026-08-17 alone (measured 2026-08-20: an Aeolus session resolved a
    concurrent chroxy session and would have written a row wrong in the id AND
    every number — unrepairable, because End step 2 is "neither append nor
    overwrite" once a row exists). Same shape as skill-templates#207.
  - $CLAUDE_CODE_SESSION_ID set but matching no transcript — set-but-stale is
    not a licence to fall through to the same heuristic.
  - an explicit argument matching no transcript.
  - a short id (or $CLAUDE_CODE_SESSION_ID) whose glob matches transcripts of more than
    one distinct session id: the candidates are listed. The same id in several project
    dirs is one session and keeps resolving to the newest. skill-templates#386.
  - a transcript or child line that is valid JSON but not an object (`null`, `[1]`, `3`,
    `"s"`): named by file and line. Lines that are not JSON at all are still skipped.
  - an argument shape that cannot be read one way: an unknown tier, `--tier` with
    no value or given twice, an unknown option, more than one session argument,
    `--figures` given twice or beside anything else.

The row's workload-note cell is emitted with THREE measured suffixes already
filled in — `· subagents: <eff>M/<count>` (from the session's subagents/
transcripts, same dedup and weights; `<count>` is the number of DISTINCT agent
transcripts — ids from `agent-<hex>.jsonl` names — so workflow `journal.jsonl` and
other non-agent files, and a copy of a transcript beside an explicit path, do not
add to it, while every child file still feeds `<eff>`; this changed in #379), `· work: <n>pr/<n>iss` (merged PRs and
closed issues this session is credited with, see scan_work) and
`· cost: $<lower>–<upper>` (the session's all-in priced range in USD, parent and
children, the same range the `model-priced USD` line on stderr gives). Replace
only the `<workload note>` text and KEEP all three suffixes — hand-typed subagent
figures produced 12+ unparseable formats in one week, and the work figures exist
precisely so the numerator stops living in unparseable prose: a scan of the
ledger's own workload notes returned 7,587 PRs for a single week. The dollars
used to be on stderr only and were copied into the row by hand, which is the same
defect a third time.

`work:` may read `n/a`, which is NOT the same as `0pr/0iss` — see scan_work.

`--tier TIER` (`low`, `medium`, `high-single` or `high-panel`) sets the cost against
that tier's reference figure: `· cost: $55.20–60.72 vs $45 high-panel (1.23x)`. When the
package passed 1.5 times its figure the parentheses end `, over 1.5x` — `$72.62–79.88 vs
$45 high-panel (1.61x, over 1.5x)`, since 72.62 is more than 1.5 times 45. The
comparison is on the all-in LOWER bound, so the figures are lower-bound figures; the
ratio is that bound over the figure, rounded half up to two places, and "over" is
decided on the unrounded values and is strict (exactly 1.5 times is not over). A figure
is a number to look at and this script never stops on one: it says so on stderr and
the workload note is where the package says why. With no `--tier` the row still
carries its cost and says on stderr that nothing was compared. The figures are
decided in the `reference-figures` rule of assets/AGENTS.md, installed at
~/.fleet/AGENTS.md and loaded through family adapters. They live here in
TIER_FIGURES, one table that `--figures`, the suffix and the stderr line all read;
usage-benchmark-row.test.sh holds the rule's prose to it.

A response the rate card cannot price (unknown model) is left out of the range and
counted, so the range is then a SUBTOTAL: ` (N unpriced)` follows it and the ratio
reads `≥`. A subtotal that looks like a total understates a column read across sessions.

CODEX HOSTS (#411): an id matching a Codex rollout under $CODEX_HOME/sessions (default
~/.codex), or a .jsonl path whose first record is a Codex `session_meta`, prints a row with
`· host: codex` in the note column, `· work:` from GitHub as for any row, and `n/a` for
what Codex cannot give here: turns, eff, out, eff/turn, `subagents` and `cost`. Tokens go to
stderr. An id matching a Claude transcript AND a Codex rollout, or several rollouts, is a
REFUSE. A Claude row is unchanged.

Which transcript was chosen, and how, is printed to stderr so a wrong pick is
visible instead of silent.

Method (must match briefs/usage-benchmark.md): effective units =
input*1 + cache_read*0.1 + cache_write*2 + output*5 over assistant turns,
deduplicated by message.id (fallback: requestId) — transcripts write one JSONL
line per content block, each repeating the same usage object, so without dedup
multi-block turns are counted 2-3x (~2.2x measured). Transcript text is treated
as opaque data; only usage numbers and timestamps are read.

DEDUP IS NOT A REFINEMENT — it is what makes a row comparable to the rows above
it. The benchmark file is a single table read across sessions, and nothing in a
row records which version produced it, so one inflated row is not a bad row but a
corrupted column. This copy shipped without the dedup for long enough that a
machine bootstrapped from it (`cp assets/scripts/usage-benchmark-row.py
~/.claude/scripts/`) wrote ~2.2x rows into a table it could not then repair —
session-lifecycle's End step 2 is "neither append nor overwrite" once a row
exists. skill-templates#207.

SCOPE: THE SUBAGENT SCAN IS KEYED BY SESSION ID — NEVER A DIRECTORY SWEEP. The
harness can recycle a session's worktree mid-run, and every worktree has its own
project dir under ~/.claude/projects/. The main transcript is carried to the NEW
dir; the subagent transcripts written before the recycle stay in the OLD one, so a
scan of only the dir beside the main transcript silently undercounts (measured: 1
of 22 files for session 5ae4397b). The OLD dir also holds other sessions'
transcripts, so sweeping it is wrong the other way (88.4M against 14.3M, both under
the pre-#259 first-record dedup; the same 22 files read 18.2M under today's
complete-record policy). Which roots are scanned is decided by
usage_accounting.session_subagent_roots, which files they hold by
usage_accounting.session_child_files, and when a session counts as split by
usage_accounting.split_project_dirs: all three are shared with usage-checkpoint.py, so
the two scripts read the same child FILES (what each does with a file's records is its
own). The rules live in those docstrings: the full-uuid scoping, the sibling root that
keeps an explicit .jsonl path outside ~/.claude/projects working, the realpath dedupe.
Two limits, shared: a symlink to a directory is not followed, and an unreadable ANCESTOR
of a root hides that root from both scripts. Messages dedupe by key across every dir. A
WARNING on stderr fires when children sit in a project dir other than the transcript's
own, and lists every dir: the figure is right, but the session was split.
skill-templates#254, #377.
"""
import json, glob, math, os, re, subprocess, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import codex_usage
except ModuleNotFoundError as _exc:     # a Claude-only install has no Codex support module
    if _exc.name != "codex_usage":
        raise
    codex_usage = None
CODEX_HINT = ("Codex support needs codex_usage.py beside this script: "
              "cp assets/scripts/codex_usage.py ~/.claude/scripts/")
from usage_accounting import (RATE_CARD_VERSION, Responses, record_problem, price_usage, session_child_files,
                              session_subagent_roots, split_project_dirs, usage_counter)
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

W_IN, W_CR, W_CW, W_OUT = 1.0, 0.1, 2.0, 5.0

# What one package of each risk tier costs, in USD, against the row's all-in LOWER
# bound. The only place these numbers live: `--figures`, the cost suffix and the
# stderr line read this table, and the tests read `--figures`. The rule that decides
# them is `reference-figures` in assets/AGENTS.md (machine: ~/.fleet/AGENTS.md,
# loaded through family adapters). A figure stops nothing.
TIER_FIGURES = {"low": Decimal("15"), "medium": Decimal("15"),
                "high-single": Decimal("30"), "high-panel": Decimal("45")}
OVER_FACTOR = Decimal("1.5")   # a package past this multiple of its figure says why
CENT = Decimal("0.01")

def fmt(d):
    """A Decimal as the table spells it: 15, 1.5, never 1.5E+1."""
    return format(d, "f")

def cents(d):
    return d.quantize(CENT, rounding=ROUND_HALF_UP)

def die(msg):
    """REFUSE and stop. Nothing was printed to stdout, so nothing can be appended."""
    print("REFUSE: " + msg, file=sys.stderr)
    sys.exit(1)

def parse_args(args):
    """Return (session argument or None, tier or None). Every shape that cannot be read
    one way is a REFUSE, so no row is made from a guess. `--figures` prints the table
    and exits here, before any transcript is looked for."""
    target = tier = None
    figures = False
    options_ended = False       # after a bare `--` every argument is the session argument (#474)
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if not options_ended and a == "--":
            options_ended = True
        elif options_ended:
            if target is not None:
                die(f"more than one session argument ({target!r} and {a!r}) — pass one id or path.")
            target = a
        elif a == "--figures":
            if figures:
                die("--figures given twice — it takes no other argument.")
            figures = True
        elif a == "--tier" or a.startswith("--tier="):
            if tier is not None:
                die("--tier given twice — name one tier.")
            if a == "--tier":
                # A following option is not a value: `--tier --figures` names no tier.
                value = args[i] if i < len(args) and not args[i].startswith("-") else ""
                i += 1 if value else 0
            else:
                value = a[len("--tier="):]
            if not value:
                die("--tier needs a value: one of " + ", ".join(TIER_FIGURES) + ".")
            if value not in TIER_FIGURES:
                die(f"unknown tier {value!r} — the tiers are " + ", ".join(TIER_FIGURES) + ".")
            tier = value
        elif a.startswith("-"):
            die(f"unknown option {a!r} — usage: usage-benchmark-row.py "
                "[--tier TIER] [--] [session-id-or-jsonl-path] | --figures.")
        elif target is not None:
            die(f"more than one session argument ({target!r} and {a!r}) — pass one id or path.")
        else:
            target = a
    if figures:
        if target is not None or tier is not None:
            die("--figures takes no other argument.")
        for name, figure in TIER_FIGURES.items():
            print(f"{name} {fmt(figure)}")
        print(f"over {fmt(OVER_FACTOR)}")
        sys.exit(0)
    return target, tier

def newest_unambiguous(pattern_id, hits, how):
    """The one transcript `hits` (the glob matches for `pattern_id`) resolve to.

    Hits sharing ONE file stem are the same session id in several project dirs (a
    recycled worktree): the newest mtime wins, as it always did. Hits spanning more
    than one stem are different sessions sharing a prefix; picking the newest would print
    one session's row under an id that names several, so that is a REFUSE listing every
    candidate. A stem EQUAL to `pattern_id` is the session the caller named in full, so it
    wins outright: a full id is never refused because a longer name also matches its glob.
    One helper for the argv and $CLAUDE_CODE_SESSION_ID branches."""
    stems = {}
    for h in hits:
        stems.setdefault(os.path.basename(h)[:-len(".jsonl")], []).append(h)
    if pattern_id in stems:
        return max(stems[pattern_id], key=os.path.getmtime), how
    if len(stems) > 1:
        lines = [f"  {stem}: " + ", ".join(sorted(paths)) for stem, paths in sorted(stems.items())]
        die(f"{pattern_id!r} matches {len(stems)} different sessions — pass a longer id or a "
            ".jsonl path. Candidates:\n" + "\n".join(lines))
    return max(hits, key=os.path.getmtime), how

# The projects dir, escaped: a `[` or `*` in HOME must not turn into a pattern (#397).
PROJECTS_GLOB = glob.escape(os.path.expanduser("~/.claude/projects"))


def one_rollout(pattern_id, rollouts):
    """The single Codex rollout `rollouts` holds. Unlike a recycled Claude worktree, a
    second file for one Codex id is a resumed or copied rollout whose counters cannot be
    told apart from the original, and two ids sharing a prefix are two sessions: both are
    a REFUSE listing every candidate, never the newest."""
    if len(rollouts) != 1:
        die(f"{pattern_id!r} matches {len(rollouts)} Codex rollouts — pass a longer id or a "
            ".jsonl path. Candidates:\n" + "\n".join(f"  {r}" for r in rollouts))
    return rollouts[0]

def pick_transcript(a):
    if a is not None:
        # An empty or glob-metachar argument would wildcard the id glob below into
        # "every transcript, newest wins" — the removed fallback through a side door.
        if not a.strip() or any(c in a for c in "*?["):
            die(f"invalid session-id argument {a!r} — pass a real id or a .jsonl path.")
        if a.endswith(".jsonl") and os.path.exists(a):
            # The host is decided by name or place, not by what the first line parses to:
            # a rollout with a bad leading line is a REFUSE, never read as Claude.
            if codex_usage is not None:
                return a, "argv path", "codex" if codex_usage.is_rollout(a) else "claude"
            if os.path.basename(a).startswith("rollout-"):
                die(CODEX_HINT)
            return a, "argv path", "claude"
        hits = glob.glob(os.path.join(PROJECTS_GLOB, "*", f"{a}*.jsonl"))
        rollouts = codex_usage.find_rollouts(a, prefix=True) if codex_usage is not None else []
        if hits and rollouts:
            # One id naming a Claude transcript AND a Codex rollout is never resolved by
            # precedence: a row under the wrong host is the corrupted column again (#411).
            die(f"{a!r} matches both a Claude transcript and a Codex rollout — pass a "
                ".jsonl path or the full session id. Candidates:\n"
                + "\n".join(f"  {h}" for h in sorted(hits) + rollouts))
        if rollouts:
            return one_rollout(a, rollouts), f"argv {a!r} (Codex rollout)", "codex"
        if hits:
            return newest_unambiguous(a, hits, f"argv {a!r}") + ("claude",)
        where = ("~/.claude/projects and " + codex_usage.codex_home() + "/sessions"
                 if codex_usage is not None else "~/.claude/projects")
        die(f"no transcript matching {a!r} (looked in {where}). Pass a session id or a .jsonl path.")
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip()
    if sid:
        hits = glob.glob(os.path.join(PROJECTS_GLOB, "*", f"{sid}*.jsonl"))
        if hits:
            return newest_unambiguous(sid, hits, f"$CLAUDE_CODE_SESSION_ID={sid[:8]}") + ("claude",)
        # Set but unresolvable is NOT a licence to guess: falling through to a
        # mtime heuristic here is exactly how a row gets another session's id.
        die(f"CLAUDE_CODE_SESSION_ID={sid!r} is set but no transcript matches it. "
            "Pass a session id or a .jsonl path explicitly.")
    # No argument, no session id: REFUSE. The newest-mtime fallback that lived
    # here resolved the WRONG session three times in one week (see docstring).
    die("no session id: pass one explicitly, or run from inside a Claude session "
        "(where $CLAUDE_CODE_SESSION_ID is set).")

def json_records(fh, source):
    """Yield (line number, record) for each line of `fh` that is a JSON object.

    A line that is not valid JSON is skipped, as it always was. A line that IS valid JSON
    but not an object (`null`, `[1]`, `3`, `"s"`), or an assistant record whose `message` is
    truthy and not an object, is a REFUSE (usage_accounting.record_problem) naming the file and line: the
    readers below call `.get` on every record, and a traceback there would be a crash, not
    an answer. The one loop both the main transcript and every child file read through."""
    for line_no, line in enumerate(fh, 1):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        problem = record_problem(rec)
        if problem:
            die(f"{source}:{line_no}: transcript line is {problem} — cannot be read as a record.")
        yield line_no, rec

# skill-templates#379: `/N` counts agent TRANSCRIPTS — distinct agent ids, not files.
AGENT_FILE = re.compile(r"^agent-[0-9a-f]+\.jsonl$")

def scan_subagents(roots, selected):
    """Add child records to the same global selection as the parent.

    Returns (distinct agent ids, child files read, the roots that held any child file).
    EVERY child
    .jsonl is still read into `selected`; only the count is by id (#379). `roots` come from
    usage_accounting.session_subagent_roots — scoped by the FULL uuid, never a
    directory sweep; see the SCOPE paragraph in the module docstring. The files come
    from usage_accounting.session_child_files; an unreadable directory or file is a
    REFUSE here, never an undercount."""
    try:
        files, held = session_child_files(roots)
    except OSError as e:
        die(f"cannot measure subagents: {e}")
    ids = set()
    for source in files:
        try:
            fh = open(source, errors="replace")
        except OSError as e:
            die(f"cannot measure subagents: {e}")
        name = os.path.basename(source)
        if AGENT_FILE.match(name):
            ids.add(name[:-len(".jsonl")])
        with fh:
            for line_no, rec in json_records(fh, source):
                selected.add(rec, source, line_no, "child")
    return len(ids), len(files), held

# --- work numerator -------------------------------------------------------
# The ledger could state spend to four significant figures and could not state
# WORK at all, so "are we getting more efficient?" was unanswerable for five
# weeks while $/merged-PR quietly doubled ($17 -> $34, weeks closing 2026-08-12
# and 2026-09-09). The denominator was measured to death; this is the numerator.
#
# Attribution is the whole difficulty, and it is done with TWO independent
# filters that must BOTH pass:
#
#   1. NOMINATED by the transcript — the number appears somewhere in this
#      session's own JSONL.
#   2. ADJUDICATED by GitHub — it actually merged/closed inside this session's
#      [t0, t1] window, per `gh search`.
#
# Neither alone works. A pure time window credits every concurrently-running
# session with the same PR (three sessions overlap on this machine as a matter
# of routine, which is the same collision class as the mtime fallback removed
# from pick_transcript above). A pure transcript scan credits a session for
# merely READING a ledger full of old PR numbers.
#
# This keeps the docstring's "transcript text is opaque data" promise intact:
# the text can only ever NARROW a set that GitHub produced. No number, state, or
# timestamp is ever taken from transcript text — GitHub is the sole authority on
# all three, and the transcript is not trusted, only consulted.
GH_TIMEOUT = 30

def _gh_json(args):
    """Run a gh command, return parsed JSON, or None if gh cannot answer."""
    try:
        r = subprocess.run(["gh"] + args, capture_output=True, text=True, timeout=GH_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None  # gh absent, or the network hung: not measurable
    if r.returncode != 0:
        return None  # unauthenticated, rate-limited, offline
    try:
        return json.loads(r.stdout)
    except Exception:
        return None

def _window(t0, t1):
    """ISO stamps -> a gh search range. Fractional seconds are stripped; gh
    rejects them, and a rejected query returns rc!=0, i.e. a silent n/a."""
    def clean(t):
        t = t.split(".")[0]
        return t if t.endswith("Z") else t + "Z"
    return f"{clean(t0)}..{clean(t1)}"

def scan_work(transcript_path, t0, t1):
    """Return the `work: ` note for the row: merged PRs and closed issues this
    session can be credited with, or 'n/a' when GitHub could not be asked.

    'n/a' and '0pr/0iss' are DELIBERATELY different strings. Measured-zero and
    could-not-measure are different facts, and collapsing them is exactly the
    error the meter ledger forbids for a missing reading ("print MISSING
    prominently ... NEVER infer or invent"). A row that says 0 because the
    laptop was offline would corrupt the $/PR series the same way an inflated
    eff column corrupted the one above it (skill-templates#207)."""
    # --- 1. NOMINATE, from the transcript's raw bytes ---------------------
    # This runs FIRST, and the ordering is load-bearing: a session that never
    # named a PR or issue is credited with none BY DEFINITION, and that answer
    # needs no network. Asking gh first made an offline machine print 'n/a' for
    # a row whose true value was a certain 0 — turning a known fact into an
    # unknown one, which is the opposite of what the n/a distinction is for.
    qualified, bare = set(), set()
    url_re = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/(?:pull|issues)/(\d+)")
    ref_re = re.compile(r"\b([\w.-]+/[\w.-]+)#(\d+)\b")
    bare_re = re.compile(r"(?<![\w/#])#(\d+)\b")
    try:
        with open(transcript_path, errors="replace") as f:
            for line in f:
                for m in url_re.finditer(line):
                    qualified.add((m.group(1), int(m.group(2))))
                for m in ref_re.finditer(line):
                    qualified.add((m.group(1), int(m.group(2))))
                for m in bare_re.finditer(line):
                    bare.add(int(m.group(1)))
    except OSError:
        return "n/a"
    if not qualified and not bare:
        return "0pr/0iss"

    # --- 2. ADJUDICATE, and only GitHub may ------------------------------
    # `gh api user --jq .login` emits a bare string, not JSON, so it is read
    # raw rather than through _gh_json. Deriving the owner instead of hardcoding
    # one keeps this copy portable to any machine that bootstraps from it.
    try:
        r = subprocess.run(["gh", "api", "user", "--jq", ".login"],
                           capture_output=True, text=True, timeout=GH_TIMEOUT)
        owner = r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        owner = None
    if not owner:
        return "n/a"

    def credited(rows):
        """Keep only what this session nominated. A bare '#245' carries no repo,
        so it matches on number alone — deliberately loose, because the window
        filter is the one doing the real work and a session that never mentioned
        a number at all is the case worth excluding."""
        n = 0
        for row in rows or []:
            num = row.get("number")
            repo = (row.get("repository") or {}).get("nameWithOwner")
            if (repo, num) in qualified or num in bare:
                n += 1
        return n

    win = _window(t0, t1)
    prs = _gh_json(["search", "prs", "--owner", owner, "--merged",
                    "--merged-at", win, "--limit", "200",
                    "--json", "number,repository"])
    iss = _gh_json(["search", "issues", "--owner", owner, "--state", "closed",
                    "--closed", win, "--limit", "200",
                    "--json", "number,repository"])
    if prs is None or iss is None:
        return "n/a"
    return f"{credited(prs)}pr/{credited(iss)}iss"


def codex_row(path, how, tier):
    """The row for a Codex-hosted session (#411): measured where the host records it,
    `n/a` where it does not, never zero. Codex has no price source here and no subagent
    transcript layout this script can read, so `subagents` and `cost` are `n/a`; the
    columns that are Claude effective units (turns, eff, out, eff/turn) are `n/a` too,
    since Codex counters are a cumulative total with no per-turn record to weight. The
    session's tokens go to stderr. The host is named in the note column."""
    if codex_usage is None:
        die(CODEX_HINT)
    try:
        snap = codex_usage.snapshot(path)    # one read: usage and timestamps agree
    except (OSError, ValueError) as e:
        die(str(e))
    session, t0, t1 = snap["session"], snap["first"], snap["last"]
    if not (t0 and t1):
        die(f"no timestamps in {path}")
    try:
        dur = (datetime.fromisoformat(t1.replace("Z", "+00:00"))
               - datetime.fromisoformat(t0.replace("Z", "+00:00"))).total_seconds() / 3600
    except ValueError:
        die(f"unreadable timestamps in {path}")
    sid = session["session_id"][:8]
    work_note = scan_work(path, t0, t1)
    row = (f"| {t0[5:10]} | {sid} | {dur:.1f} | n/a | n/a | n/a | n/a "
           f"| <workload note> · host: codex · subagents: n/a · work: {work_note} · cost: n/a |")
    print(row)
    u = session["observed_cumulative_usage"]
    print(f"\nresolved {sid} via {how}", file=sys.stderr)
    print(f"  rollout: {path}", file=sys.stderr)
    print("  host: codex. tokens (cumulative high-water, not priced): "
          + ", ".join(f"{k} {u[k]}" for k in ("input_tokens", "cached_input_tokens",
                                              "output_tokens", "reasoning_output_tokens",
                                              "total_tokens")), file=sys.stderr)
    print("  subagents: n/a and cost: n/a — no price source or child layout for Codex "
          "here. These are NOT measured zeros; do not replace them with one.", file=sys.stderr)
    if tier:
        print(f"  --tier {tier} ignored: there is no cost to compare with its figure.", file=sys.stderr)
    if work_note == "n/a":
        print("  work: n/a — GitHub could not be asked (gh missing, unauthenticated, or "
              "offline). This is NOT a measured zero; do not replace it with one.", file=sys.stderr)
    print(f"  If that is not the session you are ending, STOP — pass the id explicitly.", file=sys.stderr)
    print(f"\n(append to ~/Obsidian/no-it-all/briefs/usage-benchmark.md; replace only the "
          f"<workload note> text — the host and the three measured suffixes stay)", file=sys.stderr)
    sys.exit(0)


target, tier = parse_args(sys.argv[1:])
path, how, host = pick_transcript(target)
if host == "codex":
    codex_row(path, how, tier)
n = 0; eff = 0.0; out = 0; t0 = t1 = None
selected = Responses()
with open(path, errors="replace") as f:
    for line_no, rec in json_records(f, path):
        ts = rec.get("timestamp")
        if isinstance(ts, str) and ts:      # a non-string one is undated, as elsewhere (#469)
            t0 = t0 or ts
            t1 = ts
        if rec.get("type") != "assistant":
            continue
        msg = rec.get("message") or {}
        # Keep the explicit fallback: a keyless line is a distinct observation.
        key = msg.get("id") or rec.get("requestId")
        if key is None:
            rec = dict(rec, requestId=None, message=dict(msg, id=None))
        selected.add(rec, path, line_no, "main")
try:
    roots, main_dir = session_subagent_roots(path)
except OSError as e:
    die(f"cannot measure subagents: {e}")
sub_count, sub_files, held = scan_subagents(roots, selected)
split = split_project_dirs(held, main_dir)
sub_eff = 0.0
child_responses = 0
parent_cost = child_cost = Decimal(0)
parent_upper = child_upper = Decimal(0)
unpriced = 0


def weight_counter(u, field, item):
    """One counter for the weighting. A finite int or float is used as it always was;
    anything else is read the way usage_accounting.usage_counter reads it (null is 0, "7"
    is 7), and one that cannot be read -- including an infinite or NaN float, which would
    weigh the whole row as inf -- is a REFUSE naming the file and line (#471)."""
    value = u.get(field, 0)
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value
    try:
        return usage_counter(value)
    except ValueError as exc:
        die(f"{item['source']}:{item['line']}: usage {field}: {exc}")


for item in selected.rows():
    msg = item["record"].get("message") or {}
    u = msg.get("usage") or {}
    i, cr, cw, o = (weight_counter(u, field, item) for field in
                    ("input_tokens", "cache_read_input_tokens",
                     "cache_creation_input_tokens", "output_tokens"))
    if i + cr + cw + o == 0:
        continue
    weighted = i * W_IN + cr * W_CR + cw * W_CW + o * W_OUT
    if item["role"] == "child":
        child_responses += 1
        sub_eff += weighted
    else:
        n += 1
        out += o
        eff += weighted
    try:
        priced = price_usage(u, msg.get("model"))
    except ValueError:
        unpriced += 1
    else:
        if item["role"] == "child":
            child_cost += priced["lower_usd"]
            child_upper += priced["upper_usd"]
        else:
            parent_cost += priced["lower_usd"]
            parent_upper += priced["upper_usd"]

if not (n and t0 and t1):
    die(f"no usage records in {path}")

# One format for every row, zero included ("0.0M/0") — two shapes in one column
# is the hand-typed drift this suffix replaces, in miniature.
sub_note = f"{sub_eff/1e6:.1f}M/{sub_count}"
work_note = scan_work(path, t0, t1)
# The all-in range, parent plus children. Unpriced responses are in neither bound, so
# when there are any the range is a subtotal and must read as one.
lower, upper = parent_cost + child_cost, parent_upper + child_upper
cost_note = f"${cents(lower)}–{cents(upper)}"
if unpriced:
    cost_note += f" ({unpriced} unpriced)"
# A response Responses drops as an ambiguous identity is in neither bound either (#474).
ambiguous = selected.ambiguous_identities
if ambiguous:
    cost_note += f" ({ambiguous} ambiguous excluded)"
if tier:
    figure = TIER_FIGURES[tier]
    ratio = cents(lower / figure)             # two places, half up
    # Decided on the unrounded values, and strictly: exactly 1.5 times is not over.
    over = lower > OVER_FACTOR * figure
    ratio_note = ("≥" if unpriced else "") + f"{fmt(ratio)}x"
    if ambiguous and not unpriced:
        ratio_note = "≥" + ratio_note       # excluded ambiguous responses make it a subtotal too
    if over:
        ratio_note += f", over {fmt(OVER_FACTOR)}x"
    cost_note += f" vs ${fmt(figure)} {tier} ({ratio_note})"
dur = (datetime.fromisoformat(t1.replace("Z", "+00:00"))
       - datetime.fromisoformat(t0.replace("Z", "+00:00"))).total_seconds() / 3600
sid = os.path.basename(path)[:8]
date = t0[5:10]
row = (f"| {date} | {sid} | {dur:.1f} | {n} | {eff/1e6:.1f} | {out/1e3:.0f} | {eff/n/1e3:.1f} "
       f"| <workload note> · subagents: {sub_note} · work: {work_note} · cost: {cost_note} |")
# The row carries `–` and `≥`, which a Latin-1 stdout cannot encode. REFUSE before printing
# rather than die in a traceback with no row; the characters are never substituted (#474).
_enc = getattr(sys.stdout, "encoding", None) or "utf-8"
try:
    row.encode(_enc)
except UnicodeEncodeError:
    die(f"stdout encoding {_enc!r} cannot represent the row (it contains '–' and possibly "
        "'≥') — rerun with a UTF-8 stdout, e.g. PYTHONIOENCODING=utf-8.")
print(row)
print(f"\nresolved {sid} via {how}", file=sys.stderr)
if split:
    # stderr only: End step 2 appends stdout to a shared table verbatim.
    print(f"WARNING: subagent transcripts for {sid} found in {len(split)} project dirs — "
          f"the harness most likely recycled this session's worktree mid-run; every "
          f"dir's subagent transcripts are counted (skill-templates#254):", file=sys.stderr)
    for d in split:
        print(f"  {d}" + ("  (main transcript)" if d == main_dir else ""), file=sys.stderr)
print(f"  transcript: {path}", file=sys.stderr)
print(f"  selected responses: parent {n}, children {child_responses}; "
      f"child transcript files {sub_files}; agent transcripts {sub_count}", file=sys.stderr)
print(f"  model-priced USD ({RATE_CARD_VERSION}): parent {parent_cost}–{parent_upper}; "
      f"children {child_cost}–{child_upper}; all-in {parent_cost + child_cost}–"
      f"{parent_upper + child_upper}; {unpriced} unpriced responses"
      + (f"; {ambiguous} ambiguous-identity responses excluded" if ambiguous else ""),
      file=sys.stderr)
if tier:
    line = (f"  reference: {tier} figure ${fmt(figure)}; all-in lower bound ${cents(lower)}; "
            f"ratio {'≥' if unpriced else ''}{fmt(ratio)}x")
    if unpriced:
        line += f" ({unpriced} unpriced, so the lower bound is a subtotal)"
    if ambiguous:
        line += f" ({ambiguous} ambiguous excluded, so the lower bound is a subtotal)"
        if not unpriced:
            line = line.replace("ratio ", "ratio ≥", 1)
    if over:
        line += (f". This package passed {fmt(OVER_FACTOR)} times its reference figure: "
                 "the workload note must say why.")
    print(line, file=sys.stderr)
else:
    print("  no --tier given: the row carries its cost with no reference comparison. For a "
          "delivery package pass --tier with one of " + ", ".join(TIER_FIGURES) + ".",
          file=sys.stderr)
print(f"  If that is not the session you are ending, STOP — pass the id explicitly.", file=sys.stderr)
print(f"\n(append to ~/Obsidian/no-it-all/briefs/usage-benchmark.md; replace only the "
      f"<workload note> text — the three measured suffixes (subagents, work, cost) stay)", file=sys.stderr)
if work_note == "n/a":
    print("  work: n/a — GitHub could not be asked (gh missing, unauthenticated, or "
          "offline). This is NOT a measured zero; do not replace it with one.", file=sys.stderr)
