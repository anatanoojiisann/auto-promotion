"""Disallow external I/O in the simulated service and recovery subprocesses."""

import socket
import sys


def offline(event, args):
    if event == "socket.connect":
        pair = getattr(socket, "_fallback_socketpair", None)
        if pair and sys._getframe(1).f_code is pair.__code__ and args[1][0] in ("127.0.0.1", "::1"):
            return
    if event.startswith(("subprocess.", "os.spawn", "os.exec")) or event in {
        "os.system",
        "os.startfile",
        "socket.connect",
        "socket.sendto",
        "socket.getaddrinfo",
    }:
        raise RuntimeError("Offline verification: " + event)
