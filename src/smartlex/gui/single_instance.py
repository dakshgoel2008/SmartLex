"""Makes a second start of SmartLex show the window that is already open."""

import hashlib
from pathlib import Path

from PyQt5.QtCore import QLockFile, QObject, pyqtSignal
from PyQt5.QtNetwork import QLocalServer, QLocalSocket

# A closing window may need a few seconds to finish its background work.
CLOSING_WAIT_MS = 7000
REPLY_WAIT_MS = 1000


class SingleInstance(QObject):
    show_requested = pyqtSignal()

    def __init__(self, data_dir: Path, parent=None):
        super().__init__(parent)
        self._name = "smartlex-" + hashlib.blake2b(str(data_dir.resolve()).encode(), digest_size=8).hexdigest()
        self._lock = QLockFile(str(data_dir / "smartlex.lock"))
        self._lock.setStaleLockTime(0)  # only the end of the other process frees the lock
        self._server = QLocalServer(self)
        self._server.newConnection.connect(self._on_connection)

    def is_first(self) -> bool:
        """Returns False after asking an open window to show itself. Two running copies would
        overwrite each other's index.
        """
        if not self._lock.tryLock(0) and self._lock.error() == QLockFile.LockFailedError:
            if self._ask_to_show():
                return False
            # The other one is closing. If the lock stays, start anyway: it may be out of date.
            self._lock.tryLock(CLOSING_WAIT_MS)
        QLocalServer.removeServer(self._name)  # left behind by a crash
        self._server.listen(self._name)
        return True

    def wait_until_closed(self) -> bool:
        """Returns True once no window is open, or False if one stays open."""
        if not self._lock.tryLock(CLOSING_WAIT_MS) and self._lock.error() == QLockFile.LockFailedError:
            return False
        self._lock.unlock()
        return True

    def stop_listening(self) -> None:
        """Called when the window closes, so that a new start waits for the lock instead."""
        self._server.close()

    def _ask_to_show(self) -> bool:
        socket = QLocalSocket()
        socket.connectToServer(self._name)
        return socket.waitForConnected(REPLY_WAIT_MS)

    def _on_connection(self) -> None:
        self._server.nextPendingConnection().deleteLater()
        self.show_requested.emit()
