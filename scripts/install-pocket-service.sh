#!/usr/bin/env bash
# install-pocket-service.sh: install or undo the Nyxus Pocket systemd user service.
#
# Unprivileged user installer (refuses to run as root). Dry-run is the default.
#
#   ./scripts/install-pocket-service.sh                 print plan, change nothing (same as --dry-run)
#   ./scripts/install-pocket-service.sh --dry-run       print plan, change nothing
#   ./scripts/install-pocket-service.sh --apply         install unit, daemon-reload, enable --now
#   ./scripts/install-pocket-service.sh --undo          disable/stop, restore backup or remove unit
#   ./scripts/install-pocket-service.sh --status        show current unit and backup status
#
# Options:
#   --no-systemctl   skip systemctl --user calls (for isolated tests or offline staging)
#   -h, --help       show this help message
#
# Exit codes:
#   0  done / plan printed
#   1  failed while applying or undoing
#   2  usage error
#   3  refused (running as root, unset HOME, or missing source unit)

set -euo pipefail

MODE="dry-run"
NO_SYSTEMCTL=0

die() {
    printf 'REFUSED: %s\n' "$*" >&2
    exit 3
}

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

say() {
    printf '%s\n' "$*"
}

usage() {
    cat <<'EOF'
install-pocket-service.sh — reversible installer for nyxus-pocket.service (systemd user unit)

Usage:
  install-pocket-service.sh [--dry-run] [--no-systemctl]
  install-pocket-service.sh --apply [--no-systemctl]
  install-pocket-service.sh --undo [--no-systemctl]
  install-pocket-service.sh --status [--no-systemctl]
  install-pocket-service.sh -h | --help

Modes:
  --dry-run        Default. Print exact actions without modifying any files or services.
  --apply          Install share/nyxus-pocket.service into
                   ${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/nyxus-pocket.service
                   (saving a timestamped backup if an existing unit differs), then
                   run systemctl --user daemon-reload and enable --now.
  --undo           Disable/stop the user unit, restore the latest backup if one exists
                   (or remove the installed unit otherwise), and reload systemd --user.
  --status         Show whether the unit is installed, matches source, and any backups.

Options:
  --no-systemctl   Skip all systemctl --user invocations (useful for isolated testing).
  -h, --help       Show this help text and exit 0.

Notes:
  - Must be run as a normal unprivileged user (refuses root with exit 3).
  - Nyxus Pocket listens strictly on 127.0.0.1:8377 and requires a configured PIN
    in ~/.config/nyxus-board-32/pocket.json (run: nyxus-board-32 --pocket-setup).
EOF
    exit "${1:-2}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run)      MODE="dry-run" ;;
        --apply)        MODE="apply" ;;
        --undo)         MODE="undo" ;;
        --status)       MODE="status" ;;
        --no-systemctl) NO_SYSTEMCTL=1 ;;
        -h|--help)      usage 0 ;;
        *)
            printf 'unknown option: %s\n\n' "$1" >&2
            usage 2
            ;;
    esac
    shift
done

if [ "${EUID:-$(id -u)}" -eq 0 ]; then
    die "do not run as root; nyxus-pocket.service is a per-user systemd service"
fi

if [ -z "${HOME:-}" ]; then
    die "HOME is not set"
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
UNIT_NAME="nyxus-pocket.service"
SRC_UNIT="$REPO_ROOT/share/$UNIT_NAME"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
DEST_DIR="$CONFIG_HOME/systemd/user"
DEST_UNIT="$DEST_DIR/$UNIT_NAME"
BACKUP_PREFIX="$DEST_UNIT.bak-"
POCKET_CFG="$CONFIG_HOME/nyxus-board-32/pocket.json"

if [ ! -f "$SRC_UNIT" ]; then
    die "source unit not found: $SRC_UNIT"
fi

BACKUPS=()
collect_backups() {
    local old_lc="${LC_ALL-}"
    local had_lc=0
    local was_nullglob=0
    if [ "${LC_ALL+set}" = "set" ]; then
        had_lc=1
    fi
    if shopt -q nullglob; then
        was_nullglob=1
    else
        shopt -s nullglob
    fi
    LC_ALL=C
    BACKUPS=( "${BACKUP_PREFIX}"* )
    if [ "$had_lc" -eq 1 ]; then
        LC_ALL="$old_lc"
    else
        unset LC_ALL
    fi
    if [ "$was_nullglob" -eq 0 ]; then
        shopt -u nullglob
    fi
}

next_backup_path() {
    local stamp base candidate n
    stamp="$(date +%Y%m%d-%H%M%S)"
    base="${BACKUP_PREFIX}${stamp}"
    candidate="$base"
    if [ -e "$candidate" ]; then
        n=1
        while :; do
            candidate="$(printf '%s.%03d' "$base" "$n")"
            if [ ! -e "$candidate" ]; then
                break
            fi
            n=$((n + 1))
        done
    fi
    printf '%s' "$candidate"
}

run_systemctl() {
    if ! command -v systemctl >/dev/null 2>&1; then
        fail "systemctl not found in PATH (pass --no-systemctl to manage the unit file only)"
    fi
    printf '  +'
    printf ' %q' systemctl --user "$@"
    printf '\n'
    systemctl --user "$@"
}

do_dry_run() {
    local backup_path
    say "DRY RUN: no files or services will be changed."
    say "  source : $SRC_UNIT"
    say "  target : $DEST_UNIT"
    if [ ! -d "$DEST_DIR" ]; then
        printf '  would run: mkdir -p -- %q\n' "$DEST_DIR"
    fi
    if [ -f "$DEST_UNIT" ]; then
        if cmp -s -- "$SRC_UNIT" "$DEST_UNIT"; then
            say "  unit file already matches source (no backup or overwrite needed)"
        else
            backup_path="$(next_backup_path)"
            printf '  would run: cp -p -- %q %q\n' "$DEST_UNIT" "$backup_path"
            printf '  would run: install -m 0644 -- %q %q\n' "$SRC_UNIT" "$DEST_UNIT"
        fi
    else
        printf '  would run: install -m 0644 -- %q %q\n' "$SRC_UNIT" "$DEST_UNIT"
    fi
    if [ "$NO_SYSTEMCTL" -eq 1 ]; then
        say "  would skip systemctl --user (--no-systemctl)"
    else
        printf '  would run: systemctl --user daemon-reload\n'
        printf '  would run: systemctl --user enable --now %q\n' "$UNIT_NAME"
    fi
    if [ ! -f "$POCKET_CFG" ]; then
        say "  note: $POCKET_CFG does not exist yet; run 'nyxus-board-32 --pocket-setup' to set a PIN."
    fi
    say "To apply: $0 --apply"
}

do_apply() {
    local backup_path
    say "Installing $UNIT_NAME -> $DEST_UNIT"
    mkdir -p -- "$DEST_DIR"
    if [ -f "$DEST_UNIT" ]; then
        if cmp -s -- "$SRC_UNIT" "$DEST_UNIT"; then
            chmod 0644 -- "$DEST_UNIT"
            say "  unit file already up to date (idempotent)"
        else
            backup_path="$(next_backup_path)"
            cp -p -- "$DEST_UNIT" "$backup_path"
            say "  saved backup: $backup_path"
            install -m 0644 -- "$SRC_UNIT" "$DEST_UNIT"
            say "  updated unit: $DEST_UNIT (mode 0644)"
        fi
    else
        install -m 0644 -- "$SRC_UNIT" "$DEST_UNIT"
        say "  installed unit: $DEST_UNIT (mode 0644)"
    fi

    if [ "$NO_SYSTEMCTL" -eq 1 ]; then
        say "  skipped systemctl --user (--no-systemctl)"
    else
        run_systemctl daemon-reload
        run_systemctl enable --now "$UNIT_NAME"
    fi

    if [ ! -f "$POCKET_CFG" ]; then
        say "  note: $POCKET_CFG not found yet; unit will stay skipped until 'nyxus-board-32 --pocket-setup' is run."
    fi
    say "Done."
}

do_undo() {
    local latest
    say "Undoing $UNIT_NAME at $DEST_UNIT"
    if [ "$NO_SYSTEMCTL" -eq 1 ]; then
        say "  skipped systemctl --user (--no-systemctl)"
    elif command -v systemctl >/dev/null 2>&1; then
        if systemctl --user is-enabled "$UNIT_NAME" >/dev/null 2>&1 || systemctl --user is-active "$UNIT_NAME" >/dev/null 2>&1; then
            run_systemctl disable --now "$UNIT_NAME"
        else
            say "  service is already inactive and disabled"
        fi
    else
        say "  systemctl not found; proceeding with unit file cleanup"
    fi

    collect_backups
    if [ "${#BACKUPS[@]}" -gt 0 ]; then
        latest="${BACKUPS[${#BACKUPS[@]}-1]}"
        mv -f -- "$latest" "$DEST_UNIT"
        say "  restored prior unit from backup: $latest"
    elif [ -e "$DEST_UNIT" ] || [ -L "$DEST_UNIT" ]; then
        rm -f -- "$DEST_UNIT"
        say "  removed installed unit: $DEST_UNIT"
    else
        say "  unit file not present; nothing to remove"
    fi

    if [ "$NO_SYSTEMCTL" -eq 0 ] && command -v systemctl >/dev/null 2>&1; then
        run_systemctl daemon-reload
    fi
    say "Undo complete."
}

do_status() {
    say "Status of $UNIT_NAME"
    say "  source : $SRC_UNIT"
    say "  target : $DEST_UNIT"
    if [ -f "$DEST_UNIT" ]; then
        if cmp -s -- "$SRC_UNIT" "$DEST_UNIT"; then
            say "  file   : installed (matches source)"
        else
            say "  file   : installed (differs from source)"
        fi
    else
        say "  file   : not installed"
    fi
    collect_backups
    say "  backups: ${#BACKUPS[@]}"
    if [ "$NO_SYSTEMCTL" -eq 0 ] && command -v systemctl >/dev/null 2>&1; then
        local enabled active
        enabled="$(systemctl --user is-enabled "$UNIT_NAME" 2>/dev/null || true)"
        active="$(systemctl --user is-active "$UNIT_NAME" 2>/dev/null || true)"
        say "  systemd: enabled=${enabled:-unknown} active=${active:-unknown}"
    fi
}

case "$MODE" in
    dry-run) do_dry_run ;;
    apply)   do_apply ;;
    undo)    do_undo ;;
    status)  do_status ;;
esac
