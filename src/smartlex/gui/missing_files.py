"""Finds search results whose file no longer exists, without ever holding up the window."""

import threading
from typing import List, Optional

from PyQt5.QtCore import QObject, pyqtSignal

from smartlex.core.files import is_missing

# A normal disk answers within a millisecond. A network drive may take much longer.
MAX_WAIT_SECONDS = 0.03


class MissingFileFinder(QObject):
    found_late = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._thread: Optional[threading.Thread] = None

    def find(self, paths: List[str]) -> List[str]:
        """Returns the paths that are gone. If a drive is slow this returns [], and
        `found_late` reports them once the drive has answered.
        """
        if self._thread is not None and self._thread.is_alive():
            return []  # still waiting for the drive since an earlier search
        missing: List[str] = []
        lock = threading.Lock()
        done = threading.Event()
        gave_up = False

        def check():
            found = [path for path in paths if is_missing(path)]
            with lock:
                missing.extend(found)
                done.set()
                is_late = gave_up
            if is_late and found:
                self._report(found)

        self._thread = threading.Thread(target=check, name="SmartLexMissingFiles", daemon=True)
        self._thread.start()
        done.wait(MAX_WAIT_SECONDS)
        with lock:
            gave_up = not done.is_set()
        return missing

    def _report(self, found: List[str]) -> None:
        try:
            self.found_late.emit(found)
        except RuntimeError:
            pass  # The window was closed in the meantime
