"""beads collector: bd list/stats/ready --json via subprocess.

Verified on this host (2026-09-18):
  bd list --json --all --limit 0   -> JSON array of full issue objects
  bd stats --json  (alias: bd status --json) -> {"schema_version":1,"summary":{...}}
  bd ready --json  -> JSON array of ready issue objects (blocker-aware, excludes
                      in_progress/blocked/deferred/hooked)

`~/.config/beads/env` is a SITE-SPECIFIC CONVENTION (the original fleet's
own way of sourcing credentials for a shared beads server) -- not something
`bd` itself requires. A generic install with `bd` on PATH and a local
workspace (`bd init`, or `BEADS_DIR` pointed at one) needs no such file.
Verified live with an isolated HOME and no env file (2026-09-21):
  no workspace:  `bd list --json --all --limit 0` -> exit 1, stderr
                 "Error: no beads database found\nHint: run 'bd where' to
                 inspect the resolved workspace, or 'bd init' to create a
                 new database\n      or set BEADS_DIR to point to your
                 .beads directory"
  after `bd init`: same command -> exit 0, stdout "[]" -- works fine.
So the env file is optional, sourced only when it exists. `bd`'s own
no-workspace failure IS special-cased (see `_run` and
`_looks_like_no_workspace_error`): a host with `bd` installed but NO
workspace resolvable anywhere is a configuration gap ("bd binary
installed" != "a valid workspace exists" -- see issue #3), not an opaque
command failure, so it is classified `config_missing` with a remedy that
says exactly how to create one. Any other `bd` failure (network,
corruption, an unrelated flag error, ...) still falls through to the
plain `command_failed` classification, unchanged.

Beads is still an OPTIONAL dependency overall: a host with no beads
workflow at all has no `bd` binary, and that is a normal, expected state on
a fresh install -- not a failure. Availability is judged on exactly one
thing, checked directly in Python before any subprocess ever runs:
  1. the `bd` binary resolves (PATH, or an explicit path).
If that holds, the collector is scheduled; whatever `bd` itself then does
(no workspace configured, network unreachable, ...) surfaces through the
existing command_failed/unreachable classification with bd's own message,
which is already actionable (it suggests `bd init` or `BEADS_DIR`).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from ..tzutil import ctx_tz_name, local_day_start_utc_iso
from . import BaseCollector, CollectorIssue, now_iso

_BD_DEPENDENCY_REMEDY = "Install the bd CLI, or ignore this panel if you do not use beads."


def resolve_bd_bin(bd_bin: str) -> str | None:
    """Resolve bd_bin to an existing, executable path, or None if it can't
    be found. A bare name (no path separator, e.g. "bd") is looked up on
    PATH via shutil.which; anything containing a "/" (bd_bin's own default
    is the full path "~/.local/bin/bd") is checked directly after expanding
    "~" -- deliberately NOT dependent on the beads env file having been
    sourced yet (see module docstring), since that file's job is DB/actor
    config, not extending PATH for this specific binary."""
    if "/" in bd_bin:
        p = Path(bd_bin).expanduser()
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    return shutil.which(bd_bin)


def bd_shell_prefix(beads_env: str, actor: str, beads_dir: str = "") -> str:
    """Shell prefix for a `bd` invocation: sources `beads_env` only when
    that file actually exists -- it is an optional, site-specific
    convention (see module docstring), never something `bd` requires -- then
    exports BEADS_ACTOR. A generic `bd init`/BEADS_DIR workspace with no env
    file at all runs `bd` directly, with no `.` (dot) of a nonexistent path
    ever reaching the shell. Shared by BeadsCollector._prefix() and
    fetch_bead_detail() so the two call sites can't drift.

    `beads_dir` (config key of the same name), when set, is exported as
    BEADS_DIR *after* beads_env is sourced -- so it overrides whatever
    BEADS_DIR beads_env's own script may have exported. This is the fix for
    a `bd` that works fine from a user's own shell but reports "no
    workspace configured" here: the collector runs `bd` from CritBoard's
    own working directory, not the user's, and doesn't inherit their shell
    env at all. Precedence, high to low: beads_dir -> whatever beads_env
    provides -> bd's own resolution (nothing exported here)."""
    parts = []
    env_path = Path(os.path.expanduser(beads_env)) if beads_env else None
    if env_path is not None and env_path.is_file():
        parts.append(f". {shlex.quote(str(env_path))} 2>/dev/null;")
    parts.append(f"export BEADS_ACTOR={shlex.quote(actor)};")
    if beads_dir:
        parts.append(f"export BEADS_DIR={shlex.quote(os.path.expanduser(beads_dir))};")
    return " ".join(parts)

_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def validate_label(label: str) -> bool:
    """Same strict allow-list as validate_bead_id (alnum plus `_.-`, must
    not start with `-`) -- used before a bead label (a human label being
    removed, or a route label being added) ever reaches a subprocess argv.
    See bd_exec_argv's docstring for why labels never reach a shell string
    at all, so this is defense-in-depth (a bad label is a config mistake or
    a hostile route/human_labels value, not a shell-escaping concern), not
    the only thing standing between user input and `bd`."""
    return bool(label) and bool(_LABEL_RE.match(label))


def bd_exec_argv(beads_env: str, bd_bin: str, args: list[str]) -> list[str]:
    """Build an argv list for a `bd` write call (POST /api/bead/{id}/reply)
    run via asyncio.create_subprocess_exec -- NEVER through a shell string
    the way the read-only collector paths do (bd_shell_prefix + _run/
    _run_capture, both create_subprocess_shell). `args` may contain
    arbitrary user-typed reply text, so none of it can ever be interpolated
    into shell syntax.

    When `beads_env` names a file that exists (same optional-env-file
    convention as bd_shell_prefix), it still needs to be sourced before `bd`
    runs -- but the file's path and every element of `args` travel as
    POSITIONAL PARAMETERS ($1, $2, ...) to a short, fixed script whose text
    never changes: '. "$1" 2>/dev/null; shift; exec "$@"'. Nothing
    user-controlled is ever concatenated into that script string, so a
    reply containing shell metacharacters (;, $(...), `...`, quotes, ...)
    is inert -- it is just one argv element `bd` (or its env-file-sourcing
    wrapper) receives verbatim. BEADS_ACTOR/BEADS_DIR are set via the
    `env=` mapping passed to create_subprocess_exec (see bd_exec_env), not
    via `export` in any script text, for the same reason.

    When beads_env is unset or the file doesn't exist, `bd` is exec'd
    directly with no shell at all."""
    env_path = Path(os.path.expanduser(beads_env)) if beads_env else None
    if env_path is not None and env_path.is_file():
        return [
            "bash", "-c", '. "$1" 2>/dev/null; shift; exec "$@"', "_",
            str(env_path), bd_bin, *args,
        ]
    return [bd_bin, *args]


def bd_exec_env(actor: str, beads_dir: str = "") -> dict[str, str]:
    """Env mapping for a bd_exec_argv() subprocess: BEADS_ACTOR always,
    BEADS_DIR only when beads_dir is set -- same precedence as
    bd_shell_prefix, just carried through create_subprocess_exec's `env=`
    kwarg instead of `export` statements in a shell string."""
    env = dict(os.environ)
    env["BEADS_ACTOR"] = actor
    if beads_dir:
        env["BEADS_DIR"] = os.path.expanduser(beads_dir)
    return env


async def run_bd_exec(
    argv: list[str], env: dict[str, str], timeout: float = 20.0
) -> tuple[int, str, str]:
    """Run a bd_exec_argv() argv list via create_subprocess_exec (no shell)
    and return (returncode, stdout, stderr) -- the exec-based counterpart to
    _run_capture (which runs a shell string). Used by the bead-reply write
    path (server/critdash/bead_reply.py); every read-only collector call
    keeps using bd_shell_prefix/_run/_run_capture unchanged."""
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.CancelledError:
        # shutdown: leave no child process behind (kill() on an exited child
        # would raise and mask the cancel)
        if proc.returncode is None:
            proc.kill()
        raise
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"bd command timed out after {timeout}s: {argv[:3]}...") from None
    return proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace")


# Labels that describe agent routing intent, not a repo. Used to skip them
# when guessing a bead's repo from its labels.
_INTENT_LABEL_RE = (
    "needs-",
    "grok-review",
    "waiting-review",
    "device-check",
    "browser-check",
    "owner",
    "tech-debt",
    "tech-",
)


def guess_repo(item: dict) -> str | None:
    for label in item.get("labels") or []:
        low = label.lower()
        if any(low == p or low.startswith(p) for p in _INTENT_LABEL_RE):
            continue
        return label
    title = item.get("title") or ""
    if ":" in title:
        prefix = title.split(":", 1)[0].strip()
        # slug-ish: short, hyphenated/lowercase token, not a whole sentence
        if 2 <= len(prefix) <= 40 and " " not in prefix and any(c.isalpha() for c in prefix):
            return prefix
    return None


def is_review_lane(item: dict) -> bool:
    for label in item.get("labels") or []:
        if "review" in label.lower():
            return True
    return False


def _age_s(created_at: str | None) -> int | None:
    if not created_at:
        return None
    try:
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int((datetime.now(UTC) - created).total_seconds())


def build_dependency_maps(items: list[dict]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    blocked_by: dict[str, list[str]] = {}
    blocks: dict[str, list[str]] = {}
    for item in items:
        for dep in item.get("dependencies") or []:
            if dep.get("type") == "parent-child":
                continue
            issue_id = dep.get("issue_id")
            depends_on = dep.get("depends_on_id")
            if not issue_id or not depends_on:
                continue
            blocked_by.setdefault(issue_id, []).append(depends_on)
            blocks.setdefault(depends_on, []).append(issue_id)
    return blocked_by, blocks


def transform_item(item: dict, blocked_by: dict, blocks: dict) -> dict:
    bid = item.get("id")
    return {
        "id": bid,
        "title": item.get("title"),
        "status": item.get("status"),
        "priority": item.get("priority"),
        "type": item.get("issue_type"),
        "assignee": item.get("assignee"),
        "labels": item.get("labels") or [],
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "closed_at": item.get("closed_at"),
        "age_s": _age_s(item.get("created_at")),
        "blocked_by": blocked_by.get(bid, []),
        "blocks": blocks.get(bid, []),
        "parent": item.get("parent"),
        "repo": guess_repo(item),
        "url": None,
    }


# -- GET /api/bead/{id} -- on-demand detail (briefing Task 1) ----------------
#
# `bd show <id> --json --include-dependents` -- verified on this host
# 2026-09-18. Real shape has NO "design" field anywhere in the schema (checked
# `bd types`, `bd show --long --json`, and grepped all 281 issues in this
# workspace for a populated `design` key: zero hits) -- the frontend contract
# asks for one anyway, so it is always returned as null, a documented gap
# rather than an invented value. `notes` and `acceptance_criteria` ARE real
# fields. Dependencies embed the full related issue under `dependencies`
# (outbound, this issue depends on) and, with --include-dependents, `dependents`
# (inbound, other issues depend on this one) -- both lists also carry
# parent-child links tagged `dependency_type: "parent-child"`, which must be
# filtered out the same way build_dependency_maps() does for the list view, or
# every epic's children would show up as "blockers".

_BEAD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def validate_bead_id(bead_id: str) -> bool:
    """Plausibility check before a bead id ever reaches a subprocess argv.
    Real bead ids look like `myproject-78jr` or `...-q733.1` (dotted child
    suffix) -- alnum plus `_.-`, must not start with `-` (which `bd` could
    otherwise parse as a flag)."""
    return bool(bead_id) and bool(_BEAD_ID_RE.match(bead_id))


class BeadNotFoundError(Exception):
    def __init__(self, bead_id: str):
        self.bead_id = bead_id
        super().__init__(f"bead not found: {bead_id}")


def _non_parent_child_ids(deps: list[dict] | None) -> list[str]:
    return [
        d["id"] for d in (deps or [])
        if d.get("dependency_type") != "parent-child" and d.get("id")
    ]


def transform_bead_detail(item: dict) -> dict:
    return {
        "id": item.get("id"),
        "title": item.get("title"),
        "description": item.get("description"),
        "notes": item.get("notes"),
        # no such field in bd's schema -- see module note above.
        "design": None,
        "acceptance": item.get("acceptance_criteria"),
        "status": item.get("status"),
        "priority": item.get("priority"),
        "type": item.get("issue_type"),
        "assignee": item.get("assignee"),
        "labels": item.get("labels") or [],
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "closed_at": item.get("closed_at"),
        "parent": item.get("parent"),
        "blocked_by": _non_parent_child_ids(item.get("dependencies")),
        "blocks": _non_parent_child_ids(item.get("dependents")),
        "repo": guess_repo(item),
        "url": None,
    }


async def _run_capture(cmd: str, timeout: float = 20.0) -> tuple[int, str, str]:
    """Like _run(), but returns (returncode, stdout, stderr) instead of
    raising on a non-zero exit -- `bd show` on an unknown id exits 1 while
    still printing a well-formed {"error": ...} JSON body on stdout, which the
    caller needs to tell "not found" apart from a real failure."""
    proc = await asyncio.create_subprocess_shell(
        cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.CancelledError:
        # shutdown: leave no child process behind (kill() on an exited child
        # would raise and mask the cancel)
        if proc.returncode is None:
            proc.kill()
        raise
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"command timed out after {timeout}s: {cmd}") from None
    return proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace")


async def fetch_bead_detail(
    beads_env: str, bd_bin: str, actor: str, bead_id: str, timeout: float = 20.0, beads_dir: str = ""
) -> dict:
    """Run `bd show <id> --json --include-dependents` and return the
    transformed detail dict. Raises BeadNotFoundError if bd reports no
    matching issue, ValueError if bead_id fails validate_bead_id(), or
    RuntimeError for any other failure (timeout, bad output, non-zero exit
    that isn't a clean "not found")."""
    if not validate_bead_id(bead_id):
        raise ValueError(f"invalid bead id: {bead_id!r}")

    prefix = bd_shell_prefix(beads_env, actor, beads_dir)
    cmd = (
        f"{prefix} {shlex.quote(bd_bin)} show {shlex.quote(bead_id)} "
        "--json --include-dependents"
    )
    returncode, stdout, stderr = await _run_capture(cmd, timeout)

    try:
        parsed = _parse_json_loose(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"bad bd show output: {type(exc).__name__}: {exc}") from exc

    if isinstance(parsed, dict) and parsed.get("error"):
        raise BeadNotFoundError(bead_id)
    if returncode != 0:
        raise RuntimeError(f"bd show exit {returncode}: {stderr.strip()[:500]}")
    if not isinstance(parsed, list) or not parsed:
        raise BeadNotFoundError(bead_id)

    return transform_bead_detail(parsed[0])


def _parse_json_loose(text: str):
    """Parse the first complete JSON value in `text`, ignoring any trailing
    plain-text bd prints after it (e.g. a pagination notice on stdout)."""
    text = text.strip()
    if not text:
        return []
    return json.JSONDecoder().raw_decode(text)[0]


# bd's own two observed shapes for "there is no beads workspace here at
# all" -- plain text (bd list/stats/ready, a normal CLI error on stderr)
# and the JSON `bd where --json` reports (see check_beads_workspace's
# docstring). Matched case-insensitively, as a substring, against BOTH
# stdout and stderr -- never against the whole "bd exited N: ..." detail
# text this feeds into, so an unrelated error that happens to mention
# "workspace" in some other sentence doesn't collide (none of these three
# phrases show up in any other bd error observed on this host).
_NO_WORKSPACE_SIGNATURES = (
    "no beads database found",
    "no_beads_directory",
    "no active beads workspace found",
)

NO_WORKSPACE_REMEDY = (
    "No beads workspace was found on this host at all (bd itself is installed and ran -- "
    "there is simply nothing for it to point at yet). Fix:\n"
    "  1. Create a workspace OUTSIDE the checkout, e.g.  cd ~ && bd init --skip-agents --non-interactive\n"
    "  2. Run `bd where --json` and copy its \"path\" value verbatim.\n"
    "  3. Set that value as \"beads_dir\" in config/sources.json.\n"
    "  4. Restart CritBoard."
)


def _looks_like_no_workspace_error(text: str) -> bool:
    low = text.lower()
    return any(sig in low for sig in _NO_WORKSPACE_SIGNATURES)


async def _run(cmd: str, timeout: float = 20.0) -> str:
    """Run cmd via BeadsCollector.collect() and return stdout, or raise a
    CollectorIssue -- never a bare RuntimeError -- describing what actually
    went wrong. By the time this runs, the caller has already confirmed the
    `bd` binary and the env file both exist (see collect()), so a failure
    here means the command ran and genuinely failed: a real command_failed
    or, for a timeout, a network-shaped unreachable (the beads env file
    points `bd` at a server; a hang is the closest signal available that
    it isn't responding). `optional=False` on both -- the user HAS bd
    configured, so this is a real problem worth a warning, not an
    unconfigured-dependency notice.

    One failure shape gets its own reason_code instead of the generic
    command_failed below: bd reporting that no workspace resolves at all
    (see _looks_like_no_workspace_error). That is a config gap ("bd binary
    installed" != "a valid workspace exists" -- issue #3), not an opaque
    tool failure, so it is reported as config_missing with a remedy that
    says exactly how to create a workspace -- everything else (network,
    corruption, an unrelated bd error) is still command_failed, unchanged."""
    proc = await asyncio.create_subprocess_shell(
        cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.CancelledError:
        # shutdown: leave no child process behind (kill() on an exited child
        # would raise and mask the cancel)
        if proc.returncode is None:
            proc.kill()
        raise
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise CollectorIssue(
            "unreachable",
            f"bd command timed out after {timeout}s",
            remedy="Check network connectivity to the beads server named in your beads env file.",
        ) from None
    if proc.returncode != 0:
        out_text = stdout.decode(errors="replace").strip()
        err_text = stderr.decode(errors="replace").strip()
        # A tool that prints its error to stdout instead of stderr must not
        # produce a blank reason -- fall back to stdout when stderr is empty.
        detail = err_text[:500] or out_text[:500] or f"(no output on exit {proc.returncode})"
        if _looks_like_no_workspace_error(err_text) or _looks_like_no_workspace_error(out_text):
            raise CollectorIssue(
                "config_missing",
                f"bd exited {proc.returncode}: no beads workspace found ({detail})",
                remedy=NO_WORKSPACE_REMEDY,
                optional=False,
            )
        raise CollectorIssue(
            "command_failed",
            f"bd exited {proc.returncode}: {detail}",
            remedy="Run the bd command by hand (see beads env file) to see the full error.",
        )
    return stdout.decode(errors="replace")


_BEADS_DIR_REMEDY = (
    "Set beads_dir to the .beads directory ITSELF (e.g. /path/to/project/.beads), not its parent -- "
    "that's the easy mistake. Run `bd where --json` inside your beads workspace to see the right "
    "value (its \"path\" field)."
)

_BEADS_DIR_NOT_WORKSPACE_REMEDY = (
    "That directory exists but bd does not resolve it to a workspace. Run `bd where --json` from a "
    "directory where bd already works (or right after `bd init`) and use its \"path\" field verbatim "
    "-- that's the .beads directory ITSELF, not its parent, and not ~/.beads unless that genuinely is "
    "a workspace (on most machines ~/.beads holds only bd's global event/lock state, not a workspace)."
)


def check_beads_workspace(bd_bin: str, beads_dir: str, timeout: float = 10.0) -> tuple[bool, str]:
    """Ask `bd` itself whether `beads_dir` is a real workspace, by running
    `bd where --json` with BEADS_DIR set to the candidate -- the same
    resolution `bd_shell_prefix` makes every real collector call go
    through, and the most honest check available: it works for both
    storage modes (a server-mode workspace's `dolt/` subdir, an embedded
    one's `embeddeddolt/` subdir) without this code having to pattern-match
    either shape and risk drifting from bd's own format.

    Verified live on this host (2026-09-22):
      server-mode workspace (/srv/.../.beads, dolt/ subdir)
        -> exit 0, {"path": "...", "database_path": "...", ...}
      freshly `bd init --skip-agents`-created embedded workspace
        -> exit 0, {"path": "...", "database_path": "...", "prefix": "...", ...}
      ~/.beads (bd's global event/lock state -- NOT a workspace)
        -> exit 1, {"error": "no_beads_directory",
                     "message": "No active beads workspace found.", "hint": "..."}
      an ordinary readable directory that is not a workspace at all (/tmp)
        -> exit 0, {"path": "/tmp", "schema_version": 1} -- bd echoes the
           BEADS_DIR it was handed back as "path" and succeeds. This is why
           the check keys on "database_path" and NOT on exit status or
           "path": only a resolved workspace reports where its database
           lives. Keying on "path" classified /tmp as a valid workspace.
      a real workspace's PARENT directory (the classic mistake)
        -> same exit 1 / no_beads_directory as ~/.beads -- bd's own
           resolution rejects both identically, which is exactly why this
           is preferred over a filesystem marker (e.g. "has a dolt/ or
           embeddeddolt/ subdir"): bd already knows the difference and this
           reuses that knowledge instead of re-deriving it.

    Returns (True, "") when bd confirms a workspace (exit 0 and a non-empty
    "database_path" in its JSON -- see the /tmp case above for why "path"
    alone is not enough). Otherwise (False, detail), where detail is bd's
    own message/error/hint -- never an invented reason -- or a description
    of why bd couldn't even be asked (it timed out, or didn't produce
    parseable JSON)."""
    env = dict(os.environ)
    env["BEADS_DIR"] = os.path.expanduser(beads_dir)
    try:
        result = subprocess.run(
            [bd_bin, "where", "--json"], capture_output=True, text=True, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        return False, f"`bd where --json` timed out after {timeout}s"
    except OSError as exc:
        return False, f"could not run `bd where --json`: {exc}"
    parsed: dict = {}
    try:
        loaded = json.loads(result.stdout.strip() or "{}")
        if isinstance(loaded, dict):
            parsed = loaded
    except json.JSONDecodeError:
        pass
    if result.returncode == 0 and parsed.get("database_path"):
        return True, ""
    if result.returncode == 0:
        # bd succeeded but named no database: it simply echoed the directory
        # back (the /tmp case above). Say that plainly -- bd's own stderr here
        # is usually an unrelated grumble (e.g. a 0777 permissions warning).
        return False, (
            "bd resolved this directory but reported no database in it, so it "
            "is not a beads workspace"
        )
    detail = (
        parsed.get("message") or parsed.get("error") or parsed.get("hint")
        or result.stderr.strip()[:300] or result.stdout.strip()[:300]
        or f"bd where --json exited {result.returncode}"
    )
    return False, detail


def resolve_any_workspace(bd_bin: str, timeout: float = 10.0) -> tuple[bool, str]:
    """Like check_beads_workspace, but asks whether `bd` resolves ANY
    workspace on this host with NO BEADS_DIR override -- i.e. exactly what
    a real collector run does when beads_dir is unset (bd_shell_prefix only
    exports BEADS_DIR when beads_dir is truthy -- see its docstring). Used
    by critdash.doctor's `beads_workspace` check (issue #3) to answer "does
    beads work at all here" BEFORE beads_dir is even configured -- distinct
    from check_beads_workspace/validate_beads_dir, which only ever evaluate
    one specific configured directory.

    Returns (True, resolved_path) -- the workspace's "path", suitable to
    copy verbatim into beads_dir -- when bd names a "database_path".
    Otherwise (False, detail), same detail semantics as
    check_beads_workspace (bd's own message/error/hint, or a description of
    why bd couldn't be asked at all)."""
    try:
        result = subprocess.run(
            [bd_bin, "where", "--json"], capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"`bd where --json` timed out after {timeout}s"
    except OSError as exc:
        return False, f"could not run `bd where --json`: {exc}"
    parsed: dict = {}
    try:
        loaded = json.loads(result.stdout.strip() or "{}")
        if isinstance(loaded, dict):
            parsed = loaded
    except json.JSONDecodeError:
        pass
    database_path = parsed.get("database_path")
    if result.returncode == 0 and database_path:
        return True, str(parsed.get("path") or database_path)
    detail = (
        parsed.get("message") or parsed.get("error") or parsed.get("hint")
        or result.stderr.strip()[:300] or result.stdout.strip()[:300]
        or f"bd where --json exited {result.returncode}"
    )
    return False, detail


def check_sync_remote(bd_bin: str, beads_dir: str | None, timeout: float = 10.0) -> str | None:
    """After a workspace resolves, ask bd whether it has a `sync.remote`
    configured -- the inherited-remote trap issue #3 also reports: `bd
    init` run inside/near a git checkout that has a git remote auto-wires
    that remote as `sync.remote` in .beads/config.yaml, silently turning on
    unintended sync, with no prompt.

    Verified live (2026-09-22), throwaway workspace: a temp dir, `git init`,
    `git remote add origin https://example.com/fake/repo.git`, then
    `bd init --skip-agents --non-interactive` printed
    "Configured Dolt remote: origin -> git+https://example.com/fake/repo.git"
    unprompted, and:
      bd config get sync.remote --json
        -> exit 0, {"key": "sync.remote", "location": "config.yaml",
                     "schema_version": 1,
                     "value": "git+https://example.com/fake/repo.git"}
      after `bd config unset sync.remote` (the fix):
        -> exit 0, same shape with "value": "" -- config.yaml gets the line
           commented back out. (`bd config set dolt.local-only true` before
           `bd init` prevents it from being wired in the first place.)
      a workspace with no remote ever configured (the fleet's own,
      long-lived workspace) -> exit 0, "value": "" as well -- same shape
      either way, `get` never errors just because nothing is set.

    Returns the remote string when one is configured (truthy), else None.
    Never raises -- this is a WARNING-only check (see critdash.doctor), so
    a failure to even ask (bd missing the `config` subcommand, a timeout,
    bad JSON) is treated the same as "nothing to warn about", not an
    error."""
    env = dict(os.environ)
    if beads_dir:
        env["BEADS_DIR"] = os.path.expanduser(beads_dir)
    try:
        result = subprocess.run(
            [bd_bin, "config", "get", "sync.remote", "--json"],
            capture_output=True, text=True, timeout=timeout, env=env,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    try:
        parsed = json.loads(result.stdout.strip() or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    value = parsed.get("value")
    return value if isinstance(value, str) and value.strip() else None


def validate_beads_dir(beads_dir: str, bd_bin: str | None = None) -> CollectorIssue | None:
    """None if `beads_dir` is unset (fine -- it's optional, see module
    docstring), or points at a directory `bd` itself confirms is a real
    workspace. A configured-but-wrong value is a real misconfiguration --
    either a path that doesn't exist at all, or one that exists but isn't
    actually a workspace (e.g. ~/.beads, or the workspace's parent instead
    of its .beads directory -- see check_beads_workspace) -- so either case
    is reported as `optional=False`: worth a warning, not a quiet
    "not configured" notice.

    `bd_bin` is the resolved `bd` binary (see resolve_bd_bin) used to ask
    bd itself via check_beads_workspace. Every real caller in this codebase
    (availability_issue below, install.sh, critdash.doctor) passes one; it
    is optional here only so a caller with no resolved bd yet still gets
    the cheap existence check rather than an exception."""
    if not beads_dir:
        return None
    expanded = os.path.expanduser(beads_dir)
    if not Path(expanded).is_dir():
        return CollectorIssue(
            "config_missing",
            f"beads_dir does not exist or is not a directory: {beads_dir!r}",
            remedy=_BEADS_DIR_REMEDY,
            optional=False,
        )
    if not bd_bin:
        return None
    ok, detail = check_beads_workspace(bd_bin, expanded)
    if ok:
        return None
    return CollectorIssue(
        "config_missing",
        f"beads_dir exists but is not a beads workspace ({beads_dir!r}): {detail}",
        remedy=_BEADS_DIR_NOT_WORKSPACE_REMEDY,
        optional=False,
    )


def availability_issue(bd_bin: str, beads_dir: str = "") -> CollectorIssue | None:
    """None if `bd` is installed and `beads_dir` (if set) is a real
    workspace -- the preflight checks BeadsCollector.collect() runs before
    ever shelling out, factored out so main.py can run the exact same
    checks at startup (and on periodic re-detection) to decide whether to
    schedule this collector at all, without duplicating the logic or
    actually running collect().

    The beads env file is deliberately NOT checked here (see module
    docstring): it is optional, and a `bd` with no workspace configured
    fails with its own clear, actionable error once collect() actually runs
    it -- that surfaces through the normal command_failed classification,
    not through this availability gate. `beads_dir` IS checked here (see
    validate_beads_dir) since a bad value is a configuration mistake worth
    surfacing immediately, not a "bd itself will explain it" case -- and
    now that check runs `bd where --json` itself (see
    check_beads_workspace), so a directory that merely exists but isn't a
    real workspace (e.g. an installing agent guessing ~/.beads) is caught
    here too, not just a directory that doesn't exist at all."""
    resolved = resolve_bd_bin(bd_bin)
    if resolved is None:
        return CollectorIssue(
            "dependency_missing",
            f"bd is not installed: {bd_bin!r} was not found on PATH",
            remedy=_BD_DEPENDENCY_REMEDY,
            optional=True,
        )
    return validate_beads_dir(beads_dir, resolved)


class BeadsCollector(BaseCollector):
    name = "beads"
    interval_s = 30.0

    def __init__(self, ctx=None, beads_env: str = "~/.config/beads/env", bd_bin: str = "bd",
                 actor: str = "critdash", store=None, beads_dir: str = ""):
        super().__init__(ctx)
        self.beads_env = beads_env
        self.bd_bin = bd_bin
        self.actor = actor
        self.store = store
        self.beads_dir = beads_dir
        self._prev: dict[str, tuple[str, str | None]] = {}

    def _prefix(self) -> str:
        return bd_shell_prefix(self.beads_env, self.actor, self.beads_dir)

    async def collect(self) -> dict:
        issue = availability_issue(self.bd_bin, self.beads_dir)
        if issue is not None:
            raise issue

        bd = shlex.quote(self.bd_bin)
        list_out, stats_out, ready_out = await asyncio.gather(
            _run(f"{self._prefix()} {bd} list --json --all --limit 0"),
            _run(f"{self._prefix()} {bd} stats --json"),
            # --limit 0 = unlimited. Without it, bd ready --json truncates at 100
            # and appends a plain-text pagination notice ("Showing 100 of N ready
            # issues...") onto stdout AFTER the JSON array, which breaks json.loads.
            _run(f"{self._prefix()} {bd} ready --json --limit 0"),
        )
        items_raw = _parse_json_loose(list_out)
        stats_raw = _parse_json_loose(stats_out) or {}
        ready_raw = _parse_json_loose(ready_out)

        blocked_by, blocks = build_dependency_maps(items_raw)
        items = [transform_item(i, blocked_by, blocks) for i in items_raw]

        summary = stats_raw.get("summary", {})
        today_start = local_day_start_utc_iso(datetime.now(UTC), ctx_tz_name(self.ctx))
        closed_today = sum(
            1 for i in items if i["status"] == "closed" and (i.get("closed_at") or "") >= today_start
        )
        stats = {
            "open": summary.get("open_issues", 0),
            "in_progress": summary.get("in_progress_issues", 0),
            "blocked": summary.get("blocked_issues", 0),
            "closed_today": closed_today,
            "ready": summary.get("ready_issues", len(ready_raw)),
        }

        ready_ids = [i.get("id") for i in ready_raw if i.get("id")]
        lanes = {
            "ready": ready_ids,
            "in_progress": [i["id"] for i in items if i["status"] == "in_progress"],
            "blocked": [i["id"] for i in items if i["status"] == "blocked"],
            "review": [i["id"] for i in items if is_review_lane(i) and i["status"] != "closed"],
        }

        self._detect_transitions(items)

        # Published for AgentsCollector's session-bead cross-check (see
        # ctx.py's docstring on latest_beads_by_id): a bead a session's
        # transcript claims is only ever DISPLAYED if it is still
        # in_progress here right now -- otherwise the work ended, or
        # someone else took it, since that transcript line was written.
        if self.ctx is not None:
            self.ctx.latest_beads_by_id = {
                i["id"]: {"status": i["status"], "title": i.get("title")} for i in items
            }

        return {"beads": {"stats": stats, "items": items, "lanes": lanes}}

    def _detect_transitions(self, items: list[dict]) -> None:
        current: dict[str, tuple[str, str | None]] = {}
        ts = now_iso()
        for item in items:
            bid = item["id"]
            status = item["status"]
            assignee = item["assignee"]
            current[bid] = (status, assignee)
            prev = self._prev.get(bid)
            if self.store is None:
                continue
            if prev is None:
                self.store.add_event(ts, "bead_created", "info", f"{bid} created: {item['title']}", bid)
                self.store.add_bead_status(ts, bid, status)
                continue
            prev_status, prev_assignee = prev
            claimed = prev_assignee is None and assignee is not None and assignee != prev_assignee
            if claimed:
                self.store.add_event(ts, "bead_claimed", "info", f"{bid} claimed by {assignee}", bid)
            if status != prev_status:
                if status == "closed":
                    self.store.add_event(ts, "bead_closed", "info", f"{bid} closed", bid)
                elif not claimed:
                    self.store.add_event(
                        ts, "bead_status", "info", f"{bid} {prev_status} -> {status}", bid
                    )
                self.store.add_bead_status(ts, bid, status)
        self._prev = current
