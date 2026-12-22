"""WINTRAY2: one shell per root - a second start asks the running one to show itself over a per-user local pipe.

The pipe name comes from the user and the root, the server is user-only (UserAccessOption), and nothing else is
ever said on it: one "show" line in, one "ok" line out. No TCP, no UDP, no HTTP.
"""
import getpass
import hashlib
from dataclasses import dataclass

from PySide6.QtNetwork import QLocalServer, QLocalSocket

SHOW = b"show\n"
OK = b"ok\n"
DEADLINE_MS = 2000  # an accepted connection is closed after this, whatever it sent
MAX_OPEN = 4
READ_MAX = 64


@dataclass(frozen=True)
class Refused:
    reason: str


def name(root) -> str:
    """The pipe for this user and this root; another user or root never meets it."""
    key = f"{getpass.getuser()}|{str(root).lower()}".encode()
    return "jarvis-face-" + hashlib.sha256(key).hexdigest()[:16]


class _Server(QLocalServer):
    """Answers the exact show line and closes the rest; its own timers, because the guard allows no QTimer here."""

    def __init__(self, on_show):
        super().__init__()
        self._on_show = on_show
        self._open = {}                              # timer id -> [connection, bytes so far]
        self.newConnection.connect(self._accept)

    def _accept(self):
        while self.hasPendingConnections():
            conn = self.nextPendingConnection()
            conn.setParent(None)                     # a child with a pending deleteLater crashes when the server goes
            if len(self._open) >= MAX_OPEN:
                continue                             # its last reference goes here, and that closes it
            conn.setReadBufferSize(READ_MAX)         # else Qt takes in whatever is sent before the first read
            timer = self.startTimer(DEADLINE_MS)
            self._open[timer] = [conn, b""]
            conn.readyRead.connect(lambda t=timer: self._read(t))
            conn.disconnected.connect(lambda t=timer: self._drop(t))

    def _read(self, timer):
        conn, got = self._open[timer]
        got += bytes(conn.read(READ_MAX).data())
        if got != SHOW and SHOW.startswith(got):
            self._open[timer][1] = got               # the rest of the line may come in a second piece
            return
        if got == SHOW:
            self._on_show()
            if timer not in self._open:
                return                               # its deadline came while the window was showing itself
            conn.write(OK)
            conn.flush()
            conn.waitForBytesWritten(1000)
        conn.disconnectFromServer()

    def timerEvent(self, event):
        self._open[event.timerId()][0].abort()       # past its deadline; abort ends in _drop

    def _drop(self, timer):
        self.killTimer(timer)
        self._open.pop(timer)[0].deleteLater()       # not now: its own signal may be calling

    def close(self):
        super().close()
        for conn, _got in list(self._open.values()):
            conn.abort()                             # ends in _drop now, not later on a destroyed server


def listen(pipe: str, on_show):
    """A user-only server that calls on_show for each "show"; a crashed shell's leftover pipe is removed first."""
    server = _Server(on_show)
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)   # no other Windows user may open the pipe
    if not server.listen(pipe):
        server.removeServer(pipe)                    # stale: the old shell died without closing it
        if not server.listen(pipe):
            return Refused("listen")
    return server


def ask(pipe: str, wait_ms: int = 3000) -> bool:
    """True when a running shell said it showed its window; every wait is bounded."""
    sock = QLocalSocket()
    sock.connectToServer(pipe)
    if not sock.waitForConnected(wait_ms):
        return False
    sock.write(SHOW)
    sock.flush()
    sock.waitForBytesWritten(wait_ms)
    reply = bytes(sock.read(READ_MAX).data())             # an "ok" that came during the write wait never signals again
    while len(reply) < len(OK) and sock.waitForReadyRead(wait_ms):   # by length: endless bytes cannot hold a start
        reply += bytes(sock.read(READ_MAX).data())
    sock.disconnectFromServer()
    return reply.startswith(OK)
