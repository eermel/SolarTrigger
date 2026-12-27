"""systemd liveness notification, driven by the runtime's main accept loop.

No background watchdog feeder: if the main loop stops progressing, systemd
must stop receiving notifications. Long camera/RPC jobs run in other threads.
"""
from __future__ import annotations

import logging
import os
import socket
import time

LOG = logging.getLogger("solartrigger-runtime")


class RuntimeWatchdog:
    def __init__(self, *, environ=None, monotonic=time.monotonic, send=None):
        env = os.environ if environ is None else environ
        self._clock = monotonic
        self._send = send or self._send_datagram
        self.address = env.get("NOTIFY_SOCKET")
        self.interval = None
        self._next = 0.0
        self._failed = False
        self._ready_pending = False
        try:
            if env.get("WATCHDOG_PID") and int(env["WATCHDOG_PID"]) != os.getpid():
                return
            seconds = int(env.get("WATCHDOG_USEC", "0")) / 1_000_000
            if self.address and seconds > 0:
                self.interval = seconds / 3
        except (ValueError, OverflowError):
            LOG.warning("Invalid systemd watchdog configuration")

    def _send_datagram(self, message):
        address = self.address
        if address.startswith("@"):
            address = "\0" + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            # Notification must itself never hang a live runtime.
            sock.setblocking(False)
            sock.sendto(message.encode("ascii"), address)

    def notify(self, message):
        if not self.address:
            return False
        try:
            self._send(message)
        except OSError as exc:
            if not self._failed:
                LOG.error("systemd runtime notification failed: %s", exc)
            self._failed = True
            return False
        self._failed = False
        return True

    def ready(self):
        self._ready_pending = bool(self.address) and not self.notify("READY=1")
        self._next = self._clock()

    def tick(self):
        if self.interval is None:
            return
        now = self._clock()
        if now >= self._next:
            if self._ready_pending:
                self._ready_pending = not self.notify("READY=1")
            self.notify("WATCHDOG=1")
            self._next = now + self.interval
