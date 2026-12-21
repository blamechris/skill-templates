#!/usr/bin/env python3
"""Plan and (explicitly) apply git-worktree cleanup on top of worktree-audit.py.

# Canonical copy (skill-templates). Bootstrap: cp assets/scripts/worktree-cleanup.py ~/.claude/scripts/
# Needs its sibling worktree-audit.py installed in the same directory.

Usage:
  worktree-cleanup.py plan  [--root DIR]... [--repo PATH]... [--stale-days N]
                            [--audit-json FILE] [--out PLAN.json] [--json]
  worktree-cleanup.py apply --plan PLAN.json --path WT [--path WT]...
                            [--archive-dir DIR] [--vault-dir DIR] [--push]
                            [--max-archive-mb N] --yes

`plan` is READ-ONLY (it runs worktree-audit.py, which only reads) and is the default
mode. It turns each audit record into one action:

  REMOVE      audit class A: clean, HEAD already in base / a live remote branch / a merged PR.
  ARCHIVE     audit class B: unmerged commits, tracked edits, untracked or ignored
              non-rebuildable files. Preserved first, removed only if preservation verifies.
  PRUNE-REF   directory already gone, git still lists it (metadata-only `git worktree prune`).
  KEEP        audit KEEP (in use, liveness unknown, open PR, named in a seed, fresh, ...).
  REVIEW      needs a human: a large ignored set, leftovers with no .git, unreadable facts.

Tags annotate rows: merged, stale, duplicate (several worktrees of one repo at the same
HEAD), orphan (stranded .git file / missing repo). Orphans, leftovers and unreadable
entries are NEVER acted on by `apply`.

`apply` mutates, and only for the worktrees named with `--path` (there is no "all"), only
with `--yes`, and only after re-auditing that repo fresh. Per path it refuses unless the
fresh audit still says REMOVE/ARCHIVE and liveness is KNOWN-idle (no process has its cwd
there; an unknown answer refuses). For ARCHIVE it writes, outside any worktree, a git
bundle of unpreserved commits, a binary patch of tracked edits and a tarball of untracked
+ ignored non-rebuildable files (size-capped), verifies each, optionally pushes the branch
(`--push`, plain non-force push of the branch to origin), writes ONE short vault note, and
only then runs `git worktree remove`. `--force` is used solely when the untracked set
re-listed at that moment equals the set just archived. Branches are never deleted; the
archive never leaves this machine unless `--push` is given.

Exit: 0 ok, 1 an apply step was refused or failed (what was done is printed), 2 usage or
the audit could not be read. Python 3 stdlib only.
"""
import argparse
import datetime
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tarfile

sys.dont_write_bytecode = True  # importing the sibling audit must not leave __pycache__ beside it
HERE = os.path.dirname(os.path.abspath(__file__))
SAFE_PATH = os.environ.get("PATH", "") + os.pathsep + "/usr/sbin" + os.pathsep + "/usr/bin"
LARGE_IGNORED = 500  # ignored non-rebuildable files above this -> REVIEW (e.g. a Unity Library/)


def load_audit():
    p = os.path.join(HERE, "worktree-audit.py")
    if not os.path.isfile(p):
        sys.exit("worktree-cleanup: worktree-audit.py not found beside this script (%s)" % HERE)
    spec = importlib.util.spec_from_file_location("worktree_audit", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m, p


def run_audit(script, args):
    env = dict(os.environ, PATH=SAFE_PATH)  # lsof lives in /usr/sbin; without it liveness is unknown
    p = subprocess.run([sys.executable, "-I", script, "--json", "--sizes"] + args, capture_output=True,
                       text=True, env=env, stdin=subprocess.DEVNULL)
    try:
        return json.loads(p.stdout), p.stderr
    except ValueError:
        sys.exit("worktree-cleanup: audit produced no JSON (exit %d): %s" % (p.returncode, p.stderr[:300]))


def tilde(path):
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def human_kb(kb):
    if kb is None:
        return "?"
    for unit, div in (("GiB", 1 << 20), ("MiB", 1 << 10)):
        if kb >= div:
            return "%.1f %s" % (kb / div, unit)
    return "%d KiB" % kb


# ----------------------------------------------------------------------- plan

def build_plan(rep):
    rows = []
    for repo in rep["repos"]:
        heads = {}
        for w in repo["worktrees"]:
            if w.get("head") and not w.get("missing"):
                heads.setdefault(w["head"], []).append(w["path"])
        for w in repo["worktrees"]:
            v = w["verdict"]
            tags = []
            if w.get("in_base") or w.get("merged_pr_head"):
                tags.append("merged")
            if w.get("stale"):
                tags.append("stale")
            if len(heads.get(w.get("head"), [])) > 1:
                tags.append("duplicate")
            if v == "KEEP":
                action = "KEEP"
            elif v == "PRUNABLE-REF":
                action = "PRUNE-REF"
            elif v == "A":
                action = "REMOVE"
            elif v == "B":
                action = "REVIEW" if w.get("ignored_nonrebuildable", 0) > LARGE_IGNORED else "ARCHIVE"
            else:
                action = "REVIEW"
            reason = "; ".join(w.get("reasons") or [])
            if action == "REVIEW" and v == "B":
                reason = "%d ignored non-rebuildable files (too many to archive): %s" % (
                    w["ignored_nonrebuildable"], "; ".join(w.get("needs") or []))
            elif action == "ARCHIVE":
                reason = "; ".join(w.get("needs") or [])
            rows.append({"repo": repo["path"], "path": w["path"], "branch": w.get("branch"), "head": w.get("head"),
                         "action": action, "tags": tags, "size_kb": w.get("du_kb"), "reason": reason})
    for lo in rep.get("leftovers", []):
        rows.append({"repo": None, "path": lo["path"], "branch": None, "head": None, "action": "REVIEW",
                     "tags": ["orphan"], "size_kb": None,
                     "reason": lo.get("note") or "dated directory with no .git (age %.0f days)" % lo["age_days"]})
    for u in rep.get("unverified", []):
        rows.append({"repo": None, "path": u["path"], "branch": None, "head": None, "action": "REVIEW",
                     "tags": ["unreadable"], "size_kb": None, "reason": u["reason"][:160]})
    return {"generated_at": rep["generated_at"], "rows": rows, "notes": rep.get("notes", []),
            "audit_unverified": len(rep.get("unverified", []))}


def render_plan(plan):
    out = []
    order = ["REMOVE", "ARCHIVE", "PRUNE-REF", "REVIEW", "KEEP"]
    tot = {}
    for a in order:
        sel = [r for r in plan["rows"] if r["action"] == a]
        tot[a] = (len(sel), sum(r["size_kb"] or 0 for r in sel))
    out.append("DRY RUN - nothing was changed.")
    for a in order:
        n, kb = tot[a]
        out.append("  %-9s %4d worktrees  %s" % (a, n, human_kb(kb)))
    for a in order[:-1]:  # KEEP is summarised, not listed (it is the long tail)
        for r in plan["rows"]:
            if r["action"] == a:
                out.append("%-9s %9s  %s [%s] %s%s" % (a, human_kb(r["size_kb"]), tilde(r["path"]),
                           r["branch"] or "-", ("{%s} " % ",".join(r["tags"])) if r["tags"] else "", r["reason"][:110]))
    reasons = {}
    for r in plan["rows"]:
        if r["action"] == "KEEP":
            first = (r["reason"].split(";")[0] or "unspecified").strip()
            first = re.sub(r"NEXT-\S+", "NEXT-*", first)
            reasons[first] = reasons.get(first, 0) + 1
    if reasons:
        out.append("KEEP by first reason: " + ", ".join("%s x%d" % kv for kv in sorted(reasons.items(), key=lambda kv: -kv[1])))
    for n in plan["notes"]:
        out.append("note: " + n)
    return "\n".join(out)


def cmd_plan(a):
    audit, script = load_audit()
    if a.audit_json:
        with open(a.audit_json) as fh:
            rep, err = json.load(fh), ""
    else:
        args = []
        for r in (a.root or ["~/Projects", "~/StudioProjects", "~/VSCodeProjects", "/private/tmp"]):
            args += ["--root", os.path.expanduser(r)]
        for r in a.repo:
            args += ["--repo", os.path.expanduser(r)]
        args += ["--stale-days", str(a.stale_days)] + a.audit_arg
        rep, err = run_audit(script, args)
    plan = build_plan(rep)
    if a.out:
        write_private(a.out, json.dumps(plan, indent=1))
    print(json.dumps(plan, indent=1) if a.json else render_plan(plan))
    return 0


def write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)


# ---------------------------------------------------------------------- apply

GIT = ["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false"]


def git(args, cwd, ok=(0,)):
    p = subprocess.run(GIT + args, cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL,
                       env=dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C"))
    if p.returncode not in ok:
        raise RuntimeError("git %s: %s" % (" ".join(args[:2]), p.stderr.decode("utf-8", "replace").strip()[:200]))
    return p.stdout


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def slugify(path):
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.basename(path.rstrip("/"))).strip("-")
    return s or "worktree"


def untracked_set(audit, wt):
    raw = git(["ls-files", "-z", "--others", "--exclude-standard"], wt)
    untracked = audit.nul_list(raw)
    return sorted(set(untracked) | set(audit.ignored_nonrebuildable(wt)))


def archive_worktree(audit, f, repo, dest, cap_bytes):
    """Write bundle/patch/tarball for one worktree, verify, return (manifest, file_list)."""
    wt, head = f["path"], f["head"]
    os.makedirs(dest, mode=0o700, exist_ok=True)
    man = {"path": wt, "branch": f.get("branch"), "head": head, "files": {}}
    if f["needs"] and any(n.startswith("commits") for n in f["needs"]):
        bundle = os.path.join(dest, "head.bundle")
        base = f.get("_base")
        # A bundle needs a ref name, and a local ref keeps the commits reachable even if the
        # branch is later deleted or the worktree was on a detached HEAD.
        ref = "refs/archive/worktree/%s" % slugify(wt)
        git(["update-ref", ref, head], repo)
        git(["bundle", "create", bundle, ref] + (["--not", base] if base else []), wt)
        git(["bundle", "verify", bundle], wt)
        man["files"]["head.bundle"] = sha256(bundle)
        man["ref"] = ref
    if f["tracked_dirty"]:
        patch = os.path.join(dest, "tracked.patch")
        with open(patch, "wb") as fh:
            fh.write(git(["diff", "HEAD", "--binary"], wt))
        if os.path.getsize(patch) == 0:
            raise RuntimeError("tracked edits reported but patch is empty")
        man["files"]["tracked.patch"] = sha256(patch)
    files = untracked_set(audit, wt)
    if files:
        total = 0
        for rel in files:
            try:
                total += os.lstat(os.path.join(wt, rel)).st_size
            except OSError:
                raise RuntimeError("cannot stat %s; refusing to archive" % rel)
        if total > cap_bytes:
            raise RuntimeError("untracked+ignored files total %d MiB > cap %d MiB" % (total >> 20, cap_bytes >> 20))
        tgz = os.path.join(dest, "files.tgz")
        with tarfile.open(tgz, "w:gz") as tf:
            for rel in files:
                tf.add(os.path.join(wt, rel), arcname=rel, recursive=False)  # symlinks stored, not followed
        with tarfile.open(tgz, "r:gz") as tf:
            if sorted(m.name for m in tf.getmembers()) != sorted(files):
                raise RuntimeError("tarball member list does not match the file set")
        man["files"]["files.tgz"] = sha256(tgz)
        man["file_count"] = len(files)
    write_private(os.path.join(dest, "manifest.json"), json.dumps(man, indent=1))
    return man, files


def vault_note(vault_dir, f, repo, man, dest, pushed, today):
    os.makedirs(vault_dir, exist_ok=True)
    name = "%s-%s-%s.md" % (today, os.path.basename(repo), slugify(f["path"]))
    p = os.path.join(vault_dir, name)
    lines = ["---", "type: worktree-archive", "date: %s" % today, 'scope: "%s"' % os.path.basename(repo),
             "---", "# Archived worktree: %s" % os.path.basename(repo), "",
             "- Worktree: `%s` (branch `%s`, head `%s`)" % (tilde(f["path"]), f.get("branch") or "detached", f["head"][:10]),
             "- Why archived: %s" % ("; ".join(f.get("needs") or []) or "n/a"),
             "- Preserved: %s" % (", ".join(sorted(man["files"])) or "nothing needed (reachable elsewhere)"),
             "- Branch pushed to origin: %s" % ("yes" if pushed else "no (kept as a local ref)"),
             "- Archive: `%s` (local only, not in the vault)" % tilde(dest),
             "- Restore: `git bundle unbundle` / `git apply tracked.patch` / `tar xzf files.tgz`, then re-create the worktree.", ""]
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines))
    return p


def prune_only_selected(repo, selected):
    raw = git(["worktree", "list", "--porcelain"], repo).decode("utf-8", "replace")
    prunable = []
    cur = None
    for line in raw.splitlines():
        if line.startswith("worktree "):
            cur = line[9:]
        elif line.startswith("prunable") and cur:
            prunable.append(os.path.realpath(cur))
    extra = [p for p in prunable if p not in selected]
    if extra:
        raise RuntimeError("git worktree prune would also drop unselected entries: %s" % ", ".join(extra))
    git(["worktree", "prune"], repo)


def cmd_apply(a):
    if not a.yes:
        print("worktree-cleanup: apply needs --yes (this is a dry run: nothing changed)", file=sys.stderr)
        return 2
    audit, script = load_audit()
    with open(a.plan) as fh:
        plan = json.load(fh)
    by_path = {os.path.realpath(r["path"]): r for r in plan["rows"] if r["path"]}
    archive_root = os.path.expanduser(a.archive_dir)
    vault_dir = os.path.expanduser(a.vault_dir)
    cap = a.max_archive_mb << 20
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    status = 0
    for raw_path in a.path:
        key = os.path.realpath(os.path.expanduser(raw_path))
        row = by_path.get(key)
        try:
            if row is None or row["action"] not in ("REMOVE", "ARCHIVE", "PRUNE-REF") or not row["repo"]:
                raise RuntimeError("not an actionable row in the plan (only REMOVE/ARCHIVE/PRUNE-REF with a repo)")
            repo = row["repo"]
            rep, _ = run_audit(script, ["--repo", repo, "--stale-days", "14"] + a.audit_arg)
            fresh = next((w for r in rep["repos"] if os.path.realpath(r["path"]) == os.path.realpath(repo)
                          for w in r["worktrees"] if os.path.realpath(w["path"]) == key), None)
            if fresh is None:
                raise RuntimeError("worktree no longer listed by the fresh audit")
            expect = {"REMOVE": "A", "ARCHIVE": "B", "PRUNE-REF": "PRUNABLE-REF"}[row["action"]]
            if fresh["verdict"] != expect:
                raise RuntimeError("fresh audit verdict is %s (%s), plan said %s; re-plan" % (
                    fresh["verdict"], "; ".join(fresh.get("reasons") or []), expect))
            if row["action"] == "PRUNE-REF":
                prune_only_selected(repo, {os.path.realpath(p) for p in a.path})
                print("PRUNED   %s (metadata only)" % tilde(key))
                continue
            if fresh.get("in_use") is not False:
                raise RuntimeError("no known-idle liveness (in_use=%r); a process may be using it" % fresh.get("in_use"))
            if fresh.get("locked") or fresh.get("head") != row["head"]:
                raise RuntimeError("locked or HEAD moved since the plan; re-plan")
            fresh["_base"] = rep["repos"][0].get("default_base")
            dest = os.path.join(archive_root, os.path.basename(repo), "%s-%s" % (today, slugify(key)))
            force, pushed, note = False, False, None
            if row["action"] == "ARCHIVE":
                if os.path.exists(dest):
                    raise RuntimeError("archive dir already exists: %s" % dest)
                man, files = archive_worktree(audit, fresh, repo, dest, cap)
                if a.push and fresh.get("branch") and any(n.startswith("commits") for n in fresh["needs"]):
                    git(["push", "origin", "refs/heads/%s:refs/heads/%s" % (fresh["branch"], fresh["branch"])], repo)
                    pushed = True
                note = vault_note(vault_dir, fresh, repo, man, dest, pushed, today)
                # Re-list right before removal: any drift means something new would be lost.
                if untracked_set(audit, key) != sorted(files):
                    raise RuntimeError("untracked set changed after archiving; nothing removed, archive kept at %s" % dest)
                force = bool(files)
            cmd = ["worktree", "remove"] + (["--force"] if force else []) + [key]
            git(cmd, repo)
            print("%-8s %s%s%s" % ("ARCHIVED" if note else "REMOVED", tilde(key),
                                   (" -> %s" % tilde(dest)) if note else "", ("\n         note: %s" % note) if note else ""))
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            print("REFUSED  %s: %s" % (tilde(key), e), file=sys.stderr)
            status = 1
    return status


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--root", action="append", default=[])
    p.add_argument("--repo", action="append", default=[])
    p.add_argument("--stale-days", type=float, default=14)
    p.add_argument("--audit-json")
    p.add_argument("--audit-arg", action="append", default=[], help="extra worktree-audit.py flag (repeatable), e.g. --audit-arg=--offline")
    p.add_argument("--out")
    p.add_argument("--json", action="store_true")
    q = sub.add_parser("apply")
    q.add_argument("--plan", required=True)
    q.add_argument("--path", action="append", required=True)
    q.add_argument("--archive-dir", default="~/.claude/worktree-archive")
    q.add_argument("--vault-dir", default="~/Obsidian/no-it-all/records/worktree-archive")
    q.add_argument("--push", action="store_true")
    q.add_argument("--audit-arg", action="append", default=[])
    q.add_argument("--max-archive-mb", type=int, default=500)
    q.add_argument("--yes", action="store_true")
    a = ap.parse_args(argv)
    return cmd_plan(a) if a.cmd == "plan" else cmd_apply(a)


if __name__ == "__main__":
    sys.exit(main())
