#!/bin/bash
# shellcheck disable=SC2034
set -Eeuo pipefail

ROOT_PARTITION=""
ROOT_UUID=""
ROOT_FILESYSTEM="auto"
ROOT_SUBVOL=""
BOOT_PARTITION=""
BOOT_SUBVOL=""
EFI_PARTITION=""
EFI_MOUNT_PATH="/boot/efi"
DISK_SELECTED=""
MOUNT_POINT=""
RESTORE_MODE="1"
BOOTLOADER_ID="biglinux"
GRUB_INSTALL_COMMAND="grub-install"
GRUB_CONFIG_COMMAND="grub-mkconfig"
GRUB_SCRIPT_CHECK_COMMAND=""
GRUB_CONFIG_PATH="/boot/grub/grub.cfg"
READ_ONLY=0
REPAIR_FSTAB=0
REPAIR_MKINITCPIO=0

log_message() {
    printf '%s: %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >&2
}

show_progress() {
    printf 'EVENT:STEP:%s\n' "$1"
}

fail() {
    printf 'EVENT:ERROR:%s\n' "$1" >&2
    log_message "ERROR: $1"
    exit "${2:-1}"
}

parse_arguments() {
    while (( $# )); do
        case "$1" in
            --root) ROOT_PARTITION=${2:?}; shift 2 ;;
            --root-uuid) ROOT_UUID=${2:?}; shift 2 ;;
            --filesystem) ROOT_FILESYSTEM=${2:?}; shift 2 ;;
            --root-subvol) ROOT_SUBVOL=${2:?}; shift 2 ;;
            --boot) BOOT_PARTITION=${2:?}; shift 2 ;;
            --boot-subvol) BOOT_SUBVOL=${2:?}; shift 2 ;;
            --efi) EFI_PARTITION=${2:?}; shift 2 ;;
            --efi-mount) EFI_MOUNT_PATH=${2:?}; shift 2 ;;
            --disk) DISK_SELECTED=${2:?}; shift 2 ;;
            --mount-point) MOUNT_POINT=${2:?}; shift 2 ;;
            --mode) RESTORE_MODE=${2:?}; shift 2 ;;
            --bootloader-id) BOOTLOADER_ID=${2:?}; shift 2 ;;
            --read-only) READ_ONLY=1; shift ;;
            --repair-fstab) REPAIR_FSTAB=1; shift ;;
            --repair-mkinitcpio) REPAIR_MKINITCPIO=1; shift ;;
            *) fail "Unknown backend argument: $1" 2 ;;
        esac
    done

    [[ -n "$MOUNT_POINT" ]] || fail "Mount point was not provided."
    case "$MOUNT_POINT" in
        /run/biglinux-grub-restore/session-*/mnt|/tmp/biglinux-grub-restore-*/mnt) ;;
        *) fail "Unsafe mount point: $MOUNT_POINT" ;;
    esac
    BOOTLOADER_ID=${BOOTLOADER_ID//[^[:alnum:]_-]/}
    [[ -n "$BOOTLOADER_ID" ]] || BOOTLOADER_ID=biglinux
    [[ "$EFI_MOUNT_PATH" == /boot/efi || "$EFI_MOUNT_PATH" == /efi ]] \
        || fail "Unsafe EFI mount path: $EFI_MOUNT_PATH"
    [[ -z "$ROOT_UUID" || "$ROOT_UUID" =~ ^[[:alnum:].:_-]+$ ]] \
        || fail "Unsafe root UUID."
    validate_subvolume "$ROOT_SUBVOL"
    validate_subvolume "$BOOT_SUBVOL"
}

validate_subvolume() {
    local subvolume=$1
    [[ -z "$subvolume" ]] && return 0
    [[ "$subvolume" =~ ^[[:alnum:]_@+./-]+$ ]] || fail "Unsafe subvolume path."
    [[ "/$subvolume/" != *"/../"* ]] || fail "Unsafe subvolume path."
}

require_block_device() {
    [[ -b "$1" ]] || fail "Not a block device: $1"
}

cleanup_mount_tree() {
    local pass
    local target
    local failed=0
    [[ -n "$MOUNT_POINT" ]] || return 0

    for pass in 1 2 3; do
        failed=0
        while IFS= read -r target; do
            [[ -n "$target" ]] || continue
            umount -- "$target" 2>/dev/null || failed=1
        done < <(findmnt -Rlno TARGET "$MOUNT_POINT" 2>/dev/null | sort -r)
        [[ "$failed" == 0 ]] && return 0
        sleep 0.25
    done

    failed=0
    while IFS= read -r target; do
        [[ -n "$target" ]] || continue
        if umount --lazy -- "$target" 2>/dev/null; then
            log_message "Warning: lazy-detached busy recovery mount $target"
        else
            log_message "Warning: could not unmount $target"
            failed=1
        fi
    done < <(findmnt -Rlno TARGET "$MOUNT_POINT" 2>/dev/null | sort -r)
    return "$failed"
}

# Pamac keeps the installed system it manages mounted there after its window
# closes. A filesystem has one UUID whatever the subvolume or the name of its
# device.
refuse_system_managed_by_pamac() {
    local managed_uuid root_uuid
    managed_uuid=$(findmnt -no UUID --mountpoint /run/pamac/installation) || return 0
    root_uuid=$(blkid -s UUID -o value "$ROOT_PARTITION" || true)
    if [[ -z "$managed_uuid" || "$managed_uuid" == "$root_uuid" ]]; then
        fail "Pamac is managing the selected system. Open Pamac, choose 'Back to this computer' and try again."
    fi
}

mount_filesystems() {
    local root_options=defaults
    require_block_device "$ROOT_PARTITION"
    [[ -n "$BOOT_PARTITION" ]] && require_block_device "$BOOT_PARTITION"
    [[ -n "$EFI_PARTITION" ]] && require_block_device "$EFI_PARTITION"

    refuse_system_managed_by_pamac

    mkdir -p "$MOUNT_POINT"
    if mountpoint -q "$MOUNT_POINT"; then
        fail "Private mount point is already in use: $MOUNT_POINT"
    fi

    if [[ "$ROOT_FILESYSTEM" == btrfs && -n "$ROOT_SUBVOL" ]]; then
        root_options="defaults,subvol=$ROOT_SUBVOL"
    fi
    if [[ "$READ_ONLY" == 1 ]]; then
        root_options="ro,${root_options#defaults,}"
        [[ "$root_options" == ro,defaults ]] && root_options=ro
    fi
    log_message "Mounting $ROOT_PARTITION at $MOUNT_POINT ($root_options)"
    mount -o "$root_options" "$ROOT_PARTITION" "$MOUNT_POINT"

    if [[ -n "$BOOT_PARTITION" && ( "$BOOT_PARTITION" != "$ROOT_PARTITION" || -n "$BOOT_SUBVOL" ) ]]; then
        local boot_options=defaults
        [[ -n "$BOOT_SUBVOL" ]] && boot_options="defaults,subvol=$BOOT_SUBVOL"
        if [[ "$READ_ONLY" == 1 ]]; then
            boot_options="ro,${boot_options#defaults,}"
            [[ "$boot_options" == ro,defaults ]] && boot_options=ro
        fi
        mkdir -p "$MOUNT_POINT/boot"
        log_message "Mounting $BOOT_PARTITION at $MOUNT_POINT/boot ($boot_options)"
        mount -o "$boot_options" "$BOOT_PARTITION" "$MOUNT_POINT/boot"
    fi

    if [[ -n "$EFI_PARTITION" ]]; then
        mkdir -p "$MOUNT_POINT$EFI_MOUNT_PATH"
        log_message "Mounting $EFI_PARTITION at $MOUNT_POINT$EFI_MOUNT_PATH"
        local efi_options=defaults
        [[ "$READ_ONLY" == 1 ]] && efi_options=ro
        mount -o "$efi_options" "$EFI_PARTITION" "$MOUNT_POINT$EFI_MOUNT_PATH"
    fi
}

verify_selected_root() {
    local actual_uuid
    [[ -f "$MOUNT_POINT/etc/os-release" ]] \
        || fail "The selected root does not contain a recognizable Linux installation."
    actual_uuid=$(blkid -s UUID -o value "$ROOT_PARTITION" 2>/dev/null || true)
    [[ -n "$actual_uuid" ]] || fail "The selected root filesystem has no UUID."
    if [[ -n "$ROOT_UUID" && "$actual_uuid" != "$ROOT_UUID" ]]; then
        fail "The selected root UUID changed after detection. Run detection again."
    fi
    ROOT_UUID=$actual_uuid
}

repair_root_fstab() {
    [[ "$REPAIR_FSTAB" == 1 ]] || return 0
    [[ "$READ_ONLY" == 0 ]] || fail "Cannot repair /etc/fstab in read-only mode."
    local fstab="$MOUNT_POINT/etc/fstab"
    [[ -f "$fstab" ]] || fail "Cannot repair /etc/fstab because it does not exist."
    show_progress "Repairing root filesystem configuration"
    python3 - "$fstab" "$ROOT_UUID" "$ROOT_FILESYSTEM" "$ROOT_SUBVOL" <<'PY'
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
root_uuid = sys.argv[2]
filesystem = sys.argv[3]
root_subvol = sys.argv[4].lstrip("/")
original = path.read_text(encoding="utf-8", errors="strict")
lines = original.splitlines(keepends=True)
root_lines = 0
updated = []

for line in lines:
    body, marker, comment = line.partition("#")
    match = re.match(r"^(\s*)(\S+)(\s+)/(\s+)(\S+)(\s+)(\S+)(.*)$", body)
    if not match:
        updated.append(line)
        continue
    root_lines += 1
    prefix, _spec, gap1, gap2, fstype, gap3, options, suffix = match.groups()
    if filesystem and filesystem != "auto":
        fstype = filesystem
    if filesystem == "btrfs" and root_subvol:
        option_list = [
            item
            for item in options.split(",")
            if not item.startswith("subvol=") and not item.startswith("subvolid=")
        ]
        option_list.append(f"subvol={root_subvol}")
        options = ",".join(option_list)
    newline = "\n" if line.endswith("\n") else ""
    suffix = suffix.removesuffix("\n")
    rebuilt = f"{prefix}UUID={root_uuid}{gap1}/{gap2}{fstype}{gap3}{options}{suffix}"
    if marker:
        rebuilt += f"#{comment.removesuffix(chr(10))}"
    updated.append(rebuilt + newline)

if root_lines != 1:
    raise SystemExit(f"expected one root entry in {path}, found {root_lines}")

backup = path.with_name(f"{path.name}.biglinux-grub-restore.bak")
if not backup.exists():
    shutil.copy2(path, backup)
stat = path.stat()
fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.writelines(updated)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(temporary, stat.st_mode)
    os.chown(temporary, stat.st_uid, stat.st_gid)
    os.replace(temporary, path)
finally:
    if os.path.exists(temporary):
        os.unlink(temporary)
PY
}

repair_mkinitcpio_config() {
    [[ "$REPAIR_MKINITCPIO" == 1 ]] || return 0
    [[ "$READ_ONLY" == 0 ]] || fail "Cannot repair mkinitcpio configuration in read-only mode."
    local config="$MOUNT_POINT/etc/mkinitcpio.conf"
    [[ -f "$config" ]] || fail "Cannot repair mkinitcpio configuration because it does not exist."
    show_progress "Repairing initramfs configuration"
    python3 - "$config" <<'PY'
import os
import re
import shlex
import shutil
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
original = path.read_text(encoding="utf-8", errors="strict")
match = re.search(r"^(\s*HOOKS=\()(.*?)(\))", original, flags=re.MULTILINE | re.DOTALL)
if not match:
    raise SystemExit(f"HOOKS array not found in {path}")

uncommented = re.sub(r"#.*", "", match.group(2))
try:
    hooks = shlex.split(uncommented)
except ValueError as error:
    raise SystemExit(f"invalid HOOKS array in {path}: {error}") from error
if not hooks:
    raise SystemExit(f"empty HOOKS array in {path}")

for hook in ("block", "filesystems"):
    if hook in hooks:
        continue
    if hook == "block" and "filesystems" in hooks:
        hooks.insert(hooks.index("filesystems"), hook)
    elif "fsck" in hooks:
        hooks.insert(hooks.index("fsck"), hook)
    else:
        hooks.append(hook)

replacement = f"{match.group(1)}{' '.join(hooks)}{match.group(3)}"
updated = original[: match.start()] + replacement + original[match.end() :]
backup = path.with_name(f"{path.name}.biglinux-grub-restore.bak")
if not backup.exists():
    shutil.copy2(path, backup)
stat = path.stat()
fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(updated)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(temporary, stat.st_mode)
    os.chown(temporary, stat.st_uid, stat.st_gid)
    os.replace(temporary, path)
finally:
    if os.path.exists(temporary):
        os.unlink(temporary)
PY
}

chroot_run() {
    local description=$1
    shift
    log_message "Chroot executing: $description ($*)"
    show_progress "$description"
    manjaro-chroot "$MOUNT_POINT" "$@" || fail "Failed during: $description"
}

chroot_has() {
    manjaro-chroot "$MOUNT_POINT" test -x "/usr/bin/$1" >/dev/null 2>&1 \
        || manjaro-chroot "$MOUNT_POINT" command -v "$1" >/dev/null 2>&1
}

refresh_boot_files() {
    regenerate_initramfs
    if manjaro-chroot "$MOUNT_POINT" test -d /boot/grub2; then
        GRUB_CONFIG_PATH=/boot/grub2/grub.cfg
    fi
    # os-prober runs dmraid, which takes its lock in /var/lock, a link into
    # /run, and manjaro-chroot gives every command an empty /run: without the
    # lock directory dmraid prints an error into the log. The wrapper creates
    # it in the same chroot session that runs grub-mkconfig.
    local wrapper status=0
    wrapper=$(mktemp -p "$MOUNT_POINT" biglinux-grub-restore-mkconfig.XXXXXX)
    # shellcheck disable=SC2016 # "$@" belongs to the wrapper
    printf '#!/bin/sh\nmkdir -p /run/lock\nexec "$@"\n' >"$wrapper"
    chmod 0755 "$wrapper"
    (chroot_run "Generating GRUB configuration" "${wrapper#"$MOUNT_POINT"}" \
        "$GRUB_CONFIG_COMMAND" -o "$GRUB_CONFIG_PATH") || status=$?
    rm -f "$wrapper"
    [[ $status == 0 ]] || exit "$status"
}

regenerate_initramfs() {
    if chroot_has mkinitcpio; then
        # mkinitcpio -P fails when any preset names a kernel that is gone, and
        # a modified preset can outlive the removal of its kernel package. A
        # kernel named by version instead of path is left to mkinitcpio.
        local preset kernel regenerated=0
        for preset in "$MOUNT_POINT"/etc/mkinitcpio.d/*.preset; do
            [[ -f "$preset" ]] || continue
            kernel=$(sed -n "s/^ALL_kver=[\"']\{0,1\}\([^\"']*\).*/\1/p" "$preset" | tail -n 1)
            if [[ "$kernel" == /* && ! -e "$MOUNT_POINT$kernel" ]]; then
                log_message "Skipping ${preset##*/}: its kernel $kernel is not installed"
                continue
            fi
            preset=${preset##*/}
            chroot_run "Regenerating initramfs" mkinitcpio -p "${preset%.preset}"
            regenerated=1
        done
        [[ $regenerated == 1 ]] \
            || fail "No mkinitcpio preset names an installed kernel; no initramfs can be regenerated safely."
    elif chroot_has update-initramfs; then
        chroot_run "Regenerating initramfs" update-initramfs -u -k all
    elif chroot_has dracut; then
        chroot_run "Regenerating initramfs" dracut --regenerate-all --force
    else
        fail "No supported initramfs generator was found in the installed system."
    fi
}

detect_grub_commands() {
    if ! chroot_has grub-install && chroot_has grub2-install; then
        GRUB_INSTALL_COMMAND=grub2-install
    fi
    if ! chroot_has grub-mkconfig && chroot_has grub2-mkconfig; then
        GRUB_CONFIG_COMMAND=grub2-mkconfig
    fi
    if chroot_has grub-script-check; then
        GRUB_SCRIPT_CHECK_COMMAND=grub-script-check
    elif chroot_has grub2-script-check; then
        GRUB_SCRIPT_CHECK_COMMAND=grub2-script-check
    fi
    chroot_has "$GRUB_INSTALL_COMMAND" || fail "No GRUB installation command was found."
    chroot_has "$GRUB_CONFIG_COMMAND" || fail "No GRUB configuration command was found."
}

validate_boot_files() {
    local config="$MOUNT_POINT$GRUB_CONFIG_PATH"
    local default_output="" kernel_lines
    show_progress "Validating repaired boot files"
    [[ -s "$config" ]] || fail "The generated GRUB configuration is missing or empty."

    if [[ -n "$GRUB_SCRIPT_CHECK_COMMAND" ]]; then
        chroot_run "Checking GRUB configuration" "$GRUB_SCRIPT_CHECK_COMMAND" "$GRUB_CONFIG_PATH"
    fi

    if ! find "$MOUNT_POINT/boot" -maxdepth 1 \( -type f -o -type l \) \
        \( -name 'vmlinuz-*' -o -name 'vmlinuz-linux*' \) -print -quit | grep -q . \
        && ! find "$MOUNT_POINT/boot/EFI/Linux" -maxdepth 1 -type f -name '*.efi' \
            -print -quit 2>/dev/null | grep -q .; then
        fail "No bootable kernel image was found after the repair."
    fi

    if kernel_lines=$(grep -E '^[[:space:]]*(linux|linuxefi)[[:space:]]' "$config"); then
        find "$MOUNT_POINT/boot" -maxdepth 1 \( -type f -o -type l \) \
            \( -name 'initramfs-*.img' -o -name 'initrd.img-*' \) -print -quit | grep -q . \
            || fail "No initramfs image was found after regeneration."
        grep -Fq "root=UUID=$ROOT_UUID" "$config" \
            || fail "The generated GRUB configuration does not reference the selected root UUID."

        # The name ends at a delimiter: "@" is not "@home".
        if [[ "$ROOT_FILESYSTEM" == btrfs && -n "$ROOT_SUBVOL" \
            && ! "$kernel_lines" =~ subvol=/?"$ROOT_SUBVOL"([[:space:],\"\']|$) ]]; then
            default_output=$(btrfs subvolume get-default "$MOUNT_POINT" 2>/dev/null || true)
            [[ "$default_output" == *" path $ROOT_SUBVOL" ]] \
                || fail "The generated GRUB configuration does not reference the detected Btrfs root subvolume."
        fi
    fi
}

repair_arch_packages() {
    local complete=$1
    local keyring
    # Pamac may have opened the system since it was mounted here.
    refuse_system_managed_by_pamac
    chroot_run "Removing stale package lock" rm -f /var/lib/pacman/db.lck
    if [[ "$complete" == 1 ]]; then
        for keyring in archlinux manjaro biglinux; do
            if manjaro-chroot "$MOUNT_POINT" test -e "/usr/share/pacman/keyrings/$keyring.gpg"; then
                chroot_run "Refreshing package signing keys" pacman-key --populate "$keyring"
            fi
        done
        chroot_run "Updating the installed system" pacman --noconfirm -Syu
    fi
    chroot_run "Reinstalling GRUB package" pacman --noconfirm -S grub
    if manjaro-chroot "$MOUNT_POINT" pacman -Q grub-theme-biglinux >/dev/null 2>&1; then
        if ! manjaro-chroot "$MOUNT_POINT" pacman --noconfirm -S grub-theme-biglinux; then
            log_message "Warning: optional BigLinux GRUB theme could not be reinstalled"
        fi
    fi
}

# A step of the recovery that could not be done; the restore goes on.
warn_step() {
    log_message "Warning: $1"
    printf 'EVENT:WARNING:%s\n' "$1"
}

# The account SDDM logs in by itself, if any. SDDM reads its drop-ins and then
# /etc/sddm.conf, a later value overriding an earlier one; only [Autologin]
# holds User, and an empty value turns automatic login off. As SDDM does, a
# line is cut at its first # and trimmed, a line with = is an assignment, and
# a section name matches exactly.
sddm_autologin_user() {
    awk '
        FNR == 1 { section = "" }
        { sub(/#.*/, ""); sub(/^[[:space:]]+/, ""); sub(/[[:space:]]+$/, "") }
        !index($0, "=") && /^\[.*\]$/ { section = $0; next }
        section == "[Autologin]" && /^User[[:space:]]*=/ {
            user = $0
            sub(/^[^=]*=[[:space:]]*/, "", user)
        }
        END { print user }
    ' "$@"
}

# Plasma Login's [Autologin] becomes USER in a Wayland session, or no automatic
# login when USER is empty; other keys stay. KConfig reads [Autologin][$i] as
# the same group, locked, so it goes too. The file is replaced whole. A link
# there could point outside the installed system, so a link is refused rather
# than followed.
write_plasmalogin_autologin() {
    local config=$1 user=$2 new
    [[ ! -L "${config%/*}" && ! -L "$config" ]] || return 1
    new=$(mktemp "$config.XXXXXX") || return 1
    if ! {
        printf '[Autologin]\nUser=%s\nSession=plasma\n' "$user" &&
        if [[ -f "$config" ]]; then awk '
            /^[[:space:]]*\[/ { section = $0; sub(/#.*/, "", section); gsub(/[[:space:]]/, "", section) }
            index(section, "[Autologin]") == 1 { next }
            { print }
        ' "$config"; fi
    } >"$new" || ! chmod 644 "$new" || ! mv -fT "$new" "$config"; then
        rm -f "$new"
        return 1
    fi
}

# After weeks without updates a system can come back without a desktop: Plasma
# dropped its X11 session, so SDDM set to start it fails, and the NVIDIA 470xx
# driver, which has no Wayland support, leaves a black screen. The driver
# manager first picks a driver the session can draw with; then an SDDM login
# screen moves to Plasma Login with the BigLinux theme, keeping the account
# that logs in by itself. A step that fails is reported and GRUB is still
# restored.
repair_desktop_after_update() {
    local help="" user="" files=() config remove=() package display_manager
    # --no-load keeps the driver manager from loading modules into the kernel of
    # the live medium, which would take the rescue session's own devices; a
    # version without it is not run at all.
    if ! chroot_has big-driver-manager-cli; then
        warn_step "The driver manager is not installed, so the video driver was not checked."
    else
        help=$(manjaro-chroot "$MOUNT_POINT" big-driver-manager-cli gpu install --help 2>/dev/null) || help=""
        if [[ $help != *--no-load* ]]; then
            warn_step "The driver manager is too old to change the driver from a live system; the one installed stays."
        else
            show_progress "Choosing a video driver for this hardware"
            manjaro-chroot "$MOUNT_POINT" big-driver-manager-cli gpu install --no-load \
                || warn_step "The video driver could not be changed; the one installed stays."
        fi
    fi

    display_manager=$(readlink "$MOUNT_POINT/etc/systemd/system/display-manager.service" 2>/dev/null) || return 0
    [[ ${display_manager##*/} == sddm.service ]] || return 0
    [[ -e "$MOUNT_POINT/usr/share/wayland-sessions/plasma.desktop" ]] || return 0
    # The driver manager keeps 470xx only where an X11 session can use it, or
    # when it could not run; Plasma Login draws in Wayland, so SDDM stays.
    if manjaro-chroot "$MOUNT_POINT" pacman -Q nvidia-470xx-utils >/dev/null 2>&1; then
        warn_step "The NVIDIA 470xx driver stays and has no Wayland support, so SDDM was kept."
        return 0
    fi

    # Every file that is not hidden, whatever its name, as SDDM reads them. A
    # link would be read through the live system, not the installed one.
    for config in "$MOUNT_POINT"/usr/lib/sddm/sddm.conf.d/* \
        "$MOUNT_POINT"/etc/sddm.conf.d/* "$MOUNT_POINT/etc/sddm.conf"; do
        if [[ -L "$config" ]]; then
            warn_step "An SDDM setting is a link, so its automatic login could not be read; SDDM was kept."
            return 0
        fi
        [[ -f "$config" ]] && files+=("$config")
    done
    ((${#files[@]})) && user=$(sddm_autologin_user "${files[@]}")

    show_progress "Switching the login screen to Plasma Login"
    if ! manjaro-chroot "$MOUNT_POINT" pacman --noconfirm -S --needed \
        plasma-login-manager plasma-login-manager-theme-biglinux; then
        warn_step "Plasma Login could not be installed; SDDM stays the login screen."
        return 0
    fi
    # Written without an account too: an automatic login left in Plasma Login's
    # settings from before would start once it is the login screen.
    if ! write_plasmalogin_autologin "$MOUNT_POINT/etc/plasmalogin.conf" "$user"; then
        warn_step "Plasma Login's automatic login could not be set; SDDM stays the login screen."
        return 0
    fi
    if ! manjaro-chroot "$MOUNT_POINT" systemctl enable --force plasmalogin.service; then
        warn_step "Plasma Login was installed but could not be made the login screen."
        return 0
    fi
    [[ -n "$user" ]] && log_message "Kept automatic login for $user, now in a Wayland session"
    for package in sddm sddm-kcm; do
        manjaro-chroot "$MOUNT_POINT" pacman -Q "$package" >/dev/null 2>&1 && remove+=("$package")
    done
    manjaro-chroot "$MOUNT_POINT" pacman --noconfirm -R "${remove[@]}" \
        || log_message "SDDM stays installed because another package needs it; Plasma Login is the login screen"
}
