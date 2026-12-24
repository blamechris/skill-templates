#!/usr/bin/env python3
"""Capture immutable cumulative Claude session usage, or aggregate latest captures.

No prompt or tool content is copied. Without --out-dir, capture prints JSON only.

CODEX HOSTS (#411): --session may name a Codex session id (found under $CODEX_HOME/sessions,
default ~/.codex) or a rollout path. The checkpoint carries `host: codex`, cost null and
`priced: false`; aggregation lists such checkpoints under `codex_sessions` and keeps them out
of every Claude dollar and token total. An id matching both hosts is a REFUSE.

SCOPE: children are found by session id across every project dir, not only beside the
transcript: a worktree recycle moves the main transcript and leaves earlier children in
the old dir (#377). The roots come from usage_accounting.session_subagent_roots and the
files under them from usage_accounting.session_child_files, both shared with
usage-benchmark-row.py, so the two scripts read the same child files; an unreadable
directory or file is a REFUSE. Two limits, shared: a symlink to a directory is not
followed, and an unreadable ancestor of a root hides that root. A line with a bad byte (or
one a live writer cut inside a multi-byte character) is parsed with replacement characters
and still hashed as raw bytes. `session_project_dirs` lists the dirs that held the
transcript or a child; `quality.split_project_dirs` is 0 for a one-dir session, else the
dir count, and a split also prints one WARNING on stderr.
"""
import argparse
import glob
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from usage_accounting import (RATE_CARD_VERSION, Responses, is_codex_rollout, record_problem, price_usage,
                              session_child_files, session_subagent_roots, split_project_dirs,
                              token_split)

try:
    import codex_usage
except ModuleNotFoundError as _exc:     # a Claude-only install has no Codex support module
    if _exc.name != "codex_usage":
        raise
    codex_usage = None
CODEX_HINT = ("Codex support needs codex_usage.py beside this script: "
              "cp assets/scripts/codex_usage.py ~/.claude/scripts/")


def need_codex():
    if codex_usage is None:
        raise ValueError(CODEX_HINT)
    return codex_usage


TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_5m_tokens",
                "cache_1h_tokens", "cache_read_input_tokens", "cache_ttl_unknown_tokens")


def empty_part():
    return {"responses": 0, "priced_responses": 0, "lower_usd": Decimal(0),
            "upper_usd": Decimal(0), "tokens": {field: 0 for field in TOKEN_FIELDS},
            "by_model": {}}


def minimal_record(item, key):
    """Persist only fields needed to reselect and reprice across sessions."""
    record = item["record"]
    msg = record.get("message") or {}
    request_id = key[1] if key[0] == "pair" else record.get("requestId")
    message_id = key[2] if key[0] == "pair" else msg.get("id")
    return {"type": "assistant", "timestamp": record.get("timestamp"),
            "requestId": request_id,
            "message": {"id": message_id, "model": msg.get("model"),
                        "usage": msg.get("usage"), "stop_reason": msg.get("stop_reason")},
            "source": item["source"], "line": item["line"], "role": item["role"]}


def resolve_session(value):
    """(path, host). The host comes from HOW the path was found: a hit from the Codex
    lookup is Codex, full stop; an explicit path is Codex by name or place (see
    usage_accounting.is_codex_rollout), so a rollout with a bad leading line is a REFUSE later,
    never reclassified as a Claude transcript."""
    value = value or os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip()
    if not value:
        raise ValueError("session ID or main .jsonl path required")
    path = Path(value).expanduser()
    if path.suffix == ".jsonl" and path.is_file():
        # A relative path is joined to the working directory, so every path stored in the
        # checkpoint is absolute whatever the cwd (#397). Never normalised: `lnk/..` through
        # a symlink names a different file once `..` is collapsed lexically.
        path = path if path.is_absolute() else Path(os.getcwd()) / path
        if not is_codex_rollout(path):
            return path, "claude"
        if codex_usage is None:
            raise ValueError(CODEX_HINT)
        return path, "codex"
    if any(c in value for c in "*?["):
        raise ValueError("wildcard session ID refused")
    rollouts = codex_usage.find_rollouts(value) if codex_usage is not None else []
    # The projects dir is escaped: a `[` or `*` in HOME must not turn into a pattern (#397).
    projects = glob.escape(str(Path.home() / ".claude" / "projects"))
    hits = [Path(p) for p in glob.glob(os.path.join(projects, "*", value + ".jsonl"))]
    if hits and rollouts:
        # Never resolved by precedence: a checkpoint under the wrong host is not repairable (#411).
        raise ValueError("session ID matches both a Claude transcript and a Codex rollout; "
                         "pass the full session id or an exact path")
    if not hits and rollouts:
        if len(rollouts) != 1:
            raise ValueError("session ID resolves to %d Codex rollouts; pass the full session id "
                             "or an exact path" % len(rollouts))
        return Path(rollouts[0]), "codex"
    if len(hits) != 1:
        raise ValueError("session ID resolves to %d main transcripts; pass an exact path" % len(hits))
    return hits[0], "claude"


def capture_codex(path, run_id, captured_at, status):
    """A Codex-hosted session's checkpoint (#411). Tokens are the rollout's cumulative
    high-water counters as codex_usage reads them; there is no price source, so cost is
    null and `priced` is false, never zero. `host` marks it so latest_totals keeps it out
    of every Claude dollar and token total. Measurement, timestamps, byte count and hash
    all come from ONE read of the file (codex_usage.snapshot)."""
    snap = need_codex().snapshot(path)
    session = snap["session"]
    return {"run_id": run_id or session["session_id"], "session_id": session["session_id"],
            "captured_at": captured_at,
            "status": status, "host": "codex", "rate_card": None, "priced": False,
            "cost_usd": None,
            "source_coverage": [{"path": str(path), "bytes": snap["bytes"],
                                 "sha256": snap["sha256"]}],
            "first_timestamp": snap["first"], "last_timestamp": snap["last"],
            "observation_count": session["observation_count"],
            "observed_cumulative_usage": session["observed_cumulative_usage"],
            "disjoint_usage": session["disjoint_usage"],
            "unknown_counter_fields": session["unknown_counter_fields"],
            "coverage": {"hierarchy": "unknown", "pricing": "unknown",
                         "children": "not_measured"}}


def capture(path, run_id, captured_at, status):
    return capture_session(path, run_id, captured_at, status)[0]


def capture_session(path, run_id, captured_at, status):
    """Return (checkpoint document, the main transcript's project dir)."""
    roots, main_dir = session_subagent_roots(path)
    children, held = session_child_files(roots)
    split = split_project_dirs(held, main_dir)
    paths = [path] + [Path(child) for child in children]
    selected = Responses()
    coverage = []
    for source in paths:
        digest = hashlib.sha256()
        byte_count = 0
        with source.open("rb") as fh:
            for line_no, raw in enumerate(fh, 1):
                digest.update(raw)
                byte_count += len(raw)
                try:
                    try:
                        record = json.loads(raw)
                    except UnicodeDecodeError:
                        # a bad byte, or a line a live writer cut inside a multi-byte
                        # character: the digest above still covers the raw bytes
                        record = json.loads(raw.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                problem = record_problem(record)
                if problem:
                    raise ValueError(f"{source}:{line_no}: transcript line is {problem}")
                selected.add(record, str(source), line_no,
                             "child" if source != path else "main")
        coverage.append({"path": str(source), "bytes": byte_count,
                         "sha256": digest.hexdigest()})
    resolved = selected.selected
    out = {"run_id": run_id, "session_id": path.stem, "captured_at": captured_at,
           "status": status, "rate_card": RATE_CARD_VERSION,
           "source_coverage": coverage,
           "session_project_dirs": split or [main_dir],
           "quality": {"conflicting_response_pairs": selected.conflicts,
                       "cross_role_pairs": selected.cross_role_pairs,
                       "ambiguous_identities": selected.ambiguous_identities,
                       "selected_without_terminal_metadata": selected.without_terminal_metadata(),
                       "unidentified_records": selected.unidentified,
                       "synthetic_records": selected.synthetic,
                       "split_project_dirs": len(split),
                       "speed_unknown_responses": 0,
                       "geography_unknown_responses": 0,
                       "service_tier_unknown_responses": 0,
                       "invalid_token_responses": 0},
           "parent": empty_part(), "children": empty_part(),
           "unpriced_models": {},
           "selected_responses": [minimal_record(item, key)
                                  for key, item in resolved.items()]}
    for item in selected.rows():
        msg = item["record"].get("message") or {}
        model = msg.get("model")
        usage = msg.get("usage") or {}
        for field, name in (("speed", "speed_unknown_responses"),
                            ("inference_geo", "geography_unknown_responses"),
                            ("service_tier", "service_tier_unknown_responses")):
            if not usage.get(field) or (field == "inference_geo" and
                                        usage.get(field) == "not_available"):
                out["quality"][name] += 1
        part = out["children" if item["role"] == "child" else "parent"]
        part["responses"] += 1
        try:
            tokens = token_split(usage)
        except ValueError:
            out["quality"]["invalid_token_responses"] += 1
        else:
            # Keep observed tokens even if the model or modifier cannot be priced.
            for field in TOKEN_FIELDS:
                part["tokens"][field] += tokens[field]
        try:
            priced = price_usage(msg.get("usage"), model)
        except ValueError:
            out["unpriced_models"][model or "unknown"] = out["unpriced_models"].get(model or "unknown", 0) + 1
            continue
        part["lower_usd"] += priced["lower_usd"]
        part["upper_usd"] += priced["upper_usd"]
        part["priced_responses"] += 1
        by_model = part["by_model"].setdefault(model, {"responses": 0,
                                                       "lower_usd": Decimal(0),
                                                       "upper_usd": Decimal(0)})
        by_model["responses"] += 1
        by_model["lower_usd"] += priced["lower_usd"]
        by_model["upper_usd"] += priced["upper_usd"]
    out["all_in"] = empty_part()
    for part in (out["parent"], out["children"]):
        for key in ("responses", "priced_responses", "lower_usd", "upper_usd"):
            out["all_in"][key] += part[key]
        for field in TOKEN_FIELDS:
            out["all_in"]["tokens"][field] += part["tokens"][field]
        for model, detail in part["by_model"].items():
            target = out["all_in"]["by_model"].setdefault(model, {"responses": 0,
                         "lower_usd": Decimal(0), "upper_usd": Decimal(0)})
            for key in target:
                target[key] += detail[key]
    out["tokens_cover_selected_responses"] = out["quality"]["invalid_token_responses"] == 0
    for part in ("parent", "children", "all_in"):
        for key in ("lower_usd", "upper_usd"):
            out[part][key] = str(out[part][key])
        for detail in out[part]["by_model"].values():
            for key in ("lower_usd", "upper_usd"):
                detail[key] = str(detail[key])
    return out, main_dir


def latest_totals(directory):
    latest = {}
    codex_latest = {}
    for path in directory.glob("*.json"):
        try:
            doc = json.loads(path.read_text())
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}: checkpoint is not valid JSON ({exc})") from exc
        if not isinstance(doc, dict):
            raise ValueError(f"{path}: checkpoint is not a JSON object ({type(doc).__name__})")
        is_codex = doc.get("host") == "codex"
        if not is_codex and doc.get("rate_card") != RATE_CARD_VERSION:
            raise ValueError(f"{path}: mixed rate-card versions; reprice or segregate checkpoints")
        # The latest-checkpoint comparison below keys and orders on these, so each must be
        # a string capture() would have written; checked before any two are compared (#469).
        for name in ("run_id", "session_id", "captured_at", "status"):
            if name not in doc:
                raise ValueError(f"{path}: checkpoint lacks {name}")
            if not isinstance(doc[name], str):
                raise ValueError(f"{path}: checkpoint {name} is not a string "
                                 f"({type(doc[name]).__name__})")
        key = (doc["run_id"], doc["session_id"])
        # Codex checkpoints are counted apart: their tokens are not Claude tokens and they
        # carry no dollars, so summing them into the Claude totals would corrupt both (#411).
        bucket = codex_latest if is_codex else latest
        if key not in bucket or (doc["captured_at"], doc["status"] == "final") > (bucket[key]["captured_at"], bucket[key]["status"] == "final"):
            bucket[key] = doc
            bucket[key]["_path"] = path
    for doc in codex_latest.values():
        doc.pop("_path")
    # Validate every document's response items before accumulating anything (#467).
    for doc in latest.values():
        path = doc.pop("_path")
        items = doc.get("selected_responses")
        if items is None:
            continue                    # the "lacks response identities" refusal below
        if not isinstance(items, list):
            raise ValueError(f"{path}: selected_responses is not a list ({type(items).__name__})")
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise ValueError(f"{path}: selected_responses[{index}] is not an object "
                                 f"({type(item).__name__})")
            problem = record_problem(item)
            if problem:
                raise ValueError(f"{path}: selected_responses[{index}] is {problem}")
            missing = [name for name in ("source", "line", "role") if name not in item]
            if missing:
                raise ValueError(f"{path}: selected_responses[{index}] lacks "
                                 f"{', '.join(missing)}")
    result = {"sessions": len(latest), "partial_sessions": 0,
              "rate_card": RATE_CARD_VERSION, "cumulative": True,
              "source_checkpoints": [],
              "parent_lower_usd": Decimal(0), "parent_upper_usd": Decimal(0),
              "children_lower_usd": Decimal(0), "children_upper_usd": Decimal(0),
              "parent_responses": 0, "children_responses": 0,
              "parent_priced_responses": 0, "children_priced_responses": 0,
              "unpriced_models": {},
              "tokens": {field: 0 for field in TOKEN_FIELDS}}
    global_rows = Responses()
    for (run_id, session_id), doc in sorted(latest.items()):
        result["partial_sessions"] += doc["status"] != "final"
        if "selected_responses" not in doc:
            raise ValueError("checkpoint lacks response identities; cannot deduplicate sessions")
        result["source_checkpoints"].append({
            "run_id": run_id, "session_id": session_id,
            "captured_at": doc["captured_at"], "status": doc["status"],
            "source_coverage": [{"bytes": source["bytes"], "sha256": source["sha256"]}
                                for source in doc.get("source_coverage", [])]})
        for item in doc["selected_responses"]:
            global_rows.add(item, item["source"], item["line"], item["role"])
    response_times = []
    undated = 0
    invalid_token_responses = 0
    for item in global_rows.rows():
        msg = item["record"]["message"]
        role = "children" if item["role"] == "child" else "parent"
        result[role + "_responses"] += 1
        try:
            at = datetime.fromisoformat(item["record"]["timestamp"].replace("Z", "+00:00"))
            if at.tzinfo is None:
                raise ValueError("response timestamp needs timezone")
            response_times.append(at.astimezone(timezone.utc))
        except (KeyError, TypeError, AttributeError, ValueError):
            undated += 1
        try:
            tokens = token_split(msg["usage"])
        except (KeyError, ValueError):
            invalid_token_responses += 1
        else:
            for field in TOKEN_FIELDS:
                result["tokens"][field] += tokens[field]
        try:
            priced = price_usage(msg["usage"], msg.get("model"))
        except ValueError:
            model = msg.get("model") or "unknown"
            result["unpriced_models"][model] = result["unpriced_models"].get(model, 0) + 1
            continue
        result[role + "_priced_responses"] += 1
        result[role + "_lower_usd"] += priced["lower_usd"]
        result[role + "_upper_usd"] += priced["upper_usd"]
    result["all_in_lower_usd"] = result["parent_lower_usd"] + result["children_lower_usd"]
    result["all_in_upper_usd"] = result["parent_upper_usd"] + result["children_upper_usd"]
    # Existing consumers read these as lower-bound values. Explicit upper fields
    # and coverage keep uncertain cache lifetimes and unpriced models visible.
    for role in ("parent", "children", "all_in"):
        result[role + "_usd"] = result[role + "_lower_usd"]
    result["all_in_responses"] = result["parent_responses"] + result["children_responses"]
    result["priced_responses"] = result["parent_priced_responses"] + result["children_priced_responses"]
    result["unpriced_responses"] = result["all_in_responses"] - result["priced_responses"]
    result["excluded_ambiguous_observations"] = global_rows.ambiguous_identities
    result["coverage_gap_observations"] = (result["unpriced_responses"] +
                                           result["excluded_ambiguous_observations"])
    result["bounds_cover_all_responses"] = result["coverage_gap_observations"] == 0
    result["pricing_complete"] = (result["bounds_cover_all_responses"] and
                                  result["all_in_lower_usd"] == result["all_in_upper_usd"] and
                                  result["partial_sessions"] == 0 and
                                  global_rows.conflicts == 0 and
                                  global_rows.without_terminal_metadata() == 0)
    result["valuation_scope"] = ("all selected responses" if result["bounds_cover_all_responses"]
                                 else "priced-response subtotal; unpriced or ambiguous observations excluded")
    result["tokens_cover_selected_responses"] = invalid_token_responses == 0
    result["selected_response_time_bounds"] = {
        "first": min(response_times).isoformat() if response_times else None,
        "last": max(response_times).isoformat() if response_times else None,
        "without_timestamp": undated}
    result["quality"] = {"cross_session_conflicts": global_rows.conflicts,
                         "cross_role_pairs": global_rows.cross_role_pairs,
                         "ambiguous_identities": global_rows.ambiguous_identities,
                         "selected_without_terminal_metadata": global_rows.without_terminal_metadata(),
                         "unidentified_records": global_rows.unidentified,
                         "invalid_token_responses": invalid_token_responses,
                         # Captured before #394 may have undercounted a split session (#397).
                         "checkpoints_without_session_project_dirs": sum(
                             "session_project_dirs" not in doc for doc in latest.values())}
    for field, name in (("speed", "speed_unknown_responses"),
                        ("inference_geo", "geography_unknown_responses"),
                        ("service_tier", "service_tier_unknown_responses")):
        result["quality"][name] = sum(
            not bool((item["record"].get("message") or {}).get("usage", {}).get(field)) or
            (field == "inference_geo" and
             (item["record"].get("message") or {}).get("usage", {}).get(field) == "not_available")
            for item in global_rows.rows())
    for key in (role + suffix for role in ("parent", "children", "all_in")
                for suffix in ("_lower_usd", "_upper_usd", "_usd")):
        result[key] = str(result[key])
    if codex_latest:
        result["codex_sessions_excluded_from_totals"] = len(codex_latest)
        result["codex_sessions"] = [
            {"run_id": run_id, "session_id": session_id, "captured_at": doc["captured_at"],
             "status": doc["status"], "cost_usd": None,
             "observed_cumulative_usage": doc.get("observed_cumulative_usage")}
            for (run_id, session_id), doc in sorted(codex_latest.items())]
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--session", help="full session ID or exact main transcript path")
    ap.add_argument("--run-id", help="stable run ID; defaults to full session ID")
    ap.add_argument("--capture-at", help="UTC ISO timestamp; defaults to now")
    ap.add_argument("--status", choices=("partial", "final"), default="partial")
    ap.add_argument("--out-dir", type=Path, help="write one immutable JSON checkpoint")
    ap.add_argument("--aggregate-dir", type=Path, help="sum latest checkpoint per run/session")
    args = ap.parse_args()
    try:
        if args.aggregate_dir:
            print(json.dumps(latest_totals(args.aggregate_dir), indent=2))
            return 0
        path, host = resolve_session(args.session)
        at = args.capture_at or datetime.now(timezone.utc).isoformat()
        instant = datetime.fromisoformat(at.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            raise ValueError("capture timestamp needs a timezone")
        at = instant.astimezone(timezone.utc).isoformat()
        if host == "codex":
            doc, main_dir = capture_codex(path, args.run_id, at, args.status), None
        else:
            doc, main_dir = capture_session(path, args.run_id or path.stem, at, args.status)
        if doc.get("quality", {}).get("split_project_dirs"):
            # stderr only: stdout is the JSON, or the written path.
            print(f"WARNING: subagent transcripts for {doc['session_id']} found in "
                  f"{doc['quality']['split_project_dirs']} project dirs — the harness most likely "
                  f"recycled this session's worktree mid-run; every dir's subagent transcripts "
                  f"are counted (skill-templates#377):", file=sys.stderr)
            for d in doc["session_project_dirs"]:
                print(f"  {d}" + ("  (main transcript)" if d == main_dir else ""), file=sys.stderr)
        encoded = json.dumps(doc, indent=2) + "\n"
        if args.out_dir:
            args.out_dir.mkdir(parents=True, exist_ok=True)
            stamp = instant.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            dest = args.out_dir / (doc["session_id"] + "-" + stamp + ".json") if doc.get("host") == "codex" \
                else args.out_dir / (path.stem + "-" + stamp + ".json")
            with dest.open("x") as fh:
                fh.write(encoded)
            print(dest)
        else:
            print(encoded, end="")
        return 0
    except (OSError, ValueError, KeyError) as exc:
        print("REFUSE: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
