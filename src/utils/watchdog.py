"""systemd watchdog support without extra dependencies.

When the service runs with WatchdogSec=, systemd expects "WATCHDOG=1" on the
notify socket at least that often and restarts the service otherwise. A
heartbeat thread sends it only while the refresh loop reports itself healthy,
so a hung render, a stuck display driver, or a dead refresh thread ends in an
automatic restart instead of a frame that silently stops changing.
"""

import logging
import os
import socket
import threading

logger = logging.getLogger(__name__)


def _notify(message):
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return False
    if address.startswith("@"):
        address = "\0" + address[1:]  # abstract namespace socket
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(message.encode())
        return True
    except (OSError, AttributeError):
        # AttributeError: AF_UNIX is missing on Windows development machines.
        return False


def watchdog_interval_seconds():
    """Half of systemd's watchdog timeout, or None when the watchdog is not enabled."""
    usec = os.environ.get("WATCHDOG_USEC")
    if not usec:
        return None
    pid = os.environ.get("WATCHDOG_PID")
    if pid and pid != str(os.getpid()):
        # Launched through a wrapper that did not exec Python. Keep pinging anyway:
        # with NotifyAccess=all systemd accepts it, and staying silent would get
        # the service killed when the watchdog expires.
        logger.info("WATCHDOG_PID belongs to the launcher; sending heartbeats from this process")
    try:
        return max(1.0, int(usec) / 1_000_000 / 2)
    except ValueError:
        return None


def start_heartbeat(is_healthy):
    """Ping systemd's watchdog while is_healthy() returns True. No-op outside systemd."""
    interval = watchdog_interval_seconds()
    if interval is None:
        return None

    stop = threading.Event()
    _notify("READY=1")

    def beat():
        warned = False
        while not stop.wait(interval):
            try:
                healthy = is_healthy()
            except Exception:
                healthy = False
            if healthy:
                _notify("WATCHDOG=1")
                warned = False
            elif not warned:
                logger.error("Refresh loop is not healthy; letting the systemd watchdog restart the service")
                warned = True

    thread = threading.Thread(target=beat, name="inkypi-watchdog", daemon=True)
    thread.start()
    logger.info(f"systemd watchdog heartbeat every {interval:.0f}s")
    return stop
