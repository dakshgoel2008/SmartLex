"""Keeps the app running after unexpected errors and explains problems in plain words."""

import errno
import faulthandler
import sys
import threading

from PyQt5.QtWidgets import QApplication

from smartlex.core.logger import get_log_dir, setup_logger

logger = setup_logger(__name__)

_crash_log = None


def describe_error(error: Exception) -> str:
    """Returns a sentence for the user that says what to do, if anything can be done."""
    message = str(error)
    if getattr(error, "errno", None) == errno.ENOSPC or "disk is full" in message:
        return "Your disk is full. Free some space and try again."
    if isinstance(error, PermissionError) or "unable to open database" in message or "readonly" in message:
        return "SmartLex is not allowed to write its data. Check the permissions of its data folder."
    if isinstance(error, MemoryError):
        return "There is not enough free memory. Close some programs and try again."
    return f"Something went wrong: {message or type(error).__name__}"


def keep_running_after_errors() -> None:
    """PyQt ends the whole app when an error is not handled; this logs and shows it instead."""
    global _crash_log
    sys.excepthook = _report
    threading.excepthook = lambda args: _report(args.exc_type, args.exc_value, args.exc_traceback)
    try:
        _crash_log = open(get_log_dir() / "crash.log", "a", encoding="utf-8")
        faulthandler.enable(_crash_log)
    except OSError:
        pass  # Only the report of a hard crash is lost


def _report(error_type, error, traceback) -> None:
    logger.error("Unexpected error", exc_info=(error_type, error, traceback))
    app = QApplication.instance()
    window = getattr(app, "main_window", None)
    # Widgets may only be used from the main thread.
    if window is not None and threading.current_thread() is threading.main_thread():
        window.status_bar.show_problem(describe_error(error))
