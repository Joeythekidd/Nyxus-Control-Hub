#!/usr/bin/env bash
# owner-setup-projects-vault.sh: give ~/Projects its own Btrfs subvolume.
#
# OWNER SCRIPT. Nothing on this machine runs it for you: no agent, no board.
# Read it, dry-run it, and apply it yourself with sudo when you are ready.
#
#   ./owner-setup-projects-vault.sh                 the plan, nothing changed (same as --dry-run)
#   ./owner-setup-projects-vault.sh --status        what is true right now
#   sudo ./owner-setup-projects-vault.sh --apply    do it
#   sudo ./owner-setup-projects-vault.sh --undo     put ~/Projects back as a plain folder
#
# Options
#   --user NAME        whose ~/Projects (default: the user who called sudo, or you)
#   --projects DIR     the folder to move (default: that user's ~/Projects)
#   --name NAME        subvolume name at the top of the filesystem (default: @nyxus-projects)
#   --quota SIZE       with --apply: also limit the vault to SIZE (for example 200G).
#                      This turns Btrfs quotas on for the whole filesystem.
#   --snapper          with --apply: also create a Snapper config "nyxus-projects"
#                      (hourly timeline: 12 hourly, 7 daily, 4 weekly)
#   --allow-busy       apply even though programs are running inside the folder
#                      (not recommended: they would keep writing to the old copy)
#
# What --apply does, in this order
#   1. refuses unless: run as root, the folder is a plain directory on Btrfs,
#      no rsync is running, nothing is running inside the folder
#   2. creates the subvolume NAME at the top level of the same filesystem
#   3. copies every project into it with reflinks (instant, uses no extra space)
#   4. renames the old folder to ~/Projects.pre-vault-<time>   (kept, never deleted)
#   5. mounts the subvolume at ~/Projects and records that in /etc/fstab
#      (the old fstab is saved next to it first)
#   6. optional quota, optional Snapper config
#
# Locked folders (any name matching your private lock list)
#   Configured via ${XDG_CONFIG_HOME:-$HOME/.config}/nyxus-board-32/locked-words.list
#   (one word/substring per line; '#' comments and blank lines ignored) and/or
#   NYXUS_BOARD32_LOCKED_WORDS (comma/colon/newline-separated).
#   Matching folders are never copied, listed or opened. They stay exactly where
#   they are on disk (inside the renamed old folder) and are bind-mounted back at
#   the same path, so private folders keep working and nothing inside them is read.
#   They are therefore not part of the vault's snapshots or quota.
#
# What --undo does
#   Copies the vault's projects back into a plain folder with reflinks, removes
#   the fstab lines this script added, unmounts, and puts the plain folder at
#   ~/Projects. Locked folders are renamed back into place. The subvolume and
#   the pre-vault folder are both KEPT; it prints how to remove them by hand
#   once you are sure.
#
# Exit codes: 0 done / plan printed, 1 failed part-way (it says where),
#             2 usage, 3 refused (a precondition is not met)

set -euo pipefail

MODE="dry-run"
USER_NAME="${SUDO_USER:-${USER:-$(id -un)}}"
PROJECTS=""
SUBVOL="@nyxus-projects"
QUOTA=""
SNAPPER=0
ALLOW_BUSY=0
TAG="# nyxus-projects-vault"
LOCKED_WORDS=()

die()    { printf 'REFUSED: %s\n' "$*" >&2; exit 3; }
usage()  { sed -n '2,49p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-2}"; }
say()    { printf '%s\n' "$*"; }
step()   { printf '\n== %s\n' "$*"; }

add_locked_word() {
    local w="$1" existing
    w="${w#"${w%%[![:space:]]*}"}"
    w="${w%"${w##*[![:space:]]}"}"
    [ -n "$w" ] || return 0
    w="${w,,}"
    if [ "${#LOCKED_WORDS[@]}" -gt 0 ]; then
        for existing in "${LOCKED_WORDS[@]}"; do
            [ "$existing" = "$w" ] && return 0
        done
    fi
    LOCKED_WORDS+=("$w")
}

load_locked_words() {
    local part line cfg_file raw
    if [ -n "${NYXUS_BOARD32_LOCKED_WORDS:-}" ]; then
        raw="${NYXUS_BOARD32_LOCKED_WORDS//:/,}"
        raw="${raw//$'\n'/,}"
        local IFS=','
        for part in $raw; do
            add_locked_word "$part"
        done
    fi
    if [ -n "${NYXUS_BOARD32_LOCKED_WORDS_FILE:-}" ]; then
        cfg_file="$NYXUS_BOARD32_LOCKED_WORDS_FILE"
    elif [ -n "${XDG_CONFIG_HOME:-}" ]; then
        cfg_file="$XDG_CONFIG_HOME/nyxus-board-32/locked-words.list"
    else
        cfg_file="$USER_HOME/.config/nyxus-board-32/locked-words.list"
    fi
    if [ -f "$cfg_file" ] && [ -r "$cfg_file" ]; then
        while IFS= read -r line || [ -n "$line" ]; do
            line="${line#"${line%%[![:space:]]*}"}"
            [ -z "$line" ] && continue
            case "$line" in \#*) continue ;; esac
            add_locked_word "$line"
        done < "$cfg_file"
    fi
}

is_locked() {
    [ "${#LOCKED_WORDS[@]}" -gt 0 ] || return 1
    local low="${1,,}" w
    for w in "${LOCKED_WORDS[@]}"; do
        case "$low" in *"$w"*) return 0 ;; esac
    done
    return 1
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run)    MODE="dry-run" ;;
        --apply)      MODE="apply" ;;
        --undo)       MODE="undo" ;;
        --status)     MODE="status" ;;
        --user)       USER_NAME="${2:?--user needs a name}"; shift ;;
        --projects)   PROJECTS="${2:?--projects needs a folder}"; shift ;;
        --name)       SUBVOL="${2:?--name needs a name}"; shift ;;
        --quota)      QUOTA="${2:?--quota needs a size}"; shift ;;
        --snapper)    SNAPPER=1 ;;
        --allow-busy) ALLOW_BUSY=1 ;;
        -h|--help)    usage 0 ;;
        *)            printf 'unknown option: %s\n\n' "$1" >&2; usage 2 ;;
    esac
    shift
done

case "$SUBVOL" in
    @[A-Za-z0-9._-]*) ;;
    *) printf 'the subvolume name must start with @ and use letters, digits, dot, dash, underscore\n' >&2; exit 2 ;;
esac
if [ -n "$QUOTA" ] && ! printf '%s' "$QUOTA" | grep -Eq '^[0-9]+[KMGT]$'; then
    printf -- '--quota wants a size like 200G\n' >&2; exit 2
fi

USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"
[ -n "$USER_HOME" ] || { printf 'no such user: %s\n' "$USER_NAME" >&2; exit 2; }
USER_GROUP="$(id -gn "$USER_NAME")"
PROJECTS="${PROJECTS:-$USER_HOME/Projects}"
PROJECTS="${PROJECTS%/}"
case "$PROJECTS" in /*) ;; *) printf -- '--projects must be an absolute path\n' >&2; exit 2 ;; esac
load_locked_words
if is_locked "$PROJECTS"; then
    die "that path is locked"
fi

STAMP="$(date +%Y%m%d-%H%M%S)"
OLD="$PROJECTS.pre-vault-$STAMP"
FSTAB="${NYXUS_VAULT_FSTAB:-/etc/fstab}"       # the override exists for the tests

# In a dry run every command is printed instead of run.
run() {
    if [ "$MODE" = "dry-run" ]; then
        printf '   would run:'; printf ' %q' "$@"; printf '\n'
    else
        printf '   +'; printf ' %q' "$@"; printf '\n'
        "$@"
    fi
}

# The entries directly inside the folder, by name. Locked ones are named and
# nothing more: never stat-ed, never entered.
list_entries() {
    local e
    ENTRIES=(); LOCKED=()
    # A plain glob reads the folder's own list of names and nothing else.
    local restore; restore="$(shopt -p dotglob nullglob || true)"
    shopt -s dotglob nullglob
    for e in "$PROJECTS"/*; do
        e="${e##*/}"
        if is_locked "$e"; then LOCKED+=("$e"); else ENTRIES+=("$e"); fi
    done
    eval "$restore"
}

is_subvolume() { [ "$(stat -c %i "$1" 2>/dev/null || echo 0)" = "256" ]; }
is_mountpoint() { findmnt -n "$1" >/dev/null 2>&1; }

fs_facts() {
    FSTYPE="$(findmnt -no FSTYPE -T "$PROJECTS" 2>/dev/null || true)"
    SOURCE="$(findmnt -no SOURCE -T "$PROJECTS" 2>/dev/null || true)"
    DEVICE="${SOURCE%%\[*}"
    FS_UUID="$(findmnt -no UUID -T "$PROJECTS" 2>/dev/null || true)"
    # Keep the options /home already uses (compression, noatime...), minus the subvolume ones.
    MOUNT_OPTS="$(findmnt -no OPTIONS -T "$PROJECTS" 2>/dev/null | tr ',' '\n' \
        | grep -Ev '^(subvol=|subvolid=|rw$|ro$)' | paste -sd, - || true)"
    MOUNT_OPTS="subvol=/$SUBVOL${MOUNT_OPTS:+,$MOUNT_OPTS}"
}

# Programs whose working folder is inside the vault. They would keep using the
# old copy after the switch, so the switch waits for them. Programs inside a
# locked folder do not count: that folder never moves on disk.
busy_list() {
    local p cwd
    for p in /proc/[0-9]*; do
        cwd="$(readlink "$p/cwd" 2>/dev/null || true)"
        case "$cwd" in
            "$PROJECTS"|"$PROJECTS"/*)
                is_locked "${cwd#"$PROJECTS"}" && continue
                [ "${p#/proc/}" = "$$" ] && continue
                printf '%s  %s  %s\n' "${p#/proc/}" "$(cat "$p/comm" 2>/dev/null || echo '?')" "$cwd" ;;
        esac
    done
}

status() {
    fs_facts
    step "Status of $PROJECTS"
    if [ ! -d "$PROJECTS" ]; then say "   it does not exist"; return; fi
    say "   filesystem   ${FSTYPE:-unknown} on ${DEVICE:-?}"
    if is_subvolume "$PROJECTS"; then
        say "   layout       its own subvolume (the vault is set up)"
    else
        say "   layout       a plain folder inside $(findmnt -no TARGET -T "$PROJECTS")"
    fi
    if grep -qF "$TAG" "$FSTAB" 2>/dev/null; then
        say "   fstab        has vault lines:"; grep -F "$TAG" "$FSTAB" | sed 's/^/                  /'
    else
        say "   fstab        no vault lines"
    fi
    list_entries
    say "   projects     ${#ENTRIES[@]}   locked, by name only: ${#LOCKED[@]}${LOCKED:+  (${LOCKED[*]})}"
    local old; old="$(ls -d "$PROJECTS".pre-vault-* 2>/dev/null | tr '\n' ' ' || true)"
    [ -n "$old" ] && say "   kept copies  $old"
    return 0
}

preflight_apply() {
    fs_facts
    [ -d "$PROJECTS" ] || die "$PROJECTS does not exist"
    [ "$FSTYPE" = "btrfs" ] || die "$PROJECTS is on ${FSTYPE:-an unknown filesystem}, not Btrfs. A subvolume needs Btrfs."
    is_subvolume "$PROJECTS" && die "$PROJECTS is already its own subvolume. Nothing to do. (--status shows it.)"
    is_mountpoint "$PROJECTS" && die "$PROJECTS is already a mount point."
    grep -qF "$TAG" "$FSTAB" 2>/dev/null && die "$FSTAB already has vault lines. Run --undo first, or remove them by hand."
    [ -n "$FS_UUID" ] || die "could not read the filesystem UUID"
    if [ "$MODE" = "apply" ] && [ "$(id -u)" != 0 ]; then
        die "--apply needs root:  sudo $0 --apply"
    fi
    if pgrep -x rsync >/dev/null 2>&1; then
        die "an rsync is running (a backup?). Try again when it has finished."
    fi
    local busy; busy="$(busy_list)"
    if [ -n "$busy" ]; then
        say "   programs running inside $PROJECTS:"; printf '%s\n' "$busy" | sed 's/^/      /'
        if [ "$ALLOW_BUSY" = 1 ]; then
            say "   --allow-busy given: going on anyway. They keep using the OLD copy until restarted."
        elif [ "$MODE" = "apply" ]; then
            die "close those first (agents, terminals, editors, servers), or pass --allow-busy."
        else
            say "   --apply will refuse until they are closed (or --allow-busy)."
        fi
    fi
    return 0
}

apply() {
    step "Checks"
    preflight_apply
    list_entries
    say "   ok: $PROJECTS is a plain folder on Btrfs ($DEVICE), ${#ENTRIES[@]} entries to move, ${#LOCKED[@]} locked"
    local top="/run/nyxus-vault-top.$$"

    step "1. Create the subvolume /$SUBVOL"
    run mkdir -m 700 "$top"
    run mount -o subvolid=5 "$DEVICE" "$top"
    if [ "$MODE" = "apply" ] && [ -e "$top/$SUBVOL" ]; then
        umount "$top"; rmdir "$top"
        die "a subvolume or folder named $SUBVOL already exists at the top of the filesystem. Pick another --name or inspect it."
    fi
    run btrfs subvolume create "$top/$SUBVOL"
    run chown --reference="$PROJECTS" "$top/$SUBVOL"
    run chmod --reference="$PROJECTS" "$top/$SUBVOL"

    step "2. Copy ${#ENTRIES[@]} entries into it (reflinks: instant, no extra space)"
    local e
    for e in "${ENTRIES[@]}"; do
        run cp -a --reflink=always -- "$PROJECTS/$e" "$top/$SUBVOL/"
    done
    for e in "${LOCKED[@]}"; do
        say "   locked, not copied and not opened: $e  (stays where it is; bind-mounted back in step 4)"
        run mkdir -- "$top/$SUBVOL/$e"
        run chown "$USER_NAME:$USER_GROUP" -- "$top/$SUBVOL/$e"
    done

    step "3. Keep the old folder, put the vault in its place"
    run mv -T -- "$PROJECTS" "$OLD"
    run mkdir -- "$PROJECTS"
    run chown --reference="$OLD" "$PROJECTS"
    run cp -a -- "$FSTAB" "$FSTAB.before-nyxus-vault-$STAMP"
    local line="UUID=$FS_UUID  $PROJECTS  btrfs  $MOUNT_OPTS  0 0  $TAG"
    say "   fstab line: $line"
    if [ "$MODE" = "apply" ]; then printf '%s\n' "$line" >> "$FSTAB"; fi
    run mount "$PROJECTS"

    step "4. Locked folders: bind-mount them back, untouched"
    for e in "${LOCKED[@]}"; do
        line="$OLD/$e  $PROJECTS/$e  none  bind,x-systemd.requires-mounts-for=$PROJECTS  0 0  $TAG"
        say "   fstab line: $line"
        if [ "$MODE" = "apply" ]; then printf '%s\n' "$line" >> "$FSTAB"; fi
        run mount -- "$PROJECTS/$e"
    done
    [ "${#LOCKED[@]}" -gt 0 ] || say "   none"
    run umount "$top"
    run rmdir "$top"
    if command -v systemctl >/dev/null 2>&1; then run systemctl daemon-reload; fi

    step "5. Extras"
    if [ -n "$QUOTA" ]; then
        run btrfs quota enable "$PROJECTS"
        run btrfs qgroup limit "$QUOTA" "$PROJECTS"
    else
        say "   no quota asked for (--quota SIZE)"
    fi
    if [ "$SNAPPER" = 1 ]; then
        if command -v snapper >/dev/null 2>&1; then
            run snapper -c nyxus-projects create-config "$PROJECTS"
            run snapper -c nyxus-projects set-config "ALLOW_USERS=$USER_NAME" SYNC_ACL=yes TIMELINE_CREATE=yes \
                TIMELINE_LIMIT_HOURLY=12 TIMELINE_LIMIT_DAILY=7 TIMELINE_LIMIT_WEEKLY=4 TIMELINE_LIMIT_MONTHLY=0 TIMELINE_LIMIT_YEARLY=0
        else
            say "   snapper is not installed: skipped"
        fi
    else
        say "   no Snapper config asked for (--snapper)"
    fi

    step "Result"
    if [ "$MODE" = "dry-run" ]; then
        say "   DRY RUN: nothing was changed. To do it:  sudo $0 --apply${QUOTA:+ --quota $QUOTA}$([ "$SNAPPER" = 1 ] && echo ' --snapper')"
    else
        say "   Done. $PROJECTS is now the subvolume /$SUBVOL."
        say "   The old folder is kept at $OLD (it shares its data with the vault, so it costs no space)."
        say "   To go back:  sudo $0 --undo"
    fi
}

undo() {
    fs_facts
    step "Checks"
    [ "$MODE" != "undo" ] || [ "$(id -u)" = 0 ] || die "--undo needs root:  sudo $0 --undo"
    grep -qF "$TAG" "$FSTAB" 2>/dev/null || die "$FSTAB has no vault lines: nothing to undo."
    is_subvolume "$PROJECTS" || die "$PROJECTS is not a mounted subvolume: nothing to undo."
    pgrep -x rsync >/dev/null 2>&1 && die "an rsync is running (a backup?). Try again when it has finished."
    local busy; busy="$(busy_list)"
    if [ -n "$busy" ] && [ "$ALLOW_BUSY" != 1 ]; then
        say "   programs running inside $PROJECTS:"; printf '%s\n' "$busy" | sed 's/^/      /'
        die "close those first, or pass --allow-busy."
    fi
    list_entries
    local back="$PROJECTS.restoring-$STAMP" e src
    # The locked folders live in the pre-vault folder named in the fstab bind lines.
    local binds; binds="$(grep -F "$TAG" "$FSTAB" | awk '$3 == "none" {print $1 "\t" $2}')"

    step "1. Copy the vault back into a plain folder (reflinks)"
    run mkdir -- "$back"
    run chown --reference="$PROJECTS" "$back"
    run chmod --reference="$PROJECTS" "$back"
    for e in "${ENTRIES[@]}"; do
        run cp -a --reflink=always -- "$PROJECTS/$e" "$back/"
    done

    step "2. Unmount, and take this script's lines out of fstab"
    while IFS=$'\t' read -r src e; do
        [ -n "$e" ] || continue
        run umount -- "$e"
    done <<< "$binds"
    run umount "$PROJECTS"
    run cp -a -- "$FSTAB" "$FSTAB.before-nyxus-vault-undo-$STAMP"
    if [ "$MODE" = "undo" ]; then
        grep -vF "$TAG" "$FSTAB" > "$FSTAB.nyxus-tmp" && cat "$FSTAB.nyxus-tmp" > "$FSTAB" && rm -f "$FSTAB.nyxus-tmp"
    else
        say "   would remove the lines marked '$TAG' from $FSTAB"
    fi
    run rmdir -- "$PROJECTS"

    step "3. Put the plain folder back, and the locked folders with it (a rename, nothing is read)"
    run mv -T -- "$back" "$PROJECTS"
    while IFS=$'\t' read -r src e; do
        [ -n "$e" ] || continue
        run mv -T -- "$src" "$e"
    done <<< "$binds"
    if command -v systemctl >/dev/null 2>&1; then run systemctl daemon-reload; fi

    step "Result"
    say "   $PROJECTS is a plain folder again."
    say "   Kept, not deleted:  the subvolume /$SUBVOL  and  $PROJECTS.pre-vault-*"
    say "   When you are sure you no longer want them, remove them yourself:"
    say "      sudo mount -o subvolid=5 $DEVICE /mnt && sudo btrfs subvolume delete /mnt/$SUBVOL && sudo umount /mnt"
}

case "$MODE" in
    status)  status ;;
    dry-run) say "DRY RUN for $PROJECTS (user $USER_NAME). Nothing will be changed."; MODE="dry-run"; apply ;;
    apply)   apply ;;
    undo)    undo ;;
esac
