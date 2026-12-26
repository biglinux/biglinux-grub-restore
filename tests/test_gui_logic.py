import os
import pwd
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest


PROJECT_APP = Path(__file__).parents[1] / "usr/share/biglinux/grub-restore"
sys.path.insert(0, str(PROJECT_APP))

from gui.window import GrubRestoreWindow  # noqa: E402
from gui.application import GrubRestoreApplication  # noqa: E402
from backend.system_interface import SystemInterface  # noqa: E402
from gi.repository import Gio, GLib  # noqa: E402
from utils.translation import _  # noqa: E402


def test_failed_process_never_uses_success_copy():
    result = GrubRestoreWindow._get_result_messages(None, 1, False, "backend failed")

    assert result["title"] == _("Operation Failed!")
    assert result["description"] == "backend failed"


@pytest.mark.parametrize(
    ("mode", "exit_status", "cleanup_status", "succeeds"),
    [(4, 256, 0, True), (4, 0, 1, False), (5, 0, 0, True), (5, 256, 0, False), (5, 0, 1, False)],
)
def test_session_result(monkeypatch, mode, exit_status, cleanup_status, succeeds):
    finished = []
    monkeypatch.setattr(GLib, "idle_add", lambda callback, *args: callback(*args))
    window = GrubRestoreWindow.__new__(GrubRestoreWindow)
    window.current_mode = mode
    window.system_interface = SimpleNamespace(
        cleanup_chroot=lambda: subprocess.CompletedProcess([], cleanup_status, "", "")
    )
    window._finish_interactive_cleanup = lambda *result: finished.append(result)

    window._run_cleanup_thread(exit_status)

    [(success, error)] = finished
    assert success is succeeds
    title = window._get_result_messages(mode, success, error)["title"]
    assert (title == _("Operation Failed!")) is not succeeds


def test_recovery_with_warnings_never_claims_full_success():
    warning = "Plasma Login could not be installed; SDDM stays the login screen."
    result = GrubRestoreWindow._get_result_messages(None, 7, True, None, [warning])

    assert result["title"] == _("Recovery Completed with Warnings")
    assert warning in result["description"]
    assert GrubRestoreWindow._get_result_messages(None, 7, True)["title"] == _("System Recovered")


def test_failure_keeps_earlier_step_warnings():
    warning = "The video driver could not be changed; the one installed stays."
    result = GrubRestoreWindow._get_result_messages(None, 7, False, "backend failed", [warning])

    assert result["title"] == _("Operation Failed!")
    assert result["description"].startswith("backend failed")
    assert warning in result["description"]
    assert _("GRUB was restored, but some steps could not be done:") not in result["description"]


def test_backend_steps_have_user_facing_progress_text():
    assert GrubRestoreWindow._translate_backend_step("Installing GRUB for EFI") == _(
        "Installing GRUB for EFI..."
    )
    assert GrubRestoreWindow._translate_backend_step("Validating repaired boot files") == _(
        "Validating the repaired boot files..."
    )


def test_backend_boot_errors_are_translated():
    message = "No initramfs image was found after regeneration."

    assert GrubRestoreWindow._translate_backend_error(message) == _(message)
    cleanup_message = "GRUB was restored, but a filesystem could not be unmounted."
    assert GrubRestoreWindow._translate_backend_error(cleanup_message) == _(cleanup_message)


def test_privileged_application_does_not_require_session_bus():
    application = GrubRestoreApplication()

    assert application.get_flags() & Gio.ApplicationFlags.NON_UNIQUE


def test_terminal_log_colors_highlight_status_without_changing_plain_lines():
    assert "\033[1;31m" in GrubRestoreWindow._colorize_terminal_line("ERROR: failed\n")
    assert "\033[1;33m" in GrubRestoreWindow._colorize_terminal_line("Warning: check disk\n")
    assert "\033[1;32m" in GrubRestoreWindow._colorize_terminal_line(
        "Installation finished. No error reported.\n"
    )
    assert GrubRestoreWindow._colorize_terminal_line("ordinary output\n") == "ordinary output\n"


@pytest.mark.parametrize("stderr", ["", "Failed to connect to bus"])
def test_package_manager_opens_live_pamac(tmp_path, monkeypatch, stderr):
    """Boot findings of the installed system hold back the repairs, not Pamac,
    which runs as the user who opened this program and outside the chroot."""
    commands, errors = [], []

    def runner(args, **_options):
        commands.append(args)
        return subprocess.CompletedProcess(args, 1 if stderr else 0, "", stderr)

    monkeypatch.setenv("GRUB_RESTORE_USER_UID", str(os.getuid()))
    monkeypatch.setattr(GLib, "idle_add", lambda callback, *args: callback(*args))
    window = GrubRestoreWindow.__new__(GrubRestoreWindow)
    window.system_interface = SystemInterface(command_runner=runner, runtime_dir=tmp_path)
    window.boot_diagnostics = {"blocking": True, "issues": []}
    window._show_error = lambda *error: errors.append(error)

    window._on_execute_restore(None, 6)
    for worker in set(threading.enumerate()) - {threading.current_thread()}:
        worker.join(5)

    user = pwd.getpwuid(os.getuid()).pw_name
    assert commands == [
        [
            "systemd-run",
            "--user",
            f"--machine={user}@.host",
            "--collect",
            "--quiet",
            "/usr/bin/pamac-manager",
        ]
    ]
    assert errors == ([(_("Could Not Open Pamac"), stderr)] if stderr else [])


def test_pamac_refusal_names_its_button(tmp_path, monkeypatch):
    """The verification and the terminal show the sentence, not the backend's log."""
    script = """
source "$1"
MOUNT_POINT=$2
require_block_device() { :; }
findmnt() { echo "ROOT-UUID"; }
blkid() { echo "ROOT-UUID"; }
mount_filesystems
"""
    refusal = subprocess.run(
        ["bash", "-c", script, "bash", PROJECT_APP / "backend/common.sh", tmp_path / "mnt"],
        text=True,
        capture_output=True,
        check=False,
    )
    shown = []
    monkeypatch.setattr("gui.window.pamac_text", str.upper)
    monkeypatch.setattr(GLib, "idle_add", lambda callback, *args: callback(*args))
    window = GrubRestoreWindow.__new__(GrubRestoreWindow)
    window.terminal = True
    window.system_interface = SimpleNamespace(
        prepare_chroot=lambda **_options: refusal,
        cleanup_chroot=lambda: subprocess.CompletedProcess([], 0, "", ""),
    )
    window._finish_selection_prepare = lambda _success, message, *_rest: shown.append(message)
    window._on_restore_finished = lambda _success, message: shown.append(message)

    window._prepare_selection_thread()
    window._run_interactive_session(4)

    sentence = _("Pamac is managing the selected system. Open Pamac, choose '%s' and try again.")
    assert [message.splitlines()[1:] for message in shown] == [
        [sentence % "BACK TO THIS COMPUTER"]
    ] * 2
