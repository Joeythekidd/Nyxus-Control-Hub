#!/usr/bin/env bash
# install.sh: the Nyxus Control Hub drop-in installer.
#
#   ./install.sh                      install into ~/.local (commands in ~/.local/bin)
#   ./install.sh --prefix DIR         install somewhere else (commands in DIR/bin)
#   ./install.sh --check              what is installed, and what to run next
#   ./install.sh --uninstall          remove exactly what this installer created
#   ./install.sh --help               every option
#
# No sudo, no network, no compiler: the board engine, the cockpit and the
# phone companion are Python 3 standard library only. Nothing here touches
# your board data (~/.nyxus) or your settings (~/.config, ~/.claude).
#
# Runs on Linux and macOS with the stock bash (3.2 or newer).

set -euo pipefail

PROG="install.sh"
MIN_PY_MAJOR=3
MIN_PY_MINOR=11
MARKER_NAME=".nyxus-control-hub-install"
MANIFEST_NAME="installed-commands.txt"

# Payload copied into <prefix>/share/nyxus-control-hub (copy mode).
PAYLOAD_ITEMS="engine bin nyxus_board32 scripts share examples LICENSE README.md"

# Command name -> path inside the payload. nyxus-pocket is a small wrapper the
# installer writes itself (libexec/), because it is `nyxus-board-32 --pocket`.
COMMANDS="
nyx-board:engine/bin/nyx-board
nyx-board-mcp:engine/bin/nyx-board-mcp
nyx-board-wait:engine/bin/nyx-board-wait
nyx-board-daemon:engine/bin/nyx-board-daemon
nyx-board-gate:engine/bin/nyx-board-gate
nyx-board-ui:engine/bin/nyx-board-ui
nyx-board-ui-toggle:engine/bin/nyx-board-ui-toggle
nyxus-board-32:bin/nyxus-board-32
nyxus-statusline:bin/nyxus-statusline
nyxus-pocket:libexec/nyxus-pocket
nyx-hub-init:bin/nyx-hub-init
"

usage() {
    cat <<'EOF'
Usage: ./install.sh [options]

Install the Nyxus Control Hub (nyx-board control plane + 32" Cockpit + Pocket)
for the current user. No sudo, no network.

Options:
  --prefix DIR     install root (default: ~/.local). Files go to
                   DIR/share/nyxus-control-hub, commands to DIR/bin.
  --bin-dir DIR    where the commands are linked (default: PREFIX/bin)
  --link           developer mode: link the commands to this checkout instead
                   of copying it (edits here take effect at once; keep the
                   checkout where it is)
  --no-venv        stdlib only, nothing downloaded (the default)
  --with-tui       also create PREFIX/share/nyxus-control-hub/venv and pip
                   install Textual into it for `nyx-board ui` (needs network;
                   alias: --venv). Skip it if `python3 -c "import textual"`
                   already works.
  --python PY      Python 3.11+ interpreter to check and to build the venv with
                   (default: python3)
  --force          if a command name is already taken by something this
                   installer did not create, move it aside as
                   NAME.bak-<timestamp> instead of stopping
  --dry-run        print what would happen; change nothing
  --check          report what is installed and the next steps; change nothing
  --uninstall      remove the commands and the install folder this installer
                   created. Board data (~/.nyxus) and settings are kept.
  -h, --help       this help

After installing:
  cd /path/to/your/repo && nyx-hub-init     register the repo on your board
  nyxus-board-32 --here                     open the Cockpit in this terminal
  nyx-board gate hooks --harness claude-code    write-gate hook block to paste
EOF
}

die() { printf '%s: error: %s\n' "$PROG" "$*" >&2; exit 1; }
say() { printf '%s\n' "$*"; }
step() { printf '  %s\n' "$*"; }

# Absolute path of a directory that may not exist yet (no readlink -f on old macOS).
abs_dir() {
    local d="$1"
    case "$d" in
        "~") d="$HOME" ;;
        "~/"*) d="$HOME/${d#\~/}" ;;
    esac
    case "$d" in
        /*) ;;
        *) d="$(pwd -P)/$d" ;;
    esac
    # Normalise the part that exists, keep the rest as written.
    local head="$d" tail=""
    while [ ! -d "$head" ]; do
        tail="/$(basename -- "$head")$tail"
        head="$(dirname -- "$head")"
    done
    printf '%s%s\n' "$(cd -P -- "$head" && pwd -P)" "$tail"
}

# Where a symlink points, as an absolute path (one hop; enough for our links).
link_target() {
    local l="$1" t
    t="$(readlink -- "$l")" || return 1
    case "$t" in
        /*) printf '%s\n' "$t" ;;
        *) printf '%s/%s\n' "$(cd -P -- "$(dirname -- "$l")" && pwd -P)" "$t" ;;
    esac
}

SRC_DIR="$(cd -P -- "$(dirname -- "$0")" && pwd -P)"
PREFIX=""
BIN_DIR=""
MODE="install"
LINK=0
WITH_TUI=0
FORCE=0
DRY=0
PY="python3"

while [ $# -gt 0 ]; do
    case "$1" in
        --prefix) [ $# -ge 2 ] || die "--prefix needs a directory"; PREFIX="$2"; shift 2 ;;
        --prefix=*) PREFIX="${1#*=}"; shift ;;
        --bin-dir) [ $# -ge 2 ] || die "--bin-dir needs a directory"; BIN_DIR="$2"; shift 2 ;;
        --bin-dir=*) BIN_DIR="${1#*=}"; shift ;;
        --python) [ $# -ge 2 ] || die "--python needs an interpreter"; PY="$2"; shift 2 ;;
        --python=*) PY="${1#*=}"; shift ;;
        --link) LINK=1; shift ;;
        --no-venv) WITH_TUI=0; shift ;;
        --with-tui|--venv) WITH_TUI=1; shift ;;
        --force) FORCE=1; shift ;;
        --dry-run) DRY=1; shift ;;
        --check) MODE="check"; shift ;;
        --uninstall) MODE="uninstall"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "unknown option: $1" ;;
    esac
done

[ -n "${HOME:-}" ] || die "HOME is not set"
[ "$(id -u)" != "0" ] || die "do not run this as root: it installs for your own user, no sudo needed"

PREFIX="$(abs_dir "${PREFIX:-$HOME/.local}")"
SHARE="$PREFIX/share/nyxus-control-hub"
MARKER="$SHARE/$MARKER_NAME"
MANIFEST="$SHARE/$MANIFEST_NAME"

# For --check / --uninstall, an existing install remembers its bin dir.
marker_value() {
    [ -f "$MARKER" ] || return 1
    sed -n "s/^$1=//p" "$MARKER" | head -n 1
}
if [ -z "$BIN_DIR" ] && [ "$MODE" != "install" ]; then
    BIN_DIR="$(marker_value bin_dir || true)"
fi
BIN_DIR="$(abs_dir "${BIN_DIR:-$PREFIX/bin}")"

run() {
    if [ "$DRY" = 1 ]; then
        printf '  [dry-run]'; printf ' %q' "$@"; printf '\n'
    else
        "$@"
    fi
}

python_ok() {
    command -v "$PY" >/dev/null || return 1
    "$PY" -c "import sys; sys.exit(0 if sys.version_info >= ($MIN_PY_MAJOR, $MIN_PY_MINOR) else 1)"
}

# Is this path (a symlink in BIN_DIR) one of ours?
is_ours() {
    local p="$1" t
    [ -L "$p" ] || return 1
    t="$(link_target "$p")" || return 1
    case "$t" in
        "$SHARE"/*) return 0 ;;
    esac
    local src
    src="$(marker_value source_dir || true)"
    if [ -n "$src" ]; then
        case "$t" in "$src"/*) return 0 ;; esac
    fi
    return 1
}

path_has_bin_dir() {
    case ":${PATH:-}:" in *":$BIN_DIR:"*) return 0 ;; esac
    return 1
}

next_steps() {
    if ! path_has_bin_dir; then
        say ""
        say "$BIN_DIR is not on your PATH. Add it (and put the line in your shell profile):"
        say "  export PATH=\"$BIN_DIR:\$PATH\""
    fi
    say ""
    say "Next steps:"
    say "  cd /path/to/your/repo && nyx-hub-init     # register the repo on your local board"
    say "  nyxus-board-32 --here                     # the Cockpit, in this terminal (Q quits)"
    say "  nyx-board gate hooks --harness claude-code    # write-gate hook block (or: --harness all)"
    say "  nyx-board boot --project <your-project>   # the session brief every agent starts from"
    say "Board data lives in ~/.nyxus/control (override with NYX_BOARD_HOME)."
}

# ── check ────────────────────────────────────────────────────────────────
do_check() {
    local bad=0 name rel dest
    say "Nyxus Control Hub: install check"
    say "  prefix   $PREFIX"
    say "  bin dir  $BIN_DIR"
    if [ -f "$MARKER" ]; then
        say "  install  $SHARE ($(marker_value mode || echo unknown) mode, from $(marker_value source_dir || echo '?'))"
    else
        say "  install  not found at $SHARE"
        bad=1
    fi
    if python_ok; then
        say "  python   $("$PY" -c 'import sys; print(sys.version.split()[0])') ($PY)"
    else
        say "  python   MISSING: need Python $MIN_PY_MAJOR.$MIN_PY_MINOR+ as '$PY'"
        bad=1
    fi
    for entry in $COMMANDS; do
        name="${entry%%:*}"; rel="${entry#*:}"
        dest="$BIN_DIR/$name"
        if is_ours "$dest" && [ -e "$dest" ]; then
            step "ok       $name -> $(link_target "$dest")"
        elif [ -L "$dest" ] && ! [ -e "$dest" ]; then
            step "BROKEN   $name (dangling link)"; bad=1
        elif [ -e "$dest" ]; then
            step "OTHER    $name is something this installer did not create"; bad=1
        else
            step "missing  $name"; bad=1
        fi
    done
    if [ -x "$BIN_DIR/nyx-board" ]; then
        if "$BIN_DIR/nyx-board" daemon status >/dev/null; then
            step "board    nyx-board answers ($("$BIN_DIR/nyx-board" --json daemon status | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print("daemon running" if d.get("running") else "daemon not started yet; it starts on first use")'))"
        else
            step "board    nyx-board daemon status failed (see the error above)"; bad=1
        fi
    fi
    next_steps
    return "$bad"
}

# ── uninstall ────────────────────────────────────────────────────────────
do_uninstall() {
    if [ ! -f "$MARKER" ]; then
        say "Nothing to uninstall: no Nyxus Control Hub install at $SHARE."
        return 0
    fi
    say "Uninstalling Nyxus Control Hub from $PREFIX"
    say "  (a board daemon started from this install keeps running until you stop it: nyx-board daemon stop)"
    local p removed=0 kept=0
    if [ -f "$MANIFEST" ]; then
        while IFS= read -r p; do
            [ -n "$p" ] || continue
            if is_ours "$p"; then
                run rm -f -- "$p"; step "removed  $p"; removed=$((removed + 1))
            elif [ -e "$p" ] || [ -L "$p" ]; then
                step "kept     $p (no longer points into this install)"; kept=$((kept + 1))
            fi
        done < "$MANIFEST"
    fi
    # Remove the install folder only: it is ours (the marker proves it).
    case "$SHARE" in
        */share/nyxus-control-hub) run rm -rf -- "$SHARE"; step "removed  $SHARE" ;;
        *) die "refusing to remove unexpected path $SHARE" ;;
    esac
    if [ "$kept" -gt 0 ]; then
        say "Done: $removed command(s) removed, $kept left alone. Board data in ~/.nyxus and your settings were not touched."
    else
        say "Done: $removed command(s) removed. Board data in ~/.nyxus and your settings were not touched."
    fi
}

# ── install ──────────────────────────────────────────────────────────────
write_pocket_wrapper() {
    local dest="$1" cockpit="$2"
    if [ "$DRY" = 1 ]; then
        step "[dry-run] write $dest (runs: $cockpit --pocket ...)"
        return 0
    fi
    mkdir -p -- "$(dirname -- "$dest")"
    cat > "$dest" <<EOF
#!/bin/sh
# nyxus-pocket: Nyxus Pocket, the phone companion of the Nyxus Control Hub.
# Written by install.sh; it is \`nyxus-board-32 --pocket\`. Set a PIN first with
# \`nyxus-board-32 --pocket-setup\`. It listens on 127.0.0.1 only.
exec "$cockpit" --pocket "\$@"
EOF
    chmod 0755 "$dest"
}

copy_payload() {
    local item stage
    stage="$SHARE/.staging.$$"
    run mkdir -p -- "$stage"
    # tar is on every Linux and macOS and both flavours take --exclude.
    if [ "$DRY" = 1 ]; then
        step "[dry-run] copy $PAYLOAD_ITEMS -> $SHARE (without caches, venvs or demo data)"
    else
        # shellcheck disable=SC2086  # PAYLOAD_ITEMS is a fixed word list
        (cd "$SRC_DIR" && tar -cf - \
            --exclude='__pycache__' --exclude='*.pyc' --exclude='.pytest_cache' \
            --exclude='.venv' --exclude='.nyxus-dev' --exclude='engine/tests' \
            $PAYLOAD_ITEMS) | (cd "$stage" && tar -xf -)
    fi
    for item in $PAYLOAD_ITEMS; do
        run rm -rf -- "${SHARE:?}/$item"
        run mv -- "$stage/$item" "$SHARE/$item"
    done
    run rmdir -- "$stage"
}

do_install() {
    python_ok || die "need Python $MIN_PY_MAJOR.$MIN_PY_MINOR or newer as '$PY' (try --python /path/to/python3.11+)"
    command -v git >/dev/null || say "note: git was not found; nyx-hub-init needs it to register repos."
    for item in $PAYLOAD_ITEMS; do
        [ -e "$SRC_DIR/$item" ] || die "this does not look like a Nyxus Control Hub checkout: $SRC_DIR/$item is missing"
    done
    if [ -f "$MARKER" ] && [ "$(marker_value bin_dir || true)" != "$BIN_DIR" ]; then
        die "already installed with bin dir $(marker_value bin_dir); run --uninstall first to move it to $BIN_DIR"
    fi

    local root name rel dest target conflicts="" stamp
    if [ "$LINK" = 1 ]; then root="$SRC_DIR"; else root="$SHARE"; fi
    stamp="$(date +%Y%m%d-%H%M%S)"

    # Refuse to clobber anything we did not create (before changing a thing).
    for entry in $COMMANDS; do
        name="${entry%%:*}"
        dest="$BIN_DIR/$name"
        if { [ -e "$dest" ] || [ -L "$dest" ]; } && ! is_ours "$dest"; then
            conflicts="$conflicts $name"
        fi
    done
    if [ -n "$conflicts" ] && [ "$FORCE" != 1 ]; then
        say "These command names in $BIN_DIR belong to something else:"
        for name in $conflicts; do step "$BIN_DIR/$name"; done
        die "nothing was changed. Use another --bin-dir, or --force to move them aside as NAME.bak-$stamp"
    fi

    say "Installing Nyxus Control Hub ($([ "$LINK" = 1 ] && echo "linked to $SRC_DIR" || echo "copied to $SHARE"))"
    run mkdir -p -- "$SHARE" "$BIN_DIR"
    if [ "$LINK" != 1 ]; then
        copy_payload
    fi
    write_pocket_wrapper "$SHARE/libexec/nyxus-pocket" "$root/bin/nyxus-board-32"

    local manifest_tmp="$SHARE/.manifest.$$"
    [ "$DRY" = 1 ] || : > "$manifest_tmp"
    for entry in $COMMANDS; do
        name="${entry%%:*}"; rel="${entry#*:}"
        dest="$BIN_DIR/$name"
        case "$rel" in
            libexec/*) target="$SHARE/$rel" ;;
            *) target="$root/$rel" ;;
        esac
        [ "$DRY" = 1 ] || [ -f "$target" ] || die "missing $target"
        if { [ -e "$dest" ] || [ -L "$dest" ]; } && ! is_ours "$dest"; then
            run mv -- "$dest" "$dest.bak-$stamp"
            step "moved aside  $dest -> $dest.bak-$stamp"
        fi
        run ln -sfn -- "$target" "$dest"
        step "linked  $name -> $target"
        [ "$DRY" = 1 ] || printf '%s\n' "$dest" >> "$manifest_tmp"
    done

    if [ "$WITH_TUI" = 1 ]; then
        if [ "$LINK" = 1 ]; then
            say "note: --with-tui puts the venv in $SHARE/venv; in --link mode point the TUI at it with"
            say "      NYX_BOARD_UI_PYTHON=$SHARE/venv/bin/python"
        fi
        run "$PY" -m venv "$SHARE/venv"
        run "$SHARE/venv/bin/python" -m pip install --quiet "textual>=1.0"
        step "venv    $SHARE/venv (Textual for nyx-board ui)"
    fi

    if [ "$DRY" != 1 ]; then
        mv -- "$manifest_tmp" "$MANIFEST"
        local commit="unknown"
        if [ -e "$SRC_DIR/.git" ] && command -v git >/dev/null; then
            commit="$(git -C "$SRC_DIR" rev-parse --short HEAD || echo unknown)"
        fi
        {
            printf 'mode=%s\n' "$([ "$LINK" = 1 ] && echo link || echo copy)"
            printf 'source_dir=%s\n' "$SRC_DIR"
            printf 'bin_dir=%s\n' "$BIN_DIR"
            printf 'installed_at=%s\n' "$stamp"
            printf 'commit=%s\n' "$commit"
        } > "$MARKER"
        # Smoke test: the engine and the cockpit both start (stdout only is hidden).
        "$BIN_DIR/nyx-board" --help > /dev/null || die "installed nyx-board does not start"
        "$BIN_DIR/nyxus-board-32" --help > /dev/null || die "installed nyxus-board-32 does not start"
        "$BIN_DIR/nyx-hub-init" --help > /dev/null || die "installed nyx-hub-init does not start"
        say "Installed. Smoke test passed (nyx-board, nyxus-board-32, nyx-hub-init all start)."
    else
        say "Dry run: nothing was changed."
    fi
    next_steps
}

case "$MODE" in
    check) do_check ;;
    uninstall) do_uninstall ;;
    install) do_install ;;
esac
