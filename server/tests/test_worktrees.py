import subprocess

import pytest

from critdash.collectors.worktrees import _parse_status_v2, collect_one, find_git_dirs


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def make_repo(path):
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "a.txt").write_text("hello\n")
    _git(path, "add", "a.txt")
    _git(path, "commit", "-q", "-m", "initial commit")
    return path


def test_find_git_dirs(tmp_path):
    repo = make_repo(tmp_path / "repos" / "myrepo")
    (tmp_path / "repos" / "not_a_repo").mkdir()
    found = find_git_dirs(str(tmp_path / "repos"))
    assert str(repo) in found
    assert str(tmp_path / "repos" / "not_a_repo") not in found


def test_find_git_dirs_prunes_node_modules(tmp_path):
    repo = make_repo(tmp_path / "repos" / "myrepo")
    (tmp_path / "repos" / "myrepo" / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "repos" / "myrepo" / "node_modules" / "pkg" / ".git").mkdir()
    found = find_git_dirs(str(tmp_path / "repos"))
    assert str(repo) in found
    assert not any("node_modules" in f for f in found)


@pytest.mark.asyncio
async def test_collect_one_clean_repo(tmp_path):
    repo = make_repo(tmp_path / "clean")
    result = await collect_one(str(repo), str(tmp_path), timeout=5.0)
    assert result is not None
    assert result["branch"] == "main"
    assert result["dirty"] == 0
    assert result["untracked"] == 0
    assert result["staged"] == 0
    assert result["last_commit_msg"] == "initial commit"
    assert result["last_commit_author"] == "Test"
    assert result["stale_days"] == 0
    assert result["upstream"] is None
    assert result["ahead"] == 0 and result["behind"] == 0


@pytest.mark.asyncio
async def test_collect_one_dirty_and_untracked(tmp_path):
    repo = make_repo(tmp_path / "dirty")
    (repo / "a.txt").write_text("changed\n")
    (repo / "b.txt").write_text("new file\n")
    result = await collect_one(str(repo), str(tmp_path), timeout=5.0)
    assert result["dirty"] == 1
    assert result["untracked"] == 1
    assert result["staged"] == 0


@pytest.mark.asyncio
async def test_collect_one_staged(tmp_path):
    repo = make_repo(tmp_path / "staged")
    (repo / "a.txt").write_text("changed\n")
    _git(repo, "add", "a.txt")
    result = await collect_one(str(repo), str(tmp_path), timeout=5.0)
    assert result["staged"] == 1
    assert result["dirty"] == 0


@pytest.mark.asyncio
async def test_collect_one_not_a_repo_returns_none(tmp_path):
    not_repo = tmp_path / "not_a_repo"
    not_repo.mkdir()
    result = await collect_one(str(not_repo), str(tmp_path), timeout=5.0)
    assert result is None


@pytest.mark.asyncio
async def test_collect_one_upstream_ahead_behind(tmp_path):
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    repo = make_repo(tmp_path / "with_upstream")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "-u", "origin", "main")
    (repo / "b.txt").write_text("second\n")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-q", "-m", "second commit")

    result = await collect_one(str(repo), str(tmp_path), timeout=5.0)
    assert result["upstream"] == "origin/main"
    assert result["ahead"] == 1
    assert result["behind"] == 0
    assert result["branch"] == "main"
    assert result["head"] is not None


# -- git status --porcelain=v2 parsing -------------------------------------
# v2 uses '.' (not ' ') as the "no change in this slot" placeholder in the XY
# pair. This is the subtle bit collapsing to a single `status --porcelain=v2
# --branch` call depends on getting right -- verified against real git output.


def test_parse_status_v2_clean_repo():
    porcelain = "# branch.oid abc123\n# branch.head main\n"
    dirty, untracked, staged, branch, upstream, ahead, behind = _parse_status_v2(porcelain)
    assert (dirty, untracked, staged) == (0, 0, 0)
    assert branch == "main"
    assert upstream is None
    assert (ahead, behind) == (0, 0)


def test_parse_status_v2_unstaged_and_untracked():
    porcelain = "# branch.head main\n1 .M N... 100644 100644 100644 aaa bbb a.txt\n? b.txt\n"
    dirty, untracked, staged, *_ = _parse_status_v2(porcelain)
    assert dirty == 1
    assert untracked == 1
    assert staged == 0


def test_parse_status_v2_staged():
    porcelain = "# branch.head main\n1 M. N... 100644 100644 100644 aaa bbb a.txt\n"
    dirty, untracked, staged, *_ = _parse_status_v2(porcelain)
    assert staged == 1
    assert dirty == 0


def test_parse_status_v2_ahead_behind_and_upstream():
    porcelain = "# branch.head main\n# branch.upstream origin/main\n# branch.ab +2 -3\n"
    _, _, _, branch, upstream, ahead, behind = _parse_status_v2(porcelain)
    assert branch == "main"
    assert upstream == "origin/main"
    assert ahead == 2
    assert behind == 3


def test_parse_status_v2_detached_head():
    # matches the pre-existing behavior of `git rev-parse --abbrev-ref HEAD`,
    # which prints the literal string "HEAD" for a detached checkout
    porcelain = "# branch.head (detached)\n"
    _, _, _, branch, *_ = _parse_status_v2(porcelain)
    assert branch == "HEAD"


def test_parse_status_v2_empty_string():
    assert _parse_status_v2("") == (0, 0, 0, None, None, 0, 0)


# -- find_git_dirs pruning ---------------------------------------------------


def test_find_git_dirs_never_descends_into_a_found_repo(tmp_path):
    # a nested .git inside a found repo's own subtree must NOT be reported as
    # a separate worktree, regardless of the directory name it sits under --
    # this must hold even when that directory name is not in the prune list.
    repo = make_repo(tmp_path / "repos" / "myrepo")
    nested = tmp_path / "repos" / "myrepo" / "packages" / "sub"
    nested.mkdir(parents=True)
    (nested / ".git").mkdir()
    found = find_git_dirs(str(tmp_path / "repos"))
    assert str(repo) in found
    assert str(nested) not in found
    assert len(found) == 1


def test_find_git_dirs_prunes_configured_names(tmp_path):
    # an explicit custom prune_dirs list must work on its own (e.g. a scan
    # root that isn't itself a repo, containing a named vendor dir before any
    # repo is found -- so the "stop descending into a found repo" rule alone
    # wouldn't cover it)
    root = tmp_path / "scanroot"
    (root / "some_custom_vendor_dir" / "pkg").mkdir(parents=True)
    (root / "some_custom_vendor_dir" / "pkg" / ".git").mkdir()
    found = find_git_dirs(str(root), prune_dirs={"some_custom_vendor_dir"})
    assert found == []


def test_find_git_dirs_prunes_dotdirs_even_when_not_in_prune_list(tmp_path):
    root = tmp_path / "scanroot"
    hidden = root / ".terraform" / "modules" / "pkg"
    hidden.mkdir(parents=True)
    (hidden / ".git").mkdir()
    found = find_git_dirs(str(root))
    assert found == []


def test_find_git_dirs_respects_max_depth(tmp_path):
    root = tmp_path / "scanroot"
    # depth 1: within range even at the tightest realistic limit
    shallow = make_repo(root / "reponame")
    # depth 3: root/a (depth1) -> root/a/b (depth2, hits the depth-2 limit and
    # is pruned there) -> root/a/b/c is never visited, so its .git is never seen
    deep_parent = root / "a" / "b" / "c"
    deep_parent.mkdir(parents=True)
    (deep_parent / ".git").mkdir()
    found = find_git_dirs(str(root), max_depth=2)
    assert str(shallow) in found
    assert str(deep_parent) not in found


@pytest.mark.asyncio
async def test_collect_one_skips_git_log_while_head_is_unchanged(tmp_path, monkeypatch):
    import critdash.collectors.worktrees as wt_mod

    repo = make_repo(tmp_path / "cached")
    calls = []
    real = wt_mod._git

    async def spy(dir_, args, timeout):
        calls.append(args[0])
        return await real(dir_, args, timeout)

    monkeypatch.setattr(wt_mod, "_git", spy)
    cache: dict = {}
    first = await collect_one(str(repo), str(tmp_path), 5.0, cache)
    assert calls == ["status", "log"]

    # dirty state is live; the commit fields come from the cache
    (repo / "a.txt").write_text("changed\n")
    calls.clear()
    second = await collect_one(str(repo), str(tmp_path), 5.0, cache)
    assert calls == ["status"]
    assert second["dirty"] == 1
    assert {k: second[k] for k in ("head", "last_commit_msg", "last_commit_author", "last_commit_at")} == {
        k: first[k] for k in ("head", "last_commit_msg", "last_commit_author", "last_commit_at")
    }

    # a new commit moves HEAD: log runs again
    _git(repo, "commit", "-qam", "second commit")
    calls.clear()
    third = await collect_one(str(repo), str(tmp_path), 5.0, cache)
    assert calls == ["status", "log"]
    assert third["last_commit_msg"] == "second commit"


# -- stat-key sweep: skip worktrees whose git state did not move ------------

from critdash.collectors import worktrees as wt_mod  # noqa: E402
from critdash.collectors.worktrees import WorktreesCollector, stat_key  # noqa: E402


def _sweep_collector(tmp_path, monkeypatch, n=5, refresh_s=300.0):
    """A collector over n repos that records which paths `git status` ran on."""
    root = tmp_path / "repos"
    repos = [make_repo(root / f"r{i}") for i in range(n)]
    ran: list[str] = []
    real = wt_mod.collect_one

    async def counting(dir_, *args, **kw):
        ran.append(dir_)
        return await real(dir_, *args, **kw)

    monkeypatch.setattr(wt_mod, "collect_one", counting)
    c = WorktreesCollector(repo_roots=[str(root)], full_refresh_s=refresh_s)
    c.interval_s = 60.0
    return c, repos, ran


async def _tick(c, ran):
    ran.clear()
    out = await c.collect()
    return {w["path"]: w for w in out["worktrees"]}, set(ran)


@pytest.mark.asyncio
async def test_unchanged_worktrees_are_not_re_checked(tmp_path, monkeypatch):
    c, repos, ran = _sweep_collector(tmp_path, monkeypatch, n=5, refresh_s=3000.0)
    _wts, first = await _tick(c, ran)
    assert len(first) == 5
    wts, second = await _tick(c, ran)
    # only the round-robin share runs: ceil(5 * 60 / 3000) = 1
    assert len(second) == 1
    assert len(wts) == 5  # the skipped ones still appear, from the cache


@pytest.mark.asyncio
async def test_new_commit_is_picked_up_on_the_next_tick(tmp_path, monkeypatch):
    c, repos, ran = _sweep_collector(tmp_path, monkeypatch, n=5, refresh_s=3000.0)
    await _tick(c, ran)
    victim = repos[-1]
    (victim / "b.txt").write_text("x\n")
    _git(victim, "add", "b.txt")
    _git(victim, "commit", "-q", "-m", "second")
    wts, second = await _tick(c, ran)
    assert str(victim) in second
    assert wts[str(victim)]["last_commit_msg"] == "second"


@pytest.mark.asyncio
async def test_a_moved_branch_ref_is_picked_up_without_an_index_change(tmp_path, monkeypatch):
    c, repos, ran = _sweep_collector(tmp_path, monkeypatch, n=5, refresh_s=3000.0)
    await _tick(c, ran)
    victim = repos[-1]
    sha = subprocess.run(
        ["git", "-C", str(victim), "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "ref only"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    _git(victim, "update-ref", "refs/heads/main", sha)  # HEAD file and index untouched
    wts, second = await _tick(c, ran)
    assert str(victim) in second
    assert wts[str(victim)]["last_commit_msg"] == "ref only"


@pytest.mark.asyncio
async def test_staging_a_file_is_picked_up_on_the_next_tick(tmp_path, monkeypatch):
    c, repos, ran = _sweep_collector(tmp_path, monkeypatch, n=5, refresh_s=3000.0)
    await _tick(c, ran)
    victim = repos[-1]
    (victim / "a.txt").write_text("changed\n")
    _git(victim, "add", "a.txt")  # touches the index
    wts, second = await _tick(c, ran)
    assert str(victim) in second
    assert wts[str(victim)]["staged"] == 1


@pytest.mark.asyncio
async def test_fetch_that_moves_the_upstream_ref_is_picked_up(tmp_path, monkeypatch):
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    c, repos, ran = _sweep_collector(tmp_path, monkeypatch, n=5, refresh_s=3000.0)
    victim = repos[-1]
    _git(victim, "remote", "add", "origin", str(bare))
    _git(victim, "push", "-q", "-u", "origin", "main")
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", "-b", "main", str(bare), str(other))
    _git(other, "config", "user.email", "t@example.com")
    _git(other, "config", "user.name", "T")
    await _tick(c, ran)
    (other / "c.txt").write_text("c\n")
    _git(other, "add", "c.txt")
    _git(other, "commit", "-q", "-m", "remote work")
    _git(other, "push", "-q", "origin", "main")
    _git(victim, "fetch", "-q", "origin")  # moves refs/remotes/origin/main only
    wts, second = await _tick(c, ran)
    assert str(victim) in second
    assert wts[str(victim)]["behind"] == 1


@pytest.mark.asyncio
async def test_every_worktree_is_re_checked_within_the_bound(tmp_path, monkeypatch):
    # 10 repos, interval 60 s, bound 300 s: ceil(10 * 60 / 300) = 2 per tick,
    # so a full pass takes 5 ticks.
    c, repos, ran = _sweep_collector(tmp_path, monkeypatch, n=10, refresh_s=300.0)
    await _tick(c, ran)
    victim = repos[3]
    (victim / "a.txt").write_text("edited, never staged\n")  # index untouched
    seen: set[str] = set()
    for _ in range(5):
        wts, ticked = await _tick(c, ran)
        seen |= ticked
    assert seen == {str(r) for r in repos}
    assert wts[str(victim)]["dirty"] == 1  # the edit shows by the end of the bound


@pytest.mark.asyncio
async def test_a_removed_worktree_leaves_the_cache(tmp_path, monkeypatch):
    c, repos, ran = _sweep_collector(tmp_path, monkeypatch, n=3, refresh_s=3000.0)
    await _tick(c, ran)
    import shutil
    shutil.rmtree(repos[0])
    wts, _ = await _tick(c, ran)
    assert str(repos[0]) not in wts
    assert str(repos[0]) not in c._swept


def test_stat_key_follows_a_linked_worktree_to_the_shared_refs(tmp_path):
    main = make_repo(tmp_path / "main")
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "-q", "-b", "feat", str(linked))
    before = stat_key(str(linked))
    assert before is not None
    (linked / "n.txt").write_text("n\n")
    _git(linked, "add", "n.txt")
    _git(linked, "commit", "-q", "-m", "on feat")  # moves refs/heads/feat in the MAIN gitdir
    assert stat_key(str(linked)) != before
    assert stat_key(str(tmp_path)) is None  # not a repo


def _commit_tree(repo, msg):
    return subprocess.run(
        ["git", "-C", str(repo), "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", msg],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_stat_key_sees_a_ref_move_in_the_shared_dir_of_a_linked_worktree(tmp_path):
    # Only the ref file in the MAIN repo's refs/ moves: no commit, no index
    # write, no HEAD write. Resolving commondir is the only way to see it.
    main = make_repo(tmp_path / "main")
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "-q", "-b", "feat", str(linked))
    before = stat_key(str(linked))
    _git(linked, "update-ref", "refs/heads/feat", _commit_tree(linked, "ref only"))
    assert stat_key(str(linked)) != before


def test_stat_key_sees_packed_refs_changing_alone(tmp_path):
    repo = make_repo(tmp_path / "r")
    before = stat_key(str(repo))
    _git(repo, "pack-refs", "--all", "--no-prune")  # writes packed-refs, keeps the loose ref
    assert stat_key(str(repo)) != before


def test_stat_key_sees_a_config_only_upstream_change(tmp_path):
    # Neither tracking ref exists, so their stats are both "missing": only the
    # config file (which `git branch -u` rewrites) tells the two states apart.
    repo = make_repo(tmp_path / "r")
    _git(repo, "config", "branch.main.remote", "origin")
    _git(repo, "config", "branch.main.merge", "refs/heads/a")
    before = stat_key(str(repo))
    _git(repo, "config", "branch.main.merge", "refs/heads/b")
    assert stat_key(str(repo)) != before


def test_pick_runs_everything_older_than_the_bound_even_beyond_the_share(tmp_path):
    c = WorktreesCollector(repo_roots=[], full_refresh_s=300.0)
    c.interval_s = 60.0
    keys = {f"/r{i}": ("k",) for i in range(10)}  # share = ceil(10 * 60 / 300) = 2
    old = wt_mod.time.monotonic() - 1000
    c._swept = {d: (("k",), {}, old) for d in keys}
    assert c._pick_for_git(keys) == set(keys)
    c._swept = {d: (("k",), {}, wt_mod.time.monotonic()) for d in keys}
    assert len(c._pick_for_git(keys)) == 2  # fresh entries: only the share


@pytest.mark.asyncio
async def test_reused_worktrees_get_their_stale_days_recomputed(tmp_path, monkeypatch):
    c, repos, ran = _sweep_collector(tmp_path, monkeypatch, n=5, refresh_s=3000.0)
    await _tick(c, ran)
    ten_days_ago = "2000-01-01T00:00:00Z"
    for d, (key, result, at) in list(c._swept.items()):
        c._swept[d] = (key, {**result, "last_commit_at": ten_days_ago}, at)
    wts, ticked = await _tick(c, ran)
    reused = [p for p in wts if p not in ticked]
    assert len(reused) == 4
    for p in reused:
        assert wts[p]["stale_days"] > 9000  # from the cached date, not the cached number


@pytest.mark.asyncio
async def test_a_failed_git_status_drops_the_cache_entry(tmp_path, monkeypatch):
    c, repos, ran = _sweep_collector(tmp_path, monkeypatch, n=3, refresh_s=3000.0)
    await _tick(c, ran)
    victim = repos[-1]
    (victim / ".git" / "HEAD").write_text("garbage\n")  # key changes; git status fails
    wts, _ = await _tick(c, ran)
    assert str(victim) not in wts
    assert str(victim) not in c._swept
    wts, _ = await _tick(c, ran)  # a stale cached result must not bring it back
    assert str(victim) not in wts
