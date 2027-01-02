#!/usr/bin/env python
import ctypes, errno, logging, os, select, signal, sys, time
from dataclasses import dataclass, field

PAGES_PER_MB = 256
SECONDS_PER_DAY = 86400
WARMUP_AGE_SECONDS = 600
TICK_SECONDS = 60.0
CALM_STALL_PERCENT = 1.0
CALM_CPU_SHARE = 0.25
MCL_CURRENT, MCL_FUTURE, MCL_ONFAULT = 1, 2, 4

def _flag(value: str) -> bool: return value not in ("0", "false", "no")

@dataclass(slots=True)
class Config:
    psi_path: str = "/proc/pressure/memory"
    psi_trigger: str = "some 150000 1000000"
    zram_dev: str = "zram0"
    wb_interval_sec: float = 30.0
    wb_burst: int = 1
    wb_step_mb: int = 256
    wb_limit_mb: int = 2048
    idle_age_sec: float = 7200.0
    squeeze_age_sec: float = 86400.0
    recomp_enable: bool = True
    recomp_algo: str = "zstd"
    recomp_max_pages: int = 2048
    metrics_path: str | None = None
    hot_reload_path: str | None = None
    log_level: str = "INFO"

    @property
    def zram_sysfs(self) -> str: return f"/sys/block/{self.zram_dev}"

    @classmethod
    def from_env(cls) -> Config:
        cfg, env = cls(), os.environ.get
        cfg.psi_path = env("ZRAM_WB_PSI_PATH", cfg.psi_path)
        cfg.psi_trigger = env("ZRAM_WB_PSI_TRIGGER", cfg.psi_trigger)
        cfg.zram_dev = env("ZRAM_WB_ZRAM_DEV", cfg.zram_dev)
        cfg.wb_interval_sec = float(env("ZRAM_WB_INTERVAL_SEC", cfg.wb_interval_sec))
        cfg.wb_burst = int(env("ZRAM_WB_BURST", cfg.wb_burst))
        cfg.wb_step_mb = int(env("ZRAM_WB_STEP_MB", cfg.wb_step_mb))
        cfg.wb_limit_mb = int(env("ZRAM_WB_LIMIT_MB", cfg.wb_limit_mb))
        cfg.idle_age_sec = float(env("ZRAM_WB_IDLE_AGE_SEC", cfg.idle_age_sec))
        cfg.squeeze_age_sec = float(env("ZRAM_WB_SQUEEZE_AGE_SEC", cfg.squeeze_age_sec))
        cfg.recomp_enable = _flag(env("ZRAM_WB_RECOMP_ENABLE", "1"))
        cfg.recomp_algo = env("ZRAM_WB_RECOMP_ALGO", cfg.recomp_algo)
        cfg.recomp_max_pages = int(env("ZRAM_WB_RECOMP_MAX_PAGES", cfg.recomp_max_pages))
        cfg.metrics_path = env("ZRAM_WB_METRICS_PATH", cfg.metrics_path)
        cfg.hot_reload_path = env("ZRAM_WB_HOT_RELOAD_PATH", cfg.hot_reload_path)
        cfg.log_level = env("ZRAM_WB_LOG_LEVEL", cfg.log_level)
        return cfg

@dataclass(slots=True)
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
        rows = (
            ("zram_wb_psi_events", "counter", "Total PSI memory events observed", self.psi_events),
            ("zram_wb_writebacks_total", "counter", "Total writeback attempts", self.writebacks_triggered),
            ("zram_wb_skipped_rate_limited", "counter", "Writebacks skipped due to rate limit", self.writebacks_skipped_rate),
            ("zram_wb_failures", "counter", "Total writeback failures", self.writebacks_failed),
            ("zram_wb_errors_total", "counter", "All sysfs write errors and unhandled exceptions", self.errors),
            ("zram_wb_last_writeback_timestamp_seconds", "gauge", "Unix time of the last writeback that moved pages", f"{self.last_writeback_ts:.1f}"),
            ("zram_wb_last_cycle_pages_written", "gauge", "4K pages moved by the most recent writeback", self.last_cycle_pages_written),
            ("zram_wb_max_cycle_pages_written", "gauge", "Largest single writeback since start", self.max_cycle_pages_written),
            ("zram_wb_cumulative_pages_written", "counter", "Total 4K pages moved since start", self.cumulative_pages_written),
            ("zram_wb_recompress_total", "counter", "Total recompression passes", self.recompress_triggered),
            ("zram_wb_recompress_failures", "counter", "Total recompression failures", self.recompress_failed),
            ("zram_wb_recompress_bytes_saved", "counter", "Bytes freed by recompression", self.recompress_bytes_saved),
            ("zram_wb_recompress_unavailable", "counter", "Passes skipped because recompression is off or unregistered", self.recompress_unavailable),
            ("zram_wb_compact_total", "counter", "Total zsmalloc compaction attempts", self.compact_triggered),
            ("zram_wb_compact_pages_freed", "counter", "4K pages freed by zsmalloc compaction", self.compact_pages_freed),
            ("zram_wb_writeback_budget_remaining_mb", "gauge", "Writeback budget left for today", f"{self.wb_budget_remaining_mb:.1f}"),
            ("zram_wb_uptime_seconds", "gauge", "Daemon uptime", f"{time.monotonic() - self.start_ts:.1f}"),
        )
        return "".join(f"# HELP {name} {text}\n# TYPE {name} {kind}\n{name} {value}\n\n" for name, kind, text, value in rows)

CFG = Config.from_env()
LOG_FORMAT = "%(levelname)s [%(name)s] %(message)s" if "JOURNAL_STREAM" in os.environ else "%(asctime)s %(levelname)s [%(name)s] %(message)s"
logging.basicConfig(level=getattr(logging, CFG.log_level.upper(), logging.INFO), format=LOG_FORMAT)
log = logging.getLogger("zram-wb")
METRICS = Metrics()
TUNABLES = {"idle_age_sec": float, "squeeze_age_sec": float, "wb_interval_sec": float, "wb_burst": int, "wb_step_mb": int, "recomp_enable": _flag}
_recomp_available = False
_stop_requested = False
_reload_requested = False
_last_errno = 0

def _uptime() -> float: return time.clock_gettime(time.CLOCK_BOOTTIME)

def _boot_day() -> int: return int(_uptime() // SECONDS_PER_DAY)

_refill_day = _boot_day()

def _cold_age() -> int: return int(min(CFG.idle_age_sec, max(WARMUP_AGE_SECONDS, _uptime() / 2)))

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

def _write(name: str, value: object) -> bool:
    global _last_errno
    path = f"{CFG.zram_sysfs}/{name}"
    try:
        with open(path, "w") as fh: fh.write(str(value))
        _last_errno = 0
        return True
    except OSError as exc:
        _last_errno = exc.errno or -1
        if name == "writeback" and _last_errno == errno.EIO and CFG.wb_limit_mb > 0 and _wb_budget_pages() == 0: return True
        log.error("write_sysfs(%r, %r): %s", path, str(value), exc)
        METRICS.errors += 1
        return False

def _mark_idle(age_sec: float) -> bool: return int(_uptime()) > int(age_sec) and _write("idle", int(age_sec))

def _register_recomp_algo() -> None:
    global _recomp_available
    _recomp_available = False
    if not CFG.recomp_enable: return
    try: listed = _read("recomp_algorithm")
    except OSError as exc:
        log.warning("Cannot read recomp_algorithm on %s (%s). Recompression is off for this run.", CFG.zram_dev, exc)
        return
    _recomp_available = f"[{CFG.recomp_algo}]" in listed
    if _recomp_available: log.info("%s is registered for recompression on %s.", CFG.recomp_algo, CFG.zram_dev)
    else: log.warning("%s is not registered on %s (got %r). Register it in zram-custom before disksize is set.", CFG.recomp_algo, CFG.zram_dev, listed)

def _compact() -> None:
    before = _pages_compacted()
    if not _write("compact", 1): return
    METRICS.compact_triggered += 1
    freed = _pages_compacted() - before
    if before >= 0 and freed > 0:
        METRICS.compact_pages_freed += freed
        log.info("compact freed %d pages in zsmalloc pool on %s", freed, CFG.zram_dev)

def _recompress(kind: str, age_sec: float) -> None:
    global _recomp_available
    if not (CFG.recomp_enable and _recomp_available):
        METRICS.recompress_unavailable += 1
        return
    if not _mark_idle(age_sec): return
    chunk = f" max_pages={CFG.recomp_max_pages}" if CFG.recomp_max_pages > 0 else ""
    before = _compr_size()
    if not _write("recompress", f"type={kind} priority=1{chunk}"):
        METRICS.recompress_failed += 1
        if _last_errno not in (errno.EAGAIN, errno.ENOMEM) and _read("initstate") == "1":
            _recomp_available = False
            log.warning("The kernel rejected recompress on %s. Recompression is off for this run.", CFG.zram_dev)
        return
    METRICS.recompress_triggered += 1
    after = _compr_size()
    if 0 <= after < before:
        METRICS.recompress_bytes_saved += before - after
        log.info("%s recompress on %s: compressed data went from %d to %d bytes.", kind, CFG.zram_dev, before, after)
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
    age = _cold_age()
    if limited and budget <= 0:
        if budget == 0: _recompress("huge_idle", age)
        return
    if not _mark_idle(age): return
    step = min(budget, CFG.wb_step_mb * PAGES_PER_MB) if CFG.wb_step_mb > 0 else budget
    if limited and not _write("writeback_limit", step): return
    before = _bd_writes()
    ok = _write("writeback", "type=idle")
    moved = max(_bd_writes() - before, 0) if before >= 0 else 0
    if limited: _write("writeback_limit", max(budget - moved, 0))
    if ok: METRICS.writebacks_triggered += 1
    else: METRICS.writebacks_failed += 1
    METRICS.last_cycle_pages_written = moved
    METRICS.cumulative_pages_written += moved
    METRICS.max_cycle_pages_written = max(METRICS.max_cycle_pages_written, moved)
    if not moved: return
    METRICS.last_writeback_ts = time.time()
    log.info("idle writeback moved %d pages (%d KB) older than %d s on %s", moved, moved * 4, age, CFG.zram_dev)
    if limited and moved >= budget: log.info("The writeback budget on %s is spent until the next day.", CFG.zram_dev)
    _compact()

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

def _on_pressure(limiter: TokenBucket) -> None:
    METRICS.psi_events += 1
    if limiter.consume(): _write_back_cold_pages()
    else: METRICS.writebacks_skipped_rate += 1

def _on_tick(probe: CalmProbe) -> None:
    if probe.calm() and _uptime() > CFG.squeeze_age_sec: _recompress("idle", CFG.squeeze_age_sec)

def _flush_metrics() -> None:
    if not CFG.metrics_path: return
    try:
        budget = _wb_budget_pages()
        if budget >= 0: METRICS.wb_budget_remaining_mb = budget / PAGES_PER_MB
        with open(f"{CFG.metrics_path}.tmp", "w") as fh: fh.write(METRICS.to_prom())
        os.replace(f"{CFG.metrics_path}.tmp", CFG.metrics_path)
    except Exception as exc:
        log.warning("Failed to write metrics: %s", exc)

def _apply_reload_file(cfg: Config) -> str | None:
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

def _describe_tunables() -> str: return " ".join(f"{key}={getattr(CFG, key)}" for key in TUNABLES)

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

def _lock_memory() -> None:
    if ctypes.CDLL(None, use_errno=True).mlockall(MCL_CURRENT | MCL_FUTURE | MCL_ONFAULT): log.warning("mlockall failed (errno %s). The daemon can be swapped out.", ctypes.get_errno())
    else: log.info("Daemon memory locked in RAM.")

def _on_stop(_signum: int, _frame: object) -> None:
    global _stop_requested
    _stop_requested = True

def _on_reload(_signum: int, _frame: object) -> None:
    global _reload_requested
    _reload_requested = True

def _serve(psi_fh, poller, wake_r: int, tick: int):
    global _reload_requested
    limiter, probe = TokenBucket(), CalmProbe()
    while not _stop_requested:
        events = poller.poll()
        if _reload_requested:
            _reload_requested = False
            psi_fh = _apply_reload(psi_fh, poller)
        for fd, flags in events:
            try:
                if fd == wake_r: os.read(wake_r, 4096)
                elif fd == tick:
                    os.read(tick, 8)
                    _on_tick(probe)
                elif fd != psi_fh.fileno(): continue
                elif flags & select.POLLERR:
                    log.critical("The PSI trigger on %s stopped working.", CFG.psi_path)
                    return psi_fh, 1
                elif flags & select.POLLPRI: _on_pressure(limiter)
            except Exception:
                log.exception("Unhandled exception mid-cycle on %s. The daemon stays alive.", CFG.zram_dev)
                METRICS.errors += 1
        _flush_metrics()
    log.info("Received termination signal. Shutting down.")
    return psi_fh, 0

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
    wake_r, wake_w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    signal.set_wakeup_fd(wake_w)
    tick = os.timerfd_create(time.CLOCK_MONOTONIC, flags=os.TFD_CLOEXEC)
    os.timerfd_settime(tick, initial=TICK_SECONDS, interval=TICK_SECONDS)
    poller = select.poll()
    poller.register(psi_fh.fileno(), select.POLLPRI)
    poller.register(wake_r, select.POLLIN)
    poller.register(tick, select.POLLIN)
    _flush_metrics()
    psi_fh, code = _serve(psi_fh, poller, wake_r, tick)
    _flush_metrics()
    signal.set_wakeup_fd(-1)
    for fd in (wake_r, wake_w, tick): os.close(fd)
    psi_fh.close()
    log.info("Exited.")
    return code

if __name__ == "__main__":
    sys.exit(main())
