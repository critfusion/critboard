"""worktrees collector: git status for every repo dir under sources.json:repo_roots.

Scans each root for directories containing a `.git` (bounded depth, prunes
heavy/irrelevant dirs), runs `git -C <dir> --no-optional-locks ...` concurrently
through a bounded worker pool. A repo that times out is skipped, not fatal.

Per-repo git cost: a real fleet's worktree count can run into the hundreds
(verified against `find <roots> -maxdepth 4 -name .git`, cross-checked
against the prune-pattern list -- zero matches, they are all real per-agent
worktrees, not vendored checkouts). The original slowness was not repo count
or scan depth -- it was
issuing 5-6 separate `git` subprocesses per repo (rev-parse HEAD, rev-parse
--short HEAD, status --porcelain=v1, rev-parse upstream, rev-list
ahead/behind, log -1). `git status --porcelain=v2 --branch` returns branch,
upstream, ahead/behind counts, AND the file-status lines in one call, so
`collect_one` now does exactly 2 subprocess calls per repo (status + one
`git log -1`), not 5-6.
"""

from __future__ import annotations

import asyncio
import math
import os
import time
from datetime import UTC, datetime

from . import BaseCollector, now_iso

# Named directories to prune during the scan. This is cheap insurance against
# vendored/build checkouts that could otherwise be walked into and mistaken
# for separate worktrees -- on a real fleet it is typically a no-op (verified
# on one: zero of its real .git dirs sit under any of these), because a
# repo's own subtree is never descended into once its `.git` is found (see
# find_git_dirs). Configurable via sources.json:worktree_skip_dirs.
DEFAULT_PRUNE_DIRS = frozenset({
    "node_modules", ".venv", "venv", "vendor", "site-packages", ".cache",
    ".pub-cache", "build", "dist", "target", ".tox", ".gradle",
})
# Configurable via sources.json:repo_scan_depth. Real worktrees can go as
# deep as root/group/wt-name (depth 2 under a repos root) and
# root/repos/group/wt-name (depth 3 under its parent) -- 4 leaves headroom
# without needing to be raised.
_DEFAULT_MAX_DEPTH = 4


def find_git_dirs(
    root: str,
    max_depth: int = _DEFAULT_MAX_DEPTH,
    prune_dirs: frozenset[str] | set[str] | None = None,
) -> list[str]:
    """Find every directory containing a `.git` under `root`, up to
    `max_depth` levels down. A directory is checked for `.git` BEFORE any
    pruning is applied, so a repo sitting exactly at max_depth is still
    found. Once a `.git` is found, that directory is never descended into
    further -- a repo's own submodules or vendored copies are not separate
    worktrees. Directories named in `prune_dirs`, and any dotted directory
    (other than the `.git` entry itself, which triggers detection rather
    than being walked), are pruned before descending.
    """
    prune = set(prune_dirs) if prune_dirs is not None else set(DEFAULT_PRUNE_DIRS)
    found: list[str] = []
    if not os.path.isdir(root):
        return found
    root_depth = root.rstrip("/").count("/")

    for dirpath, dirnames, _filenames in os.walk(root):
        depth = dirpath.rstrip("/").count("/") - root_depth
        is_repo = ".git" in dirnames or os.path.isfile(os.path.join(dirpath, ".git"))
        if is_repo:
            found.append(dirpath)
            dirnames[:] = []  # never descend into a found repo's own subtree
            continue
        if depth >= max_depth:
            dirnames[:] = []  # hit the depth limit -- don't go any deeper from here
            continue
        dirnames[:] = [d for d in dirnames if d not in prune and not d.startswith(".")]
    return found


def _stat_sig(path: str) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    # git rewrites these files through a lock file and a rename, so the inode
    # changes even when two writes land in the same clock tick
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _git_dirs(dir_: str) -> tuple[str, str] | None:
    """(gitdir, commondir) of a worktree. A linked worktree has a `.git`
    FILE ("gitdir: <path>") and a `commondir` file in its gitdir that points
    at the shared dir holding refs/, packed-refs and config."""
    dotgit = os.path.join(dir_, ".git")
    if os.path.isdir(dotgit):
        return dotgit, dotgit
    line = _read(dotgit).strip()
    if not line.startswith("gitdir:"):
        return None
    gitdir = os.path.normpath(os.path.join(dir_, line[len("gitdir:"):].strip()))
    common = _read(os.path.join(gitdir, "commondir")).strip()
    return gitdir, os.path.normpath(os.path.join(gitdir, common)) if common else gitdir


def _upstream_ref_path(common: str, branch: str) -> str | None:
    """Path of the remote-tracking ref `branch` follows, from the
    `[branch "<name>"]` remote/merge lines in the shared config."""
    section = f'[branch "{branch}"]'
    in_section = False
    remote = merge = None
    for raw in _read(os.path.join(common, "config")).splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_section = line == section
        elif in_section and "=" in line:
            key, _eq, val = line.partition("=")
            if key.strip() == "remote":
                remote = val.strip()
            elif key.strip() == "merge":
                merge = val.strip()
    if not remote or not merge or not merge.startswith("refs/heads/"):
        return None
    return os.path.join(common, "refs", "remotes", remote, merge[len("refs/heads/"):])


def stat_key(dir_: str) -> tuple | None:
    """What `git status` output depends on that a stat can see: HEAD, the
    index, the ref HEAD points at, packed-refs, the upstream ref (so
    ahead/behind moves on a fetch or push) and the shared config (so a
    changed upstream setting, e.g. `git branch -u`, shows). None when the
    dirs cannot be resolved: the caller then always re-runs status.

    Known misses, all bounded by worktrees_full_refresh_s:
    - edits to tracked files and new untracked files do not touch the index;
    - an upstream that is a local branch (`remote = .`) is not followed;
    - a submodule pointer that moved in the submodule's own repo;
    - reftable repositories (no ref files to stat).
    """
    dirs = _git_dirs(dir_)
    if dirs is None:
        return None
    gitdir, common = dirs
    head_path = os.path.join(gitdir, "HEAD")
    head = _read(head_path).strip()
    branch_ref = head[len("ref:"):].strip() if head.startswith("ref:") else None
    ref_path = os.path.join(common, branch_ref) if branch_ref else None
    upstream = (
        _upstream_ref_path(common, branch_ref[len("refs/heads/"):])
        if branch_ref and branch_ref.startswith("refs/heads/") else None
    )
    index, packed = os.path.join(gitdir, "index"), os.path.join(common, "packed-refs")
    config = os.path.join(common, "config")
    paths = [head_path, index, packed, ref_path, upstream, config]
    return (head, *(_stat_sig(p) if p else None for p in paths))


def _stale_days(last_commit_at: str | None) -> int | None:
    if not last_commit_at:
        return None
    try:
        at = datetime.strptime(last_commit_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        return (datetime.now(UTC) - at).days
    except ValueError:
        return None


async def _git(dir_: str, args: list[str], timeout: float) -> str | None:
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", dir_, "--no-optional-locks", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.CancelledError:
        # shutdown: leave no child process behind (kill() on an exited child
        # would raise and mask the cancel)
        if proc.returncode is None:
            proc.kill()
        raise
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    if proc.returncode != 0:
        return None
    # NOTE: rstrip only -- `git status --porcelain` lines carry meaningful
    # leading characters (e.g. " M file" / ".M file" = unstaged modify); a
    # blanket .strip() would eat that first line's leading column and
    # misclassify it.
    return stdout.decode(errors="replace").rstrip("\n")


def _parse_status_v2(porcelain: str) -> tuple[int, int, int, str | None, str | None, int, int]:
    """Parse `git status --porcelain=v2 --branch` output into
    (dirty, untracked, staged, branch, upstream, ahead, behind).

    v2 uses '.' (not ' ') for the "no change in this slot" placeholder in
    the XY status pair -- verified against real `git status --porcelain=v2`
    output, this differs from porcelain=v1.
    """
    dirty = untracked = staged = ahead = behind = 0
    branch: str | None = None
    upstream: str | None = None
    if not porcelain:
        return dirty, untracked, staged, branch, upstream, ahead, behind
    for line in porcelain.splitlines():
        if not line:
            continue
        if line.startswith("# branch.head "):
            head_field = line[len("# branch.head "):]
            branch = "HEAD" if head_field == "(detached)" else head_field
            continue
        if line.startswith("# branch.upstream "):
            upstream = line[len("# branch.upstream "):]
            continue
        if line.startswith("# branch.ab "):
            for part in line[len("# branch.ab "):].split():
                if part.startswith("+"):
                    ahead = int(part[1:])
                elif part.startswith("-"):
                    behind = int(part[1:])
            continue
        if line.startswith("#"):
            continue
        if line.startswith("? "):
            untracked += 1
            continue
        if line.startswith("! "):
            continue  # ignored entries; not requested (--ignored not passed) but skip defensively
        # ordinary "1 XY ...", rename/copy "2 XY ...", unmerged "u XY ..."
        if len(line) < 4:
            continue
        x, y = line[2], line[3]
        if x != ".":
            staged += 1
        if y != ".":
            dirty += 1
    return dirty, untracked, staged, branch, upstream, ahead, behind


def _status_oid(porcelain: str) -> str | None:
    """The HEAD commit id from `# branch.oid <sha>` (None on an unborn branch)."""
    for line in porcelain.splitlines():
        if line.startswith("# branch.oid "):
            oid = line[len("# branch.oid "):]
            return None if oid == "(initial)" else oid
        if not line.startswith("#"):
            break
    return None


async def collect_one(
    dir_: str, root: str, timeout: float, commit_cache: dict[str, tuple[str, list[str]]] | None = None,
) -> dict | None:
    """`commit_cache` maps path -> (HEAD sha, log -1 fields). The HEAD sha
    comes free in the status output, so `git log -1` runs only when HEAD moved.
    Dirty state, ahead/behind and staleness are recomputed every call."""
    status_raw = await _git(dir_, ["status", "--porcelain=v2", "--branch"], timeout)
    if status_raw is None:
        return None
    dirty, untracked, staged, branch, upstream, ahead, behind = _parse_status_v2(status_raw)

    oid = _status_oid(status_raw)
    cached = commit_cache.get(dir_) if commit_cache is not None else None
    if cached is not None and oid is not None and cached[0] == oid:
        parts: list[str] | None = cached[1]
    else:
        log = await _git(
            dir_, ["log", "-1", "--format=%h\x1f%H\x1f%ct\x1f%an\x1f%s"], timeout
        )
        parts = log.split("\x1f") if log else None
        if parts is not None and len(parts) != 5:
            parts = None
        if commit_cache is not None:
            if parts is not None and oid is not None:
                commit_cache[dir_] = (oid, parts)
            else:
                commit_cache.pop(dir_, None)
    head = last_commit_sha = last_commit_at = last_commit_msg = last_commit_author = None
    stale_days = None
    if parts is not None:
        head, last_commit_sha, epoch_s, last_commit_author, last_commit_msg = parts
        try:
            dt = datetime.fromtimestamp(int(epoch_s), tz=UTC)
            last_commit_at = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            stale_days = (datetime.now(UTC) - dt).days
        except ValueError:
            pass

    if branch is None:
        branch = head or "HEAD"

    return {
        "path": dir_,
        "repo": os.path.basename(dir_.rstrip("/")),
        "root": root,
        "branch": branch,
        "head": head,
        "dirty": dirty,
        "untracked": untracked,
        "staged": staged,
        "ahead": ahead,
        "behind": behind,
        "upstream": upstream,
        "last_commit_at": last_commit_at,
        "last_commit_msg": last_commit_msg,
        "last_commit_author": last_commit_author,
        "agents": [],
        "stale_days": stale_days,
        "_last_commit_sha": last_commit_sha,  # internal, stripped before publish
    }


class WorktreesCollector(BaseCollector):
    name = "worktrees"
    interval_s = 60.0

    def __init__(
        self,
        ctx=None,
        repo_roots: list[str] | None = None,
        worker_pool: int = 32,
        git_timeout_s: float = 5.0,
        store=None,
        max_depth: int = _DEFAULT_MAX_DEPTH,
        prune_dirs: frozenset[str] | set[str] | None = None,
        host: str = "localhost",
        full_refresh_s: float = 600.0,
    ):
        super().__init__(ctx)
        self.repo_roots = repo_roots or []
        self.worker_pool = worker_pool
        self.git_timeout_s = git_timeout_s
        self.store = store
        self.max_depth = max_depth
        self.prune_dirs = set(prune_dirs) if prune_dirs is not None else set(DEFAULT_PRUNE_DIRS)
        self.host = host
        self._prev_heads: dict[str, str] = {}
        self._commit_cache: dict[str, tuple[str, list[str]]] = {}
        # Every worktree is re-checked at least this often even when its stat
        # key is unchanged (dirty state can change without touching the index).
        self.full_refresh_s = full_refresh_s
        # path -> (stat key, collect_one result, monotonic time of that git run)
        self._swept: dict[str, tuple[tuple | None, dict, float]] = {}

    async def collect(self) -> dict:
        # repo_roots can legitimately overlap (e.g. sources.json lists both
        # a parent dir and a "repos" subdir under it, since non-repo content
        # can live directly under the parent too). Without dedup, any repo
        # under a nested root gets git-queried once per enclosing root --
        # dropped real-world first-run time from ~68s to well under that.
        seen: dict[str, str] = {}
        for root in sorted(self.repo_roots, key=len, reverse=True):  # most specific root wins
            for d in find_git_dirs(root, max_depth=self.max_depth, prune_dirs=self.prune_dirs):
                seen.setdefault(d, root)
        dirs = list(seen.items())
        for gone in self._commit_cache.keys() - seen.keys():
            del self._commit_cache[gone]  # a removed worktree must not pin its entry
        for gone in self._swept.keys() - seen.keys():
            del self._swept[gone]

        keys = await asyncio.to_thread(lambda: {d: stat_key(d) for d, _root in dirs})
        run = self._pick_for_git(keys)

        sem = asyncio.Semaphore(self.worker_pool)

        async def bound(dir_, root):
            if dir_ not in run:
                _key, cached, _at = self._swept[dir_]
                reused = dict(cached)
                reused["stale_days"] = _stale_days(reused["last_commit_at"])
                return reused
            async with sem:
                started = time.monotonic()
                result = await collect_one(dir_, root, self.git_timeout_s, self._commit_cache)
            if result is None:
                self._swept.pop(dir_, None)
            else:
                self._swept[dir_] = (keys[dir_], dict(result), started)
            return result

        results = await asyncio.gather(*(bound(d, r) for d, r in dirs))
        worktrees = [r for r in results if r is not None]

        # join LOCAL agent cwd -> longest matching LOCAL worktree path prefix.
        # Host-filtered: ctx.latest_agents can hold remote agents too once
        # AgentsCollector starts merging them in, and a remote agent's cwd
        # (e.g. another host's "/home/user/repos/foo") must never match a
        # same-looking path scanned on this host.
        agents = [
            a for a in (self.ctx.latest_agents if self.ctx is not None else [])
            if a.get("host", self.host) == self.host
        ]
        for wt in worktrees:
            matched = []
            for agent in agents:
                cwd = agent.get("cwd") or ""
                if cwd == wt["path"] or cwd.startswith(wt["path"].rstrip("/") + "/"):
                    matched.append((len(wt["path"]), agent.get("id")))
            wt["agents"] = [aid for _len, aid in matched if aid]
            wt["host"] = self.host
            wt["stale"] = False

        self._detect_commits(worktrees)

        for wt in worktrees:
            wt.pop("_last_commit_sha", None)

        # Fleet-wide merge: remote worktrees already carry their own agents[]
        # join (done inside remote_probe.py against that SAME host's agent
        # list), so they're appended as-is aside from a live-recomputed
        # `stale` flag -- see AgentsCollector's matching comment for why this
        # is recomputed here rather than baked in by RemoteCollector.
        remote_hosts = self.ctx.remote_hosts if self.ctx is not None else {}
        merged_worktrees = list(worktrees)
        for rh in remote_hosts.values():
            stale = not rh.get("ok", False)
            for w in rh.get("worktrees", []):
                w2 = dict(w)
                w2["stale"] = stale
                merged_worktrees.append(w2)

        if self.ctx is not None:
            self.ctx.latest_worktrees = merged_worktrees

        return {"worktrees": merged_worktrees}

    def _pick_for_git(self, keys: dict[str, tuple | None]) -> set[str]:
        """Paths to run `git status` on this tick: every worktree whose stat
        key changed (or never ran), plus the least recently run of the rest.
        The share of the rest is sized so each worktree runs once per
        full_refresh_s: ceil(count * interval / full_refresh_s) per tick, and
        anything already older than full_refresh_s runs regardless."""
        now = time.monotonic()
        run: set[str] = set()
        same: list[tuple[float, str]] = []
        for d, key in keys.items():
            entry = self._swept.get(d)
            if entry is None or key is None or entry[0] != key:
                run.add(d)
            elif self.full_refresh_s <= 0 or now - entry[2] >= self.full_refresh_s:
                run.add(d)
            else:
                same.append((entry[2], d))
        if self.full_refresh_s > 0:
            share = math.ceil(len(keys) * self.interval_s / self.full_refresh_s)
            same.sort()
            run.update(d for _at, d in same[:share])
        return run

    def _detect_commits(self, worktrees: list[dict]) -> None:
        if self.store is None:
            return
        ts = now_iso()
        current: dict[str, str] = {}
        for wt in worktrees:
            sha = wt.get("_last_commit_sha")
            if not sha:
                continue
            current[wt["path"]] = sha
            prev_sha = self._prev_heads.get(wt["path"])
            if prev_sha is not None and prev_sha != sha:
                self.store.add_event(
                    ts, "commit", "info",
                    f"{wt['repo']}@{wt['branch']}: {wt.get('last_commit_msg') or sha[:7]}",
                    wt["repo"],
                )
        self._prev_heads = current
