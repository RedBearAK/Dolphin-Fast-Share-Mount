#!/bin/bash
#
# install.sh - install or repair Dolphin-Fast-Share-Mount.
#
# Run it as your desktop user (not with sudo). It installs the user part
# into your home folder and asks for root rights (sudo) once for the system
# part: the root helper and the polkit action.
#
# Running it again over an existing installation repairs it: every file is
# written again with the right mode and owner, and files that an older
# version installed but this one no longer uses are removed (listed in a
# manifest). A settings file you already have is never overwritten.
#
#   ./install.sh                  user part and system part
#   ./install.sh --user-only      user part only (the helper must already be installed)
#   sudo ./install.sh --system-only
#   ./install.sh --prefix /usr    system part under /usr instead of /usr/local
#
# DESTDIR=/some/dir stages only the system part below that folder (for
# packaging and tests): no sudo, no ownership changes, no polkit check.
#
# SPDX-License-Identifier: GPL-3.0-or-later

VERSION=20261026

set -euo pipefail
umask 022

APP_ID=dolphin-fast-share-mount
SOURCE_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PREFIX=/usr/local
DESTDIR=${DESTDIR:-}
POLICY_NAME=io.github.redbearak.dolphin-fast-share-mount.policy
POLKIT_ACTION=io.github.redbearak.dolphin-fast-share-mount.mount

say() { printf '%s\n' "$*"; }
warn() { printf 'Warning: %s\n' "$*" >&2; }
die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

usage() {
    sed -n '3,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

# ---- file helpers ---------------------------------------------------------------

# A path is safe to put into sed replacement text and a .desktop Exec line
# (where "%" would start a field code): is_plain_path tests it,
# check_plain_path stops the installer when it is not.
is_plain_path() {
    [[ $1 == /* && $1 != *[\"\\\`\$\&\|\;%$'\n'$'\t']* ]]
}

check_plain_path() {
    local path=$1
    [[ $path == /* ]] || die "Not an absolute path: $path"
    is_plain_path "$path" || die "The path contains characters this installer does not handle: $path"
}

ensure_dir() {
    local dir=$1
    if [[ -L $dir && ! -d $dir ]]; then
        die "$dir is a broken symbolic link; remove it and run the installer again"
    fi
    if [[ -e $dir && ! -d $dir ]]; then
        die "$dir exists but is not a folder; move it away and run the installer again"
    fi
    mkdir -p -- "$dir"
}

# install_file SOURCE TARGET MODE [@KEY@ value]...
# Writes TARGET atomically (temporary file in the same folder, then rename),
# replacing whatever was there: a damaged file, a wrong mode, a symbolic link.
install_file() {
    local source=$1 target=$2 mode=$3
    shift 3
    local dir=${target%/*} tmp expression=""
    ensure_dir "$dir"
    if [[ -d $target && ! -L $target ]]; then
        die "$target is a folder; move it away and run the installer again"
    fi
    while (( $# >= 2 )); do
        # A value is a plain path, or a plain word such as a polkit default.
        [[ $2 =~ ^[a-z_]+$ ]] || check_plain_path "$2"
        expression+="s|$1|$2|g;"
        shift 2
    done
    tmp=$(mktemp -- "$dir/.${target##*/}.XXXXXX")
    if [[ -n $expression ]]; then
        sed -e "$expression" -- "$source" > "$tmp" || { rm -f -- "$tmp"; die "Could not write $target"; }
    else
        cat -- "$source" > "$tmp" || { rm -f -- "$tmp"; die "Could not write $target"; }
    fi
    chmod "$mode" -- "$tmp"
    mv -fT -- "$tmp" "$target"
    INSTALLED+=("$target")
}

# prune_old_files MANIFEST STAGING FOLDER...
# Remove files listed in an older manifest that this version did not install.
# Manifest entries are the installed paths without the staging folder
# (DESTDIR). Only plain files below the given folders are touched.
prune_old_files() {
    local manifest=$1 staging=$2 path keep kept root allowed
    shift 2
    [[ -f $manifest && ! -L $manifest ]] || return 0
    while IFS= read -r path; do
        [[ -n $path ]] || continue
        path=$staging$path
        keep=""
        for kept in "${INSTALLED[@]}"; do
            [[ $kept == "$path" ]] && keep=1 && break
        done
        [[ -z $keep ]] || continue
        allowed=""
        for root in "$@"; do
            [[ $path == "$root"/* && $path != *"/../"* ]] && allowed=1 && break
        done
        if [[ -n $allowed && ( -f $path || -L $path ) ]]; then
            rm -f -- "$path" && say "  removed old file $path"
        fi
    done < "$manifest"
}

# write_manifest MANIFEST STAGING: the installed paths, without STAGING.
write_manifest() {
    local manifest=$1 staging=$2 tmp
    ensure_dir "${manifest%/*}"
    tmp=$(mktemp -- "${manifest%/*}/.manifest.XXXXXX")
    printf '%s\n' "${INSTALLED[@]#"$staging"}" > "$tmp"
    chmod 0644 -- "$tmp"
    mv -fT -- "$tmp" "$manifest"
}

# ---- system part -------------------------------------------------------------------

# unsafe_folder DIR: print the first folder from DIR up to / that is not
# root-only (owned by root, not writable by group or others) and return 1;
# return 0 when all are root-only. DIR is a fully resolved path: with no
# symbolic link in it, these folders are the only way to change what it names.
unsafe_folder() {
    local dir=$1 mode
    while :; do
        mode=$(stat -c '%u %a' -- "$dir" 2>/dev/null) || mode="none 777"
        if [[ ${mode% *} != 0 ]] || (( 0${mode#* } & 022 )); then
            printf '%s\n' "$dir"
            return 1
        fi
        [[ $dir != / ]] || return 0
        dir=${dir%/*}
        dir=${dir:-/}
    done
}

# is_simple_folder PATH: PATH is absolute and every component is made only
# of ASCII letters, digits, ".", "_", "+" and "-", and is neither empty nor
# "." nor "..". The characters are listed one by one rather than as ranges,
# so the match does not depend on the locale. This is narrower than
# is_plain_path: such a path is safe in sed, the shell and the policy's XML.
is_simple_folder() {
    local path=$1 rest part
    local allowed='ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._+-'
    [[ $path == /* ]] || return 1
    rest=${path#/}
    while :; do
        part=${rest%%/*}
        [[ -n $part && $part != . && $part != .. && -z ${part//["$allowed"]/} ]] || return 1
        [[ $rest == */* ]] || return 0
        rest=${rest#*/}
    done
}

# unmount_settings STAGING LIBEXEC: set UNMOUNT_LIBEXEC, the folder that the
# unmount action and the unmount helper name, and UNMOUNT_ACTIVE, the unmount
# action's allow_active. LIBEXEC is resolved once, so the password-free
# pieces never go through a symbolic link, and unmount goes without the
# password ("yes") only when root alone can change the folders the programs
# really live in; else "auth_admin_keep", with a warning. A staged install
# (STAGING set) has nothing to resolve: a package's files land at the real
# prefix later, so it keeps LIBEXEC as written and "yes".
UNMOUNT_LIBEXEC="" UNMOUNT_ACTIVE=""
unmount_settings() {
    local staging=$1 libexec=$2 folder
    UNMOUNT_LIBEXEC=$libexec
    UNMOUNT_ACTIVE=yes
    [[ -z $staging ]] || return 0
    if ! folder=$(readlink -f -- "$libexec") || [[ $folder != /* ]]; then
        UNMOUNT_ACTIVE=auth_admin_keep
        warn "could not resolve '$libexec'; unmount will keep asking for the password until ./install.sh is run again"
        return 0
    fi
    if ! is_simple_folder "$folder"; then
        UNMOUNT_ACTIVE=auth_admin_keep
        warn "'$folder' (where '$libexec' leads) has characters other than ASCII letters, digits and . _ + -; unmount will keep asking for the password"
        return 0
    fi
    UNMOUNT_LIBEXEC=$folder
    if folder=$(unsafe_folder "$UNMOUNT_LIBEXEC"); then
        return 0
    fi
    UNMOUNT_ACTIVE=auth_admin_keep
    warn "'$folder' can be changed by a user other than root; the helper will refuse to run from there, and unmount will keep asking for the password until the folder is root-only and ./install.sh is run again"
}

install_system() {
    local root=$DESTDIR
    if [[ -z $root ]]; then
        (( EUID == 0 )) || die "The system part needs root: sudo $0 --system-only"
    fi
    check_plain_path "$PREFIX"
    local helper="$PREFIX/libexec/fast-share-mount-helper"
    local unmount_helper="$PREFIX/libexec/fast-share-mount-unmount-helper"
    local policy="/usr/share/polkit-1/actions/$POLICY_NAME"
    local share_dir="$PREFIX/share/$APP_ID"
    local manifest="$share_dir/installed-files.txt"

    say "Installing the system part under ${root:-}$PREFIX"
    INSTALLED=()
    install_file "$SOURCE_DIR/libexec/fast-share-mount-helper" "$root$helper" 0755
    unmount_settings "$root" "${helper%/*}"
    install_file "$SOURCE_DIR/libexec/fast-share-mount-unmount-helper" "$root$unmount_helper" 0755 \
        @HELPER@ "$UNMOUNT_LIBEXEC/fast-share-mount-helper"
    install_file "$SOURCE_DIR/polkit/$POLICY_NAME.in" "$root$policy" 0644 @HELPER@ "$helper" \
        @UNMOUNT_HELPER@ "$UNMOUNT_LIBEXEC/fast-share-mount-unmount-helper" @UNMOUNT_ACTIVE@ "$UNMOUNT_ACTIVE"
    install_file "$SOURCE_DIR/uninstall.sh" "$root$share_dir/uninstall.sh" 0755
    INSTALLED+=("$root$manifest")
    prune_old_files "$root$manifest" "$root" "$root$PREFIX/libexec" "$root/usr/share/polkit-1/actions" "$root$share_dir"
    write_manifest "$root$manifest" "$root"

    if [[ -z $root ]]; then
        local path
        for path in "${INSTALLED[@]}"; do
            chown root:root -- "$path"
        done
        if command -v pkaction >/dev/null; then
            if pkaction --action-id "$POLKIT_ACTION" >/dev/null 2>&1; then
                say "  polkit action $POLKIT_ACTION is registered"
            else
                warn "polkit does not list $POLKIT_ACTION yet; it usually appears within seconds (check: pkaction --action-id $POLKIT_ACTION)"
            fi
        else
            warn "pkaction not found; polkit may be missing (sudo with ksshaskpass is the fallback)"
        fi
        if [[ $PREFIX != /usr && -e /usr/libexec/fast-share-mount-helper ]]; then
            warn "/usr/libexec/fast-share-mount-helper also exists (a distribution package?) and is used first"
        fi
    fi
    say "System part done."
}

# ---- user part ----------------------------------------------------------------------

install_user() {
    (( EUID != 0 )) || die "Run the installer as your desktop user, not with sudo"
    [[ -n ${HOME:-} && -d $HOME ]] || die "HOME is not set to a folder"
    local data=${XDG_DATA_HOME:-$HOME/.local/share}
    local config=${XDG_CONFIG_HOME:-$HOME/.config}
    local bin_dir=$HOME/.local/bin
    local command="$bin_dir/fast-share-mount"
    local own_dir="$data/$APP_ID"
    local manifest="$own_dir/installed-files.txt"
    check_plain_path "$command"

    if [[ ! -x /usr/bin/python3 ]]; then
        die "/usr/bin/python3 is missing; install your distribution's python3 package"
    fi
    if ! /usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
        die "/usr/bin/python3 is older than 3.10"
    fi

    say "Installing the user part for $(id -un)"
    INSTALLED=()
    install_file "$SOURCE_DIR/bin/fast-share-mount" "$command" 0755
    local menu
    for menu in dolphin-fast-share-mount.desktop dolphin-fast-share-mount-unmount.desktop; do
        # Service menus in this folder must be executable (KF 5.85 and later).
        install_file "$SOURCE_DIR/servicemenus/$menu" "$data/kio/servicemenus/$menu" 0755 @BIN@ "$command"
    done
    install_file "$SOURCE_DIR/uninstall.sh" "$own_dir/uninstall.sh" 0755
    INSTALLED+=("$manifest")
    prune_old_files "$manifest" "" "$bin_dir" "$data/kio/servicemenus" "$own_dir"
    write_manifest "$manifest" ""

    local settings="$config/$APP_ID.conf"
    if [[ -L $settings || -e $settings ]]; then
        say "  kept your settings in $settings"
    else
        ensure_dir "$config"
        cp -- "$SOURCE_DIR/config/$APP_ID.conf.example" "$settings"
        chmod 0644 -- "$settings"
        say "  settings template written to $settings"
    fi

    case ":${PATH:-}:" in
        *":$bin_dir:"*) ;;
        *) say "  note: $bin_dir is not in PATH; the Dolphin menu works anyway, the terminal command needs the full path" ;;
    esac
    say "User part done."
}

# ---- main ----------------------------------------------------------------------------

main() {
    local mode=both
    while (( $# )); do
        case $1 in
            --user-only) mode=user; shift ;;
            --system-only) mode=system; shift ;;
            --prefix)
                (( $# >= 2 )) || die "--prefix needs a folder"
                PREFIX=${2%/}
                shift 2
                ;;
            --version) say "$VERSION"; exit 0 ;;
            -h|--help) usage; exit 0 ;;
            *) die "Unknown option: $1 (see --help)" ;;
        esac
    done
    case $PREFIX in
        /usr|/usr/local) ;;
        *) die "--prefix must be /usr or /usr/local (polkit and the user side look there)" ;;
    esac

    case $mode in
        system)
            install_system
            ;;
        user)
            [[ -z $DESTDIR ]] || die "DESTDIR only applies to the system part"
            install_user
            ;;
        both)
            (( EUID != 0 )) || die "Run the installer as your desktop user, not with sudo (it asks for root itself)"
            if [[ -n $DESTDIR ]]; then
                say "DESTDIR is set: staging the system part only."
                install_system
                return
            elif command -v sudo >/dev/null; then
                say "Root rights are needed for the system part (helper and polkit action)."
                sudo -- /bin/bash "$SOURCE_DIR/install.sh" --system-only --prefix "$PREFIX" \
                    || die "The system part was not installed"
            elif command -v pkexec >/dev/null; then
                pkexec /bin/bash "$SOURCE_DIR/install.sh" --system-only --prefix "$PREFIX" \
                    || die "The system part was not installed"
            else
                die "Neither sudo nor pkexec is available for the system part"
            fi
            install_user
            say "Installed. Right-click a folder in an smb:// location in Dolphin: Fast share mount."
            say "Check the setup with: fast-share-mount check"
            ;;
    esac
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
    main "$@"
fi

# End of File #
