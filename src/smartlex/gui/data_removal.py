"""Asks before SmartLex data is removed, and removes it once the window has closed."""

import logging
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QCheckBox, QMessageBox

import smartlex
from smartlex.core.config import load_config
from smartlex.core.removal import delete_all, find_app_data, find_speech_models, total_size
from smartlex.gui.result_formatting import format_file_size
from smartlex.gui.single_instance import SingleInstance
from smartlex.gui.theme import apply_theme

REMOVE_DATA = "--remove-data"
KEEP_MODELS = "--keep-models"


def ask_to_remove(parent) -> Optional[bool]:
    """Returns whether to delete the speech models as well, or None if the user cancels."""
    question = QMessageBox(parent)
    question.setIcon(QMessageBox.Warning)
    question.setWindowTitle("Remove SmartLex data")
    question.setText(
        f"Delete the index, your settings and recent searches ({format_file_size(total_size(find_app_data()))})?\n\n"
        "Your own files are not touched. SmartLex will close. If you open it again, it starts from the beginning."
    )
    models = find_speech_models()
    models_box = QCheckBox(f"Also delete the speech models ({format_file_size(total_size(models))})")
    models_box.setChecked(True)
    if models:
        question.setCheckBox(models_box)
    remove_button = question.addButton("Remove", QMessageBox.DestructiveRole)
    cancel_button = question.addButton(QMessageBox.Cancel)
    question.setDefaultButton(cancel_button)
    question.exec_()
    return models_box.isChecked() if question.clickedButton() is remove_button else None


def start_removal(with_models: bool) -> None:
    """Starts a second process that removes the data once this window has closed, because Windows
    cannot delete files that are open here and a step still finishing could write them again."""
    program = Path(sys.executable)
    windowless = program.with_name("pythonw.exe")  # python.exe would open a console window
    command = [str(windowless if windowless.exists() else program), "-m", "smartlex.main", REMOVE_DATA]
    if not with_models:
        command.append(KEEP_MODELS)
    package_dir = str(Path(smartlex.__file__).resolve().parents[1])
    search_path = os.pathsep.join(filter(None, [package_dir, os.environ.get("PYTHONPATH")]))
    _start_outliving_this_window(command, {**os.environ, "PYTHONPATH": search_path})


def _start_outliving_this_window(command, env) -> None:
    """Starts a normal child that finishes its work after SmartLex closes. A terminal that SmartLex
    was started in ends with it and would end the child too, so the child ignores that signal.
    What it prints goes to a log in the temporary folder, as the data folder is deleted."""
    hangup = getattr(signal, "SIGHUP", None)  # not on Windows
    previous = signal.signal(hangup, signal.SIG_IGN) if hangup is not None else None
    try:
        with tempfile.NamedTemporaryFile(prefix="smartlex-removal-", suffix=".log", delete=False) as log:
            subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    finally:
        if previous is not None:
            signal.signal(hangup, previous)


def remove_data(with_models: bool) -> None:
    """Deletes the data once no window is open, and tells the user how it went."""
    cfg = load_config()
    apply_theme(cfg["APPEARANCE"])
    if not SingleInstance(Path(cfg["INDEX_FILE"]).parent).wait_until_closed():
        QMessageBox.warning(None, "Nothing was removed", "SmartLex is still open. Close it and try again.")
        return

    paths = find_app_data() + (find_speech_models() if with_models else [])
    size = total_size(paths)
    logging.shutdown()  # closes the log file, which is deleted too
    remaining = delete_all(paths)
    if remaining:
        message = "Some files could not be deleted. You can delete them yourself:\n\n" + "\n".join(map(str, remaining))
    else:
        message = f"{format_file_size(size)} were deleted. Your own files were not touched."
    message += f"\n\nTo remove the program too, run this in a terminal:\n{_uninstall_command()}"

    result = QMessageBox(QMessageBox.Information, "SmartLex data was removed", message)
    if remaining:
        result.setIcon(QMessageBox.Warning)
        result.setWindowTitle("SmartLex data was partly removed")
    result.setTextInteractionFlags(Qt.TextSelectableByMouse)
    result.exec_()


def _uninstall_command() -> str:
    if "pipx" in Path(sys.prefix).parts:
        return "pipx uninstall smartlex-search"
    return f'"{sys.executable}" -m pip uninstall smartlex-search'
