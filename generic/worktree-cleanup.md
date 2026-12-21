# /worktree-cleanup

Find every git worktree across the machine's repos, flag the duplicate, merged, stale and orphaned ones (including leftovers in `/private/tmp` and `.claude/worktrees`), prove nothing would be lost, then archive or remove only what is safe. Report-only by default: nothing is changed until the user says yes to a specific list.

Use this for a periodic sweep or when disk fills with agent worktrees. It is the *acting* half of `worktree-audit.py` (read-only classifier); the split keeps "what is safe" in one tested place and "what to do about it" behind an explicit confirmation.

## Arguments

- `$ARGUMENTS` — optional, space-separated:
  - `--root=DIR` — extra scan root (repeatable). Defaults cover the usual project folders plus `/private/tmp`.
  - `--repo=PATH` — limit to one repo.
  - `--stale-days=N` — age threshold for the "stale" tag (default 14).
  - `--apply` — after showing the plan, ask which rows to act on. **Never** acts without that answer; see Step 5.
  - `--keep-branches` — with `--apply`, keep the local branch of every removed worktree. Default is to delete it when merge is proven (Step 5).
  - `--push` — with `--apply`, also push an unpreserved branch to `origin` (plain non-force push). Off by default: pushing publishes work, and many repos are public.

No arguments means the dry run (Steps 1-4 only).

## Instructions

### 0. Install the helpers

Both scripts must sit in the same directory:

```bash
cp assets/scripts/worktree-audit.py assets/scripts/worktree-cleanup.py ~/.claude/scripts/
```

{{CUSTOMIZE: if the helpers are already installed at a different path in this repo's setup, use that path below.}}

### 1. Plan (read-only)

```bash
python3 ~/.claude/scripts/worktree-cleanup.py plan --out ~/.claude/state/worktree-plan.json
```

The script runs `worktree-audit.py` with `/usr/sbin` on `PATH` (macOS keeps `lsof` there; without it every worktree is "liveness unknown" and nothing can be acted on) and turns each record into one action:

| Action | Meaning |
|---|---|
| `REMOVE` | Clean, and HEAD is already in the default branch, a live remote branch or a merged PR. |
| `ARCHIVE` | Has unmerged commits, tracked edits, untracked files or ignored non-rebuildable files. Preserved first, removed only if preservation verifies. |
| `PRUNE-REF` | Directory is gone, git still lists it. Metadata-only prune. |
| `REVIEW` | A human decides: dangling `.git` files, dated leftovers, unreadable facts, submodules, assume-unchanged/skip-worktree files (invisible to `git status`), nested repos or special files among the untracked set, or an untracked+ignored set over the archive cap. Never acted on by `apply`. |
| `KEEP` | In use, liveness unknown, locked, open PR, named in a session seed, or created in the last 24h with unpreserved work. |

Rows are tagged `merged`, `stale`, `duplicate` (several worktrees of one repo at the same HEAD) and `orphan`/`unreadable`.

### 2. Check the plan for gaps before showing it

- If the audit exited non-zero or the plan notes say "unverified", say so; unverified items are `REVIEW`, never "clean".
- `.claude/worktrees` and `/private/tmp` worktrees appear because the audit lists every linked worktree of each repo it finds. A directory in `/private/tmp` whose repo is gone shows up as an orphan under `REVIEW`; look at it (`ls`, `git -C <dir> log -1`) before recommending anything.
- Do not trust a size alone: sizes use `du` and may overcount data shared between worktrees. Say that in the report.

### 3. Show the dry-run table

Present a short table: action, repo, path, branch, tags, size, reason — grouped REMOVE / ARCHIVE / PRUNE-REF / REVIEW, with KEEP summarised by its most common reason (do not list a long tail). Total the reclaimable size per action. State plainly that nothing has been changed. If `--apply` was not given, stop here.

### 4. Preservation guarantees (what `apply` will do, so the user can judge the plan)

For each `ARCHIVE` row `apply` writes, outside any worktree (`~/.claude/worktree-archive/<repo>/<date>-<slug>-<hash>/`, mode 0700, local only; `apply` refuses an archive or vault dir inside any worktree or repo of the plan):

- `head.bundle` — a `git bundle` of unpreserved commits, verified, plus a local ref `refs/archive/worktree/<slug>-<date>-<hash>` so the commits stay reachable;
- `tracked.patch` — `git diff HEAD --binary` for staged and unstaged edits;
- `files.tgz` — untracked and ignored non-rebuildable files (size-capped, default 500 MiB; over the cap the worktree is `REVIEW`, not trimmed), checked member-by-member against the files on disk;
- `manifest.json` — sha256 of each file.

`--push` additionally pushes the branch to `origin`.

### 5. Apply (only on an explicit yes)

1. Ask the user which rows to act on, naming them (use the host question UI). "Clean everything" is not an answer: list the paths. The user may approve a whole action class only after seeing its exact rows in this turn.
2. **Skip any worktree with a running process.** `apply` re-audits each repo fresh and refuses unless liveness is *known* idle (no process has its cwd inside; checked at start and again just before removal). Also check by hand for anything `lsof` cannot see (an editor window, a dev server rooted elsewhere) when the plan flags a recently modified tree. Skipped paths are reported, not retried.
3. Run `apply` once with every approved path:

   ```bash
   python3 ~/.claude/scripts/worktree-cleanup.py apply --plan ~/.claude/state/worktree-plan.json \
     --vault-dir {{CUSTOMIZE: vault records dir}} --path <abs path> --path <abs path> --yes
   ```

   Per path it re-audits, snapshots (HEAD, tracked diff, a digest of every untracked/ignored file), archives, verifies the tarball against the snapshot, then **re-snapshots and re-checks liveness immediately before** `git worktree remove`; `--force` is passed only when that second snapshot is identical to the first, because `--force` discards whatever git sees as dirty. Any difference, or a process that appeared meanwhile, stops removal and keeps the archive. A refusal prints the reason and leaves the worktree untouched (an archive already written is kept and named in the message; a retry makes a new timestamped one); nothing is retried with a bigger hammer. The snapshot is taken after the fresh audit and HEAD must still be the audited commit, so an edit made in between is archived or refused, never dropped. The vault note is written only after the removal succeeded. A window of a few milliseconds between the final check and the remove remains; it is the reason running processes are checked twice.
4. **Vault note per archived worktree.** `apply` writes one short note per `ARCHIVE` row to the `--vault-dir` you passed (default: `$WORKTREE_CLEANUP_VAULT_DIR`, else the maintainer vault's records folder; always pass it explicitly on another machine) (repo, branch, head, what was preserved, where, how to restore, ~10 lines; deliberately not file-by-file). Commit those notes with explicit paths only:

   ```bash
   git -C <vault> add -- <note path> && git -C <vault> commit -m "docs: worktree archive notes" -- <note path>
   ```

5. **Merged local branches are deleted, as standard behaviour.** After a worktree is removed, `apply` deletes its local branch only when merged is *proven*: the tip equals the removed worktree's HEAD and is an ancestor of the default branch, or a merged PR's head equals the tip (a squash merge looks unmerged to git). It never deletes the default branch, a `main`/`master`/`develop`/`trunk`/`release*`/`hotfix*` name, a branch GitHub reports protected (an unanswered check counts as protected), an unmerged branch, or a branch whose tip moved, and it never touches remote branches. All branch names and tip SHAs are written to one vault note *before* the first deletion (no note, no deletion), as ready-to-run, shell-quoted restore commands (`git -C <repo> branch -- <branch> <tip>`, names recorded exactly). A branch still checked out in another worktree is kept. Caveat: the merged-PR proof comes from the audit and does not check which branch the PR merged into, so a PR merged into a stacked branch counts; the tip stays restorable from the note and the PR's head ref. Commit that note like the archive notes. Pass `--keep-branches` to skip all of it.
6. Re-run Step 1 and show the before/after counts and reclaimed space. Report anything that was refused.

### 6. Never

- `rm -rf` a worktree, a leftover or an orphan, or run `git worktree remove --force` yourself. Orphans and leftovers have no git facts to verify; hand the user the list.
- `git worktree prune` directly (it drops every missing entry, including one on an unmounted volume). `apply` prunes only when git's own prunable set (directory gone, or its `.git` file missing) equals exactly the paths validated as `PRUNE-REF` in that run (otherwise nothing is pruned), and first pins a detached HEAD under `refs/archive/prune/` so its commits survive.
- Delete a default, protected or unmerged branch, a stash, or any remote ref. (`apply` deletes only proven-merged local branches of the worktrees it removed, after recording them.)
- Act on a plan older than the current session without re-planning; `apply` re-audits anyway and refuses on drift.
- Push without `--push`, or force-push at all.

## Notes

- **Dry run is the default and the contract.** A skill invocation that ends after Step 3 changed nothing on disk except the plan file under `~/.claude/state/`.
- **Unknown is KEEP.** Missing `gh`, an offline remote, no `lsof`, an unreadable seed directory: each makes a worktree KEEP or REVIEW with the reason shown, never "clean".
- **Branch deletion needs proof, not age.** Staleness never justifies deleting a branch; only the ancestor or merged-PR-head proof does.
- **Duplicates** are only flagged. Removing one copy still needs that copy to be class A/ARCHIVE on its own merits.
- **Commit the notes, not the archive.** The archive directory can hold secrets from ignored files (`.env`); it stays local and is never committed. The vault note only points at it.
- **No attribution** in vault notes or commit messages.
- End the report with the registry's mechanical **Status** block (4 slots, then `Next`).

## Customization Points

- **Scan roots** — the project folders to sweep (defaults: `~/Projects`, `~/StudioProjects`, `~/VSCodeProjects`, `/private/tmp`).
- **Vault records dir** — where archive notes go, and the vault's commit procedure.
- **Archive dir and size cap** — default `~/.claude/worktree-archive`, 500 MiB per worktree.
- **Push policy** — whether `--push` is ever appropriate (public repos: usually no).
