"""Shared, versioned Claude transcript accounting. No transcript text is retained."""
import errno
import glob
import json
import os
from decimal import Decimal
from datetime import datetime
from pathlib import Path

RATE_CARD_VERSION = "anthropic-standard-global-2026-12-24-geo-bounds"
# USD per million: uncached input, output, 5m write, 1h write, cache read.
RATES = {
    "claude-opus-5-5": (4, 20, 5, 8, ".20"),
    "claude-sonnet-5": (2, 10, "2.50", 4, ".20"),
    "claude-sonnet-5-5": (2, 10, "2.50", 4, ".10"),
    "claude-haiku-4-5-20251001": (1, 5, "1.25", 2, ".10"),
    "claude-haiku-4-5": (1, 5, "1.25", 2, ".10"),
    "claude-opus-5": (5, 25, "6.25", 10, ".50"),
    "claude-fable-5-2": (8, 40, 10, 16, ".20"),
    "claude-mythos-5-2": (8, 40, 10, 16, ".20"),
    "claude-fable-5-1": (10, 50, "12.50", 20, ".25"),
    "claude-mythos-5-1": (10, 50, "12.50", 20, ".25"),
    "claude-fable-5": (10, 50, "12.50", 20, 1),
    "claude-mythos-1": (10, 50, "12.50", 20, 1),
    "claude-sonnet-4-5": (3, 15, "3.75", 6, ".30"),
    "claude-sonnet-4-6": (3, 15, "3.75", 6, ".30"),
    "claude-opus-4-5": (5, 25, "6.25", 10, ".50"),
    "claude-opus-4-6": (5, 25, "6.25", 10, ".50"),
    "claude-opus-4-7": (5, 25, "6.25", 10, ".50"),
    "claude-opus-4-8": (5, 25, "6.25", 10, ".50"),
    "claude-opus-4-1": (15, 75, "18.75", 30, "1.50"),
    "claude-haiku-3-5": (".80", 4, 1, "1.60", ".08"),
}
RATES = {model: tuple(Decimal(str(v)) for v in values) for model, values in RATES.items()}
US_PREMIUM_MODELS = {
    "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5", "claude-sonnet-5-5",
    "claude-fable-5", "claude-fable-5-1", "claude-fable-5-2",
    "claude-mythos-5-1", "claude-mythos-5-2", "claude-sonnet-4-6",
    "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8",
}
FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def usage_counter(value):
    """One usage counter, read as token_split always read it: `int(value or 0)`, so a
    falsy value is 0 and a numeric string is its number. A value `int()` cannot take
    (`[1]`, `{}`, `"abc"`, an overflowing number) raises ValueError, the invalid-counter
    error a negative counter already gets, rather than TypeError (#471)."""
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("usage counter is not a number (%s)" % type(value).__name__) from None


def token_split(usage):
    """Return disjoint token classes and expose unknown cache duration."""
    u = usage or {}
    c = u.get("cache_creation") or {}
    if not isinstance(c, dict):
        raise ValueError("cache_creation is not an object (%s)" % type(c).__name__)
    vals = [usage_counter(u.get(k)) for k in FIELDS]
    if any(v < 0 for v in vals):
        raise ValueError("negative usage counter")
    c5 = usage_counter(c.get("ephemeral_5m_input_tokens"))
    c1 = usage_counter(c.get("ephemeral_1h_input_tokens"))
    if c5 < 0 or c1 < 0 or c5 + c1 > vals[2]:
        raise ValueError("inconsistent cache creation split")
    return dict(input_tokens=vals[0], output_tokens=vals[1],
                cache_5m_tokens=c5, cache_1h_tokens=c1,
                cache_read_input_tokens=vals[3],
                cache_ttl_unknown_tokens=vals[2] - c5 - c1)


def price_usage(usage, model):
    """Return Decimal lower/upper USD; unknown TTL is bracketed at 5m/1h rates."""
    if not isinstance(model, str) or model not in RATES:   # [] or {} is unpriced, not a crash
        raise ValueError("unpriced model: %s" % model)
    t = token_split(usage)
    ri, ro, r5, r1, rr = RATES[model]
    known = (t["input_tokens"] * ri + t["output_tokens"] * ro +
             t["cache_5m_tokens"] * r5 + t["cache_1h_tokens"] * r1 +
             t["cache_read_input_tokens"] * rr)
    unknown = t["cache_ttl_unknown_tokens"]
    speed = (usage or {}).get("speed")
    service_tier = (usage or {}).get("service_tier")
    geography = (usage or {}).get("inference_geo")
    if speed not in (None, "standard", "fast"):
        raise ValueError("unsupported speed: %s" % speed)
    if service_tier not in (None, "standard", "batch"):
        raise ValueError("unsupported service tier: %s" % service_tier)
    if geography not in (None, "global", "us", "not_available"):
        raise ValueError("unsupported inference geography: %s" % geography)
    modifier = Decimal(1)
    if speed == "fast":
        if model not in ("claude-opus-5-5", "claude-opus-5", "claude-opus-4-8",
                         "claude-fable-5-2", "claude-mythos-5-2"):
            raise ValueError("unsupported fast pricing: %s" % model)
        modifier *= 2
    if service_tier == "batch":
        if speed == "fast":
            raise ValueError("fast and batch are incompatible")
        modifier *= Decimal(".5")
    if geography == "us":
        if model not in US_PREMIUM_MODELS:
            raise ValueError("unverified US-inference pricing: %s" % model)
        modifier *= Decimal("1.1")
    # Claude Code can emit this sentinel or omit the field for a current model
    # even though the API supports both global and US inference. Neither identifies
    # the route. Keep the standard price as the lower bound and the US premium as
    # the upper bound;
    # older models without a US premium retain one exact rate.
    geography_uncertain = geography in (None, "not_available") and model in US_PREMIUM_MODELS
    scale = Decimal(1000000)
    return {"lower_usd": modifier * (known + unknown * r5) / scale,
            "upper_usd": modifier * (known + unknown * r1) *
                         (Decimal("1.1") if geography_uncertain else Decimal(1)) / scale,
            "tokens": t, "rate_card": RATE_CARD_VERSION,
            "speed": speed or "unknown", "service_tier": service_tier or "unknown",
            "inference_geo": geography or "unknown",
            "geography_uncertain": geography_uncertain}


def session_subagent_roots(transcript):
    """Return (roots, main_dir) for the session whose main transcript is `transcript`.

    roots: every existing `subagents` directory that can hold this session's children.
    The harness can recycle a session's worktree mid-run, and every worktree has its own
    project dir under ~/.claude/projects: the main transcript moves to the NEW dir while
    the children written earlier stay in the OLD one, so the dir beside the transcript is
    not enough. The roots are that sibling (first, which keeps an explicit .jsonl path
    outside ~/.claude/projects working) and `<full uuid>/subagents` under every project
    dir, sorted. The scan is keyed by the FULL uuid, escaped so a metacharacter in a
    filename cannot widen it, and is never a directory sweep: the old dir also holds other
    sessions' transcripts. Roots dedupe by realpath, the first spelling surviving.

    main_dir: the realpath of the directory holding the main transcript.
    A transcript with no id in its name (a file literally called `.jsonl`) has no roots:
    an empty id would widen the glob to every `projects/*/subagents`.
    Raises PermissionError when a directory that could hold this session's children cannot
    be searched -- the projects dir, a project dir in it, or a `<full uuid>` dir -- because
    the glob skips it silently and the root would vanish from the count (#397).
    Used by usage-benchmark-row.py and usage-checkpoint.py; skill-templates#254, #377."""
    base = os.fspath(transcript)
    if base.endswith(".jsonl"):
        base = base[:-len(".jsonl")]
    main_dir = os.path.realpath(os.path.dirname(os.fspath(transcript)))
    sid = os.path.basename(base)
    if not sid:
        return [], main_dir
    projects = os.path.expanduser("~/.claude/projects")
    _refuse_hidden_roots(projects, base, sid)
    roots = [os.path.join(base, "subagents")]
    roots += sorted(glob.glob(os.path.join(glob.escape(projects), "*", glob.escape(sid), "subagents")))
    seen, found = set(), []
    for root in roots:
        real = os.path.realpath(root)
        if real not in seen and os.path.isdir(root):
            seen.add(real)
            found.append(root)
    return found, main_dir


def _refuse_hidden_roots(projects, base, sid):
    """Raise PermissionError for any directory a root could sit under that cannot be
    searched: the glob in session_subagent_roots and `os.path.isdir` both read such a
    directory as empty, which would drop a root without a word (#397). Only a directory
    on a root's own path is checked, never an unrelated subdirectory."""
    def refuse(path):
        raise PermissionError(errno.EACCES, "cannot search a directory that could hold "
                              "this session's subagent transcripts", path)
    if os.path.isdir(base) and not os.access(base, os.X_OK):
        refuse(base)
    if not os.path.isdir(projects):
        return
    # An unlistable projects dir needs no check of its own: scandir raises PermissionError.
    with os.scandir(projects) as listing:
        entries = sorted(listing, key=lambda e: e.name)
    for entry in entries:
        if not entry.is_dir():
            continue
        if not os.access(entry.path, os.X_OK):
            refuse(entry.path)
        holder = os.path.join(entry.path, sid)
        if os.path.isdir(holder) and not os.access(holder, os.X_OK):
            refuse(holder)


def session_child_files(roots):
    """Return (files, holding_roots): every child transcript under `roots`, and the roots
    that held at least one (an empty `subagents` dir is no holder).

    The one walker both usage-benchmark-row.py and usage-checkpoint.py read children
    through, so the two scripts read the same child FILES. Every name `os.walk` lists as a
    non-directory and ending in `.jsonl` counts, with no is-a-regular-file filter: a
    dangling symlink must still reach the caller's `open()` and refuse there. An unreadable
    directory raises OSError (a REFUSE for the callers), never a silent undercount.
    Files come back as strings in ONE global order over all roots, sorted by path
    components (`Path(f).parts`). That is not always the order `sorted(Path)` gives: on
    Python 3.12 and later the two differ when a relative and an absolute root mix.

    One limit, shared by both scripts: a symlink to a directory is not followed. An
    unsearchable ANCESTOR of a root (a project dir, or the `<uuid>` dir) is refused by
    `session_subagent_roots` before any root is chosen (#397)."""
    def refuse(error):
        raise error
    files, holding = [], []
    for root in roots:
        before = len(files)
        for dirpath, _dirs, names in os.walk(root, onerror=refuse):
            files += [os.path.join(dirpath, name) for name in names if name.endswith(".jsonl")]
        if len(files) > before:
            holding.append(root)
    return sorted(files, key=lambda f: Path(f).parts), holding


def split_project_dirs(holding_roots, main_dir):
    """The session's project dirs, sorted, when it is split across more than one; else [].

    `holding_roots` are the roots (from session_subagent_roots) that actually held at
    least one .jsonl child: an empty `<uuid>/subagents` folder is no holder, because the
    harness creates them eagerly. A session is SPLIT when any child sits in a project dir
    other than `main_dir`. The transcript's own dir is then listed even if it holds no
    children: the commonest recycle shape is every child in the old dir."""
    holders = {os.path.realpath(os.path.dirname(os.path.dirname(root))) for root in holding_roots}
    return sorted(holders | {main_dir}) if any(d != main_dir for d in holders) else []


def response_key(record, source, line):
    msg = record.get("message") or {}
    request_id, message_id = record.get("requestId"), msg.get("id")
    if request_id and message_id:
        return ("pair", request_id, message_id)
    if message_id:
        return ("message", message_id)
    if request_id:
        return ("request", request_id)
    return ("unidentified", source, line)


def _clock(record):
    value = record.get("timestamp")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, AttributeError):
        return float("-inf")


def _counters(record):
    u = (record.get("message") or {}).get("usage") or {}
    return tuple(_comparable(u.get(field)) for field in FIELDS)


def _comparable(value):
    # Comparison only: an unreadable counter carries no observation, so it compares as 0
    # instead of crashing the dedup; pricing still reports it as invalid (#471).
    try:
        return usage_counter(value)
    except ValueError:
        return 0


def prefer_response(previous, candidate):
    """Select a coherent cumulative observation without using model price."""
    a, b = _counters(previous["record"]), _counters(candidate["record"])
    if all(x >= y for x, y in zip(b, a)) and any(x > y for x, y in zip(b, a)):
        return candidate
    if all(x >= y for x, y in zip(a, b)) and any(x > y for x, y in zip(a, b)):
        return previous
    if a != b:
        # Incomparable counters are anomalous; keep the completed observation,
        # then the latest. Callers surface the conflict count.
        ac = bool((previous["record"].get("message") or {}).get("stop_reason"))
        bc = bool((candidate["record"].get("message") or {}).get("stop_reason"))
        if ac != bc:
            return candidate if bc else previous
    ac = bool((previous["record"].get("message") or {}).get("stop_reason"))
    bc = bool((candidate["record"].get("message") or {}).get("stop_reason"))
    if ac != bc:
        return candidate if bc else previous
    if previous["role"] != candidate["role"]:
        # Identical observations copied between parent and child have no reliable
        # file-write order. Attribute them to the main transcript consistently;
        # surface the cross-role ambiguity to the caller.
        return previous if previous["role"] == "main" else candidate
    return candidate if (candidate["time"], candidate["source"], candidate["line"]) >= (previous["time"], previous["source"], previous["line"]) else previous


def record_problem(record):
    """Why `record` cannot be read as a transcript record, or None when it can.

    The one validation both scripts run on every JSON line BEFORE `Responses.add`:
    - a line that is valid JSON but not an object (`null`, `[1]`, `3`, `"s"`);
    - an assistant record whose `message` is truthy and not an object (`"x"`, `[1]`, `3`,
      `true`), which `add` would otherwise crash on;
    - an assistant record whose `requestId` or `message.id` is truthy and not a string
      (`["a"]`, `{"a": 1}`, `5`, `true`): they key the deduplication, so `add` crashes on an
      unhashable one and usage-pace.py on any non-string one (#469);
    - an assistant record whose `message.model` is a non-empty list or object: it keys the
      rate card and the per-model totals, which crash on an unhashable value (#471). Any
      other non-string model (`[]`, `{}`, `1`, `true`) is unpriced, as a scalar always was.
    Deliberately NOT problems, because they were always tolerated: a falsy `message`
    (`null`, `""`, `[]`, `0`, `false` are read as empty, as `or {}` always did), a falsy
    `requestId` or `message.id` (read as absent, as `response_key` always did), a
    non-object `usage` (`add` skips the record), a `timestamp` of any shape (an
    unreadable one is undated), a usage counter of any shape (an unreadable one is an
    invalid counter: the response is kept and reported unpriced, see `usage_counter`),
    and any `message` on a record that is not an assistant one (never read)."""
    if not isinstance(record, dict):
        return f"valid JSON but not an object ({type(record).__name__})"
    if record.get("type") == "assistant":
        message = record.get("message")
        if message and not isinstance(message, dict):
            return f"valid JSON but its message is not an object ({type(message).__name__})"
        request_id = record.get("requestId")
        if request_id and not isinstance(request_id, str):
            return f"valid JSON but its requestId is not a string ({type(request_id).__name__})"
        message_id = (message or {}).get("id")
        if message_id and not isinstance(message_id, str):
            return f"valid JSON but its message.id is not a string ({type(message_id).__name__})"
        model = (message or {}).get("model")
        if model and isinstance(model, (list, dict)):
            return f"valid JSON but its message.model is not a string ({type(model).__name__})"
    return None


class Responses:
    """One globally deduplicated selection over main, child and copied records."""
    def __init__(self):
        self._groups = {}
        self._resolved = None
        self.conflicts = 0
        self._base_conflicts = 0
        self.unidentified = 0
        self.synthetic = 0
        self.cross_role_pairs = 0
        self._base_cross_role_pairs = 0
        self.ambiguous_identities = 0
        self.by_message = {}
        self.by_request = {}

    def _choose(self, prior, candidate, base=False):
        if prior["role"] != candidate["role"]:
            self.cross_role_pairs += 1
            if base:
                self._base_cross_role_pairs += 1
        a, b = _counters(prior["record"]), _counters(candidate["record"])
        if a != b and not (all(x >= y for x, y in zip(a, b)) or
                           all(x >= y for x, y in zip(b, a))):
            self.conflicts += 1
            if base:
                self._base_conflicts += 1
        return prefer_response(prior, candidate)

    def add(self, record, source, line, role="main"):
        if record.get("type") != "assistant":
            return
        msg = record.get("message") or {}
        if msg.get("model") == "<synthetic>" or record.get("isApiErrorMessage"):
            self.synthetic += 1
            return
        if not isinstance(msg.get("usage"), dict):
            return
        key = response_key(record, source, line)
        if key[0] == "unidentified":
            self.unidentified += 1
        candidate = {"record": record, "source": source, "line": line,
                     "role": role, "time": _clock(record)}
        if key[0] == "pair":
            self.by_request.setdefault(key[1], set()).add(key)
            self.by_message.setdefault(key[2], set()).add(key)
        prior = self._groups.get(key)
        if prior is not None:
            candidate = self._choose(prior, candidate, base=True)
        self._groups[key] = candidate
        self._resolved = None

    @property
    def selected(self):
        if self._resolved is None:
            self.conflicts = self._base_conflicts
            self.cross_role_pairs = self._base_cross_role_pairs
            self.ambiguous_identities = 0
            resolved = {key: item for key, item in self._groups.items()
                        if key[0] not in ("request", "message")}
            for key, item in self._groups.items():
                if key[0] not in ("request", "message"):
                    continue
                pairs = (self.by_request if key[0] == "request" else self.by_message).get(key[1], set())
                if len(pairs) == 1:
                    pair = next(iter(pairs))
                    resolved[pair] = self._choose(resolved[pair], item)
                elif len(pairs) > 1:
                    # No defensible parent, price or timestamp attribution exists.
                    # Exclude the orphan alias and surface the uncertainty.
                    self.ambiguous_identities += 1
                else:
                    resolved[key] = item
            self._resolved = resolved
        return self._resolved

    def rows(self):
        return self.selected.values()

    def without_terminal_metadata(self):
        return sum(not bool((item["record"].get("message") or {}).get("stop_reason"))
                   for item in self.selected.values())


def codex_home():
    return os.environ.get("CODEX_HOME", "").strip() or os.path.join(os.path.expanduser("~"), ".codex")


def is_codex_rollout(path):
    """True for a Codex rollout, decided WITHOUT trusting the file's content alone: a name
    `rollout-*.jsonl`, a place under CODEX_HOME/sessions, or a first record that is a
    `session_meta`. A malformed first line must not turn a rollout into a Claude
    transcript, so a name or place match wins over what the content parses to. It lives
    here rather than in codex_usage.py so a caller installed without that module still
    refuses a rollout instead of capturing it as an empty Claude session."""
    p = Path(path)
    if p.name.startswith("rollout-") and p.suffix == ".jsonl":
        return True
    try:
        sessions = Path(codex_home(), "sessions").resolve()
        if sessions in p.resolve().parents:
            return True
    except (OSError, ValueError):
        pass
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.strip():
                    record = json.loads(line)
                    return isinstance(record, dict) and record.get("type") == "session_meta"
    except (OSError, ValueError):
        pass
    return False
