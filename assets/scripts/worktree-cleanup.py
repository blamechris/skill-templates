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
re-listed at that moment equals the set just archived. The archive never leaves this
machine unless `--push` is given.

BRANCHES (standard behaviour, `--keep-branches` turns it off): after a worktree is removed,
its LOCAL branch is deleted only when merged is PROVEN: the branch tip equals the removed
worktree's HEAD and is an ancestor of the default branch's tracking ref, OR the audit found a
merged PR whose head equals the tip (squash merges look unmerged to git). Never deleted: the
default branch, a name like main/master/develop/trunk/release*/hotfix*, a branch GitHub reports
as protected (an unanswered check counts as protected), an unmerged branch, a branch whose tip
moved. Remote branches are never touched. Every branch name and tip SHA goes into ONE vault
note (written, O_EXCL, before the first deletion) with a restore command; if the note cannot
be written nothing is deleted.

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
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import urllib.parse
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
        raise RuntimeError("audit produced no JSON (exit %d): %s" % (p.returncode, p.stderr[:300]))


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
    cap = a.max_archive_mb << 20
    for r in plan["rows"]:
        if r["action"] in ("REMOVE", "ARCHIVE") and r["repo"] and os.path.isdir(r["path"]):
            why = plan_review_reason(audit, r, cap)
            if why:
                r["action"], r["reason"] = "REVIEW", why
    if a.out:
        write_private(a.out, json.dumps(plan, indent=1))
    print(json.dumps(plan, indent=1) if a.json else render_plan(plan))
    return 0


def write_private(path, text):
    """Create `path` fresh with mode 0600. An existing file (or symlink) is replaced, never
    written through, so a pre-planted file cannot keep a looser mode or redirect the write."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    if os.path.lexists(path):
        os.unlink(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)


# ---------------------------------------------------------------------- apply

GIT = ["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false"]


def git(args, cwd, ok=(0,)):
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")}
    env.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    p = subprocess.run(GIT + args, cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL, env=env, timeout=900)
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
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.basename(path.rstrip("/")))
    s = re.sub(r"\.{2,}", ".", s).strip("-.")  # valid inside a ref name: no leading dot, no ".."
    s = re.sub(r"\.lock$", "-lock", s)
    return s or "worktree"


def safe_text(s):
    """Neutralise anything that could break YAML frontmatter or a markdown code span."""
    return re.sub(r"[^A-Za-z0-9._/@+-]", "?", s or "")


def inside(path, root):
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root + os.sep)


def untracked_set(audit, wt):
    raw = git(["ls-files", "-z", "--others", "--exclude-standard"], wt)
    untracked = audit.nul_list(raw)
    return sorted(set(untracked) | set(audit.ignored_nonrebuildable(wt)))


def file_digest(path):
    """sha256 of a regular file, or 'L:<target>' for a symlink. Anything else is not archivable."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        return "L:" + os.readlink(path)
    if stat.S_ISREG(st.st_mode):
        if st.st_nlink > 1:
            raise RuntimeError("%s is hardlinked (%d links); archive it by hand" % (path, st.st_nlink))
        return sha256(path)
    raise RuntimeError("%s is not a regular file or symlink (nested repo, fifo, socket?); archive it by hand" % path)


def unsafe_reason(audit, wt):
    """Facts the audit and `git diff` cannot see. A non-None answer means: do not auto-clean."""
    for line in git(["ls-files", "-s", "-z"], wt).split(b"\0"):
        if line.startswith(b"160000 "):
            return "contains a submodule (its own commits and edits live in the worktree's admin dir)"
    for line in git(["ls-files", "-v", "-z"], wt).split(b"\0"):
        if line[:2] in (b"h ", b"S ", b"s "):
            return "has assume-unchanged/skip-worktree files that git status and diff cannot see"
    return None


def check_cap(audit, wt, cap_bytes):
    """Reasons an untracked+ignored set cannot be archived, found with lstat only (no hashing)."""
    total = 0
    for rel in untracked_set(audit, wt):
        if rel.endswith("/"):
            return "contains a nested repository or directory entry (%s); archive by hand" % rel
        st = os.lstat(os.path.join(wt, rel))
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
            return "contains a special file (%s); archive by hand" % rel
        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
            return "contains a hardlinked file (%s); archive by hand" % rel
        total += st.st_size
    if total > cap_bytes:
        return "untracked+ignored files total %d MiB, over the %d MiB archive cap" % (total >> 20, cap_bytes >> 20)
    return None


def snapshot(audit, wt):
    """Everything that would be destroyed by `git worktree remove --force`, as comparable digests."""
    files = untracked_set(audit, wt)
    patch = git(["diff", "HEAD", "--binary", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/"], wt)
    return {"head": git(["rev-parse", "HEAD"], wt).decode().strip(),
            "patch": hashlib.sha256(patch).hexdigest(), "patch_bytes": patch,
            "files": {rel: file_digest(os.path.join(wt, rel)) for rel in files}}


def same_snapshot(x, y):
    return x["head"] == y["head"] and x["patch"] == y["patch"] and x["files"] == y["files"]


def plan_review_reason(audit, row, cap_bytes):
    """Extra plan-time checks for rows that look removable. Returns a REVIEW reason or None."""
    wt = row["path"]
    try:
        reason = unsafe_reason(audit, wt)
        if reason:
            return reason
        if row["action"] == "ARCHIVE":
            return check_cap(audit, wt, cap_bytes)
    except (RuntimeError, OSError) as e:
        return "could not inspect: %s" % e
    return None


def archive_worktree(audit, f, repo, dest, cap_bytes, snap, ref):
    """Write bundle/patch/tarball for one worktree and verify them against `snap`."""
    wt, head = f["path"], snap["head"]
    os.makedirs(dest, mode=0o700, exist_ok=False)
    man = {"path": wt, "branch": f.get("branch"), "head": head, "files": {}}
    if f["needs"] and any(n.startswith("commits") for n in f["needs"]):
        bundle = os.path.join(dest, "head.bundle")
        base = f.get("_base")
        # A bundle needs a ref name, and a local ref keeps the commits reachable even if the
        # branch is later deleted or the worktree was on a detached HEAD. "" = must not exist yet.
        git(["update-ref", ref, head, ""], repo)
        git(["bundle", "create", bundle, ref] + (["--not", base] if base else []), wt)
        git(["bundle", "verify", bundle], wt)
        man["files"]["head.bundle"] = sha256(bundle)
        man["ref"] = ref
    if snap["patch_bytes"]:  # keyed on what the snapshot saw, not on the (older) audit's counts
        patch = os.path.join(dest, "tracked.patch")
        with open(patch, "wb") as fh:
            fh.write(snap["patch_bytes"])
        man["files"]["tracked.patch"] = sha256(patch)
    files = sorted(snap["files"])
    if files:
        total = sum(os.lstat(os.path.join(wt, rel)).st_size for rel in files)
        if total > cap_bytes:
            raise RuntimeError("untracked+ignored files total %d MiB > cap %d MiB" % (total >> 20, cap_bytes >> 20))
        tgz = os.path.join(dest, "files.tgz")
        with tarfile.open(tgz, "w:gz") as tf:
            for rel in files:
                tf.add(os.path.join(wt, rel), arcname=rel, recursive=False)  # symlinks stored, not followed
        # Verify what is IN the tarball against the pre-archive snapshot, member by member:
        # catches a file that grew or changed while it was being read.
        with tarfile.open(tgz, "r:gz") as tf:
            got = {}
            for m in tf.getmembers():
                if m.issym():
                    got[m.name] = "L:" + m.linkname
                elif m.isreg():
                    h, src = hashlib.sha256(), tf.extractfile(m)
                    for chunk in iter(lambda: src.read(1 << 20), b""):
                        h.update(chunk)
                    got[m.name] = h.hexdigest()
                else:
                    raise RuntimeError("tarball member %s is not a file or symlink" % m.name)
        if got != snap["files"]:
            raise RuntimeError("tarball contents differ from the files on disk (changed while archiving?)")
        man["files"]["files.tgz"] = sha256(tgz)
        man["file_count"] = len(files)
    write_private(os.path.join(dest, "manifest.json"), json.dumps(man, indent=1))
    return man, files


def vault_note(vault_dir, f, repo, man, dest, pushed, today, tag):
    os.makedirs(vault_dir, exist_ok=True)
    name = "%s-%s-%s-%s.md" % (today, slugify(repo), slugify(f["path"]), tag)
    p = os.path.join(vault_dir, name)
    lines = ["---", "type: worktree-archive", "date: %s" % today, 'scope: "%s"' % safe_text(os.path.basename(repo)),
             "---", "# Archived worktree: %s" % safe_text(os.path.basename(repo)), "",
             "- Worktree: `%s` (branch `%s`, head `%s`)" % (safe_text(tilde(f["path"])), safe_text(f.get("branch")) or "detached", f["head"][:10]),
             "- Why archived: %s" % (safe_text("; ".join(f.get("needs") or [])) or "n/a"),
             "- Preserved: %s" % (", ".join(sorted(man["files"])) or "nothing needed (reachable elsewhere)"),
             "- Branch pushed to origin: %s" % ("yes" if pushed else "no (kept as a local ref)"),
             "- Archive: `%s` (local only, not in the vault)" % safe_text(tilde(dest)),
             "- Restore: `git bundle unbundle` / `git apply tracked.patch` / `tar xzf files.tgz`, then re-create the worktree.", ""]
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines))
    return p


def prune_exact(audit, repo, validated, today):
    """`git worktree prune` drops EVERY entry git calls prunable (directory gone, or its .git file
    missing/pointing elsewhere), not only the ones this run looked at. Run it only when that set
    equals the set validated as PRUNE-REF in this run. A detached HEAD that no ref reaches is
    pinned under refs/archive/prune/ first, because pruning deletes the admin dir holding it."""
    ver = re.search(r"(\d+)\.(\d+)", git(["--version"], repo).decode())
    if not ver or (int(ver.group(1)), int(ver.group(2))) < (2, 31):
        raise RuntimeError("git older than 2.31 cannot list prunable entries; prune by hand")
    ents = audit.parse_porcelain(git(["worktree", "list", "--porcelain", "-z"], repo))[1:]
    prunable = [e for e in ents if e["prunable"] and not e["locked"]]
    got = {os.path.realpath(e["path"]) for e in prunable}
    if got != validated:
        raise RuntimeError("git worktree prune would drop %s; it must match exactly the validated set, so nothing was pruned"
                           % (", ".join(sorted(got ^ validated)) or "a different set"))
    for e in prunable:
        if e["head"] and (e["detached"] or not e["branch"]):
            git(["update-ref", "refs/archive/prune/%s-%s" % (slugify(e["path"]), e["head"][:10]), e["head"]], repo)
    git(["worktree", "prune"], repo)


def idle(audit, wt):
    cw = audit.lsof_cwds("auto")
    return cw is not None and not any(inside(c, wt) for c in cw)


PROTECTED_NAME = re.compile(r"^(main|master|develop|development|trunk|stable|production|release([/-].*)?|hotfix([/-].*)?)$")


def gh_api(args):
    return subprocess.run(["gh", "api"] + args, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          timeout=int(os.environ.get("WORKTREE_CLEANUP_GH_TIMEOUT", "60")),
                          env=dict(os.environ, GH_PROMPT_DISABLED="1"))


def gh_protected(audit, repo, branch):
    """True/False when GitHub answers, None when it cannot (treated as protected)."""
    slug = audit.gh_slug(repo)
    if not slug:
        return False  # not a GitHub remote: only the name rules apply
    if not shutil.which("gh"):
        return None
    p = gh_api(["repos/%s/branches/%s" % (slug, urllib.parse.quote(branch, safe="")), "--jq", ".protected"])
    if p.returncode == 0:
        return p.stdout.strip() == "true"
    if "404" in p.stderr or "Not Found" in p.stderr:
        # 404 also means "repo not visible to this token". Only believe "no such branch" if the repo itself is visible.
        return False if gh_api(["repos/%s" % slug, "--jq", ".id"]).returncode == 0 else None
    return None


def merged_proof(audit, repo, fresh, base):
    """-> (reason, tip) when the local branch of a removed worktree is provably merged, else (None, why)."""
    b = fresh.get("branch")
    if not b or fresh.get("detached"):
        return None, "no branch"
    tip = git(["rev-parse", "--verify", "-q", "refs/heads/%s" % b], repo, ok=(0, 1)).decode().strip()
    if not tip:
        return None, "branch ref is gone"
    if tip != fresh["head"]:
        return None, "branch tip differs from the removed worktree's HEAD"
    pref = "refs/remotes/origin/"
    default = (base or "")[len(pref):] if (base or "").startswith(pref) else (base or "").rsplit("/", 1)[-1]
    if b == default or PROTECTED_NAME.match(b):
        return None, "default or protected name"
    cur = git(["symbolic-ref", "-q", "--short", "HEAD"], repo, ok=(0, 1)).decode().strip()
    if b == cur:
        return None, "checked out in the main checkout"
    reason = None
    if base:
        rc = subprocess.run(GIT + ["merge-base", "--is-ancestor", tip, base], cwd=repo, capture_output=True,
                            stdin=subprocess.DEVNULL).returncode
        if rc == 0:
            reason = "ancestor of %s" % base
    if reason is None and fresh.get("merged_pr_head"):
        reason = "merged PR whose head equals the tip"
    if reason is None:
        return None, "not proven merged"
    prot = gh_protected(audit, repo, b)  # one network call, only for branches already proven merged
    if prot is None or prot:
        return None, "protected (or protection could not be checked)"
    return reason, tip


def safe_proof(audit, repo, fresh, base):
    """merged_proof must never turn a finished removal into a REFUSED line, or lose its notes."""
    try:
        return merged_proof(audit, repo, fresh, base)
    except Exception as e:
        return None, "proof error: %s: %s" % (type(e).__name__, e)


def delete_branches(audit, vault_dir, candidates, today, stamp):
    """Record every (branch, tip) in one vault note FIRST, then delete each ref only if its tip
    is still the recorded one (update-ref with an old value is atomic). The note stores each
    name losslessly as a ready-to-run, shell-quoted restore command."""
    os.makedirs(vault_dir, exist_ok=True)
    p = os.path.join(vault_dir, "%s-%s-%s-branches-deleted.md" % (today, stamp, secrets.token_hex(3)))  # unique: two runs in one second must not collide
    lines = ["---", "type: worktree-branches-deleted", "date: %s" % today, 'scope: "fleet"', "---",
             "# Local branches deleted with their merged worktrees", "",
             "Each line restores one branch (objects stay until git gc; a merged PR's head is also kept by GitHub as `refs/pull/<n>/head`).",
             "", "```sh"]
    for c in candidates:
        lines.append("git -C %s branch -- %s %s   # %s" % (shlex.quote(c["repo"]), shlex.quote(c["branch"]), c["tip"], c["proof"]))
    lines.append("```")
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)  # failure here: nothing is deleted
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    deleted, refused = [], []
    for c in candidates:
        try:
            ents = audit.parse_porcelain(git(["worktree", "list", "--porcelain", "-z"], c["repo"]))
            if any(e["branch"] == c["branch"] for e in ents):
                raise RuntimeError("still checked out in a worktree; kept")
            git(["update-ref", "-d", "refs/heads/%s" % c["branch"], c["tip"]], c["repo"])
            git(["config", "--remove-section", "branch.%s" % c["branch"]], c["repo"], ok=(0, 1, 128))
            deleted.append(c)
        except RuntimeError as e:
            refused.append((c, str(e)))
    return p, deleted, refused


def cmd_apply(a):
    if not a.yes:
        print("worktree-cleanup: apply needs --yes (this is a dry run: nothing changed)", file=sys.stderr)
        return 2
    os.environ["PATH"] = SAFE_PATH  # lsof lives in /usr/sbin
    audit, script = load_audit()
    with open(a.plan) as fh:
        plan = json.load(fh)
    by_path = {os.path.realpath(r["path"]): r for r in plan["rows"] if r["path"]}
    archive_root = os.path.realpath(os.path.expanduser(a.archive_dir))
    vault_dir = os.path.realpath(os.path.expanduser(a.vault_dir))
    # Output dirs must be outside every worktree and repo the plan knows: a relative or
    # nested path would otherwise be destroyed with the worktree it was meant to protect.
    for r in plan["rows"]:
        for p in (r["path"], r["repo"]):
            if p and (inside(archive_root, p) or inside(vault_dir, p)):
                print("worktree-cleanup: --archive-dir/--vault-dir may not be inside %s" % p, file=sys.stderr)
                return 2
    cap = a.max_archive_mb << 20
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    status = 0
    to_prune = {}  # repo -> set of validated missing paths
    branch_candidates = []  # branches of worktrees removed in this run whose merge is proven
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
                to_prune.setdefault(repo, set()).add(key)  # pruned below, once per repo, only if exact
                continue
            if fresh.get("in_use") is not False or not idle(audit, key):
                raise RuntimeError("no known-idle liveness (a process may be using it, or lsof is unavailable)")
            if fresh.get("locked") or fresh.get("head") != row["head"]:
                raise RuntimeError("locked or HEAD moved since the plan; re-plan")
            reason = unsafe_reason(audit, key)
            if reason:
                raise RuntimeError(reason)
            fresh["_base"] = next(r for r in rep["repos"] if os.path.realpath(r["path"]) == os.path.realpath(repo)).get("default_base")
            force, pushed, note, dest, man = False, False, None, None, None
            # The audit is seconds old by now. Everything below keys on a snapshot taken AFTER it, and
            # HEAD must still be the audited commit, so a change made in the meantime is archived or refused.
            if row["action"] == "ARCHIVE":
                why = check_cap(audit, key, cap)
                if why:
                    raise RuntimeError(why)
            before = snapshot(audit, key)
            if before["head"] != fresh["head"]:
                raise RuntimeError("HEAD moved after the audit; re-plan")
            if row["action"] == "REMOVE" and (before["patch_bytes"] or before["files"]):
                raise RuntimeError("no longer clean (tracked or untracked/ignored files appeared); re-plan")
            if row["action"] == "ARCHIVE":
                tag = hashlib.sha1(key.encode("utf-8", "surrogateescape")).hexdigest()[:8]
                stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%H%M%S")
                dest = os.path.join(archive_root, slugify(repo), "%s-%s-%s-%s" % (today, stamp, slugify(key), tag))
                ref = "refs/archive/worktree/%s-%s-%s-%s" % (slugify(key), today, stamp, tag)
                man, files = archive_worktree(audit, fresh, repo, dest, cap, before, ref)
                if a.push and fresh.get("branch") and any(n.startswith("commits") for n in fresh["needs"]):
                    git(["push", "origin", "refs/heads/%s:refs/heads/%s" % (fresh["branch"], fresh["branch"])], repo)
                    pushed = True
                force = bool(before["patch_bytes"] or files)
            # Re-verify immediately before removal. `--force` discards everything git considers dirty
            # (and a plain remove still deletes ignored files), so any drift since the snapshot, or a
            # process that has appeared, would lose something un-archived: stop, keep any archive.
            after = snapshot(audit, key)
            if not same_snapshot(before, after):
                raise RuntimeError("worktree changed while archiving; nothing removed%s" % (", archive kept at %s" % dest if dest else ""))
            if not idle(audit, key):
                raise RuntimeError("a process now has its cwd here; nothing removed%s" % (", archive kept at %s" % dest if dest else ""))
            git(["worktree", "remove"] + (["--force"] if force else []) + [key], repo)
            if man is not None:  # the archive note first: nothing below may lose it
                note = vault_note(vault_dir, fresh, repo, man, dest, pushed, today, "%s-%s" % (stamp, tag))
            if not a.keep_branches:
                why, tip = safe_proof(audit, repo, fresh, fresh.get("_base"))
                if why and not any(c["repo"] == repo and c["branch"] == fresh["branch"] for c in branch_candidates):
                    branch_candidates.append({"repo": repo, "branch": fresh["branch"], "tip": tip, "proof": why})
                elif not why:
                    print("BRANCH-KEPT %s [%s]: %s" % (tilde(repo), fresh.get("branch") or "-", tip))
            print("%-8s %s%s%s" % ("ARCHIVED" if note else "REMOVED", tilde(key),
                                   (" -> %s" % tilde(dest)) if note else "", ("\n         note: %s" % note) if note else ""))
        except Exception as e:  # one bad path must not abort the rest of the batch
            print("REFUSED  %s: %s: %s" % (tilde(key), type(e).__name__, e) if not isinstance(e, RuntimeError) else "REFUSED  %s: %s" % (tilde(key), e), file=sys.stderr)
            status = 1
    if branch_candidates:
        try:
            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%H%M%S")
            note, deleted, refused = delete_branches(audit, vault_dir, branch_candidates, today, stamp)
            for c in deleted:
                print("BRANCH-DELETED %s [%s] tip %s (%s)" % (tilde(c["repo"]), c["branch"], c["tip"][:10], c["proof"]))
            for c, why in refused:
                print("BRANCH-KEPT %s [%s]: %s" % (tilde(c["repo"]), c["branch"], why))
            print("         branch note: %s" % note)
        except Exception as e:
            print("REFUSED  branch deletion (record could not be written, nothing deleted): %s" % e, file=sys.stderr)
            status = 1
    for repo, validated in to_prune.items():
        try:
            prune_exact(audit, repo, validated, today)
            for p in sorted(validated):
                print("PRUNED   %s (metadata only)" % tilde(p))
        except Exception as e:
            print("REFUSED  prune in %s: %s" % (tilde(repo), e), file=sys.stderr)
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
    p.add_argument("--max-archive-mb", type=int, default=500)
    p.add_argument("--json", action="store_true")
    q = sub.add_parser("apply")
    q.add_argument("--plan", required=True)
    q.add_argument("--path", action="append", required=True)
    q.add_argument("--archive-dir", default="~/.claude/worktree-archive")
    q.add_argument("--vault-dir", default=os.environ.get("WORKTREE_CLEANUP_VAULT_DIR", "~/Obsidian/no-it-all/records/worktree-archive"))
    q.add_argument("--push", action="store_true")
    q.add_argument("--keep-branches", action="store_true", help="do not delete the local branch of a removed, proven-merged worktree")
    q.add_argument("--audit-arg", action="append", default=[])
    q.add_argument("--max-archive-mb", type=int, default=500)
    q.add_argument("--yes", action="store_true")
    a = ap.parse_args(argv)
    return cmd_plan(a) if a.cmd == "plan" else cmd_apply(a)


if __name__ == "__main__":
    sys.exit(main())
