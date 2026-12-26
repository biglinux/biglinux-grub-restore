import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest


PROJECT_APP = Path(__file__).parents[1] / "usr/share/biglinux/grub-restore"
sys.path.insert(0, str(PROJECT_APP))

from backend.system_interface import EFI_PARTTYPE_GUID, SystemInterface  # noqa: E402


def device(
    path,
    device_type,
    *,
    fstype=None,
    uuid=None,
    partuuid=None,
    parttype=None,
    model=None,
    size=0,
    pttype=None,
    rm=False,
    mountpoints=None,
    children=None,
):
    name = path.removeprefix("/dev/")
    return {
        "path": path,
        "name": name,
        "kname": name,
        "type": device_type,
        "fstype": fstype,
        "uuid": uuid,
        "partuuid": partuuid,
        "parttype": parttype,
        "partlabel": None,
        "label": None,
        "pkname": None,
        "model": model,
        "size": size,
        "pttype": pttype,
        "rm": rm,
        "mountpoints": mountpoints or [],
        "children": children or [],
    }


def inventory():
    return {
        "blockdevices": [
            device(
                "/dev/sda",
                "disk",
                model="Live USB",
                size=16_000_000_000,
                pttype="gpt",
                rm=True,
                children=[
                    device(
                        "/dev/sda1",
                        "part",
                        fstype="vfat",
                        uuid="LIVE-EFI",
                        parttype=EFI_PARTTYPE_GUID,
                        mountpoints=["/run/miso/bootmnt"],
                    )
                ],
            ),
            device(
                "/dev/nvme0n1",
                "disk",
                model="Fast NVMe",
                size=1_000_000_000_000,
                pttype="gpt",
                children=[
                    device(
                        "/dev/nvme0n1p1",
                        "part",
                        fstype="vfat",
                        uuid="SYSTEM-EFI",
                        partuuid="esp-partuuid",
                        parttype=EFI_PARTTYPE_GUID,
                        size=536_870_912,
                    ),
                    device(
                        "/dev/nvme0n1p2",
                        "part",
                        fstype="btrfs",
                        uuid="ROOT-UUID",
                        size=999_000_000_000,
                    ),
                    device(
                        "/dev/nvme0n1p3",
                        "part",
                        fstype="ext4",
                        uuid="BOOT-UUID",
                        size=1_073_741_824,
                    ),
                ],
            ),
            device(
                "/dev/sdb",
                "disk",
                model="Data Disk",
                size=2_000_000_000_000,
                pttype="gpt",
                children=[
                    device(
                        "/dev/sdb1",
                        "part",
                        fstype="vfat",
                        uuid="FAT-DATA",
                        size=10_000_000_000,
                    )
                ],
            ),
        ]
    }


class FakeRunner:
    def __init__(self, block_inventory):
        self.block_inventory = block_inventory
        self.calls = []
        self.os_prober_output = "/dev/nvme0n1p2:BigCommunity:BigLinux:linux\n"
        self.mount_returncode = 32
        self.btrfs_subvolume_output = ""

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        if args[0] == "lsblk":
            return subprocess.CompletedProcess(args, 0, json.dumps(self.block_inventory), "")
        if args[0] == "os-prober":
            return subprocess.CompletedProcess(args, 0, self.os_prober_output, "")
        if args[0] == "mount":
            return subprocess.CompletedProcess(
                args,
                self.mount_returncode,
                "",
                "" if self.mount_returncode == 0 else "fixture does not mount",
            )
        if args[:3] == ["btrfs", "subvolume", "list"]:
            return subprocess.CompletedProcess(args, 0, self.btrfs_subvolume_output, "")
        return subprocess.CompletedProcess(args, 0, "", "")


def build_interface(tmp_path):
    runner = FakeRunner(inventory())
    interface = SystemInterface(command_runner=runner, runtime_dir=tmp_path / "session")
    return interface, runner


def test_detection_excludes_live_and_regular_fat_partitions(tmp_path):
    interface, _runner = build_interface(tmp_path)

    interface.detect_systems()

    assert [item["device"] for item in interface.efi_partitions] == ["/dev/nvme0n1p1"]
    assert [item["partition"] for item in interface.detected_systems] == ["/dev/nvme0n1p2"]
    assert interface.detected_systems[0]["disk"] == "/dev/nvme0n1"
    assert "/dev/sda" not in [item["device"] for item in interface.grub_disks]


def test_detection_inspects_filesystems_when_os_prober_returns_nothing(tmp_path):
    interface, runner = build_interface(tmp_path)
    runner.os_prober_output = ""
    runner.mount_returncode = 0
    runner.btrfs_subvolume_output = "ID 256 gen 1 top level 5 path @\n"
    (interface.probe_point / "@/etc").mkdir(parents=True)
    (interface.probe_point / "@/etc/os-release").write_text(
        'ID=biglinux\nPRETTY_NAME="BigLinux fallback"\n', encoding="utf-8"
    )

    interface.detect_systems()

    assert [item["partition"] for item in interface.detected_systems] == ["/dev/nvme0n1p2"]
    assert interface.detected_systems[0]["name"] == "BigLinux fallback"
    assert interface.detected_systems[0]["root_subvol"] == "@"


@pytest.mark.parametrize(
    ("held", "mounted_uuid", "found"),
    [
        (True, "HELD-UUID", ["/dev/mapper/root"]),
        (True, "OTHER-UUID", []),
        (False, "OTHER-UUID", ["/dev/mapper/root"]),
    ],
)
def test_ext4_system_held_by_pamac_is_listed(tmp_path, held, mounted_uuid, found):
    """The kernel refuses a read-only mount of what Pamac holds read-write, and
    Pamac can move to another system while the disks are read."""
    block_inventory = inventory()
    block_inventory["blockdevices"][1]["children"].append(
        device(
            "/dev/mapper/root",
            "crypt",
            fstype="ext4",
            uuid="HELD-UUID",
            mountpoints=["/run/pamac/installation"],
        )
    )
    runner = FakeRunner(block_inventory)
    runner.os_prober_output = ""

    def mounts(args, **options):
        if args[:3] == ["findmnt", "-no", "UUID"]:
            return subprocess.CompletedProcess(args, 0, f"{mounted_uuid}\n", "")
        mountable = "--bind" in args or (not held and "/dev/mapper/root" in args)
        runner.mount_returncode = 0 if mountable else 32
        return runner(args, **options)

    interface = SystemInterface(command_runner=mounts, runtime_dir=tmp_path / "session")
    (interface.probe_point / "etc").mkdir()
    (interface.probe_point / "etc/os-release").write_text("ID=biglinux\n", encoding="utf-8")

    interface.detect_systems()

    assert [item["partition"] for item in interface.detected_systems] == found


def test_filesystem_fallback_excludes_every_partition_on_live_disk(tmp_path):
    block_inventory = inventory()
    block_inventory["blockdevices"][0]["children"].append(
        device("/dev/sda2", "part", fstype="ext4", uuid="LIVE-ROOT")
    )
    interface = SystemInterface(
        command_runner=FakeRunner(block_inventory), runtime_dir=tmp_path / "session"
    )
    interface._load_block_inventory()

    candidates = interface._filesystem_system_candidates()

    assert "/dev/sda2" not in [item["partition"] for item in candidates]


def test_recommends_esp_on_same_physical_disk(tmp_path):
    interface, _runner = build_interface(tmp_path)
    interface.detect_systems()

    ranked = interface.recommend_efi_partitions(interface.detected_systems[0])

    assert ranked[0]["device"] == "/dev/nvme0n1p1"
    assert ranked[0]["recommended"] is True
    assert ranked[0]["score"] == 60


def test_fstab_match_has_strongest_recommendation(tmp_path):
    interface, _runner = build_interface(tmp_path)
    interface.detect_systems()
    system = interface.detected_systems[0]
    system["efi_partition"] = "/dev/nvme0n1p1"

    ranked = interface.recommend_efi_partitions(system)

    assert ranked[0]["score"] == 160
    assert "boot/efi" in ranked[0]["reason"]


def test_parser_rejects_duplicate_and_non_linux_results(tmp_path):
    interface, _runner = build_interface(tmp_path)
    interface._load_block_inventory()
    output = "\n".join(
        [
            "/dev/nvme0n1p2:BigLinux:BigLinux:linux",
            "/dev/nvme0n1p2:BigLinux:BigLinux:linux",
            "/dev/nvme0n1p1:Windows:Windows:chain",
        ]
    )

    systems = interface._parse_os_prober(output)

    assert len(systems) == 1
    assert systems[0]["filesystem"] == "btrfs"
    assert systems[0]["uuid"] == "ROOT-UUID"


def test_runtime_directory_is_private(tmp_path):
    runtime = tmp_path / "session"
    interface = SystemInterface(command_runner=FakeRunner(inventory()), runtime_dir=runtime)

    assert stat.S_IMODE(os.stat(runtime).st_mode) == 0o700
    assert interface.mount_point.parent == runtime


def test_fstab_resolves_subvolume_boot_and_efi(tmp_path):
    interface, _runner = build_interface(tmp_path)
    interface._load_block_inventory()
    root = tmp_path / "mounted-root"
    (root / "etc").mkdir(parents=True)
    (root / "etc/os-release").write_text(
        'ID=biglinux\nPRETTY_NAME="BigLinux Test"\n', encoding="utf-8"
    )
    (root / "etc/fstab").write_text(
        "UUID=ROOT-UUID / btrfs defaults,subvol=@system 0 0\n"
        "UUID=BOOT-UUID /boot ext4 defaults 0 2\n"
        "UUID=SYSTEM-EFI /boot/efi vfat umask=0077 0 2\n",
        encoding="utf-8",
    )
    system = {
        "filesystem": "btrfs",
        "name": "Detected",
        "root_subvol": "",
        "boot_partition": "",
        "boot_subvol": "",
        "efi_partition": "",
        "efi_mountpoint": "/boot/efi",
    }

    interface._read_installation_metadata(root, system)

    assert system["root_subvol"] == "@system"
    assert system["boot_partition"] == "/dev/nvme0n1p3"
    assert system["efi_partition"] == "/dev/nvme0n1p1"
    assert system["efi_mountpoint"] == "/boot/efi"
    assert system["name"] == "BigLinux Test"
    assert system["supported"] is True


def test_stale_fstab_does_not_override_detected_root_subvolume(tmp_path):
    interface, _runner = build_interface(tmp_path)
    interface._load_block_inventory()
    root = tmp_path / "mounted-root"
    (root / "etc").mkdir(parents=True)
    (root / "etc/os-release").write_text("ID=biglinux\n", encoding="utf-8")
    (root / "etc/fstab").write_text(
        "UUID=OLD-ROOT / btrfs defaults,subvol=@old 0 0\n", encoding="utf-8"
    )
    system = {
        "filesystem": "btrfs",
        "name": "Detected",
        "root_subvol": "@system",
        "boot_partition": "",
        "boot_subvol": "",
        "efi_partition": "",
        "efi_mountpoint": "/boot/efi",
    }

    interface._read_installation_metadata(root, system)

    assert system["root_subvol"] == "@system"
    assert system["fstab_root_subvol"] == "@old"
    assert system["fstab_root_path"] == ""


def test_human_readable_sizes():
    assert SystemInterface.format_size(536_870_912) == "512.0 MiB"
    assert SystemInterface.format_size(1_073_741_824) == "1.0 GiB"


def test_cancel_restore_terminates_the_process_group(tmp_path):
    interface, _runner = build_interface(tmp_path)
    interface.current_process = subprocess.Popen(["bash", "-c", "sleep 30"], start_new_session=True)

    interface.cancel_restore()
    return_code = interface.current_process.wait(timeout=2)

    assert return_code < 0


def test_runtime_is_not_removed_when_mount_cleanup_fails(tmp_path):
    interface, _runner = build_interface(tmp_path)
    interface.cleanup_chroot = lambda: subprocess.CompletedProcess([], 1, "", "busy")

    interface.cleanup_runtime()

    assert interface.runtime_dir.exists()


def create_boot_fixture(interface, *, root_spec, fstab_subvol, grub_uuid, grub_subvol):
    root = interface.mount_point
    (root / "etc").mkdir(parents=True, exist_ok=True)
    (root / "boot/grub").mkdir(parents=True, exist_ok=True)
    (root / "usr/bin").mkdir(parents=True, exist_ok=True)
    (root / "etc/mkinitcpio.d").mkdir(parents=True, exist_ok=True)
    (root / "etc/os-release").write_text("ID=biglinux\n", encoding="utf-8")
    (root / "etc/fstab").write_text(
        f"{root_spec} / btrfs defaults,subvol={fstab_subvol} 0 0\n",
        encoding="utf-8",
    )
    (root / "boot/vmlinuz-linux").touch()
    (root / "boot/initramfs-linux.img").touch()
    (root / "usr/bin/mkinitcpio").touch()
    (root / "etc/mkinitcpio.conf").write_text(
        "HOOKS=(base udev autodetect block filesystems fsck)\n", encoding="utf-8"
    )
    (root / "etc/mkinitcpio.d/linux.preset").touch()
    (root / "boot/grub/grub.cfg").write_text(
        f"menuentry test {{\n  linux /boot/vmlinuz-linux root=UUID={grub_uuid} "
        f"rootflags=subvol={grub_subvol} rw\n}}\n",
        encoding="utf-8",
    )


def selected_system():
    return {
        "partition": "/dev/nvme0n1p2",
        "filesystem": "btrfs",
        "uuid": "ROOT-UUID",
        "root_subvol": "@system",
        "boot_partition": "",
        "boot_subvol": "",
        "efi_mountpoint": "/boot/efi",
        "distro_id": "biglinux",
        "supported": True,
    }


def test_boot_diagnostics_accept_matching_root_configuration(tmp_path):
    interface, _runner = build_interface(tmp_path)
    interface._load_block_inventory()
    system = selected_system()
    interface.save_selection(system, effective_boot_mode="EFI")
    create_boot_fixture(
        interface,
        root_spec="UUID=ROOT-UUID",
        fstab_subvol="@system",
        grub_uuid="ROOT-UUID",
        grub_subvol="@system",
    )

    report = interface.diagnose_mounted_system()

    assert report["status"] == "ok"
    assert report["blocking"] is False
    assert report["issues"] == []


def test_boot_diagnostics_offers_repair_for_stale_fstab(tmp_path):
    interface, _runner = build_interface(tmp_path)
    interface._load_block_inventory()
    system = selected_system()
    interface.save_selection(system, effective_boot_mode="EFI")
    create_boot_fixture(
        interface,
        root_spec="UUID=OLD-ROOT",
        fstab_subvol="@old",
        grub_uuid="OLD-ROOT",
        grub_subvol="@old",
    )

    report = interface.diagnose_mounted_system()
    codes = {issue["code"] for issue in report["issues"]}

    assert report["status"] == "repair"
    assert report["blocking"] is False
    assert report["repairable"] is True
    assert report["requires_confirmation"] is True
    assert {"fstab_root_mismatch", "fstab_subvol_mismatch"} <= codes
    assert {"grub_root_mismatch", "grub_subvol_mismatch"} <= codes


def test_boot_diagnostics_offers_repair_for_wrong_fstab_filesystem(tmp_path):
    interface, _runner = build_interface(tmp_path)
    interface._load_block_inventory()
    system = selected_system()
    interface.save_selection(system, effective_boot_mode="EFI")
    create_boot_fixture(
        interface,
        root_spec="UUID=ROOT-UUID",
        fstab_subvol="@system",
        grub_uuid="ROOT-UUID",
        grub_subvol="@system",
    )
    fstab = interface.mount_point / "etc/fstab"
    fstab.write_text("UUID=ROOT-UUID / ext4 defaults,subvol=@system 0 0\n", encoding="utf-8")

    report = interface.diagnose_mounted_system()

    assert report["status"] == "repair"
    assert report["repair_fstab"] is True
    assert "fstab_filesystem_mismatch" in {issue["code"] for issue in report["issues"]}


def test_boot_diagnostics_blocks_missing_kernel(tmp_path):
    interface, _runner = build_interface(tmp_path)
    interface._load_block_inventory()
    system = selected_system()
    interface.save_selection(system, effective_boot_mode="EFI")
    create_boot_fixture(
        interface,
        root_spec="UUID=ROOT-UUID",
        fstab_subvol="@system",
        grub_uuid="ROOT-UUID",
        grub_subvol="@system",
    )
    (interface.mount_point / "boot/vmlinuz-linux").unlink()

    report = interface.diagnose_mounted_system()

    assert report["status"] == "blocked"
    assert report["blocking"] is True
    assert "missing_kernel" in {issue["code"] for issue in report["issues"]}


def test_boot_diagnostics_offers_repair_for_missing_mkinitcpio_hooks(tmp_path):
    interface, _runner = build_interface(tmp_path)
    interface._load_block_inventory()
    system = selected_system()
    interface.save_selection(system, effective_boot_mode="EFI")
    create_boot_fixture(
        interface,
        root_spec="UUID=ROOT-UUID",
        fstab_subvol="@system",
        grub_uuid="ROOT-UUID",
        grub_subvol="@system",
    )
    (interface.mount_point / "etc/mkinitcpio.conf").write_text(
        "HOOKS=(base udev autodetect fsck)\n", encoding="utf-8"
    )

    report = interface.diagnose_mounted_system()

    assert report["status"] == "repair"
    assert report["repair_mkinitcpio"] is True
    assert report["missing_mkinitcpio_hooks"] == ["block", "filesystems"]


def test_boot_diagnostics_blocks_missing_mkinitcpio_presets(tmp_path):
    interface, _runner = build_interface(tmp_path)
    interface._load_block_inventory()
    system = selected_system()
    interface.save_selection(system, effective_boot_mode="EFI")
    create_boot_fixture(
        interface,
        root_spec="UUID=ROOT-UUID",
        fstab_subvol="@system",
        grub_uuid="ROOT-UUID",
        grub_subvol="@system",
    )
    (interface.mount_point / "etc/mkinitcpio.d/linux.preset").unlink()

    report = interface.diagnose_mounted_system()

    assert report["status"] == "blocked"
    assert "missing_mkinitcpio_presets" in {issue["code"] for issue in report["issues"]}


def test_backend_arguments_include_root_identity(tmp_path, monkeypatch):
    interface, _runner = build_interface(tmp_path)
    interface._load_block_inventory()
    system = selected_system()
    interface.save_selection(system, effective_boot_mode="EFI")
    monkeypatch.setattr(interface, "_validate_device", lambda path, *, expected_types: path)

    arguments = interface._backend_arguments(include_target=False)

    assert arguments[arguments.index("--root-uuid") + 1] == "ROOT-UUID"
    assert arguments[arguments.index("--root-subvol") + 1] == "@system"


def test_legacy_targets_skip_zram(tmp_path):
    interface, runner = build_interface(tmp_path)
    runner.block_inventory["blockdevices"].append(device("/dev/zram0", "disk", size=4_000_000))

    interface.detect_systems()

    assert [disk["device"] for disk in interface.grub_disks] == ["/dev/nvme0n1", "/dev/sdb"]


def grub_on(*disks):
    def read_boot_sector(path):
        return b"\xeb\x63\x90GRUB \x00Geom" if path in disks else b"\x00" * 512

    return staticmethod(read_boot_sector)


def test_legacy_targets_mark_grub_and_boot_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(SystemInterface, "_read_boot_sector", grub_on("/dev/sdb"))
    interface, _runner = build_interface(tmp_path)
    interface.detect_systems()

    marks = {disk["device"]: disk["has_grub"] for disk in interface.grub_disks}

    assert marks == {"/dev/nvme0n1": False, "/dev/sdb": True}
    assert interface.recommend_grub_disk(selected_system()) == "/dev/nvme0n1"


def test_diagnosis_warns_of_other_grub_disks(tmp_path, monkeypatch):
    monkeypatch.setattr(SystemInterface, "_read_boot_sector", grub_on("/dev/nvme0n1", "/dev/sdb"))
    interface, _runner = build_interface(tmp_path)
    interface.detect_systems()
    interface.save_selection(
        selected_system(), selected_disk="/dev/nvme0n1", effective_boot_mode="LEGACY"
    )
    create_boot_fixture(
        interface,
        root_spec="UUID=ROOT-UUID",
        fstab_subvol="@system",
        grub_uuid="ROOT-UUID",
        grub_subvol="@system",
    )

    report = interface.diagnose_mounted_system()

    assert [issue["code"] for issue in report["issues"]] == ["grub_on_other_disks"]
    assert "/dev/sdb" in report["issues"][0]["message"]
    assert report["status"] == "warning"


def encrypted_inventory(*, opened):
    container = device(
        "/dev/sdc2", "part", fstype="crypto_LUKS", uuid="bb752a3a-aa06", size=40_000_000_000
    )
    if opened:
        container["children"] = [device("/dev/mapper/luks-bb752a3a-aa06", "crypt", fstype="btrfs")]
    payload = inventory()
    payload["blockdevices"].append(
        device("/dev/sdc", "disk", pttype="gpt", size=40_000_000_000, children=[container])
    )
    return payload


def test_locked_luks_lists_closed_containers(tmp_path):
    interface, runner = build_interface(tmp_path)
    runner.block_inventory = encrypted_inventory(opened=False)
    interface._load_block_inventory()
    assert [part["path"] for part in interface.locked_luks_partitions()] == ["/dev/sdc2"]

    runner.block_inventory = encrypted_inventory(opened=True)
    interface._load_block_inventory()
    assert interface.locked_luks_partitions() == []


def test_unlock_reports_rejected_passphrase(tmp_path, monkeypatch):
    interface, runner = build_interface(tmp_path)
    runner.block_inventory = encrypted_inventory(opened=False)
    interface._load_block_inventory()
    monkeypatch.setattr(interface, "_validate_device", lambda path, *, expected_types: path)
    received = {}

    def cryptsetup(args, **kwargs):
        received.update(args=args, input=kwargs.get("input"))
        return subprocess.CompletedProcess(args, 2, "", "No key available with this passphrase.")

    interface._run = cryptsetup

    assert interface.unlock_luks("/dev/sdc2", "wrong") is False
    assert received["args"][-2:] == ["/dev/sdc2", "luks-bb752a3a-aa06"]
    assert "--key-file=-" in received["args"]
    assert received["input"] == "wrong"


def test_cleanup_closes_only_opened_luks(tmp_path, monkeypatch):
    interface, runner = build_interface(tmp_path)
    runner.block_inventory = encrypted_inventory(opened=False)
    interface._load_block_inventory()
    monkeypatch.setattr(interface, "_validate_device", lambda path, *, expected_types: path)

    assert interface.unlock_luks("/dev/sdc2", "secret") is True
    interface.cleanup_runtime()

    closes = [call for call in runner.calls if call[:2] == ["cryptsetup", "close"]]
    assert closes == [["cryptsetup", "close", "luks-bb752a3a-aa06"]]
