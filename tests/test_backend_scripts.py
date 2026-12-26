import subprocess
from pathlib import Path

import pytest

BACKEND = Path(__file__).parents[1] / "usr/share/biglinux/grub-restore/backend"


def test_backend_scripts_have_valid_bash_syntax():
    scripts = [
        BACKEND / "common.sh",
        BACKEND / "prepare-chroot.sh",
        BACKEND / "cleanup-chroot.sh",
        BACKEND / "grub-restore",
        BACKEND / "grub-apply-efi",
        BACKEND / "grub-apply-legacy",
    ]
    for script in scripts:
        subprocess.run(["bash", "-n", script], check=True)


def test_package_repair_runs_before_grub_command_detection():
    for script_name in ("grub-apply-efi", "grub-apply-legacy"):
        script = (BACKEND / script_name).read_text(encoding="utf-8")

        assert script.index('case "$RESTORE_MODE"') < script.index("detect_grub_commands")


def test_cleanup_rejects_global_mount_point():
    result = subprocess.run(
        [BACKEND / "cleanup-chroot.sh", "--mount-point", "/mnt"],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "Unsafe mount point" in result.stderr


def test_cleanup_retries_busy_mounts_before_succeeding():
    script = r"""
source "$1"
MOUNT_POINT=/tmp/biglinux-grub-restore-test/mnt
attempts=0
findmnt() { printf '%s\n' "$MOUNT_POINT/boot/efi" "$MOUNT_POINT"; }
umount() {
    attempts=$((attempts + 1))
    (( attempts > 2 ))
}
sleep() { :; }
cleanup_mount_tree
printf 'attempts=%s\n' "$attempts"
"""

    result = subprocess.run(
        ["bash", "-c", script, "bash", BACKEND / "common.sh"],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "attempts=4" in result.stdout


def test_cleanup_lazy_detaches_after_repeated_busy_mounts():
    script = r"""
source "$1"
MOUNT_POINT=/tmp/biglinux-grub-restore-test/mnt
findmnt() { printf '%s\n' "$MOUNT_POINT"; }
umount() { [[ "$1" == "--lazy" ]]; }
sleep() { :; }
cleanup_mount_tree
"""

    result = subprocess.run(
        ["bash", "-c", script, "bash", BACKEND / "common.sh"],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "lazy-detached busy recovery mount" in result.stderr


def test_cleanup_unmounts_nested_mount_paths():
    # findmnt draws a tree unless asked for a list, and umount cannot use a
    # path that starts with the tree's branch characters.
    script = r"""
source "$1"
MOUNT_POINT=/tmp/biglinux-grub-restore-test/mnt
findmnt() {
    if [[ "$1" == *l* ]]; then
        printf '%s\n' "$MOUNT_POINT" "$MOUNT_POINT/boot/efi"
    else
        printf '%s\n' "$MOUNT_POINT" "└─$MOUNT_POINT/boot/efi"
    fi
}
umount() { printf 'umount %s\n' "$2"; }
cleanup_mount_tree
"""

    result = subprocess.run(
        ["bash", "-c", script, "bash", BACKEND / "common.sh"],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "umount /tmp/biglinux-grub-restore-test/mnt/boot/efi",
        "umount /tmp/biglinux-grub-restore-test/mnt",
    ]


@pytest.mark.parametrize(
    ("managed", "refused"),
    [
        ('echo "ROOT-UUID"', True),
        # Something is mounted and its filesystem cannot be named.
        ("echo", True),
        ('echo "OTHER-UUID"', False),
        ("return 1", False),
    ],
)
def test_system_managed_by_pamac_refused(tmp_path, managed, refused):
    """Two package managers writing one system would lose its data."""
    script = f"""
source "$1"
MOUNT_POINT=$2
ROOT_PARTITION=/dev/mapper/root
require_block_device() {{ :; }}
findmnt() {{ [[ "${{!#}}" == /run/pamac/installation ]] || return 1; {managed}; }}
blkid() {{ echo "ROOT-UUID"; }}
mount() {{ echo "mounted"; }}
trap 'echo "trapped"' ERR
mount_filesystems
"""

    result = subprocess.run(
        ["bash", "-c", script, "bash", BACKEND / "common.sh", tmp_path / "mnt"],
        text=True,
        capture_output=True,
        check=False,
    )

    assert (result.returncode != 0) is refused, result.stderr
    assert result.stdout == ("" if refused else "mounted\n")
    assert ("EVENT:ERROR:Pamac" in result.stderr) is refused


def test_repair_stops_when_pamac_opened_the_system(tmp_path):
    script = """
source "$1"
ROOT_PARTITION=/dev/mapper/root
findmnt() { echo "ROOT-UUID"; }
blkid() { echo "ROOT-UUID"; }
chroot_run() { echo "ran $*"; }
repair_arch_packages 0
"""

    result = subprocess.run(
        ["bash", "-c", script, "bash", BACKEND / "common.sh"],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert result.stdout == ""


def test_fstab_root_repair_creates_backup(tmp_path):
    mount_point = tmp_path / "mnt"
    fstab = mount_point / "etc/fstab"
    fstab.parent.mkdir(parents=True)
    original = "UUID=OLD / ext4 defaults,subvol=@old 0 0\n"
    fstab.write_text(original, encoding="utf-8")
    script = """
source "$1"
MOUNT_POINT=$2
ROOT_UUID=ROOT-UUID
ROOT_FILESYSTEM=btrfs
ROOT_SUBVOL=@system
REPAIR_FSTAB=1
READ_ONLY=0
repair_root_fstab
"""

    result = subprocess.run(
        ["bash", "-c", script, "bash", BACKEND / "common.sh", mount_point],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert fstab.read_text(encoding="utf-8") == (
        "UUID=ROOT-UUID / btrfs defaults,subvol=@system 0 0\n"
    )
    assert (fstab.parent / "fstab.biglinux-grub-restore.bak").read_text(
        encoding="utf-8"
    ) == original


def _validate_boot_files(root, grub_config, subvolume):
    boot = root / "boot"
    (boot / "grub").mkdir(parents=True, exist_ok=True)
    (boot / "vmlinuz-linux").touch()
    (boot / "initramfs-linux.img").touch()
    (boot / "grub/grub.cfg").write_text(grub_config, encoding="utf-8")
    script = """
source "$1"
MOUNT_POINT=$2
GRUB_CONFIG_PATH=/boot/grub/grub.cfg
GRUB_SCRIPT_CHECK_COMMAND=
ROOT_UUID=ROOT-UUID
ROOT_FILESYSTEM=btrfs
ROOT_SUBVOL=$3
btrfs() { printf 'ID 5 (FS_TREE)\\n'; }
validate_boot_files
"""
    return subprocess.run(
        ["bash", "-c", script, "bash", BACKEND / "common.sh", root, subvolume],
        text=True,
        capture_output=True,
        check=False,
    )


def test_subvolume_found_among_many_kernels(tmp_path):
    # More text than a pipe holds, so a reader that stops early breaks the writer.
    entry = "linux /@/boot/vmlinuz-linux root=UUID=ROOT-UUID rootflags=subvol=@ rw\n"

    found = _validate_boot_files(tmp_path, entry * 2000, "@")

    assert found.returncode == 0, found.stderr
    assert _validate_boot_files(tmp_path, entry * 2000, "@other").returncode != 0


@pytest.mark.parametrize(
    ("rootflags", "accepted"),
    [
        ("rootflags=subvol=@ rw", True),
        ("rootflags=subvol=/@", True),
        ("rootflags=subvol=@,compress=zstd rw", True),
        ("'rootflags=subvol=@' rw", True),
        ("rootflags=subvol=@home rw", False),
        ("rootflags=subvol=@/.snapshots/1/snapshot rw", False),
        ("rw", False),
    ],
)
def test_root_subvolume_name_matched_whole(tmp_path, rootflags, accepted):
    entry = f"linux /@/boot/vmlinuz-linux root=UUID=ROOT-UUID {rootflags}\n"

    result = _validate_boot_files(tmp_path, entry, "@")

    assert (result.returncode == 0) is accepted, result.stderr


def test_initramfs_regeneration_is_mandatory():
    script = """
source "$1"
MOUNT_POINT=/tmp/biglinux-grub-restore-test/mnt
chroot_has() { return 1; }
regenerate_initramfs
"""

    result = subprocess.run(
        ["bash", "-c", script, "bash", BACKEND / "common.sh"],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "No supported initramfs generator" in result.stderr


def test_mkinitcpio_repair_adds_required_hooks_and_backup(tmp_path):
    mount_point = tmp_path / "mnt"
    config = mount_point / "etc/mkinitcpio.conf"
    config.parent.mkdir(parents=True)
    original = "HOOKS=(base udev autodetect fsck)\n"
    config.write_text(original, encoding="utf-8")
    script = """
source "$1"
MOUNT_POINT=$2
REPAIR_MKINITCPIO=1
READ_ONLY=0
repair_mkinitcpio_config
"""

    result = subprocess.run(
        ["bash", "-c", script, "bash", BACKEND / "common.sh", mount_point],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert config.read_text(encoding="utf-8") == (
        "HOOKS=(base udev autodetect block filesystems fsck)\n"
    )
    assert (config.parent / "mkinitcpio.conf.biglinux-grub-restore.bak").read_text(
        encoding="utf-8"
    ) == original


def test_initramfs_skips_presets_without_kernel(tmp_path):
    mount_point = tmp_path / "biglinux-grub-restore-test/mnt"
    presets = mount_point / "etc/mkinitcpio.d"
    presets.mkdir(parents=True)
    (mount_point / "boot").mkdir()
    (mount_point / "boot/vmlinuz-6.18-x86_64").touch()
    (presets / "linux60.preset").write_text('ALL_kver="/boot/vmlinuz-6.0-x86_64"\n')
    (presets / "linux618.preset").write_text('ALL_kver="/boot/vmlinuz-6.18-x86_64"\n')
    (presets / "custom.preset").write_text("ALL_kver='6.18.2-1-MANJARO'\n")
    script = """
source "$1"
MOUNT_POINT=$2
chroot_has() { [[ $1 == mkinitcpio ]]; }
chroot_run() { shift; echo "RUN $*"; }
regenerate_initramfs
"""

    result = subprocess.run(
        ["bash", "-c", script, "bash", BACKEND / "common.sh", mount_point],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert sorted(line for line in result.stdout.splitlines() if line.startswith("RUN")) == [
        "RUN mkinitcpio -p custom",
        "RUN mkinitcpio -p linux618",
    ]


DESKTOP_REPAIR = r"""
source "$1"
MOUNT_POINT=$2
install_status=$3
legacy_status=$4
manjaro-chroot() {
    shift
    printf '%s\n' "$*" >>"$MOUNT_POINT/calls"
    case "$*" in
    "pacman -Q sddm") return 0 ;;
    "pacman -Q sddm-kcm") return 1 ;;
    "pacman --noconfirm -S --needed "*) return "$install_status" ;;
    "test -x /usr/bin/big-driver-manager-cli") return 0 ;;
    "big-driver-manager-cli gpu install --help") printf '  --no-load\n' ;;
    "pacman -Q nvidia-470xx-utils") return "$legacy_status" ;;
    esac
    return 0
}
repair_desktop_after_update
"""


def _desktop_repair(
    tmp_path,
    install_status,
    legacy_status=1,
    display_manager="sddm.service",
    sddm_user="ana",
    drop_in="autologin.conf",
):
    root = tmp_path / "root"
    (root / "etc/systemd/system").mkdir(parents=True)
    (root / "etc/systemd/system/display-manager.service").symlink_to(
        f"/usr/lib/systemd/system/{display_manager}"
    )
    (root / "usr/share/wayland-sessions").mkdir(parents=True)
    (root / "usr/share/wayland-sessions/plasma.desktop").touch()
    (root / "etc/sddm.conf.d").mkdir()
    (root / "etc/sddm.conf.d" / drop_in).write_text(
        f"[Autologin]\nUser={sddm_user}\nSession=plasmax11\n", encoding="utf-8"
    )
    (root / "etc/plasmalogin.conf").write_text(
        "[Autologin] # earlier\nUser=old\n[Theme]\nCurrent=biglinux\n[Autologin][$i]\nUser=old\n",
        encoding="utf-8",
    )
    calls_file = root / "calls"
    calls_file.touch()
    result = subprocess.run(
        ["bash", "-c", DESKTOP_REPAIR, "bash", BACKEND / "common.sh", root]
        + [str(install_status), str(legacy_status)],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return root, calls_file.read_text(encoding="utf-8").splitlines()


def test_sddm_gives_way_to_plasma_login_keeping_autologin(tmp_path):
    root, calls = _desktop_repair(tmp_path, 0)
    config = (root / "etc/plasmalogin.conf").read_text(encoding="utf-8")
    assert config == "[Autologin]\nUser=ana\nSession=plasma\n[Theme]\nCurrent=biglinux\n"

    assert "systemctl enable --force plasmalogin.service" in calls
    assert "pacman --noconfirm -R sddm" in calls
    # The driver comes first: Plasma Login draws with it.
    assert calls.index("big-driver-manager-cli gpu install --no-load") < calls.index(
        "systemctl enable --force plasmalogin.service"
    )


def test_drop_in_without_conf_suffix_read(tmp_path):
    root, _calls = _desktop_repair(tmp_path, 0, drop_in="90-local")
    config = (root / "etc/plasmalogin.conf").read_text(encoding="utf-8")
    assert config.startswith("[Autologin]\nUser=ana\n")


def test_linked_sddm_setting_keeps_sddm(tmp_path):
    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)
    (root / "etc/sddm.conf").symlink_to("/etc/sddm-shared.conf")
    _root, calls = _desktop_repair(tmp_path, 0)

    assert not any(call.startswith(("systemctl", "pacman --noconfirm")) for call in calls)


def test_stale_plasma_login_autologin_cleared(tmp_path):
    root, calls = _desktop_repair(tmp_path, 0, sddm_user="")
    config = (root / "etc/plasmalogin.conf").read_text(encoding="utf-8")
    assert config == "[Autologin]\nUser=\nSession=plasma\n[Theme]\nCurrent=biglinux\n"
    assert "systemctl enable --force plasmalogin.service" in calls


def test_plasma_login_settings_never_moved_into_a_folder(tmp_path):
    config = tmp_path / "plasmalogin.conf"
    config.mkdir()
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; write_plasmalogin_autologin "$2" ana', "bash"]
        + [str(BACKEND / "common.sh"), str(config)],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert not any(config.iterdir())


def test_sddm_stays_when_plasma_login_cannot_be_installed(tmp_path):
    _root, calls = _desktop_repair(tmp_path, 1)

    assert not any(call.startswith("systemctl") for call in calls)
    assert "pacman --noconfirm -R sddm" not in calls
    assert "big-driver-manager-cli gpu install --no-load" in calls


def test_sddm_autologin_follows_sddm_precedence(tmp_path):
    drop_in = tmp_path / "10-autologin.conf"
    drop_in.write_text("[Autologin]\nUser=ana\n", encoding="utf-8")
    main = tmp_path / "sddm.conf"
    cases = [
        ("[Autologin]\nUser=\n", ""),
        ("[Users]\nUser=bob\n", "ana"),
        ("[Autologin]\nUser=carla\n", "carla"),
        ("[Autologin] # login\nUser=dora # main account\n", "dora"),
        ("[Auto login]\nUser=eva\n", "ana"),
    ]
    for content, expected in cases:
        main.write_text(content, encoding="utf-8")
        result = subprocess.run(
            ["bash", "-c", 'source "$1"; shift; sddm_autologin_user "$@"', "bash"]
            + [str(BACKEND / "common.sh"), str(drop_in), str(main)],
            text=True,
            capture_output=True,
            check=True,
        )
        assert result.stdout.strip() == expected, content


def test_login_screen_stays_with_470xx_or_another_display_manager(tmp_path):
    _root, calls = _desktop_repair(tmp_path / "legacy", 0, legacy_status=0)
    assert not any(call.startswith(("systemctl", "pacman --noconfirm")) for call in calls)

    _root, calls = _desktop_repair(tmp_path / "gdm", 0, display_manager="gdm.service")
    assert not any(call.startswith(("systemctl", "pacman --noconfirm")) for call in calls)
