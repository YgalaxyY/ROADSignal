"""Out-of-process supervision of the managed bot and the city browser loop."""

import logging
import mmap
import os
import signal
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic


LOG = logging.getLogger(__name__)
WATCHDOG_ENV = "ROADSIGNAL_WORKER_PROGRESS"
GRACE_SECONDS = 30
GENERATION_WARNING_SECONDS = 300

# Independent single-writer bytes. The parent timestamps changes on its own
# monotonic clock. No SQLite lock, log rotation, or working asyncio loop needed.
BOT, CYCLE, FULL, GENERATION, PAUSED, SESSION, REQUIRE_PAUSE, PAUSED_RESTART, RESTART = range(9)
LIMITS = {
    # First pulse from process creation, then maximum silence after a pulse.
    BOT: ("telegram_loop", 150, 45),
    CYCLE: ("city_cycle", 240, 120),
    FULL: ("city_full_confirmed", 240, 180),
}


def _restart_requested(shared):
    # Zero means no request. A late write by the parent for the old browser
    # must not stop a new one, even if the entire pause happened between polls.
    slot = PAUSED_RESTART if shared[PAUSED] else RESTART
    return shared[slot] == shared[SESSION] + 1


class WorkerProgress:
    def __init__(self, shared):
        self.shared = shared
        self.version = None

    @classmethod
    def attach(cls):
        path = os.environ.pop(WATCHDOG_ENV, None)
        if path is None:
            return None
        with open(path, "r+b") as handle:
            return cls(mmap.mmap(handle.fileno(), 0))

    def pulse(self, slot):
        self.shared[slot] = (self.shared[slot] + 1) % 256

    def cycle(self, record):
        self.pulse(CYCLE)
        if record["full_overview"] and record["data_freshness"] == "confirmed":
            self.pulse(FULL)
            version = (record.get("road_event_layer") or {}).get("version")
            if version and (self.version is None or version > self.version):
                self.version = version
                self.pulse(GENERATION)

    def pause(self):
        self.shared[PAUSED] = 1

    @property
    def require_pause(self):
        """A control-only launch must see the stored pause before allowing any map work."""
        return bool(self.shared[REQUIRE_PAUSE])

    def resume(self):
        """Start a new watch period after the owner confirmed map access."""
        if not self.shared[PAUSED]:
            return
        self.version = None
        for slot in (*LIMITS, GENERATION):
            self.shared[slot] = 0
        self.shared[SESSION] = (self.shared[SESSION] + 1) % 255
        self.shared[REQUIRE_PAUSE] = 0
        self.shared[PAUSED] = 0

    @property
    def restart_requested(self):
        return _restart_requested(self.shared)


class Watchdog:
    def __init__(self, shared):
        self.shared = shared
        self.started = monotonic()
        self.previous = bytes(shared)
        self.last = {}
        self.warned = False

    @property
    def paused(self):
        return bool(self.shared[PAUSED])

    @property
    def restart_requested(self):
        return _restart_requested(self.shared)

    def stalled(self, now):
        sample = bytes(self.shared)
        if sample[SESSION] != self.previous[SESSION]:
            self.started = now
            self.previous = bytes(len(sample))
            self.last.clear()
            self.warned = False
            self.shared[RESTART] = 0
            self.shared[PAUSED_RESTART] = 0
            LOG.info("watchdog_resumed session=%s", sample[SESSION])
        # A map pause suspends only the map deadlines. The Telegram loop
        # must still process commands, including the owner's confirmation.
        paused = sample[PAUSED]
        for slot in ((BOT,) if paused else (*LIMITS, GENERATION)):
            if sample[slot] != self.previous[slot]:
                if slot not in self.last and slot in LIMITS:
                    LOG.info("watchdog_first_progress stage=%s elapsed_s=%.1f", LIMITS[slot][0], now - self.started)
                self.last[slot] = now
                if slot == GENERATION:
                    if self.warned:
                        LOG.info("watchdog_layer_advanced")
                    self.warned = False
        self.previous = sample
        # A provider publishing the same timestamp is not a local deadlock.
        if (not paused and GENERATION in self.last and now - self.last[GENERATION] >= GENERATION_WARNING_SECONDS
                and not self.warned):
            LOG.warning("watchdog_layer_unchanged seconds=%.1f", now - self.last[GENERATION])
            self.warned = True
        for slot, (stage, startup, running) in LIMITS.items():
            if paused and slot != BOT:
                continue
            silence = now - self.last.get(slot, self.started)
            if silence >= (running if slot in self.last else startup):
                LOG.warning("watchdog_stall stage=%s startup=%s silence_s=%.1f", stage, slot not in self.last, silence)
                self.shared[PAUSED_RESTART if paused else RESTART] = sample[SESSION] + 1
                return stage
        return None


@contextmanager
def worker_watchdog(*, require_pause=False):
    # Each launch gets a private mapping. A previous incarnation cannot renew it.
    with TemporaryDirectory(prefix="roadsignal-", ignore_cleanup_errors=True) as directory:
        path = Path(directory) / "progress"
        initial = bytearray(RESTART + 1)
        if require_pause:
            initial[PAUSED] = initial[REQUIRE_PAUSE] = 1
        path.write_bytes(initial)
        with path.open("r+b") as handle, mmap.mmap(handle.fileno(), 0) as shared:
            yield Watchdog(shared), {**os.environ, WATCHDOG_ENV: str(path)}


def terminate_worker_tree(worker):
    """Last resort after cooperative shutdown. Never target by executable name."""
    if worker.poll() is not None:
        return False
    try:
        if os.name == "nt":
            # The venv python.exe launcher can own another Python process.
            command = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
            result = subprocess.run([str(command), "/PID", str(worker.pid), "/T", "/F"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    creationflags=subprocess.CREATE_NO_WINDOW, timeout=15)
            if result.returncode:
                LOG.error("watchdog_terminate_failed pid=%d code=%s", worker.pid, result.returncode)
                return False
        else:
            # city_live starts the child in its own session on POSIX.
            os.killpg(worker.pid, signal.SIGKILL)
        LOG.warning("watchdog_terminated pid=%d", worker.pid)
        return True
    except (OSError, subprocess.TimeoutExpired) as error:
        LOG.error("watchdog_terminate_failed pid=%d error=%s", worker.pid, type(error).__name__)
        return False
