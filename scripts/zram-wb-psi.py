#!/usr/bin/env python3
import ctypes, errno, logging, os, select, signal, sys, threading, time
from dataclasses import dataclass, field
from typing import Optional

PAGES_PER_MB = 256
SECONDS_PER_DAY = 86400
WRITE_STEP_PAGES = 8192
SQUEEZE_TICK_SECONDS = 60.0
CALM_STALL_PERCENT = 1.0
CALM_CPU_SHARE = 0.25
MCL_CURRENT, MCL_FUTURE, MCL_ONFAULT = 1, 2, 4

def _flag(value: str) -> bool: return value not in ("0", "false", "no")

@dataclass
class Config:
    psi_path: str = "/proc/pressure/memory"
    psi_trigger: str = "some 200000 1000000"
    zram_dev: str = "zram0"
    wb_interval_sec: float = 30.0
    idle_age_sec: float = 7200.0
    squeeze_age_sec: float = 86400.0
    wb_burst: int = 1
    poll_timeout_ms: int = 5000
    metrics_path: Optional[str] = None
    log_level: str = "INFO"
    hot_reload_path: Optional[str] = None
    recomp_enable: bool = True
    recomp_algo: str = "zstd"
    recomp_max_pages: int = 2048
    wb_limit_mb: int = 2048

    @property
    def zram_sysfs(self) -> str: return f"/sys/block/{self.zram_dev}"

    @classmethod
    def from_env(cls) -> "Config":
        d, env = cls(), os.environ.get
        d.psi_path = env("ZRAM_WB_PSI_PATH", d.psi_path)
        d.psi_trigger = env("ZRAM_WB_PSI_TRIGGER", d.psi_trigger)
        d.zram_dev = env("ZRAM_WB_ZRAM_DEV", d.zram_dev)
        d.wb_interval_sec = float(env("ZRAM_WB_INTERVAL_SEC", d.wb_interval_sec))
        d.idle_age_sec = float(env("ZRAM_WB_IDLE_AGE_SEC", d.idle_age_sec))
        d.squeeze_age_sec = float(env("ZRAM_WB_SQUEEZE_AGE_SEC", d.squeeze_age_sec))
        d.wb_burst = int(env("ZRAM_WB_BURST", d.wb_burst))
        d.poll_timeout_ms = int(env("ZRAM_WB_POLL_TIMEOUT_MS", d.poll_timeout_ms))
        d.metrics_path = env("ZRAM_WB_METRICS_PATH", d.metrics_path)
        d.log_level = env("ZRAM_WB_LOG_LEVEL", d.log_level)
        d.hot_reload_path = env("ZRAM_WB_HOT_RELOAD_PATH", d.hot_reload_path)
        d.recomp_enable = _flag(env("ZRAM_WB_RECOMP_ENABLE", "1"))
        d.recomp_algo = env("ZRAM_WB_RECOMP_ALGO", d.recomp_algo)
        d.recomp_max_pages = int(env("ZRAM_WB_RECOMP_MAX_PAGES", d.recomp_max_pages))
        d.wb_limit_mb = int(env("ZRAM_WB_LIMIT_MB", d.wb_limit_mb))
        return d

CFG = Config.from_env()
LOG_FORMAT = "%(levelname)s [%(name)s] %(message)s" if "JOURNAL_STREAM" in os.environ else "%(asctime)s %(levelname)s [%(name)s] %(message)s"
logging.basicConfig(level=getattr(logging, CFG.log_level.upper(), logging.INFO), format=LOG_FORMAT)
log = logging.getLogger("zram-wb")
METRICS_LOCK = threading.Lock()

@dataclass
class Metrics:
    psi_events: int = 0
    writebacks_triggered: int = 0
    writebacks_skipped_rate: int = 0
    writebacks_failed: int = 0
    errors: int = 0
    last_writeback_ts: float = 0.0
    last_cycle_pages_written: int = 0
    max_cycle_pages_written: int = 0
    cumulative_pages_written: int = 0
    recompress_triggered: int = 0
    recompress_failed: int = 0
    recompress_bytes_saved: int = 0
    recompress_unavailable: int = 0
    compact_triggered: int = 0
    compact_pages_freed: int = 0
    wb_budget_remaining_mb: float = -1.0
    start_ts: float = field(default_factory=time.monotonic)

    def to_prom(self) -> str:
        with METRICS_LOCK:
            rows = (
                ("zram_wb_psi_events", "counter", "Total PSI memory events observed", self.psi_events),
                ("zram_wb_writebacks_total", "counter", "Total writeback attempts", self.writebacks_triggered),
                ("zram_wb_skipped_rate_limited", "counter", "Writebacks skipped due to rate limit", self.writebacks_skipped_rate),
                ("zram_wb_failures", "counter", "Total writeback failures", self.writebacks_failed),
                ("zram_wb_errors_total", "counter", "All sysfs write errors", self.errors),
                ("zram_wb_last_writeback_timestamp_seconds", "gauge", "Unix time of the last writeback that moved pages", f"{self.last_writeback_ts:.1f}"),
                ("zram_wb_last_cycle_pages_written", "gauge", "4K pages moved by the most recent writeback", self.last_cycle_pages_written),
                ("zram_wb_max_cycle_pages_written", "gauge", "Largest single writeback since start", self.max_cycle_pages_written),
                ("zram_wb_cumulative_pages_written", "counter", "Total 4K pages moved since start", self.cumulative_pages_written),
                ("zram_wb_recompress_total", "counter", "Total squeeze attempts", self.recompress_triggered),
                ("zram_wb_recompress_failures", "counter", "Total squeeze failures", self.recompress_failed),
                ("zram_wb_recompress_bytes_saved", "counter", "Bytes freed by squeezing cold pages", self.recompress_bytes_saved),
                ("zram_wb_recompress_unavailable", "counter", "Squeeze attempts skipped because recompression is off or unregistered", self.recompress_unavailable),
                ("zram_wb_compact_total", "counter", "Total zsmalloc compaction attempts", self.compact_triggered),
                ("zram_wb_compact_pages_freed", "counter", "4K pages freed by zsmalloc compaction", self.compact_pages_freed),
                ("zram_wb_writeback_budget_remaining_mb", "gauge", "Writeback budget left for today", f"{self.wb_budget_remaining_mb:.1f}"),
                ("zram_wb_uptime_seconds", "gauge", "Daemon uptime", f"{time.monotonic() - self.start_ts:.1f}"),
            )
        return "".join(f"# HELP {name} {text}\n# TYPE {name} {kind}\n{name} {value}\n\n" for name, kind, text, value in rows)

METRICS = Metrics()
_stop_event = threading.Event()
_reload_event = threading.Event()
_psi_pending = threading.Event()
_recomp_available = True
_last_errno = 0

def _bump(attr: str) -> None:
    with METRICS_LOCK: setattr(METRICS, attr, getattr(METRICS, attr) + 1)

def _uptime() -> float: return time.clock_gettime(time.CLOCK_BOOTTIME)

def _boot_day() -> int: return int(_uptime() // SECONDS_PER_DAY)

_refill_day = _boot_day()

def _read(name: str) -> str:
    with open(f"{CFG.zram_sysfs}/{name}") as fh: return fh.read().strip()

def _read_int(name: str, column: int = 0) -> int:
    try: return int(_read(name).split()[column])
    except (OSError, IndexError, ValueError) as exc:
        log.error("Could not read %s: %s", name, exc)
        return -1

def _bd_writes() -> int: return _read_int("bd_stat", 2)

def _compr_size() -> int: return _read_int("mm_stat", 1)

def _pages_compacted() -> int: return _read_int("mm_stat", 6)

def _wb_budget_pages() -> int: return _read_int("writeback_limit")

def _zram_ready() -> bool: return _read("initstate") == "1"

def _budget_used_up() -> bool: return _last_errno == errno.EIO and CFG.wb_limit_mb > 0 and _wb_budget_pages() == 0

def _write(name: str, value: object) -> bool:
    global _last_errno
    path = f"{CFG.zram_sysfs}/{name}"
    try:
        with open(path, "w") as fh: fh.write(str(value))
        _last_errno = 0
        return True
    except OSError as exc:
        _last_errno = exc.errno or -1
        if name == "writeback" and _budget_used_up(): return True
        log.error("write_sysfs(%r, %r): %s", path, str(value), exc)
        _bump("errors")
        return False

def _mark_idle(age_sec: float) -> bool: return int(_uptime()) > int(age_sec) and _write("idle", int(age_sec))

def _cpu_ticks() -> tuple[int, int]:
    with open("/proc/stat") as fh: ticks = [int(part) for part in fh.readline().split()[1:9]]
    return sum(ticks), ticks[3] + ticks[4]

def _stall_avg60() -> float:
    with open(CFG.psi_path) as fh: some = next(line for line in fh if line.startswith("some"))
    return float(dict(part.split("=") for part in some.split()[1:])["avg60"])

class CalmProbe:
    def __init__(self) -> None:
        self._last = _cpu_ticks()

    def calm(self) -> bool:
        total, idle = _cpu_ticks()
        last_total, last_idle = self._last
        self._last = total, idle
        busy = 1.0 - (idle - last_idle) / max(total - last_total, 1)
        return busy < CALM_CPU_SHARE and _stall_avg60() < CALM_STALL_PERCENT

class TokenBucket:
    def __init__(self) -> None:
        self.tokens = float(CFG.wb_burst)
        self._last = time.monotonic()

    def consume(self) -> bool:
        now = time.monotonic()
        rate = 1.0 / CFG.wb_interval_sec if CFG.wb_interval_sec > 0 else 0.0
        self.tokens = min(CFG.wb_burst, self.tokens + (now - self._last) * rate)
        self._last = now
        if self.tokens < 1.0: return False
        self.tokens -= 1.0
        return True

def _register_recomp_algo() -> None:
    global _recomp_available
    _recomp_available = False
    if not CFG.recomp_enable: return
    try: listed = _read("recomp_algorithm")
    except OSError as exc:
        log.warning("Cannot read recomp_algorithm on %s (%s). Squeezing is off for this run.", CFG.zram_dev, exc)
        return
    _recomp_available = f"[{CFG.recomp_algo}]" in listed
    if _recomp_available: log.info("%s is registered for squeezing on %s.", CFG.recomp_algo, CFG.zram_dev)
    else: log.warning("%s is not registered on %s (got %r). Register it in zram-custom before disksize is set.", CFG.recomp_algo, CFG.zram_dev, listed)

def _compact() -> None:
    before = _pages_compacted()
    if not _write("compact", 1): return
    _bump("compact_triggered")
    freed = _pages_compacted() - before
    if before >= 0 and freed > 0:
        with METRICS_LOCK: METRICS.compact_pages_freed += freed
        log.info("compact freed %d pages in zsmalloc pool on %s", freed, CFG.zram_dev)

def _squeeze_cold_pages() -> None:
    global _recomp_available
    if not (CFG.recomp_enable and _recomp_available):
        _bump("recompress_unavailable")
        return
    if not _mark_idle(CFG.squeeze_age_sec): return
    chunk = f" max_pages={CFG.recomp_max_pages}" if CFG.recomp_max_pages > 0 else ""
    before = _compr_size()
    if not _write("recompress", f"type=idle priority=1{chunk}"):
        _bump("recompress_failed")
        if _last_errno not in (errno.EAGAIN, errno.ENOMEM) and _zram_ready():
            _recomp_available = False
            log.warning("The kernel rejected recompress on %s. Squeezing is off for this run.", CFG.zram_dev)
        return
    _bump("recompress_triggered")
    after = _compr_size()
    if 0 <= after < before:
        with METRICS_LOCK: METRICS.recompress_bytes_saved += before - after
        log.info("Squeezed cold pages on %s: compressed data went from %d to %d bytes.", CFG.zram_dev, before, after)
        _compact()

def _refill_budget() -> bool:
    global _refill_day
    if not (_write("writeback_limit", CFG.wb_limit_mb * PAGES_PER_MB) and _write("writeback_limit_enable", 1)): return False
    _refill_day = _boot_day()
    return True

def _ensure_wb_limit() -> None:
    if CFG.wb_limit_mb <= 0: return
    try:
        if _read("writeback_limit_enable") == "1": return
    except OSError: return
    if _refill_budget(): log.info("writeback_limit armed: %s MB on %s.", CFG.wb_limit_mb, CFG.zram_dev)

def _maybe_rearm_wb_budget() -> None:
    if CFG.wb_limit_mb <= 0 or _boot_day() <= _refill_day: return
    remaining = _wb_budget_pages()
    if _refill_budget(): log.info("writeback_limit re-armed to %d MB on %s (was %.1f MB remaining).", CFG.wb_limit_mb, CFG.zram_dev, remaining / PAGES_PER_MB)

def _write_back_cold_pages() -> None:
    _maybe_rearm_wb_budget()
    _ensure_wb_limit()
    limited = CFG.wb_limit_mb > 0
    budget = _wb_budget_pages() if limited else 0
    if limited and budget <= 0: return
    if not _mark_idle(CFG.idle_age_sec): return
    before = _bd_writes()
    if limited and not _write("writeback_limit", min(budget, WRITE_STEP_PAGES)): return
    ok = _write("writeback", "type=idle")
    moved = max(_bd_writes() - before, 0) if before >= 0 else 0
    if limited: _write("writeback_limit", max(budget - moved, 0))
    _bump("writebacks_triggered" if ok else "writebacks_failed")
    with METRICS_LOCK:
        METRICS.last_cycle_pages_written = moved
        METRICS.cumulative_pages_written += moved
        METRICS.max_cycle_pages_written = max(METRICS.max_cycle_pages_written, moved)
        if moved: METRICS.last_writeback_ts = time.time()
    if not moved: return
    log.info("idle writeback moved %d pages (%d KB) on %s", moved, moved * 4, CFG.zram_dev)
    if limited and moved >= budget: log.info("The writeback budget on %s is spent until the next day.", CFG.zram_dev)
    _compact()

def _on_pressure(limiter: TokenBucket) -> None:
    if limiter.consume(): _write_back_cold_pages()
    else: _bump("writebacks_skipped_rate")

def _squeeze_when_calm(probe: CalmProbe) -> None:
    if probe.calm() and _uptime() > CFG.squeeze_age_sec: _squeeze_cold_pages()

def _flush_metrics() -> None:
    if not CFG.metrics_path: return
    try:
        budget = _wb_budget_pages()
        if budget >= 0:
            with METRICS_LOCK: METRICS.wb_budget_remaining_mb = budget / PAGES_PER_MB
        with open(f"{CFG.metrics_path}.tmp", "w") as fh: fh.write(METRICS.to_prom())
        os.replace(f"{CFG.metrics_path}.tmp", CFG.metrics_path)
    except Exception as exc:
        log.warning("Failed to write metrics: %s", exc)

def _worker() -> None:
    limiter, probe = TokenBucket(), CalmProbe()
    next_squeeze = time.monotonic() + SQUEEZE_TICK_SECONDS
    while not _stop_event.is_set():
        pressed = _psi_pending.wait(max(next_squeeze - time.monotonic(), 0.0))
        if _stop_event.is_set(): break
        try:
            if pressed: _on_pressure(limiter)
            if time.monotonic() >= next_squeeze:
                next_squeeze = time.monotonic() + SQUEEZE_TICK_SECONDS
                _squeeze_when_calm(probe)
        except Exception:
            log.exception("Unhandled exception mid-cycle on %s. The worker stays alive.", CFG.zram_dev)
            _bump("errors")
        if pressed: _psi_pending.clear()
        _flush_metrics()
    log.info("Worker thread exiting.")

def _lock_memory() -> None:
    if ctypes.CDLL(None, use_errno=True).mlockall(MCL_CURRENT | MCL_FUTURE | MCL_ONFAULT): log.warning("mlockall failed (errno %s). The daemon can be swapped out.", ctypes.get_errno())
    else: log.info("Daemon memory locked in RAM.")

TUNABLES = {"idle_age_sec": float, "squeeze_age_sec": float, "wb_interval_sec": float, "wb_burst": int, "recomp_enable": _flag}

def _apply_reload_file(cfg: Config) -> Optional[str]:
    if not cfg.hot_reload_path or not os.path.exists(cfg.hot_reload_path): return None
    try:
        with open(cfg.hot_reload_path) as fh: lines = fh.read().splitlines()
    except OSError as exc:
        log.warning("Cannot read %s: %s", cfg.hot_reload_path, exc)
        return None
    trigger = None
    for line in lines:
        key, separator, value = (part.strip() for part in line.partition("="))
        if not separator: continue
        if key == "psi_trigger": trigger = value
        elif key not in TUNABLES: log.warning("Reload: unknown key %r ignored.", key)
        else:
            try: setattr(cfg, key, TUNABLES[key](value))
            except ValueError as exc: log.warning("Reload: bad value for %s=%r ignored: %s", key, value, exc)
    return trigger

def _describe_tunables() -> str:
    return f"idle_age_sec={CFG.idle_age_sec} squeeze_age_sec={CFG.squeeze_age_sec} wb_interval_sec={CFG.wb_interval_sec} wb_burst={CFG.wb_burst}"

def _open_psi(trigger: str):
    fh = open(CFG.psi_path, "r+b", buffering=0)
    try: fh.write(f"{trigger}\n".encode())
    except OSError:
        fh.close()
        raise
    return fh

def _apply_reload(psi_fh, poller):
    if not CFG.hot_reload_path:
        log.warning("Reload requested but ZRAM_WB_HOT_RELOAD_PATH is not set. Nothing to reload.")
        return psi_fh
    was_recomp = CFG.recomp_enable
    trigger = _apply_reload_file(CFG)
    if CFG.recomp_enable != was_recomp or (CFG.recomp_enable and not _recomp_available): _register_recomp_algo()
    log.info("Reloaded tunables from %s (%s)", CFG.hot_reload_path, _describe_tunables())
    if not trigger or trigger == CFG.psi_trigger: return psi_fh
    try: new_fh = _open_psi(trigger)
    except OSError as exc:
        log.warning("Reload: the kernel rejected PSI trigger %r, so %r stays: %s", trigger, CFG.psi_trigger, exc)
        return psi_fh
    poller.unregister(psi_fh.fileno())
    poller.register(new_fh.fileno(), select.POLLPRI)
    psi_fh.close()
    CFG.psi_trigger = trigger
    log.info("PSI trigger swapped live, no restart: %s", trigger)
    return new_fh

def _on_psi_event(psi_fh) -> None:
    psi_fh.seek(0)
    log.debug("PSI event: %s", psi_fh.read(128).decode().partition("\n")[0])
    with METRICS_LOCK: METRICS.psi_events += 1
    _psi_pending.set()

def _watch_psi(psi_fh, wake_r: int):
    poller = select.poll()
    poller.register(psi_fh.fileno(), select.POLLPRI)
    poller.register(wake_r, select.POLLIN)
    while not _stop_event.is_set():
        try: events = poller.poll(CFG.poll_timeout_ms)
        except (OSError, ValueError): break
        if _reload_event.is_set():
            _reload_event.clear()
            psi_fh = _apply_reload(psi_fh, poller)
        for fd, flag in events:
            if fd == wake_r: os.read(wake_r, 4096)
            elif fd == psi_fh.fileno() and flag & select.POLLPRI: _on_psi_event(psi_fh)
    return psi_fh

def _on_stop(_signum: int, _frame: object) -> None:
    _stop_event.set()
    log.info("Received termination signal. Shutting down.")

def _on_reload(_signum: int, _frame: object) -> None:
    _reload_event.set()

def main() -> int:
    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT, _on_stop)
    signal.signal(signal.SIGHUP, _on_reload)
    _lock_memory()
    trigger = _apply_reload_file(CFG)
    if trigger: CFG.psi_trigger = trigger
    if CFG.hot_reload_path and os.path.exists(CFG.hot_reload_path):
        log.info("Tunables applied at startup from %s (%s psi_trigger=%s)", CFG.hot_reload_path, _describe_tunables(), CFG.psi_trigger)
    if not os.path.exists(CFG.psi_path):
        log.critical("PSI interface not found at %s. Is CONFIG_PSI enabled?", CFG.psi_path)
        return 1
    if not os.path.isdir(CFG.zram_sysfs):
        log.critical("ZRAM device %s not found at %s.", CFG.zram_dev, CFG.zram_sysfs)
        return 1
    _register_recomp_algo()
    _ensure_wb_limit()
    try: psi_fh = _open_psi(CFG.psi_trigger)
    except OSError as exc:
        log.critical("Cannot register PSI trigger %r on %s: %s", CFG.psi_trigger, CFG.psi_path, exc)
        return 1
    log.info("PSI trigger registered: %s", CFG.psi_trigger)
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_w, False)
    signal.set_wakeup_fd(wake_w)
    worker = threading.Thread(target=_worker, name="wb-worker")
    worker.start()
    _flush_metrics()
    psi_fh = _watch_psi(psi_fh, wake_r)
    _stop_event.set()
    _psi_pending.set()
    worker.join(timeout=CFG.wb_interval_sec + 10.0)
    if worker.is_alive(): log.warning("The worker is still busy after the grace period. The process waits until it finishes.")
    worker.join()
    log.info("Flushing final metrics.")
    _flush_metrics()
    psi_fh.close()
    os.close(wake_r)
    log.info("Exited cleanly.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
