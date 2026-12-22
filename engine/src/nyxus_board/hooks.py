"""Unbypassable git hooks (pre-commit, pre-receive), hook installer, and aw-merge guard."""

from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .client import ControlPlaneClient
from .config import BoardConfig, resolve_config
from .errors import BoardError, GateViolationError, LockViolationError, ValidationError
from .timeutil import utc_now

ZERO_SHA = "0" * 40
MANAGED_MARKER = "# NYXUS-BOARD-MANAGED-HOOK"
BINDING_FILENAME = "nyxus-board.json"


def _run_git(cwd: Path, args: list[str], *, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _run_git_bytes(cwd: Path, args: list[str], *, timeout: float = 20.0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        timeout=timeout,
    )


def parse_name_status_z(raw: bytes) -> tuple[list[str], list[str]]:
    """Parse `git diff/diff-tree --name-status -z` into (touched_paths, deleted_paths)."""
    if not raw:
        return [], []
    tokens = [tok.decode("utf-8", errors="surrogateescape") for tok in raw.split(b"\x00") if tok]
    touched: list[str] = []
    deleted: list[str] = []
    i = 0
    while i < len(tokens):
        status = tokens[i]
        i += 1
        if not status:
            continue
        code = status[0]
        if code in {"R", "C"}:
            if i + 1 < len(tokens):
                old_p = tokens[i]
                new_p = tokens[i + 1]
                i += 2
                # Include both source and destination so locked files cannot be moved/renamed out
                touched.append(old_p)
                touched.append(new_p)
        else:
            if i < len(tokens):
                p = tokens[i]
                i += 1
                if code == "D":
                    deleted.append(p)
                else:
                    touched.append(p)
    return list(dict.fromkeys(touched)), list(dict.fromkeys(deleted))


def _resolve_git_dirs(repo_path: Path) -> dict[str, Any]:
    """Return git_dir, common_dir, toplevel (None for bare), and is_bare."""
    is_bare_proc = _run_git(repo_path, ["rev-parse", "--is-bare-repository"])
    if is_bare_proc.returncode != 0:
        raise ValidationError(f"Not a git repository: {repo_path} ({is_bare_proc.stderr.strip()})")
    is_bare = is_bare_proc.stdout.strip().lower() == "true"

    git_dir_proc = _run_git(repo_path, ["rev-parse", "--absolute-git-dir"])
    common_proc = _run_git(repo_path, ["rev-parse", "--git-common-dir"])
    if git_dir_proc.returncode != 0 or common_proc.returncode != 0:
        raise ValidationError(f"Unable to resolve git directories for {repo_path}")

    git_dir = Path(git_dir_proc.stdout.strip()).resolve()
    common_raw = Path(common_proc.stdout.strip())
    common_dir = common_raw.resolve() if common_raw.is_absolute() else (repo_path / common_raw).resolve()

    toplevel: Path | None = None
    if not is_bare:
        top_proc = _run_git(repo_path, ["rev-parse", "--show-toplevel"])
        if top_proc.returncode == 0 and top_proc.stdout.strip():
            toplevel = Path(top_proc.stdout.strip()).resolve()

    return {
        "is_bare": is_bare,
        "git_dir": git_dir,
        "common_dir": common_dir,
        "toplevel": toplevel,
    }


def _env_unlock_tokens(extra: list[str] | None = None) -> list[str]:
    tokens: list[str] = list(extra or [])
    env_val = os.environ.get("NYX_BOARD_UNLOCK_TOKENS", "").strip()
    if env_val:
        for part in env_val.split(","):
            tok = part.strip()
            if tok and tok not in tokens:
                tokens.append(tok)
    return tokens


def _load_binding(common_dir: Path) -> dict[str, Any]:
    binding_path = common_dir / BINDING_FILENAME
    if not binding_path.is_file():
        return {}
    try:
        return json.loads(binding_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError(f"Corrupt {binding_path}: {exc}") from exc


def _resolve_hook_client(
    binding: dict[str, Any],
    *,
    config_override: BoardConfig | None = None,
) -> tuple[str, ControlPlaneClient]:
    project_id = os.environ.get("NYX_BOARD_PROJECT") or binding.get("project_id")
    if not project_id:
        raise ValidationError(
            "Unable to determine project_id for git hook (missing nyxus-board.json binding and NYX_BOARD_PROJECT)."
        )
    if config_override is not None:
        cfg = config_override
    else:
        cfg = resolve_config(
            home_dir=os.environ.get("NYX_BOARD_HOME") or binding.get("home_dir"),
            db_path=os.environ.get("NYX_BOARD_DB") or binding.get("db_path"),
            socket_path=os.environ.get("NYX_BOARD_SOCKET") or binding.get("socket_path"),
            auto_start_daemon=False if os.environ.get("NYX_BOARD_NO_AUTOSTART") else None,
        )
    return str(project_id), ControlPlaneClient(cfg, client_kind="hook")


def _run_gate_commands(
    gate_commands: list[str],
    *,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Run every configured project gate command without suppressing stderr (Rule 10)."""
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    results: list[dict[str, Any]] = []
    for cmd in gate_commands:
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=str(cwd),
                env=env,
                capture_output=True,
                text=True,
                timeout=120.0,
            )
            combined = proc.stdout
            if proc.stderr:
                combined = f"{combined}\n[stderr]\n{proc.stderr}" if combined else f"[stderr]\n{proc.stderr}"
            results.append(
                {
                    "command": cmd,
                    "exit_code": proc.returncode,
                    "output": combined[-2000:],
                }
            )
        except subprocess.TimeoutExpired:
            results.append(
                {
                    "command": cmd,
                    "exit_code": 124,
                    "output": "Gate command timed out after 120s",
                }
            )
    return results


# ----------------------------------------------------------------------
# Hook Installer (Safe, Idempotent, Archives Pre-Existing Hooks)
# ----------------------------------------------------------------------


def install_hooks(
    *,
    repo_path: str | Path,
    project_id: str,
    config: BoardConfig,
    nyx_board_bin: str | Path,
    hooks: list[str] | None = None,
) -> dict[str, Any]:
    """Install managed pre-commit / pre-receive / post-merge hooks into a git repo."""
    target = Path(repo_path).expanduser().resolve()
    info = _resolve_git_dirs(target)
    common_dir: Path = info["common_dir"]
    hooks_dir = common_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)

    if hooks:
        chosen_hooks = [h.strip() for h in hooks if h.strip()]
    elif info["is_bare"]:
        chosen_hooks = ["pre-receive"]
    else:
        chosen_hooks = ["pre-commit", "post-merge"]

    allowed_hooks = {"pre-commit", "pre-receive", "post-merge"}
    invalid = set(chosen_hooks) - allowed_hooks
    if invalid:
        raise ValidationError(f"Unsupported hook name(s): {sorted(invalid)}. Allowed: {sorted(allowed_hooks)}")

    bin_resolved = str(Path(nyx_board_bin).expanduser().resolve())
    binding = {
        "project_id": project_id,
        "home_dir": str(config.home_dir),
        "db_path": str(config.db_path),
        "socket_path": str(config.socket_path),
        "nyx_board_bin": bin_resolved,
    }
    binding_path = common_dir / BINDING_FILENAME
    binding_path.write_text(json.dumps(binding, indent=2) + "\n", encoding="utf-8")

    installed: list[dict[str, Any]] = []
    archived: list[dict[str, str]] = []
    stamp = utc_now().strftime("%Y%m%d-%H%M%S")

    for hook_name in chosen_hooks:
        hook_path = hooks_dir / hook_name
        if hook_path.exists():
            existing_text = hook_path.read_text(encoding="utf-8", errors="replace")
            if MANAGED_MARKER not in existing_text:
                # Rule 5: NEVER delete or silently overwrite pre-existing user hooks!
                backup_path = hooks_dir / f"{hook_name}.pre-nyxus.{stamp}.bak"
                hook_path.rename(backup_path)
                archived.append({"original": str(hook_path), "backup": str(backup_path)})

        q_bin = shlex.quote(bin_resolved)
        q_home = shlex.quote(str(config.home_dir))
        q_sock = shlex.quote(str(config.socket_path))
        q_db = shlex.quote(str(config.db_path))

        script = (
            "#!/usr/bin/env sh\n"
            f"{MANAGED_MARKER}\n"
            f"# Project: {project_id}\n"
            "set -eu\n"
            f'exec {q_bin} --home {q_home} --db {q_db} --socket {q_sock} hook {hook_name} "$@"\n'
        )
        hook_path.write_text(script, encoding="utf-8")
        os.chmod(hook_path, 0o755)
        installed.append({"hook": hook_name, "path": str(hook_path)})

    return {
        "repo_path": str(target),
        "is_bare": info["is_bare"],
        "common_dir": str(common_dir),
        "binding_path": str(binding_path),
        "installed": installed,
        "archived_existing_hooks": archived,
    }


def inspect_hooks(repo_path: str | Path) -> dict[str, Any]:
    """Read-only status check of installed nyxus-board hooks in a git repo."""
    target = Path(repo_path).expanduser().resolve()
    info = _resolve_git_dirs(target)
    common_dir: Path = info["common_dir"]
    hooks_dir = common_dir / "hooks"
    binding = _load_binding(common_dir)

    statuses: dict[str, dict[str, Any]] = {}
    for hook_name in ("pre-commit", "pre-receive", "post-merge"):
        hp = hooks_dir / hook_name
        if not hp.exists():
            statuses[hook_name] = {"installed": False, "managed": False, "executable": False}
        else:
            txt = hp.read_text(encoding="utf-8", errors="replace")
            st = os.stat(hp)
            statuses[hook_name] = {
                "installed": True,
                "managed": MANAGED_MARKER in txt,
                "executable": bool(st.st_mode & stat.S_IXUSR),
                "path": str(hp),
            }
    return {
        "repo_path": str(target),
        "is_bare": info["is_bare"],
        "common_dir": str(common_dir),
        "binding": binding,
        "hooks": statuses,
    }


# ----------------------------------------------------------------------
# Hook Runners: pre-commit, pre-receive, post-merge
# ----------------------------------------------------------------------


def run_pre_commit_hook(
    *,
    repo_path: str | Path | None = None,
    config_override: BoardConfig | None = None,
) -> dict[str, Any]:
    """Enforce path locks, Rule 5 deletions, protected branch guard, ticket bounds, and project gates."""
    cwd = Path(repo_path).expanduser().resolve() if repo_path else Path.cwd().resolve()
    info = _resolve_git_dirs(cwd)
    if info["is_bare"] or info["toplevel"] is None:
        raise ValidationError("pre-commit hook cannot run in a bare repository.")
    toplevel: Path = info["toplevel"]
    git_dir: Path = info["git_dir"]
    common_dir: Path = info["common_dir"]

    binding = _load_binding(common_dir)
    project_id, client = _resolve_hook_client(binding, config_override=config_override)
    proj = client.call("get_project", {"project_id": project_id})

    # Inspect staged paths via NUL-delimited name-status
    diff_proc = _run_git_bytes(toplevel, ["diff", "--cached", "--name-status", "-z"])
    if diff_proc.returncode != 0:
        raise ValidationError(f"git diff --cached failed: {diff_proc.stderr.decode('utf-8', errors='replace')}")
    touched_paths, deleted_paths = parse_name_status_z(diff_proc.stdout)

    merge_head_file = git_dir / "MERGE_HEAD"
    is_merge = merge_head_file.is_file()
    if not touched_paths and not deleted_paths and not is_merge:
        return {"allowed": True, "project_id": project_id, "reason": "No staged changes."}

    br_proc = _run_git(toplevel, ["symbolic-ref", "--short", "-q", "HEAD"])
    current_branch = br_proc.stdout.strip() if br_proc.returncode == 0 else None
    protected_branches = {proj["live_branch"], proj["ship_branch"]}
    unlock_tokens = _env_unlock_tokens()

    # 1. Protected branch enforcement: block direct unverified commits onto live/ship branch!
    if current_branch in protected_branches:
        if is_merge:
            merge_sha = merge_head_file.read_text(encoding="utf-8").splitlines()[0].strip()
            auth = client.call(
                "verify_commit_authorization",
                {
                    "project_id": project_id,
                    "commit_sha": merge_sha,
                    "touched_paths": touched_paths,
                    "deleted_paths": deleted_paths,
                    "unlock_tokens": unlock_tokens or None,
                },
            )
            if not auth["authorized"]:
                raise GateViolationError(
                    f"Merge commit onto protected branch {current_branch!r} refused: "
                    + "; ".join(auth["reasons"]),
                    details=auth,
                )
        else:
            raise GateViolationError(
                f"Direct commits onto protected branch {current_branch!r} are forbidden by Nyxus Control Board. "
                "Commit inside a scoped ticket worktree/branch, pass Stage 1 + Stage 2 verification, "
                "and land via `nyx-aw-merge`.",
                details={"branch": current_branch, "project_id": project_id},
            )

    # 2. Resolve active builder ticket (explicit NYX_BOARD_TICKET or automatic worktree match)
    ticket_id = os.environ.get("NYX_BOARD_TICKET") or None
    active_ticket: dict[str, Any] | None = None
    if ticket_id:
        matches = client.call(
            "list_tickets",
            {"project_id": project_id, "status": "ACTIVE"},
        )
        active_ticket = next(
            (tk for tk in matches if tk["id"] == ticket_id and tk["role"] == "builder"),
            None,
        )
        if active_ticket is None and proj.get("require_ticket_for_commits"):
            raise GateViolationError(
                f"pre-commit refused: NYX_BOARD_TICKET={ticket_id!r} is not an ACTIVE builder ticket "
                f"for project {project_id!r}."
            )
    else:
        active_ticket = client.call(
            "find_active_ticket_for_worktree",
            {"project_id": project_id, "worktree_path": str(toplevel), "role": "builder"},
        )
        if active_ticket:
            ticket_id = active_ticket["id"]

    # Optional strict project mode: refuse non-Head commits outside an active builder ticket
    if proj.get("require_ticket_for_commits") and active_ticket is None and not is_merge:
        caller_agent = os.environ.get("NYX_BOARD_AGENT_ID", "").strip()
        active_head = client.call("get_active_head", {"project_id": project_id})
        is_active_head = bool(
            caller_agent and active_head and active_head.get("agent_id") == caller_agent
        )
        if not is_active_head:
            raise GateViolationError(
                f"pre-commit refused: project {project_id!r} requires an ACTIVE builder ticket for "
                "non-Head commits (require_ticket_for_commits=true). Commit inside an assigned ticket "
                "worktree or set NYX_BOARD_TICKET (or sign in as Head with NYX_BOARD_AGENT_ID)."
            )

    caller_model = os.environ.get("NYX_BOARD_MODEL") or None

    # 3. Evaluate active locks, Rule 5 deletions, and ticket write boundaries
    lock_check = client.call(
        "check_locks",
        {
            "project_id": project_id,
            "paths": touched_paths,
            "deleted_paths": deleted_paths,
            "ticket_id": ticket_id,
            "caller_model": caller_model,
            "unlock_tokens": unlock_tokens or None,
        },
    )
    if not lock_check["allowed"]:
        msg = "; ".join(v["message"] for v in lock_check["violations"])
        raise LockViolationError(f"pre-commit blocked: {msg}", details=lock_check)

    # 4. Run configured project gate commands (Rule 10: no suppressed stderr)
    gate_results = _run_gate_commands(
        proj.get("gate_commands") or [],
        cwd=toplevel,
        extra_env={
            "NYX_BOARD_PROJECT": project_id,
            "NYX_BOARD_HOOK": "pre-commit",
        },
    )
    failed_gates = [g for g in gate_results if g["exit_code"] != 0]
    if failed_gates:
        summary = "; ".join(f"{g['command']} (exit={g['exit_code']})" for g in failed_gates)
        raise GateViolationError(
            f"pre-commit blocked by failing project gate(s): {summary}",
            details={"failed_gates": failed_gates},
        )

    return {
        "allowed": True,
        "project_id": project_id,
        "branch": current_branch,
        "ticket_id": ticket_id,
        "touched_paths": touched_paths,
        "deleted_paths": deleted_paths,
        "gate_results": gate_results,
    }


MERGE_MODES = ("ff-only", "no-ff")


def land_merge_source(cwd: Path, sha: str) -> str | None:
    """If `sha` is a pure "Land T-…" merge commit, the verified commit it lands; else None.

    Pure means: exactly two parents (P1 = the ship tip it was made on, P2 = the
    verified commit), P1 is an ancestor of P2, and the merge's tree is P2's tree
    byte for byte. Such a commit adds nothing of its own: landing it is the same
    content and the same ancestry as fast-forwarding to P2, so it is authorized
    exactly when P2 is. Anything else (an extra parent, a conflict resolution,
    an edit folded into the merge, a P2 that does not contain P1) returns None
    and is judged as an ordinary commit.
    """
    parents = _run_git(cwd, ["rev-list", "--parents", "-n", "1", sha])
    if parents.returncode != 0:
        return None
    ids = parents.stdout.split()
    if len(ids) != 3:
        return None
    _, p1, p2 = ids
    if _run_git(cwd, ["merge-base", "--is-ancestor", p1, p2]).returncode != 0:
        return None
    trees = _run_git(cwd, ["rev-parse", f"{sha}^{{tree}}", f"{p2}^{{tree}}"])
    if trees.returncode != 0:
        return None
    t_merge, t_p2 = (trees.stdout.split() + ["", ""])[:2]
    return p2 if t_merge and t_merge == t_p2 else None


def _make_land_merge(repo_dir: Path, target_sha: str, source_sha: str, message: str) -> str:
    """Build the --no-ff "Land" merge commit: parents (ship tip, verified commit), tree = the verified tree.

    Made with `git commit-tree` so it never touches a working tree or index and
    can never pick up anything but the verified content.
    """
    tree = _run_git(repo_dir, ["rev-parse", "--verify", f"{source_sha}^{{tree}}"])
    if tree.returncode != 0:
        raise ValidationError(f"Cannot read the tree of {source_sha[:12]}: {tree.stderr.strip()}")
    made = _run_git(
        repo_dir, ["commit-tree", tree.stdout.strip(), "-p", target_sha, "-p", source_sha, "-m", message]
    )
    if made.returncode != 0:
        raise GateViolationError(f"Could not create the --no-ff merge commit: {made.stderr.strip()}")
    merge_sha = made.stdout.strip()
    if land_merge_source(repo_dir, merge_sha) != source_sha:      # belt and braces
        raise GateViolationError(f"--no-ff merge commit {merge_sha[:12]} is not a pure land of {source_sha[:12]}.")
    return merge_sha


def run_pre_receive_hook(
    *,
    repo_path: str | Path | None = None,
    updates_stdin: str | None = None,
    config_override: BoardConfig | None = None,
) -> dict[str, Any]:
    """Enforce signed Stage 1 + Stage 2 tickets, ancestry, locks, and Rule 5 branch/file deletion checks on push."""
    cwd = Path(repo_path).expanduser().resolve() if repo_path else Path.cwd().resolve()
    info = _resolve_git_dirs(cwd)
    common_dir: Path = info["common_dir"]

    binding = _load_binding(common_dir)
    project_id, client = _resolve_hook_client(binding, config_override=config_override)
    proj = client.call("get_project", {"project_id": project_id})

    raw_input = updates_stdin if updates_stdin is not None else sys.stdin.read()
    lines = [ln.strip() for ln in raw_input.splitlines() if ln.strip()]
    if not lines:
        return {"allowed": True, "project_id": project_id, "checked_updates": []}

    protected_refs = {
        f"refs/heads/{proj['live_branch']}",
        f"refs/heads/{proj['ship_branch']}",
        f"refs/heads/{proj['remote_branch']}",
    }
    unlock_tokens = _env_unlock_tokens()
    checked: list[dict[str, Any]] = []

    for line in lines:
        parts = line.split()
        if len(parts) != 3:
            raise ValidationError(f"Malformed pre-receive input line: {line!r}")
        old_sha, new_sha, ref_name = parts
        short_ref = ref_name[len("refs/heads/") :] if ref_name.startswith("refs/heads/") else ref_name

        # 1. Rule 5: Block branch/ref deletion without Owner approve_delete token
        if new_sha == ZERO_SHA:
            del_check = client.call(
                "check_locks",
                {
                    "project_id": project_id,
                    "paths": [],
                    "deleted_paths": [f"branch:{short_ref}"],
                    "unlock_tokens": unlock_tokens or None,
                },
            )
            if not del_check["allowed"]:
                raise LockViolationError(
                    f"pre-receive refused deletion of ref {ref_name!r} (Rule 5): "
                    + "; ".join(v["message"] for v in del_check["violations"]),
                    details=del_check,
                )
            checked.append({"ref": ref_name, "action": "delete", "authorized": True})
            continue

        # 2. Extract exact diff paths introduced by this push
        if old_sha == ZERO_SHA:
            diff_proc = _run_git_bytes(
                cwd, ["diff-tree", "--root", "-r", "--no-commit-id", "--name-status", "-z", new_sha]
            )
        else:
            diff_proc = _run_git_bytes(
                cwd, ["diff-tree", "-r", "--no-commit-id", "--name-status", "-z", old_sha, new_sha]
            )
        if diff_proc.returncode != 0:
            raise ValidationError(
                f"git diff-tree failed for {old_sha}..{new_sha}: "
                f"{diff_proc.stderr.decode('utf-8', errors='replace')}"
            )
        touched_paths, deleted_paths = parse_name_status_z(diff_proc.stdout)

        # 3. Protected branch updates require fast-forward ancestry + signed Stage 1 & Stage 2 ticket
        if ref_name in protected_refs:
            if old_sha != ZERO_SHA:
                anc = _run_git(cwd, ["merge-base", "--is-ancestor", old_sha, new_sha])
                if anc.returncode != 0:
                    raise GateViolationError(
                        f"pre-receive refused non-fast-forward update on protected ref {ref_name!r} "
                        f"({old_sha[:12]} is not an ancestor of {new_sha[:12]}). Rule 12 forbids history rewrites."
                    )

            # A pure --no-ff "Land" merge carries the verified commit as its second
            # parent and adds nothing of its own: authorize it through that commit.
            verified_sha = new_sha
            landed_via = land_merge_source(cwd, new_sha)
            if landed_via is not None:
                verified_sha = landed_via
            auth = client.call(
                "verify_commit_authorization",
                {
                    "project_id": project_id,
                    "commit_sha": verified_sha,
                    "touched_paths": touched_paths,
                    "deleted_paths": deleted_paths,
                    "unlock_tokens": unlock_tokens or None,
                },
            )
            if not auth["authorized"]:
                raise GateViolationError(
                    f"pre-receive refused push to protected ref {ref_name!r} @ {new_sha[:12]}: "
                    + "; ".join(auth["reasons"]),
                    details=auth,
                )
            checked.append(
                {
                    "ref": ref_name,
                    "commit_sha": new_sha,
                    **({"land_merge_of": landed_via} if landed_via else {}),
                    "protected": True,
                    "task_id": auth["task_id"],
                    "stage1_verification_id": auth["stage1_verification_id"],
                    "stage2_verification_id": auth["stage2_verification_id"],
                }
            )
        else:
            # Non-protected branches still enforce hard path locks & Rule 5 deletions
            lock_check = client.call(
                "check_locks",
                {
                    "project_id": project_id,
                    "paths": touched_paths,
                    "deleted_paths": deleted_paths,
                    "unlock_tokens": unlock_tokens or None,
                },
            )
            if not lock_check["allowed"]:
                raise LockViolationError(
                    f"pre-receive refused push to {ref_name!r}: "
                    + "; ".join(v["message"] for v in lock_check["violations"]),
                    details=lock_check,
                )
            checked.append({"ref": ref_name, "commit_sha": new_sha, "protected": False})

    return {"allowed": True, "project_id": project_id, "checked_updates": checked}


def run_post_merge_hook(
    *,
    repo_path: str | Path | None = None,
    config_override: BoardConfig | None = None,
) -> dict[str, Any]:
    """Trigger self-reconcile and snapshot refresh immediately after git merges."""
    cwd = Path(repo_path).expanduser().resolve() if repo_path else Path.cwd().resolve()
    info = _resolve_git_dirs(cwd)
    binding = _load_binding(info["common_dir"])
    project_id, client = _resolve_hook_client(binding, config_override=config_override)
    return client.call("reconcile_project", {"project_id": project_id, "run_health": False})


# ----------------------------------------------------------------------
# aw-merge Guard: Atomic Verified Land + Ancestry + Gates + 3-Way Sync
# ----------------------------------------------------------------------


def _find_checked_out_branch_worktree(repo_dir: Path, branch_name: str) -> Path | None:
    """Return the worktree path currently checking out refs/heads/<branch_name>, or None."""
    proc = _run_git(repo_dir, ["worktree", "list", "--porcelain"])
    if proc.returncode != 0:
        return None
    target_ref = f"refs/heads/{branch_name}"
    cur_path: str | None = None
    cur_branch: str | None = None
    for raw_line in proc.stdout.splitlines() + [""]:
        line = raw_line.strip()
        if not line:
            if cur_path and cur_branch == target_ref:
                return Path(cur_path).expanduser().resolve()
            cur_path = None
            cur_branch = None
            continue
        if line.startswith("worktree "):
            cur_path = line[len("worktree ") :].strip()
        elif line.startswith("branch "):
            cur_branch = line[len("branch ") :].strip()
    return None


def _sync_live_subdir_repo(
    *,
    repo_dir: Path,
    source_sha: str,
    live_dir: Path,
    live_subdir: str,
    verified_task_id: str,
    authorized_deleted_paths: list[str],
) -> tuple[str, str | None]:
    """Mirror verified files from repo_dir@source_sha:<live_subdir> into separate live_dir git repo.

    Returns (new_live_sha, previous_live_sha_or_none_if_unchanged).
    """
    clean_sub = live_subdir.strip().strip("/")
    prefix = f"{clean_sub}/"

    prev_proc = _run_git(live_dir, ["rev-parse", "--verify", "HEAD"])
    if prev_proc.returncode != 0:
        raise GateViolationError(f"sync_live failed: live_repo_path {live_dir} has no valid HEAD.")
    prev_live_sha = prev_proc.stdout.strip()

    # Enumerate target files at source_sha:<live_subdir>
    ls_proc = _run_git_bytes(repo_dir, ["ls-tree", "-r", "-z", source_sha, "--", clean_sub])
    if ls_proc.returncode != 0:
        raise GateViolationError(
            f"sync_live failed: unable to read {clean_sub!r} at {source_sha[:12]}: "
            f"{ls_proc.stderr.decode('utf-8', errors='replace').strip()}"
        )

    desired: dict[str, tuple[str, str]] = {}
    for entry in ls_proc.stdout.split(b"\x00"):
        if not entry or b"\t" not in entry:
            continue
        meta_raw, path_raw = entry.split(b"\t", 1)
        parts = meta_raw.decode("ascii", errors="replace").split()
        if len(parts) < 3 or parts[1] != "blob":
            continue
        rel = path_raw.decode("utf-8", errors="surrogateescape")
        if not rel.startswith(prefix):
            continue
        desired[rel[len(prefix) :]] = (parts[0], parts[2])

    # Enumerate existing tracked files in live_dir
    live_ls = _run_git_bytes(live_dir, ["ls-tree", "-r", "-z", "HEAD"])
    if live_ls.returncode != 0:
        raise GateViolationError(
            f"sync_live failed: unable to inspect live_repo_path {live_dir}: "
            f"{live_ls.stderr.decode('utf-8', errors='replace').strip()}"
        )
    existing: dict[str, tuple[str, str]] = {}
    for entry in live_ls.stdout.split(b"\x00"):
        if not entry or b"\t" not in entry:
            continue
        meta_raw, path_raw = entry.split(b"\t", 1)
        parts = meta_raw.decode("ascii", errors="replace").split()
        if len(parts) < 3 or parts[1] != "blob":
            continue
        existing[path_raw.decode("utf-8", errors="surrogateescape")] = (parts[0], parts[2])

    if desired == existing:
        return prev_live_sha, None

    # Check if any file in live_dir would be removed; only allow deletions explicitly authorized for this diff
    auth_del_sub = {
        p[len(prefix) :] for p in authorized_deleted_paths if p.startswith(prefix)
    }
    to_remove = sorted(set(existing) - set(desired))
    unapproved_removals = [p for p in to_remove if p not in auth_del_sub]
    if unapproved_removals:
        raise GateViolationError(
            f"sync_live refused (Rule 5): syncing {clean_sub!r} into {live_dir} would remove "
            f"unapproved live file(s): {unapproved_removals}"
        )

    # Apply additions/updates
    for rel_path, (mode, oid) in desired.items():
        if existing.get(rel_path) == (mode, oid):
            continue
        blob_proc = _run_git_bytes(repo_dir, ["cat-file", "blob", oid])
        if blob_proc.returncode != 0:
            raise GateViolationError(f"sync_live failed reading blob {oid} for {rel_path}.")
        dest = live_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blob_proc.stdout)
        if mode == "100755":
            os.chmod(dest, 0o755)

    for rel_path in to_remove:
        rm_proc = _run_git(live_dir, ["rm", "-f", "--", rel_path])
        if rm_proc.returncode != 0:
            raise GateViolationError(f"sync_live git rm failed for {rel_path}: {rm_proc.stderr.strip()}")

    add_proc = _run_git(live_dir, ["add", "-A"])
    if add_proc.returncode != 0:
        raise GateViolationError(f"sync_live git add failed: {add_proc.stderr.strip()}")

    st_proc = _run_git(live_dir, ["status", "--porcelain"])
    if not st_proc.stdout.strip():
        return prev_live_sha, None

    cm_proc = _run_git(
        live_dir,
        [
            "commit",
            "--no-verify",
            "-m",
            f"nyx-aw-merge: sync {clean_sub}/ from {source_sha[:12]} ({verified_task_id})",
        ],
    )
    if cm_proc.returncode != 0:
        raise GateViolationError(f"sync_live commit failed in {live_dir}: {cm_proc.stderr.strip()}")
    new_sha = _run_git(live_dir, ["rev-parse", "HEAD"]).stdout.strip()
    return new_sha, prev_live_sha


def _ship_strategy(merge_mode: str, checked_out: bool) -> str:
    move = "ff-merge" if checked_out else "update-ref"
    return move if merge_mode == "ff-only" else f"no-ff-commit+{move}"


def _land_message(client: ControlPlaneClient, task_id: str, message: str | None) -> str:
    """The --no-ff merge message: the one given, else the house convention "Land T-0001: <task title>"."""
    if message and message.strip():
        return message.strip()
    title = ""
    try:
        task = client.call("get_task", {"task_id": task_id})
        title = " ".join(str((task or {}).get("title") or "").split())
    except Exception:  # the title is cosmetic; the merge never fails for want of it
        title = ""
    return f"Land {task_id}: {title}" if title else f"Land {task_id}"


def run_aw_merge(
    *,
    project_id: str,
    source_ref: str,
    head_agent_id: str,
    client: ControlPlaneClient,
    task_id: str | None = None,
    push: bool = False,
    sync_live: bool = True,
    dry_run: bool = False,
    unlock_tokens: list[str] | None = None,
    merge_mode: str = "ff-only",
    merge_message: str | None = None,
) -> dict[str, Any]:
    """Unbypassable merge guard enforcing Head lease, ancestry, Stage 1+2 verification, locks, gates, and rollback.

    merge_mode "ff-only" (the default) fast-forwards ship_branch to the verified
    commit. "no-ff" records a "Land T-…: <title>" merge commit on ship_branch
    instead (parents: the old ship tip and the verified commit; tree: exactly
    the verified tree), for projects whose history keeps one merge per landed
    task. Every check before the branch moves is identical in both modes.
    """
    if merge_mode not in MERGE_MODES:
        raise ValidationError(f"merge_mode must be one of {', '.join(MERGE_MODES)}; got {merge_mode!r}.")
    # 1. Verify active Head lease (and renew heartbeat)
    client.call("heartbeat_head", {"project_id": project_id, "agent_id": head_agent_id})
    proj = client.call("get_project", {"project_id": project_id})
    repo_dir = Path(proj["repo_path"]).expanduser().resolve()
    ship_branch = proj["ship_branch"]
    live_branch = proj["live_branch"]
    live_subdir = proj.get("live_subdir")
    remote_name = proj["remote_name"]
    remote_branch = proj["remote_branch"]

    # 2. Check cleanliness ONLY on the worktree checking out ship_branch (if any).
    # Unrelated dirty branch checkouts in repo_dir do NOT block landing via atomic update-ref!
    ship_worktree = _find_checked_out_branch_worktree(repo_dir, ship_branch)
    if ship_worktree is not None:
        st_proc = _run_git(ship_worktree, ["status", "--porcelain"])
        if st_proc.returncode != 0:
            raise ValidationError(f"git status failed in {ship_worktree}: {st_proc.stderr.strip()}")
        if st_proc.stdout.strip():
            raise GateViolationError(
                f"aw-merge refused: worktree {ship_worktree} has {ship_branch!r} checked out with "
                "uncommitted changes. Clean or switch branches before landing."
            )

    # Pre-validate separate live_repo_path BEFORE mutating ship_branch (never fail silently!)
    live_dir: Path | None = None
    if sync_live and proj.get("live_repo_path"):
        cand = Path(proj["live_repo_path"]).expanduser().resolve()
        if cand != repo_dir:
            if not cand.is_dir():
                raise GateViolationError(
                    f"aw-merge refused: configured live_repo_path does not exist: {cand}"
                )
            live_st = _run_git(cand, ["status", "--porcelain"])
            if live_st.returncode != 0:
                raise GateViolationError(
                    f"aw-merge refused: live_repo_path {cand} is not a valid git repo: {live_st.stderr.strip()}"
                )
            if live_st.stdout.strip():
                raise GateViolationError(
                    f"aw-merge refused: live_repo_path {cand} has uncommitted changes; "
                    "sync_live cannot proceed cleanly."
                )
            live_dir = cand

    # 3. Resolve target & source SHAs and enforce Rule 12 ancestry check
    target_proc = _run_git(repo_dir, ["rev-parse", "--verify", f"refs/heads/{ship_branch}"])
    source_proc = _run_git(repo_dir, ["rev-parse", "--verify", source_ref])
    if target_proc.returncode != 0:
        raise ValidationError(f"Ship branch {ship_branch!r} not found in {repo_dir}.")
    if source_proc.returncode != 0:
        raise ValidationError(f"Source ref {source_ref!r} not found in {repo_dir}.")
    target_sha = target_proc.stdout.strip()
    source_sha = source_proc.stdout.strip()

    anc_proc = _run_git(repo_dir, ["merge-base", "--is-ancestor", target_sha, source_sha])
    if anc_proc.returncode != 0:
        raise GateViolationError(
            f"aw-merge refused (Rule 12 ancestry check): {ship_branch} ({target_sha[:12]}) is NOT an "
            f"ancestor of {source_ref} ({source_sha[:12]}). Rebase onto {ship_branch} and re-verify Stage 1 + Stage 2."
        )
    if merge_mode == "no-ff" and target_sha == source_sha:
        raise GateViolationError(
            f"aw-merge --no-ff refused: {source_ref} ({source_sha[:12]}) is already the tip of {ship_branch}; "
            "there is nothing to record a merge for."
        )

    # 4. Extract exact diff between target_sha..source_sha
    diff_proc = _run_git_bytes(repo_dir, ["diff", "--name-status", "-z", f"{target_sha}..{source_sha}"])
    if diff_proc.returncode != 0:
        raise ValidationError(
            f"git diff failed for {target_sha}..{source_sha}: "
            f"{diff_proc.stderr.decode('utf-8', errors='replace')}"
        )
    touched_paths, deleted_paths = parse_name_status_z(diff_proc.stdout)

    # 5. Verify signed Stage 1 + Stage 2 ticket, locks, and Rule 5 deletions via daemon
    eff_tokens = _env_unlock_tokens(unlock_tokens)
    auth = client.call(
        "verify_commit_authorization",
        {
            "project_id": project_id,
            "commit_sha": source_sha,
            "touched_paths": touched_paths,
            "deleted_paths": deleted_paths,
            "task_id": task_id,
            "unlock_tokens": eff_tokens or None,
        },
    )
    if not auth["authorized"]:
        raise GateViolationError(
            f"aw-merge refused for {source_ref} @ {source_sha[:12]}: " + "; ".join(auth["reasons"]),
            details=auth,
        )
    verified_task_id = auth["task_id"]
    if not verified_task_id:
        raise GateViolationError("aw-merge requires a matched task_id with Stage 1 + Stage 2 PASS.")

    # 6. Execute configured project gate commands against the exact source_sha tree in an isolated worktree
    gate_commands = proj.get("gate_commands") or []
    gate_results: list[dict[str, Any]] = []
    if gate_commands:
        gate_base = Path(proj["state_dir"]).expanduser().resolve() / ".gate-worktrees"
        gate_base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="aw-merge-", dir=str(gate_base)) as tmp_wt:
            wt_dir = Path(tmp_wt) / "verify"
            add_proc = _run_git(repo_dir, ["worktree", "add", "--detach", str(wt_dir), source_sha])
            if add_proc.returncode != 0:
                raise ValidationError(f"Failed creating isolated gate worktree: {add_proc.stderr.strip()}")
            try:
                gate_results = _run_gate_commands(
                    gate_commands,
                    cwd=wt_dir,
                    extra_env={
                        "NYX_BOARD_PROJECT": project_id,
                        "NYX_BOARD_TASK": verified_task_id,
                        "NYX_BOARD_COMMIT": source_sha,
                    },
                )
            finally:
                _run_git(repo_dir, ["worktree", "remove", "--force", str(wt_dir)])

        failed_gates = [g for g in gate_results if g["exit_code"] != 0]
        if failed_gates:
            summary = "; ".join(f"{g['command']} (exit={g['exit_code']})" for g in failed_gates)
            raise GateViolationError(
                f"aw-merge refused by failing project gate(s): {summary}",
                details={"failed_gates": failed_gates},
            )

    if dry_run:
        return {
            "dry_run": True,
            "authorized": True,
            "project_id": project_id,
            "task_id": verified_task_id,
            "source_ref": source_ref,
            "source_sha": source_sha,
            "target_branch": ship_branch,
            "target_sha": target_sha,
            "merge_mode": merge_mode,
            "ship_update_strategy": _ship_strategy(merge_mode, ship_worktree is not None),
            "merge_message": _land_message(client, verified_task_id, merge_message) if merge_mode == "no-ff" else None,
            "touched_paths": touched_paths,
            "deleted_paths": deleted_paths,
            "stage1_verification_id": auth["stage1_verification_id"],
            "stage2_verification_id": auth["stage2_verification_id"],
            "gate_results": gate_results,
        }

    # 7. Atomically advance ship_branch (via ff-merge if checked out, else atomic compare-and-swap update-ref).
    #    --no-ff: first record the "Land" merge commit (tree = the verified tree), then advance to it
    #    the same way, so a checked-out ship worktree stays in step and a racing writer still loses the CAS.
    merge_commit_sha: str | None = None
    new_tip = source_sha
    if merge_mode == "no-ff":
        merge_commit_sha = _make_land_merge(
            repo_dir, target_sha, source_sha, _land_message(client, verified_task_id, merge_message)
        )
        new_tip = merge_commit_sha
    if ship_worktree is not None:
        ff_proc = _run_git(ship_worktree, ["merge", "--ff-only", new_tip])
        if ff_proc.returncode != 0:
            raise GateViolationError(f"git merge --ff-only failed in {ship_worktree}: {ff_proc.stderr.strip()}")
    else:
        upd_proc = _run_git(
            repo_dir, ["update-ref", f"refs/heads/{ship_branch}", new_tip, target_sha]
        )
        if upd_proc.returncode != 0:
            raise GateViolationError(
                f"git update-ref refs/heads/{ship_branch} failed: {upd_proc.stderr.strip()}"
            )

    prev_live_branch_sha: str | None = None
    live_branch_wt: Path | None = None
    prev_live_repo_sha: str | None = None

    def _rollback() -> None:
        # Roll back ship_branch cleanly to target_sha
        if ship_worktree is not None:
            _run_git(ship_worktree, ["reset", "--hard", target_sha])
        else:
            _run_git(repo_dir, ["update-ref", f"refs/heads/{ship_branch}", target_sha, new_tip])
        # Roll back same-repo live_branch if updated
        if prev_live_branch_sha is not None:
            if live_branch_wt is not None:
                _run_git(live_branch_wt, ["reset", "--hard", prev_live_branch_sha])
            else:
                _run_git(repo_dir, ["update-ref", f"refs/heads/{live_branch}", prev_live_branch_sha])
        # Roll back separate live_dir repo if updated
        if live_dir is not None and prev_live_repo_sha is not None:
            _run_git(live_dir, ["reset", "--hard", prev_live_repo_sha])

    sync_local_sha = new_tip
    sync_live_sha: str | None = new_tip if (live_dir is None and live_branch == ship_branch) else None
    sync_github_sha: str | None = None

    try:
        # 8. Live sync (NEVER silently swallowed!)
        if sync_live:
            if live_dir is not None:
                if live_subdir:
                    new_live_sha, prev_live_repo_sha = _sync_live_subdir_repo(
                        repo_dir=repo_dir,
                        source_sha=source_sha,
                        live_dir=live_dir,
                        live_subdir=live_subdir,
                        verified_task_id=verified_task_id,
                        authorized_deleted_paths=deleted_paths,
                    )
                    sync_live_sha = new_live_sha
                else:
                    prev_proc = _run_git(live_dir, ["rev-parse", "--verify", "HEAD"])
                    prev_head = prev_proc.stdout.strip() if prev_proc.returncode == 0 else None
                    fetch_live = _run_git(live_dir, ["fetch", str(repo_dir), ship_branch])
                    if fetch_live.returncode != 0:
                        raise GateViolationError(
                            f"sync_live fetch failed in {live_dir}: {fetch_live.stderr.strip()}"
                        )
                    ff_live = _run_git(live_dir, ["merge", "--ff-only", "FETCH_HEAD"])
                    if ff_live.returncode != 0:
                        raise GateViolationError(
                            f"sync_live merge --ff-only failed in {live_dir}: {ff_live.stderr.strip()}"
                        )
                    prev_live_repo_sha = prev_head
                    sync_live_sha = new_tip
            elif live_branch != ship_branch:
                lb_proc = _run_git(repo_dir, ["rev-parse", "--verify", f"refs/heads/{live_branch}"])
                if lb_proc.returncode != 0:
                    raise GateViolationError(
                        f"sync_live failed: live_branch {live_branch!r} not found in {repo_dir}."
                    )
                lb_old = lb_proc.stdout.strip()
                anc_lb = _run_git(repo_dir, ["merge-base", "--is-ancestor", lb_old, new_tip])
                if anc_lb.returncode != 0:
                    raise GateViolationError(
                        f"sync_live refused: live_branch {live_branch!r} ({lb_old[:12]}) is not an "
                        f"ancestor of {new_tip[:12]}."
                    )
                live_branch_wt = _find_checked_out_branch_worktree(repo_dir, live_branch)
                if live_branch_wt is not None:
                    lb_st = _run_git(live_branch_wt, ["status", "--porcelain"])
                    if lb_st.stdout.strip():
                        raise GateViolationError(
                            f"sync_live refused: live_branch worktree {live_branch_wt} has uncommitted changes."
                        )
                    lb_ff = _run_git(live_branch_wt, ["merge", "--ff-only", new_tip])
                    if lb_ff.returncode != 0:
                        raise GateViolationError(
                            f"sync_live merge --ff-only failed on {live_branch!r}: {lb_ff.stderr.strip()}"
                        )
                else:
                    upd_lb = _run_git(
                        repo_dir, ["update-ref", f"refs/heads/{live_branch}", new_tip, lb_old]
                    )
                    if upd_lb.returncode != 0:
                        raise GateViolationError(
                            f"sync_live update-ref failed on {live_branch!r}: {upd_lb.stderr.strip()}"
                        )
                prev_live_branch_sha = lb_old
                sync_live_sha = new_tip

        # 9. Optional push to remote (will also pass remote pre-receive hook!)
        if push:
            push_env = os.environ.copy()
            if eff_tokens:
                push_env["NYX_BOARD_UNLOCK_TOKENS"] = ",".join(eff_tokens)
            push_proc = subprocess.run(
                ["git", "-C", str(repo_dir), "push", remote_name, f"{ship_branch}:{remote_branch}"],
                capture_output=True,
                text=True,
                env=push_env,
                timeout=60.0,
            )
            if push_proc.returncode != 0:
                raise GateViolationError(
                    f"git push {remote_name} {ship_branch}:{remote_branch} failed "
                    f"(rolled back {ship_branch} to {target_sha[:12]}): {push_proc.stderr.strip()}"
                )
            sync_github_sha = new_tip

        # 10. Mark task LANDED atomically in board.db in the same turn (Rule 12)
        landed_task = client.call(
            "land_task",
            {
                "task_id": verified_task_id,
                "head_agent_id": head_agent_id,
                "landed_commit_sha": source_sha,
                "sync_live_sha": sync_live_sha,
                "sync_local_sha": sync_local_sha,
                "sync_github_sha": sync_github_sha,
                "gate_checks": gate_results or None,
                "unlock_tokens": eff_tokens or None,
            },
        )
    except Exception:
        _rollback()
        raise

    # 11. Self-reconcile and regenerate read-only MASTER-TODO.md / SESSION-BRIEF.md
    reconcile_report = client.call(
        "reconcile_project",
        {"project_id": project_id, "run_health": False, "render_snapshots": True},
    )

    return {
        "dry_run": False,
        "landed": True,
        "project_id": project_id,
        "task": landed_task,
        "merge_mode": merge_mode,
        "ship_update_strategy": _ship_strategy(merge_mode, ship_worktree is not None),
        "landed_commit_sha": source_sha,
        "merge_commit_sha": merge_commit_sha,
        "sync_live_sha": sync_live_sha,
        "sync_local_sha": sync_local_sha,
        "sync_github_sha": sync_github_sha,
        "gate_results": gate_results,
        "reconcile": reconcile_report,
    }
