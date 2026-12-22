"""nyxus-agent-jail: run one AI agent where it can see exactly one project.

    nyxus-agent-jail --project ~/Projects/NAME [options] [--] [COMMAND ...]

The command (default: your shell) runs inside a bubblewrap sandbox whose
filesystem is built from nothing. Only these exist inside it:

    /usr (and the /bin, /lib, /lib64, /sbin links)   read-only
    a short list of files from /etc                   read-only
    /proc, /dev, /tmp, /run, /var                     fresh and private
    the one project folder                            read-write
    the board's socket folder (~/.nyxus/control)      read-only (a socket
                                                      can still be connected)
    the project's board notes folder, if it has one   read-write
    the chosen agent's own config folder              read-write
    the board's own command-line tools                read-only

Everything else is not hidden, it is absent: ~/Documents, ~/.ssh, ~/.gnupg,
~/.nyxus-signing, browser profiles, every other project, and any private
locked path (configured in ~/.config/nyxus-board-32/locked-words.list) give
"No such file or directory".

Options:
    --profile NAME      whose config folder to bind: none (default), claude,
                        codex, gemini, agy, grok, or claude-NAME for another
                        Claude account kept in ~/.claude-NAME
    --rw DIR            one more folder, read-write   (repeatable)
    --ro PATH           one more path, read-only      (repeatable)
    --setenv K=V        set a variable inside         (repeatable)
    --keep-env NAME     pass one variable through     (repeatable)
    --chdir DIR         start here instead of the project folder
    --no-board          no board socket and no board tools inside
    --no-net            no network either
    --allow-outside-vault   let --project live outside ~/Projects
    --print             print the bwrap command line and exit
    --explain           say in plain words what will be visible, and exit

Exit codes: the command's own; 2 for bad usage; 3 when the request is
refused (locked or sensitive path, outside the vault); 4 if bwrap is missing.

Nothing here needs root, and nothing here ever calls sudo.
"""

from __future__ import annotations

import os
import pwd
import re
import shlex
import shutil
import sys

from . import privlocks

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Folders that are never made visible, whatever is asked for. A request for
# one of them, for anything inside one, or for a parent of one, is refused.
SENSITIVE = (
    "Documents", "Pictures", "Downloads", "Videos", "Music", "Desktop",
    ".nyxus-signing", ".gnupg", ".ssh", ".thunderbird",
    ".mozilla", ".zen", ".librewolf", ".config/google-chrome", ".config/chromium",
    ".config/BraveSoftware", ".config/microsoft-edge", ".config/vivaldi",
    ".password-store", ".aws", ".kube", ".docker", ".config/gh", ".config/nyxus",
    ".config/gcloud", ".local/share/keyrings", ".netrc",
)

# What an agent program needs of its own, and nothing of anyone else's.
#   rw:    its config / sign-in folder (it writes sessions and refreshed sign-ins)
#   bins:  its launcher names, looked for in ~/.local/bin and ~/.npm-global/bin
#   env:   variables it needs inside
#   links: a folder its config links into (see _link_targets)
PROFILES: dict[str, dict] = {
    "none": {},
    "claude": {"rw": ["~/.claude", "~/.claude.json"], "bins": ["claude"]},
    "codex": {"rw": ["~/.codex"], "bins": ["codex"]},
    "gemini": {"rw": ["~/.gemini"], "bins": ["gemini"]},
    "agy": {"rw": ["~/.gemini"], "bins": ["agy"]},
    "grok": {"rw": ["~/.grok", "~/.config/grok"], "bins": ["grok"]},
}
_CLAUDE_ACCOUNT = re.compile(r"claude-[a-z0-9][a-z0-9-]{0,30}")
BOARD_BINS = ("nyx-board", "nyx-board-mcp", "nyx-board-wait")

# The controlled /etc: enough to resolve names, verify TLS and start a shell.
ETC_ALLOW = (
    "passwd", "group", "hosts", "nsswitch.conf", "resolv.conf", "localtime", "ld.so.cache",
    "ld.so.conf", "ld.so.conf.d", "ssl", "ca-certificates", "pki", "os-release", "profile",
    "bash.bashrc", "bash.bash_logout", "inputrc", "terminfo", "mime.types", "protocols",
    "services", "gai.conf", "host.conf", "shells", "locale.conf", "gitconfig", "nanorc", "vimrc",
)
ENV_PASS = ("TERM", "COLORTERM", "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TZ", "TERM_PROGRAM",
            "TERM_PROGRAM_VERSION", "NO_COLOR", "NYX_BOARD_HOME", "NYX_BOARD_DB", "NYX_BOARD_SOCKET")


class JailError(Exception):
    """The request is refused. Exit code 3."""


def profile_for(name: str, home: str) -> dict:
    """What a profile makes visible. Raises JailError for a name that means nothing here.

    Claude Code can be signed in to several accounts, each with a config folder of its own. `claude-NAME` is the one
    kept in ~/.claude-NAME, whatever it is called.
    """
    if name in PROFILES:
        return PROFILES[name]
    if _CLAUDE_ACCOUNT.fullmatch(name) and os.path.isdir(os.path.join(home, "." + name)):
        return {"rw": [f"~/.{name}"], "bins": ["claude", name], "links": "~/.claude", "env": {"CLAUDE_CONFIG_DIR": f"~/.{name}"}}
    raise JailError(f"unknown profile {name!r} (have: {', '.join(PROFILES)}, and claude-NAME for a ~/.claude-NAME folder)")


def has_locked(path: str) -> bool:
    return privlocks.is_locked_text(path)


def within(path: str, parent: str) -> bool:
    """Is path the same as parent, or inside it? (plain string comparison of clean paths)"""
    path, parent = os.path.normpath(path), os.path.normpath(parent)
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


def home_dir() -> str:
    h = os.environ.get("HOME") or pwd.getpwuid(os.getuid()).pw_dir
    return os.path.realpath(h)


def vault_dir(home: str) -> str:
    v = os.environ.get("NYXUS_BOARD32_VAULT") or os.path.join(home, "Projects")
    return os.path.realpath(os.path.expanduser(v))


def control_dir(home: str) -> str:
    return os.path.realpath(os.environ.get("NYX_BOARD_HOME") or os.path.join(home, ".nyxus", "control"))


def _expand(p: str, home: str) -> str:
    if p == "~" or p.startswith("~/"):
        p = home + p[1:]
    return os.path.normpath(os.path.abspath(p))


def refusal(real: str, home: str) -> str | None:
    """Why this (already resolved) path may never be made visible, or None."""
    if has_locked(real):
        return "it is a private locked path"
    if real == os.sep or within(home, real):
        return "it would expose the whole home folder"
    for s in SENSITIVE:
        sp = os.path.join(home, s)
        if within(real, sp):
            return f"it is inside a private folder (~/{s})"
        if within(sp, real):
            return f"it contains a private folder (~/{s})"
    return None


class Plan:
    """The mounts of one jail, in the order bwrap will make them."""

    def __init__(self, home: str):
        self.home = home
        self.args: list[str] = []
        self.visible: list[tuple[str, str, str]] = []   # (mode, path, why)
        self._have: set[tuple[str, str]] = set()
        self._tree: list[str] = []                       # folders already bound, for "is it reachable"

    def covered(self, path: str) -> bool:
        return any(within(path, t) for t in self._tree)

    def bind(self, src: str, why: str, rw: bool = False, dest: str | None = None, checked: bool = True) -> bool:
        """Bind an existing path at the same place inside. Returns False if it is not there."""
        if has_locked(src):
            raise JailError(f"refusing to bind {src}: it is a private locked path")
        if not os.path.lexists(src):
            return False
        real = os.path.realpath(src)
        if checked:
            why_not = refusal(real, self.home)
            if why_not:
                raise JailError(f"refusing to bind {src}: {why_not}")
        elif has_locked(real):
            raise JailError(f"refusing to bind {src}: it is a private locked path")
        dest = dest or src
        key = ("rw" if rw else "ro", dest)
        if key in self._have:
            return True
        self._have.add(key)
        self.args += ["--bind" if rw else "--ro-bind", real, dest]
        self.visible.append(("read-write" if rw else "read-only", dest, why))
        if os.path.isdir(real):
            self._tree.append(dest)
            if real != dest:
                self._tree.append(real)
        return True

    def symlink(self, target: str, path: str) -> None:
        if has_locked(target) or has_locked(path):
            raise JailError(f"refusing to link {path}: it is a private locked path")
        key = ("ln", path)
        if key not in self._have:
            self._have.add(key)
            self.args += ["--symlink", target, path]


def _expose_bin(plan: Plan, name: str, home: str, why: str) -> bool:
    """Make one launcher runnable inside, at the path it has outside.

    A plain file is bound as it is. A symlink is recreated as a symlink and
    whatever it finally points at is made reachable read-only: the two
    folders of a zero-install launcher (bin/ beside src/ or beside a
    package folder), the package folder of a node tool, or the one file.
    """
    for d in (os.path.join(home, ".local", "bin"), os.path.join(home, ".npm-global", "bin")):
        path = os.path.join(d, name)
        if os.path.lexists(path):
            break
    else:
        return False
    if not os.path.islink(path):
        return plan.bind(path, why)
    real = os.path.realpath(path)
    if not os.path.exists(real):
        return False
    plan.symlink(os.readlink(path), path)
    if plan.covered(real):
        return True
    parent = os.path.dirname(real)
    base = os.path.dirname(parent)
    if os.path.basename(parent) == "bin" and os.path.isdir(os.path.join(base, "src")):
        plan.bind(parent, why)
        plan.bind(os.path.join(base, "src"), why)
    elif os.path.basename(parent) == "bin" and os.path.isdir(os.path.join(base, "nyxus_board32")):
        plan.bind(parent, why)
        plan.bind(os.path.join(base, "nyxus_board32"), why)
    elif "/node_modules/" in real:
        head, _, tail = real.partition("/node_modules/")
        parts = tail.split(os.sep)
        pkg = os.path.join(head, "node_modules", *parts[: 2 if parts[0].startswith("@") else 1])
        plan.bind(pkg, why)
    else:
        plan.bind(real, why)
    return True


def _link_targets(plan: Plan, cfg_dir: str, family: str, why: str) -> None:
    """A second account's folder shares pieces of the first by symlink
    (settings, skills, session history). Bind just those pieces: folders
    read-write, single files read-only (a bound file cannot be replaced)."""
    try:
        names = sorted(os.listdir(cfg_dir))
    except OSError:
        return
    for n in names:
        p = os.path.join(cfg_dir, n)
        if not os.path.islink(p):
            continue
        real = os.path.realpath(p)
        if within(real, family) and real != family and os.path.exists(real) and not has_locked(real):
            plan.bind(real, why, rw=os.path.isdir(real), checked=False)


def build(project: str, command: list[str], *, profile: str = "none", rw: tuple = (), ro: tuple = (),
          setenv: dict | None = None, keep_env: tuple = (), chdir: str | None = None, board: bool = True,
          net: bool = True, allow_outside_vault: bool = False, bwrap: str = "bwrap") -> tuple[list[str], Plan]:
    """The bwrap command line for one jailed run. Raises JailError to refuse."""
    home = home_dir()
    vault = vault_dir(home)
    prof = profile_for(profile, home)

    # ── the one project ──────────────────────────────────────────────
    if has_locked(project):
        raise JailError(f"refusing {project}: it is a private locked path; no agent is launched there")
    given = _expand(project, home)
    real = os.path.realpath(given)
    if has_locked(real):
        raise JailError(f"refusing {project}: it points into a private locked path")
    if not os.path.isdir(real):
        raise JailError(f"{project} is not a folder")
    why_not = refusal(real, home)
    if why_not:
        raise JailError(f"refusing {project}: {why_not}")
    if within(vault, real):
        raise JailError(f"refusing {project}: it would expose every project in the vault")
    if not (within(given, vault) and given != vault) and not allow_outside_vault:
        raise JailError(f"refusing {project}: it is outside the Projects vault ({vault}). "
                        "Move it into the vault, or pass --allow-outside-vault.")

    plan = Plan(home)
    a = plan.args
    a += ["--die-with-parent", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try",
          "--hostname", "nyxus-jail"]
    if not net:
        a += ["--unshare-net"]
    try:
        with open("/proc/sys/dev/tty/legacy_tiocsti") as f:
            if f.read().strip() == "1":
                a += ["--new-session"]   # this kernel still lets a program type into its terminal
    except OSError:
        pass

    # ── the system, read-only ────────────────────────────────────────
    a += ["--ro-bind", "/usr", "/usr"]
    for d in ("/bin", "/sbin", "/lib", "/lib64"):
        if os.path.islink(d):
            a += ["--symlink", os.readlink(d), d]
        elif os.path.isdir(d):
            a += ["--ro-bind", d, d]
    a += ["--proc", "/proc", "--dev", "/dev", "--perms", "1777", "--tmpfs", "/tmp",
          "--tmpfs", "/run", "--tmpfs", "/var", "--perms", "1777", "--tmpfs", "/var/tmp", "--tmpfs", "/etc"]
    for name in ETC_ALLOW:
        src = os.path.join("/etc", name)
        if os.path.exists(src):
            a += ["--ro-bind", os.path.realpath(src), src]
    a += ["--remount-ro", "/etc"]   # the list above is all of /etc there will ever be
    plan.visible.append(("read-only", "/usr, /bin, /lib, /lib64, /sbin", "the system"))
    plan.visible.append(("read-only", "/etc (a short list: names, certificates, shell)", "the system"))
    plan.visible.append(("private", "/proc, /dev, /tmp, /run, /var", "fresh, empty, gone afterwards"))

    # ── home: empty, then the few things that belong in it ───────────
    a += ["--dir", home]
    plan.bind(real, "the project", rw=True)
    if given != real:
        plan.symlink(real, given)
    # The board's folder goes in before the extras: a later mount sits on
    # top of an earlier one, and the project's notes folder (--rw) lives
    # inside the read-only board folder.
    if board:
        ctl = control_dir(home)
        if os.path.isdir(ctl):
            plan.bind(ctl, "the board's socket (read-only: it can be connected, not edited)", checked=False)
    for extra in ro:
        e = _expand(extra, home)
        if not plan.bind(e, "extra path (--ro)"):
            raise JailError(f"--ro {extra}: no such path")
    for extra in rw:
        e = _expand(extra, home)
        if not plan.bind(e, "extra folder (--rw)", rw=True):
            raise JailError(f"--rw {extra}: no such folder")

    env = {"HOME": home, "USER": pwd.getpwuid(os.getuid()).pw_name, "SHELL": "/bin/bash",
           "PATH": f"{home}/.local/bin:{home}/.npm-global/bin:/usr/local/bin:/usr/bin",
           "NYXUS_JAIL": "1", "NYXUS_JAIL_PROJECT": given, "NYX_BOARD_NO_AUTOSTART": "1"}
    env["LOGNAME"] = env["USER"]
    for k in (*ENV_PASS, *keep_env):
        if k in os.environ:
            env[k] = os.environ[k]

    for p in prof.get("rw", ()):
        plan.bind(_expand(p, home), f"{profile}'s own config and sign-in", rw=True, checked=False)
    if prof.get("links"):
        _link_targets(plan, _expand(prof["rw"][0], home), _expand(prof["links"], home),
                      f"shared with {profile} by symlink")
    for b in prof.get("bins", ()):
        _expose_bin(plan, b, home, f"the {profile} program")
    for k, v in (prof.get("env") or {}).items():
        env[k] = _expand(v, home) if v.startswith("~") else v

    if board:
        for b in BOARD_BINS:
            _expose_bin(plan, b, home, "the board's command-line tools")
        # This board's own helpers (nyxus-wake, the status-line collector).
        for sub in ("bin", "nyxus_board32"):
            p = os.path.join(ROOT, sub)
            if os.path.isdir(p) and not plan.covered(p) and not has_locked(p):
                plan.bind(p, "this board's helper tools", checked=False)
        rt = os.environ.get("XDG_RUNTIME_DIR")
        if rt:
            sl = os.path.join(rt, "nyxus-board-32", "statusline")
            if os.path.isdir(sl):
                plan.bind(sl, "live context readings for the board", rw=True, checked=False)
                env["XDG_RUNTIME_DIR"] = rt
        state = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(home, ".local", "state"),
                             "nyxus-board-32", "wake")
        if os.path.isdir(state):
            plan.bind(state, "wake-ups from the board", checked=False)

    for k, v in (setenv or {}).items():
        env[k] = v
    a += ["--clearenv"]
    for k in sorted(env):
        a += ["--setenv", k, env[k]]
    start = _expand(chdir, home) if chdir else given
    if not (within(start, given) or within(start, real) or plan.covered(start)):
        raise JailError(f"--chdir {chdir}: that folder is not visible inside the jail")
    a += ["--chdir", start, "--"]
    return [bwrap, *a, *(command or ["/bin/bash"])], plan


def explain(plan: Plan, project: str) -> str:
    lines = [f"Jail for {project}", "", "Visible inside:"]
    w = max(len(m) for m, _, _ in plan.visible)
    for mode, path, why in plan.visible:
        lines.append(f"  {mode:<{w}}  {path}   ({why})")
    lines += ["", "Everything else does not exist inside: ~/Documents, ~/Pictures, ~/Downloads, ~/Videos, ~/Music,",
              "~/Desktop, ~/.ssh, ~/.gnupg, ~/.nyxus-signing, browser profiles, every other project, and any",
              "path matching your private lock list (~/.config/nyxus-board-32/locked-words.list)."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    opt = {"project": None, "profile": "none", "rw": [], "ro": [], "setenv": {}, "keep": [], "chdir": None,
           "board": True, "net": True, "outside": False, "print": False, "explain": False}
    cmd: list[str] = []
    i = 0

    def value(flag: str) -> str:
        nonlocal i
        if i + 1 >= len(argv):
            print(f"nyxus-agent-jail: {flag} needs a value", file=sys.stderr)
            raise SystemExit(2)
        i += 1
        return argv[i]

    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            cmd = argv[i + 1:]
            break
        if arg in ("-h", "--help"):
            print(__doc__.strip())
            return 0
        if arg == "--project":
            opt["project"] = value(arg)
        elif arg == "--profile":
            opt["profile"] = value(arg)
        elif arg == "--rw":
            opt["rw"].append(value(arg))
        elif arg == "--ro":
            opt["ro"].append(value(arg))
        elif arg == "--chdir":
            opt["chdir"] = value(arg)
        elif arg == "--setenv":
            k, sep, v = value(arg).partition("=")
            if not sep or not k:
                print("nyxus-agent-jail: --setenv takes NAME=VALUE", file=sys.stderr)
                return 2
            opt["setenv"][k] = v
        elif arg == "--keep-env":
            opt["keep"].append(value(arg))
        elif arg == "--no-board":
            opt["board"] = False
        elif arg == "--no-net":
            opt["net"] = False
        elif arg == "--allow-outside-vault":
            opt["outside"] = True
        elif arg == "--print":
            opt["print"] = True
        elif arg == "--explain":
            opt["explain"] = True
        elif arg.startswith("-"):
            print(f"nyxus-agent-jail: unknown option {arg} (see --help)", file=sys.stderr)
            return 2
        else:
            cmd = argv[i:]
            break
        i += 1
    if not opt["project"]:
        print("nyxus-agent-jail: --project DIR is required (see --help)", file=sys.stderr)
        return 2
    bwrap = os.environ.get("NYXUS_BOARD32_BWRAP") or shutil.which("bwrap") or "/usr/bin/bwrap"
    try:
        full, plan = build(opt["project"], cmd, profile=opt["profile"], rw=tuple(opt["rw"]), ro=tuple(opt["ro"]),
                           setenv=opt["setenv"], keep_env=tuple(opt["keep"]), chdir=opt["chdir"],
                           board=opt["board"], net=opt["net"], allow_outside_vault=opt["outside"], bwrap=bwrap)
    except JailError as e:
        print(f"nyxus-agent-jail: {e}", file=sys.stderr)
        return 3
    if opt["explain"]:
        print(explain(plan, opt["project"]))
        return 0
    if opt["print"]:
        print(shlex.join(full))
        return 0
    if not os.access(bwrap, os.X_OK):
        print(f"nyxus-agent-jail: bubblewrap not found at {bwrap}; nothing was run", file=sys.stderr)
        return 4
    os.execv(bwrap, full)
    return 4  # not reached


if __name__ == "__main__":
    sys.exit(main())
