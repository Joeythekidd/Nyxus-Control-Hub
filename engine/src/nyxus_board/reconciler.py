"""Self-reconciling 3-way sync, branch, stash, worktree, scratch, and health watcher.

This runs inside the daemon: as the user, outside every agent's sandbox. The
repositories it looks at are writable by those agents, and a repository's own
config can name programs for git to run (clean filters, fsmonitor, hooks, ssh
commands, signature checkers). So git is never let near that config with a
command that could act on it, and health probes run without a shell.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterator

from .config import BoardConfig
from .engine import ControlPlaneEngine, health_argv
from .errors import ValidationError
from .locks import glob_match
from .snapshots import render_project_snapshots
from .timeutil import format_local_12h

RECONCILER_MANAGED_ALERT_TYPES: tuple[str, ...] = (
    "3WAY_DRIFT",
    "UNMERGED_BRANCH",
    "FORGOTTEN_STASH",
    "DIRTY_WORKTREE",
    "STALE_WORKTREE",
    "ORPHANED_SCRATCH",
    "HEALTH_FAILURE",
)


# Turned off for every command, whatever the repository's config says.
_GIT = ("git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.pager=cat",
        "-c", "log.showSignature=false")
_USER_GIT_CONFIG = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")


def _git_env(**extra: str) -> dict[str, str]:
    """The daemon's environment without what a git hook may have left in it, and with every transport shut."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in _USER_GIT_CONFIG}
    env.update(GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    env.update(extra)
    return env


def _run_git(repo_dir: Path, args: list[str], *, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
    """For commands that only read refs and objects. Anything that reads the working tree goes through _git_view."""
    return subprocess.run([*_GIT, "-C", str(repo_dir), *args], capture_output=True, text=True, errors="replace",
                          timeout=timeout, stdin=subprocess.DEVNULL, env=_git_env())


# Settings taken over from a repository's own config: plain words that change how files compare, never a command.
_PLAIN_SETTINGS = ("core.autocrlf", "core.checkstat", "core.eol", "core.filemode", "core.ignorecase",
                   "core.precomposeunicode", "core.sparsecheckout", "core.sparsecheckoutcone", "core.symlinks",
                   "core.trustctime", "extensions.objectformat", "extensions.refstorage",
                   "core.repositoryformatversion", "status.showuntrackedfiles")
_SHARED_FILES = ("objects", "refs", "packed-refs", "logs", "info", "reftable", "shallow")


@contextlib.contextmanager
def _git_view(path: Path, settings: dict[str, str] | None = None) -> Iterator[dict[str, str] | None]:
    """Environment for running git on the checkout at `path` with a config of our own, or None if it is no checkout.

    Reading .git/config and then overriding what looks dangerous loses to an agent that rewrites the
    file in between. Here git never opens it: the shared half of the repository is a temporary folder
    with links to the real objects, refs and exclude list, and a config holding only plain settings.
    """
    found = _run_git(path, ["rev-parse", "--absolute-git-dir", "--git-common-dir"])
    dirs = found.stdout.splitlines()
    if found.returncode != 0 or len(dirs) != 2:
        yield None
        return
    common = (path / dirs[1]).resolve()
    listed = subprocess.run([*_GIT, "config", "--file", str(common / "config"), "--null", "--list"],
                            capture_output=True, text=True, errors="replace", timeout=15.0, env=_git_env())
    lines = []
    for item in listed.stdout.split("\0"):
        key, _, value = item.partition("\n")
        if key in _PLAIN_SETTINGS and re.fullmatch(r"[A-Za-z0-9]{1,16}", value):
            section, name = key.split(".")
            lines.append(f"[{section}]\n\t{name} = {value}\n")
    with tempfile.TemporaryDirectory(prefix="nyx-board-git-") as tmp:
        view = Path(tmp)
        for name in _SHARED_FILES:
            if (common / name).exists():
                (view / name).symlink_to(common / name)
        (view / "config").write_text("".join(lines), encoding="utf-8")
        for key, value in (settings or {}).items():
            subprocess.run([*_GIT, "config", "--file", str(view / "config"), "--add", key, value],
                           capture_output=True, timeout=15.0, env=_git_env(), check=True)
        yield _git_env(GIT_DIR=dirs[0], GIT_COMMON_DIR=str(view), GIT_WORK_TREE=str(path))


def _uncommitted(path: Path) -> list[str]:
    """Lines of `git status --porcelain`. A submodule counts when its commit moved; its own files are not looked into."""
    with _git_view(path) as env:
        if env is None:
            return []
        proc = subprocess.run([*_GIT, "status", "--porcelain", "--ignore-submodules=dirty"], cwd=str(path), env=env,
                              capture_output=True, text=True, errors="replace", timeout=30.0, stdin=subprocess.DEVNULL)
    return [line for line in proc.stdout.splitlines() if line.strip()] if proc.returncode == 0 else []


def _fetch(repo_dir: Path, remote: str) -> subprocess.CompletedProcess[str]:
    """`git fetch`, over the usual transports, using the user's own git settings but none of the repository's."""
    url = _run_git(repo_dir, ["config", "--get", f"remote.{remote}.url"]).stdout.strip()
    settings = {f"remote.{remote}.url": url, f"remote.{remote}.fetch": f"+refs/heads/*:refs/remotes/{remote}/*",
                "gc.auto": "0", "maintenance.auto": "false"}
    with _git_view(repo_dir, settings) as env:
        args = [*_GIT, "fetch", "--no-tags", "--no-recurse-submodules", remote]
        if env is None or not url:
            return subprocess.CompletedProcess(args, 128, "", f"no address for remote {remote!r}")
        return subprocess.run(args, cwd=str(repo_dir), env={**env, "GIT_ALLOW_PROTOCOL": "https:http:ssh:git:file"},
                              capture_output=True, text=True, errors="replace", timeout=30.0, stdin=subprocess.DEVNULL)


def _probe(command: str, cwd: Path) -> dict[str, Any]:
    """Run one health command, without a shell."""
    try:
        proc = subprocess.run(health_argv(command), cwd=str(cwd) if cwd.is_dir() else None, capture_output=True,
                              text=True, errors="replace", timeout=30.0, stdin=subprocess.DEVNULL)
        code, out, err = proc.returncode, proc.stdout, proc.stderr
    except ValidationError as exc:           # set before shell syntax was refused
        code, out, err = 126, "", f"Not run. {exc}"
    except subprocess.TimeoutExpired as exc:
        code, out, err = 124, exc.stdout if isinstance(exc.stdout, str) else "", "Health command timed out after 30s"
    except OSError as exc:
        code, out, err = 127, "", f"Could not be started: {exc}"
    return {"command": command, "exit_code": code, "stdout": out[-1000:], "stderr": err[-1000:]}


def _rev_parse(repo_dir: Path, ref: str) -> str | None:
    proc = _run_git(repo_dir, ["rev-parse", "--verify", "--quiet", ref])
    if proc.returncode != 0:
        return None
    val = proc.stdout.strip()
    return val or None


def _is_ancestor(repo_dir: Path, ancestor: str, descendant: str) -> bool:
    proc = _run_git(repo_dir, ["merge-base", "--is-ancestor", ancestor, descendant])
    return proc.returncode == 0


def _compare_pair(repo_dir: Path, sha_a: str | None, sha_b: str | None) -> str:
    if not sha_a or not sha_b:
        return "missing"
    if sha_a == sha_b:
        return "equal"
    if _is_ancestor(repo_dir, sha_a, sha_b):
        return "behind"
    if _is_ancestor(repo_dir, sha_b, sha_a):
        return "ahead"
    return "diverged"


def _git_tree_blob_map(
    repo_dir: Path,
    ref: str,
    *,
    subdir: str | None = None,
    exclude_globs: list[str] | None = None,
) -> dict[str, str] | None:
    """Return {relative_path: mode:blob_oid} for a git tree ref, optionally scoped to subdir & excluding globs."""
    args = ["ls-tree", "-r", "-z", ref]
    clean_sub = subdir.strip().strip("/") if subdir and subdir.strip() else None
    if clean_sub:
        args.extend(["--", clean_sub])
    proc = subprocess.run([*_GIT, "-C", str(repo_dir), *args], capture_output=True, timeout=20.0, env=_git_env())
    if proc.returncode != 0:
        return None

    prefix = f"{clean_sub}/" if clean_sub else ""
    excludes = list(exclude_globs or [])
    result: dict[str, str] = {}
    for entry in proc.stdout.split(b"\x00"):
        if not entry or b"\t" not in entry:
            continue
        meta_raw, path_raw = entry.split(b"\t", 1)
        meta_parts = meta_raw.decode("ascii", errors="replace").split()
        if len(meta_parts) < 3:
            continue
        mode, obj_type, oid = meta_parts[0], meta_parts[1], meta_parts[2]
        if obj_type != "blob":
            continue
        rel_path = path_raw.decode("utf-8", errors="surrogateescape")
        if prefix:
            if not rel_path.startswith(prefix):
                continue
            rel_path = rel_path[len(prefix) :]
        if excludes and any(glob_match(rel_path, pat) for pat in excludes):
            continue
        result[rel_path] = f"{mode}:{oid}"
    return result


def _dir_content_hash_map(
    root_dir: Path,
    *,
    exclude_globs: list[str] | None = None,
) -> dict[str, str]:
    """Compute {relative_path: sha256} for a plain non-git directory (ignoring .git)."""
    excludes = list(exclude_globs or [])
    result: dict[str, str] = {}
    for p in sorted(root_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root_dir).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        if excludes and any(glob_match(rel, pat) for pat in excludes):
            continue
        result[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return result


def _git_tree_sha256_map(
    repo_dir: Path,
    ref: str,
    *,
    subdir: str | None = None,
    exclude_globs: list[str] | None = None,
) -> dict[str, str] | None:
    """Compute {relative_path: sha256} directly from git blobs (used when comparing git repo against non-git live dir)."""
    blob_map = _git_tree_blob_map(repo_dir, ref, subdir=subdir, exclude_globs=exclude_globs)
    if blob_map is None:
        return None
    out: dict[str, str] = {}
    for rel_path, mode_oid in blob_map.items():
        oid = mode_oid.split(":", 1)[1]
        proc = subprocess.run(
            [*_GIT, "-C", str(repo_dir), "cat-file", "blob", oid],
            capture_output=True,
            timeout=15.0,
            env=_git_env(),
        )
        if proc.returncode != 0:
            return None
        out[rel_path] = hashlib.sha256(proc.stdout).hexdigest()
    return out


def _diff_tree_maps(
    left: dict[str, str] | None,
    right: dict[str, str] | None,
) -> dict[str, Any]:
    if left is None or right is None:
        return {"status": "missing", "equal": False, "only_in_left": [], "only_in_right": [], "modified": []}
    left_keys = set(left)
    right_keys = set(right)
    only_left = sorted(left_keys - right_keys)
    only_right = sorted(right_keys - left_keys)
    modified = sorted(k for k in (left_keys & right_keys) if left[k] != right[k])
    equal = not (only_left or only_right or modified)
    return {
        "status": "tree_equal" if equal else "tree_drift",
        "equal": equal,
        "only_in_left": only_left[:25],
        "only_in_right": only_right[:25],
        "modified": modified[:25],
    }


def _systemd_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _parse_worktrees(repo_dir: Path) -> list[dict[str, Any]]:
    proc = _run_git(repo_dir, ["worktree", "list", "--porcelain"])
    if proc.returncode != 0:
        return []
    entries: list[dict[str, Any]] = []
    cur: dict[str, Any] = {}
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if cur:
                entries.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            cur["branch_ref"] = ref
            cur["branch"] = ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
        elif line == "bare":
            cur["bare"] = True
        elif line == "detached":
            cur["detached"] = True
        elif line.startswith("prunable"):
            cur["prunable"] = True
            cur["prunable_reason"] = line
    if cur:
        entries.append(cur)
    return entries


def _remote_exists(repo_dir: Path, remote_name: str) -> bool:
    proc = _run_git(repo_dir, ["remote"])
    if proc.returncode != 0:
        return False
    return remote_name in {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def reconcile_project(
    engine: ControlPlaneEngine,
    *,
    project_id: str,
    fetch_remote: bool = False,
    run_health: bool = True,
    render_snapshots: bool = True,
    snapshot_out_dir: str | Path | None = None,
    health_skipped: str | None = None,
) -> dict[str, Any]:
    """Inspect git 3-way sync, branches, stashes, worktrees, scratch, leases, and health probes.

    `health_skipped` is the daemon's reason for not running the probes for this caller; it is reported back.
    """
    proj = engine.get_project(project_id)
    repo_dir = Path(proj["repo_path"]).expanduser().resolve()
    live_repo_dir = (
        Path(proj["live_repo_path"]).expanduser().resolve()
        if proj.get("live_repo_path")
        else repo_dir
    )

    maintenance = engine.sweep_maintenance()
    findings: list[dict[str, Any]] = []
    health_results: list[dict[str, Any]] = []

    is_git_repo = (repo_dir / ".git").exists() or (
        repo_dir.is_dir() and _run_git(repo_dir, ["rev-parse", "--git-dir"]).returncode == 0
    )

    sync_status: dict[str, Any] = {
        "is_git_repo": is_git_repo,
        "live_branch": proj["live_branch"],
        "ship_branch": proj["ship_branch"],
        "remote_ref": f"{proj['remote_name']}/{proj['remote_branch']}",
        "remote_configured": False,
        "live_sha": None,
        "ship_sha": None,
        "remote_sha": None,
        "live_vs_ship": "missing",
        "ship_vs_remote": "missing",
        "in_sync": False,
    }

    unmerged_branches: list[dict[str, Any]] = []
    stashes: list[str] = []
    dirty_worktrees: list[dict[str, Any]] = []
    stale_worktrees: list[dict[str, Any]] = []
    orphaned_scratch: list[str] = []

    if not is_git_repo:
        findings.append(
            {
                "alert_type": "3WAY_DRIFT",
                "fingerprint": "3way_not_git_repo",
                "severity": "critical",
                "summary": f"Project repo_path is not a valid git repository: {repo_dir}",
                "details": {"repo_path": str(repo_dir)},
            }
        )
    else:
        remote_configured = _remote_exists(repo_dir, proj["remote_name"])
        sync_status["remote_configured"] = remote_configured

        if fetch_remote and remote_configured:
            fetch_proc = _fetch(repo_dir, proj["remote_name"])
            sync_status["fetch_exit_code"] = fetch_proc.returncode
            if fetch_proc.returncode != 0:
                sync_status["fetch_stderr"] = fetch_proc.stderr.strip()

        ship_sha = _rev_parse(repo_dir, f"refs/heads/{proj['ship_branch']}")
        live_subdir = proj.get("live_subdir")
        public_compare_mode = proj.get("public_compare_mode") or "sha"
        public_exclude_globs = proj.get("public_exclude_globs") or []

        live_is_git = False
        if proj.get("live_repo_path"):
            live_is_git = live_repo_dir.is_dir() and (
                (live_repo_dir / ".git").exists()
                or _run_git(live_repo_dir, ["rev-parse", "--git-dir"]).returncode == 0
            )
            live_sha = _rev_parse(live_repo_dir, "HEAD") if live_is_git else None
        else:
            live_sha = _rev_parse(repo_dir, f"refs/heads/{proj['live_branch']}")
        remote_sha = (
            _rev_parse(repo_dir, f"refs/remotes/{proj['remote_name']}/{proj['remote_branch']}")
            if remote_configured
            else None
        )

        # Pairwise comparison: supports shared-history SHA mode AND subdir/separate-repo tree parity
        live_diff_details: dict[str, Any] | None = None
        if proj.get("live_repo_path") and live_subdir:
            if not ship_sha or not live_repo_dir.is_dir():
                live_vs_ship = "missing"
                live_synced = False
            elif live_is_git and live_sha:
                ship_map = _git_tree_blob_map(repo_dir, f"refs/heads/{proj['ship_branch']}", subdir=live_subdir)
                live_map = _git_tree_blob_map(live_repo_dir, "HEAD")
                live_diff_details = _diff_tree_maps(live_map, ship_map)
                live_vs_ship = live_diff_details["status"]
                live_synced = live_diff_details["equal"]
            else:
                ship_map = _git_tree_sha256_map(repo_dir, f"refs/heads/{proj['ship_branch']}", subdir=live_subdir)
                live_map = _dir_content_hash_map(live_repo_dir)
                live_diff_details = _diff_tree_maps(live_map, ship_map)
                live_vs_ship = live_diff_details["status"]
                live_synced = live_diff_details["equal"]
        elif proj.get("live_repo_path"):
            live_vs_ship = (
                "equal"
                if (live_sha and ship_sha and live_sha == ship_sha)
                else ("missing" if (not live_sha or not ship_sha) else _compare_pair(repo_dir, live_sha, ship_sha))
            )
            live_synced = live_vs_ship == "equal"
        else:
            live_vs_ship = _compare_pair(repo_dir, live_sha, ship_sha)
            live_synced = live_vs_ship == "equal"

        # Ship vs remote comparison: standard SHA mode OR scrubbed public branch tree parity!
        remote_diff_details: dict[str, Any] | None = None
        if not remote_configured:
            ship_vs_remote = "no_remote"
            remote_synced = True
        elif public_compare_mode == "tree":
            if not ship_sha or not remote_sha:
                ship_vs_remote = "missing"
                remote_synced = False
            else:
                ship_pub_map = _git_tree_blob_map(
                    repo_dir,
                    f"refs/heads/{proj['ship_branch']}",
                    exclude_globs=public_exclude_globs,
                )
                rem_pub_map = _git_tree_blob_map(
                    repo_dir,
                    f"refs/remotes/{proj['remote_name']}/{proj['remote_branch']}",
                )
                remote_diff_details = _diff_tree_maps(ship_pub_map, rem_pub_map)
                ship_vs_remote = remote_diff_details["status"]
                remote_synced = remote_diff_details["equal"]
        else:
            ship_vs_remote = _compare_pair(repo_dir, ship_sha, remote_sha)
            remote_synced = ship_vs_remote == "equal"

        in_sync = bool(ship_sha and live_synced and remote_synced)

        sync_status.update(
            {
                "live_sha": live_sha,
                "ship_sha": ship_sha,
                "remote_sha": remote_sha,
                "live_subdir": live_subdir,
                "public_compare_mode": public_compare_mode,
                "live_vs_ship": live_vs_ship,
                "ship_vs_remote": ship_vs_remote,
                "live_tree_diff": live_diff_details,
                "remote_tree_diff": remote_diff_details,
                "in_sync": in_sync,
            }
        )

        if not in_sync:
            live_short = (live_sha or ("dir" if (proj.get("live_repo_path") and not live_is_git and live_repo_dir.is_dir()) else "missing"))[:12]
            ship_short = (ship_sha or "missing")[:12]
            rem_short = (remote_sha or ("no-remote" if not remote_configured else "missing"))[:12]
            severity = "critical" if ("diverged" in (live_vs_ship, ship_vs_remote) or not ship_sha) else "warn"
            findings.append(
                {
                    "alert_type": "3WAY_DRIFT",
                    "fingerprint": "3way_sync_drift",
                    "severity": severity,
                    "summary": (
                        f"3-way drift detected: LIVE={live_short} ({live_vs_ship} vs SHIP), "
                        f"SHIP={ship_short} ({ship_vs_remote} vs GITHUB={rem_short})"
                    ),
                    "details": dict(sync_status),
                }
            )

        # 2. Detect unmerged local branches
        protected_names = {proj["ship_branch"], proj["live_branch"]}
        br_proc = _run_git(
            repo_dir, ["for-each-ref", "--format=%(refname:short)\t%(objectname)", "refs/heads"]
        )
        if br_proc.returncode == 0 and ship_sha:
            for line in br_proc.stdout.splitlines():
                if not line.strip() or "\t" not in line:
                    continue
                bname, bsha = line.split("\t", 1)
                if bname in protected_names:
                    continue
                if not _is_ancestor(repo_dir, bsha, ship_sha):
                    cnt_proc = _run_git(repo_dir, ["rev-list", "--count", f"{ship_sha}..{bsha}"])
                    ahead = int(cnt_proc.stdout.strip()) if cnt_proc.returncode == 0 and cnt_proc.stdout.strip().isdigit() else 0
                    info = {"branch": bname, "sha": bsha, "ahead_commits": ahead}
                    unmerged_branches.append(info)
                    findings.append(
                        {
                            "alert_type": "UNMERGED_BRANCH",
                            "fingerprint": f"unmerged_branch:{bname}",
                            "severity": "warn",
                            "summary": f"Unmerged local branch {bname!r} @ {bsha[:12]} ({ahead} commit(s) ahead of {proj['ship_branch']})",
                            "details": info,
                        }
                    )

        # 3. Detect forgotten git stashes
        st_proc = _run_git(repo_dir, ["stash", "list"])
        if st_proc.returncode == 0:
            stashes = [l.strip() for l in st_proc.stdout.splitlines() if l.strip()]
            if stashes:
                findings.append(
                    {
                        "alert_type": "FORGOTTEN_STASH",
                        "fingerprint": "forgotten_stash",
                        "severity": "warn",
                        "summary": f"{len(stashes)} forgotten git stash entry(ies) detected in {repo_dir.name}",
                        "details": {"count": len(stashes), "entries": stashes[:10]},
                    }
                )

        # 4. Detect dirty or stale worktrees
        open_tickets = [
            tk
            for tk in engine.list_tickets(project_id=project_id)
            if tk["status"] in {"ISSUED", "ACTIVE", "SUBMITTED"}
        ]
        active_wt_paths = {
            str(Path(tk["worktree_path"]).expanduser().resolve()) for tk in open_tickets
        }

        worktrees = _parse_worktrees(repo_dir)
        for wt in worktrees:
            wt_path_str = wt.get("path", "")
            if not wt_path_str or wt.get("bare"):
                continue
            wt_path = Path(wt_path_str).expanduser().resolve()
            if wt.get("prunable") or not wt_path.exists():
                info = {"worktree_path": str(wt_path), "reason": wt.get("prunable_reason", "missing on disk")}
                stale_worktrees.append(info)
                findings.append(
                    {
                        "alert_type": "STALE_WORKTREE",
                        "fingerprint": f"stale_worktree:{wt_path}",
                        "severity": "warn",
                        "summary": f"Prunable/missing git worktree: {wt_path}",
                        "details": info,
                    }
                )
                continue

            dirty_lines = _uncommitted(wt_path)
            if dirty_lines:
                info = {
                    "worktree_path": str(wt_path),
                    "branch": wt.get("branch"),
                    "dirty_count": len(dirty_lines),
                    "sample": dirty_lines[:15],
                }
                dirty_worktrees.append(info)
                findings.append(
                    {
                        "alert_type": "DIRTY_WORKTREE",
                        "fingerprint": f"dirty_worktree:{wt_path}",
                        "severity": "warn",
                        "summary": f"Dirty worktree {wt_path.name} ({len(dirty_lines)} uncommitted change(s))",
                        "details": info,
                    }
                )

            # Flag clean secondary worktrees that have no active ticket and are already merged
            if not dirty_lines and wt_path != repo_dir and str(wt_path) not in active_wt_paths:
                wt_head = wt.get("head")
                merged = bool(wt_head and ship_sha and _is_ancestor(repo_dir, wt_head, ship_sha))
                if merged:
                    info = {
                        "worktree_path": str(wt_path),
                        "branch": wt.get("branch"),
                        "head": wt_head,
                        "merged_into_ship": True,
                    }
                    stale_worktrees.append(info)
                    findings.append(
                        {
                            "alert_type": "STALE_WORKTREE",
                            "fingerprint": f"stale_worktree:{wt_path}",
                            "severity": "info",
                            "summary": f"Stale merged worktree with no open ticket: {wt_path.name}",
                            "details": info,
                        }
                    )

        # Also inspect live_repo_path cleanliness if distinct from repo_path
        if proj.get("live_repo_path") and live_repo_dir != repo_dir and live_repo_dir.is_dir():
            live_dirty = _uncommitted(live_repo_dir)
            if live_dirty:
                info = {
                    "worktree_path": str(live_repo_dir),
                    "role": "live_checkout",
                    "dirty_count": len(live_dirty),
                    "sample": live_dirty[:15],
                }
                dirty_worktrees.append(info)
                findings.append(
                    {
                        "alert_type": "DIRTY_WORKTREE",
                        "fingerprint": f"dirty_worktree:{live_repo_dir}",
                        "severity": "critical",
                        "summary": f"Live checkout {live_repo_dir.name} has {len(live_dirty)} uncommitted change(s)",
                        "details": info,
                    }
                )

    # 5. Detect orphaned scratch outputs in <project.state_dir>/scratch
    state_dir = Path(proj["state_dir"]).expanduser().resolve() if proj.get("state_dir") else None
    if state_dir is not None:
        scratch_dir = state_dir / "scratch"
        if scratch_dir.is_dir():
            open_ticket_ids = {
                tk["id"]
                for tk in engine.list_tickets(project_id=project_id)
                if tk["status"] in {"ISSUED", "ACTIVE", "SUBMITTED"}
            }
            active_task_ids = {
                t["id"]
                for t in engine.list_tasks(project_id=project_id)
                if t["state"] in {"STAGED", "QUEUED", "BUILDING", "STAGE_1_VERIFY", "STAGE_2_HEAD", "HELD"}
            }
            live_refs = open_ticket_ids | active_task_ids
            for item in sorted(scratch_dir.iterdir()):
                name = item.name
                if any(ref in name for ref in live_refs):
                    continue
                orphaned_scratch.append(str(item))
                findings.append(
                    {
                        "alert_type": "ORPHANED_SCRATCH",
                        "fingerprint": f"orphaned_scratch:{name}",
                        "severity": "info",
                        "summary": f"Orphaned scratch artifact not tied to an open task/ticket: {name}",
                        "details": {"path": str(item), "name": name},
                    }
                )

    # 6. Run configured project health probes (Rule 10: capture full stdout & stderr)
    if run_health:
        for cmd in proj.get("health_commands") or []:
            entry = _probe(cmd, repo_dir)
            health_results.append(entry)
            if entry["exit_code"] != 0:
                findings.append(
                    {
                        "alert_type": "HEALTH_FAILURE",
                        "fingerprint": f"health:{cmd}",
                        "severity": "critical",
                        "summary": f"Health probe failed (exit={entry['exit_code']}): {cmd}",
                        "details": entry,
                    }
                )

    recorded = engine.record_reconcile_state(
        project_id=project_id,
        sync_status=sync_status,
        findings=findings,
        # Probes that were not run say nothing about an alert they raised earlier: leave it open.
        managed_alert_types=[t for t in RECONCILER_MANAGED_ALERT_TYPES if run_health or t != "HEALTH_FAILURE"],
    )

    snapshot_info: dict[str, Any] | None = None
    if render_snapshots:
        snapshot_info = render_project_snapshots(
            engine, project_id=project_id, out_dir=snapshot_out_dir
        )

    return {
        "project_id": project_id,
        "reconciled_at_utc": recorded["reconciled_at"],
        "reconciled_at_12h": format_local_12h(recorded["reconciled_at"]),
        "sync": sync_status,
        "unmerged_branches": unmerged_branches,
        "stashes": stashes,
        "dirty_worktrees": dirty_worktrees,
        "stale_worktrees": stale_worktrees,
        "orphaned_scratch": orphaned_scratch,
        "health_results": health_results,
        "health_skipped": health_skipped,
        "maintenance": maintenance,
        "opened_alerts": recorded["opened_alerts"],
        "updated_alerts": recorded["updated_alerts"],
        "auto_resolved_alerts": recorded["auto_resolved_alerts"],
        "snapshots": snapshot_info,
    }


def reconcile_all_projects(
    engine: ControlPlaneEngine,
    *,
    fetch_remote: bool = False,
    run_health: bool = True,
    render_snapshots: bool = True,
    health_skipped: str | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for proj in engine.list_projects():
        results.append(
            reconcile_project(
                engine,
                project_id=proj["id"],
                fetch_remote=fetch_remote,
                run_health=run_health,
                render_snapshots=render_snapshots,
                health_skipped=health_skipped,
            )
        )
    return results


def generate_systemd_user_units(
    config: BoardConfig,
    *,
    out_dir: str | Path,
    bin_dir: str | Path,
    interval_minutes: int = 3,
    scheduler: str = "timer",
) -> dict[str, Any]:
    """Generate reviewable systemd --user unit files (single scheduler only; properly quoted ExecStart)."""
    sched = scheduler.strip().lower()
    if sched not in {"timer", "daemon"}:
        raise ValueError("scheduler must be 'timer' or 'daemon'.")
    if interval_minutes <= 0:
        raise ValueError("interval_minutes must be positive.")

    target = Path(out_dir).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    bdir = Path(bin_dir).expanduser().resolve()

    q_daemon = _systemd_quote(str(bdir / "nyx-board-daemon"))
    q_cli = _systemd_quote(str(bdir / "nyx-board"))
    q_home = _systemd_quote(str(config.home_dir))

    # Avoid double-scheduling: daemon reconciler runs ONLY when scheduler='daemon'
    daemon_reconcile_sec = interval_minutes * 60 if sched == "daemon" else 0
    daemon_unit = (
        "[Unit]\n"
        "Description=Nyxus Control Board UNIX Socket Daemon\n"
        "After=default.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={q_daemon} --home {q_home} --reconcile-interval {daemon_reconcile_sec}\n"
        "Restart=on-failure\n"
        "RestartSec=3\n"
        "UMask=0077\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )

    p_daemon = target / "nyx-board-daemon.service"
    p_daemon.write_text(daemon_unit, encoding="utf-8")
    written_files = [str(p_daemon)]

    if sched == "timer":
        reconcile_service = (
            "[Unit]\n"
            "Description=Nyxus Control Board Self-Reconciler Sweep\n"
            "After=nyx-board-daemon.service\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"ExecStart={q_cli} --home {q_home} reconcile --all\n"
        )
        reconcile_timer = (
            "[Unit]\n"
            "Description=Run Nyxus Control Board Reconciler every few minutes\n\n"
            "[Timer]\n"
            "OnBootSec=1min\n"
            f"OnUnitActiveSec={interval_minutes}min\n"
            "Unit=nyx-board-reconcile.service\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
        )
        p_rec_svc = target / "nyx-board-reconcile.service"
        p_rec_tmr = target / "nyx-board-reconcile.timer"
        p_rec_svc.write_text(reconcile_service, encoding="utf-8")
        p_rec_tmr.write_text(reconcile_timer, encoding="utf-8")
        written_files.extend([str(p_rec_svc), str(p_rec_tmr)])

    return {
        "output_dir": str(target),
        "scheduler": sched,
        "files": written_files,
        "note": "Generated for Owner review only; not installed into ~/.config/systemd/user.",
    }
