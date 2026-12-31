#!/usr/bin/env python3
import ctypes, errno, logging, os, select, signal, sys, threading, time
from dataclasses import dataclass, field
from typing import Optional

PAGE_BYTES = 4096
PAGES_PER_MB = 256
SECONDS_PER_DAY = 86400
WB_SLICE_PAGES = 8192
WB_MIN_PAGES = 2048
WB_MIN_REST_SECONDS = 1.0
RECOMP_THRESHOLD_BYTES = 0
PACE_SHARE = 0.5
MCL_CURRENT, MCL_FUTURE, MCL_ONFAULT = 1, 2, 4

def _flag(value: str) -> bool: return value not in ("0", "false", "no")

@dataclass
class Config:
    psi_path: str = "/proc/pressure/memory"
    psi_trigger: str = "some 200000 1000000"
    zram_dev: str = "zram0"
    idle_mark_sec: float = 2.0
    wb_interval_sec: float = 30.0
    idle_age_sec: float = 60.0
    wb_burst: int = 1
    poll_timeout_ms: int = 5000
    metrics_path: Optional[str] = None
    log_level: str = "INFO"
    hot_reload_path: Optional[str] = None
    recomp_enable: bool = True
    recomp_algo: str = "zstd"
    recomp_max_pages: int = 16384
    wb_limit_mb: int = 2048

    @property
    def zram_sysfs(self) -> str: return f"/sys/block/{self.zram_dev}"

    @classmethod
    def from_env(cls) -> "Config":
        d, env = cls(), os.environ.get
        d.psi_path = env("ZRAM_WB_PSI_PATH", d.psi_path)
        d.psi_trigger = env("ZRAM_WB_PSI_TRIGGER", d.psi_trigger)
        d.zram_dev = env("ZRAM_WB_ZRAM_DEV", d.zram_dev)
        d.idle_mark_sec = float(env("ZRAM_WB_IDLE_MARK_SEC", d.idle_mark_sec))
        d.wb_interval_sec = float(env("ZRAM_WB_INTERVAL_SEC", d.wb_interval_sec))
        d.idle_age_sec = float(env("ZRAM_WB_IDLE_AGE_SEC", d.idle_age_sec))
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
                ("zram_wb_skipped_rate_limited", "counter", "Writebacks skipped due to rate-limit", self.writebacks_skipped_rate),
                ("zram_wb_failures", "counter", "Total writeback failures", self.writebacks_failed),
                ("zram_wb_errors_total", "counter", "Non-writeback errors (e.g. sysfs I/O)", self.errors),
                ("zram_wb_last_writeback_timestamp_seconds", "gauge", "Unix epoch timestamp of last writeback", f"{self.last_writeback_ts:.1f}"),
                ("zram_wb_last_cycle_pages_written", "gauge", "4K pages moved by the most recent writeback cycle", self.last_cycle_pages_written),
                ("zram_wb_max_cycle_pages_written", "gauge", "Largest single-call page count observed since start", self.max_cycle_pages_written),
                ("zram_wb_cumulative_pages_written", "counter", "Total 4K pages moved across all writeback calls since start", self.cumulative_pages_written),
                ("zram_wb_recompress_total", "counter", "Total recompress attempts", self.recompress_triggered),
                ("zram_wb_recompress_failures", "counter", "Total recompress failures", self.recompress_failed),
                ("zram_wb_recompress_bytes_saved", "counter", "Cumulative bytes freed in the zsmalloc pool by recompression", self.recompress_bytes_saved),
                ("zram_wb_recompress_unavailable", "counter", "Cycles skipped because recompression is disabled or unregistered", self.recompress_unavailable),
                ("zram_wb_compact_total", "counter", "Total zsmalloc compaction attempts", self.compact_triggered),
                ("zram_wb_compact_pages_freed", "counter", "Cumulative 4K pages freed by zsmalloc compaction", self.compact_pages_freed),
                ("zram_wb_writeback_budget_remaining_mb", "gauge", "Remaining writeback_limit budget until next zram reset", f"{self.wb_budget_remaining_mb:.1f}"),
                ("zram_wb_uptime_seconds", "gauge", "Daemon uptime", f"{time.monotonic() - self.start_ts:.1f}"),
            )
        return "".join(f"# HELP {name} {text}\n# TYPE {name} {kind}\n{name} {value}\n\n" for name, kind, text, value in rows)

METRICS = Metrics()

def _bump(attr: str) -> None:
    with METRICS_LOCK: setattr(METRICS, attr, getattr(METRICS, attr) + 1)

def _uptime() -> float: return time.clock_gettime(time.CLOCK_BOOTTIME)

def _boot_day() -> int: return int(_uptime() // SECONDS_PER_DAY)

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

class PagePacer:
    def __init__(self) -> None:
        self.tokens = CFG.wb_limit_mb * PAGES_PER_MB * PACE_SHARE
        self._last = _uptime()

    def available(self) -> int:
        cap = CFG.wb_limit_mb * PAGES_PER_MB * PACE_SHARE
        now = _uptime()
        self.tokens = min(cap, self.tokens + cap * (now - self._last) / SECONDS_PER_DAY)
        self._last = now
        return int(self.tokens)

    def spend(self, pages: int) -> None: self.tokens = max(self.tokens - pages, 0.0)

PACER = PagePacer()
_stop_event = threading.Event()
_reload_event = threading.Event()
_psi_pending = threading.Event()
_idle_by_age = True
_wb_keyval = True
_recomp_available = True
_last_errno = 0
_refill_day = _boot_day()

def _read(name: str) -> str:
    with open(f"{CFG.zram_sysfs}/{name}") as fh: return fh.read().strip()

def _read_int(name: str, column: int = 0) -> int:
    try: return int(_read(name).split()[column])
    except (OSError, IndexError, ValueError) as exc:
        log.error("Could not read %s: %s", name, exc); return -1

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

def _mark_idle() -> bool:
    global _idle_by_age
    if _write("idle", int(CFG.idle_age_sec) if _idle_by_age else "all"): return True
    if not (_idle_by_age and _zram_ready()): return False
    _idle_by_age = False
    log.warning("Age-based idle marking (needs CONFIG_ZRAM_TRACK_ENTRY_ACTIME) rejected by kernel; falling back to blanket 'all' for remaining runtime.")
    return _write("idle", "all")

def _register_recomp_algo() -> None:
    global _recomp_available
    _recomp_available = False
    if not CFG.recomp_enable: return
    try: listed = _read("recomp_algorithm")
    except OSError as exc:
        log.warning("recomp_algorithm unreadable on %s (%s); recompression disabled for this run.", CFG.zram_dev, exc)
        return
    _recomp_available = f"[{CFG.recomp_algo}]" in listed
    if _recomp_available: log.info("%s confirmed active as a registered recompression algorithm on %s.", CFG.recomp_algo, CFG.zram_dev)
    else: log.warning("%s not active in recomp_algorithm on %s (got: %r); register it in zram-custom.service before disksize is set, not from this daemon.", CFG.recomp_algo, CFG.zram_dev, listed)

def _trigger_recompress(type_: str, threshold: int = 0) -> bool:
    global _recomp_available
    if not (CFG.recomp_enable and _recomp_available):
        _bump("recompress_unavailable")
        return False
    args = f"type={type_}"
    if threshold > 0: args += f" threshold={threshold}"
    args += " priority=1"
    if CFG.recomp_max_pages > 0: args += f" max_pages={CFG.recomp_max_pages}"
    before = _compr_size()
    if not _write("recompress", args):
        _bump("recompress_failed")
        if _last_errno in (errno.EAGAIN, errno.ENOMEM): log.warning("recompress busy on %s (errno %s); retrying next cycle.", CFG.zram_dev, _last_errno)
        elif _zram_ready():
            _recomp_available = False
            log.warning("recompress rejected on %s; disabling recompression for this run.", CFG.zram_dev)
        return False
    _bump("recompress_triggered")
    after = _compr_size()
    if before >= 0 and after >= 0:
        with METRICS_LOCK: METRICS.recompress_bytes_saved += max(before - after, 0)
        log.info("%s recompress: zsmalloc data on %s went from %d to %d bytes, swapping included.", type_, CFG.zram_dev, before, after)
    return True

def _write_back(wb_type: str) -> bool:
    global _wb_keyval
    if _write("writeback", f"type={wb_type}" if _wb_keyval else wb_type): return True
    if not (_wb_keyval and _last_errno == errno.EINVAL): return False
    _wb_keyval = False
    log.warning("key=value writeback syntax rejected by kernel; falling back to legacy bare-word form.")
    return _write("writeback", wb_type)

def _stall_total_us() -> int:
    kind = CFG.psi_trigger.split()[0]
    with open(CFG.psi_path) as fh: return int(next(line for line in fh if line.startswith(kind)).rpartition("total=")[2])

def _trigger_stall_share() -> float:
    _, stall_us, window_us = CFG.psi_trigger.split()
    return int(stall_us) / int(window_us)

def _rest_and_check_eased(stall_before_us: int, started: float) -> bool:
    if _stop_event.wait(max(time.monotonic() - started, WB_MIN_REST_SECONDS)): return False
    share = (_stall_total_us() - stall_before_us) / ((time.monotonic() - started) * 1_000_000)
    return share < _trigger_stall_share() / 2

def _write_back_in_slices(wb_type: str) -> bool:
    if CFG.wb_limit_mb <= 0: return _write_back(wb_type)
    left = _wb_budget_pages()
    allowed = min(left, PACER.available())
    if allowed < min(left, WB_MIN_PAGES): allowed = 0
    while allowed > 0 and not _stop_event.is_set():
        size = min(allowed, WB_SLICE_PAGES)
        stall_before_us, started = _stall_total_us(), time.monotonic()
        if not _write("writeback_limit", size): return False
        ok = _write_back(wb_type)
        used = size - _wb_budget_pages()
        left -= used
        allowed -= used
        PACER.spend(used)
        _write("writeback_limit", max(left, 0))
        if not ok: return False
        if used < size or allowed <= 0: break
        if _rest_and_check_eased(stall_before_us, started):
            log.info("Memory pressure has eased; the other idle pages on %s stay in zram.", CFG.zram_dev)
            break
    if left == 0: log.info("Writeback budget on %s is spent.", CFG.zram_dev)
    elif allowed <= 0: log.info("Writeback paced on %s: %d MB of today's budget kept for later.", CFG.zram_dev, left // PAGES_PER_MB)
    return left >= 0

def _trigger_writeback(wb_type: str) -> bool:
    before = _bd_writes()
    ok = _write_back_in_slices(wb_type)
    after = _bd_writes()
    moved = after - before if before >= 0 and after >= 0 else -1
    _bump("writebacks_triggered" if ok else "writebacks_failed")
    with METRICS_LOCK:
        if ok: METRICS.last_writeback_ts = time.time()
        if moved > 0:
            METRICS.last_cycle_pages_written += moved
            METRICS.cumulative_pages_written += moved
            METRICS.max_cycle_pages_written = max(METRICS.max_cycle_pages_written, moved)
    log.info("%s writeback moved %s pages (%s KB) on %s", wb_type, moved if moved >= 0 else "?", moved * 4 if moved >= 0 else "?", CFG.zram_dev)
    return ok

def _trigger_compact() -> bool:
    before = _pages_compacted()
    if not _write("compact", 1): return False
    _bump("compact_triggered")
    after = _pages_compacted()
    freed = after - before if before >= 0 and after >= 0 else -1
    if freed > 0:
        with METRICS_LOCK: METRICS.compact_pages_freed += freed
    log.info("compact freed %s pages in zsmalloc pool on %s", freed if freed >= 0 else "?", CFG.zram_dev)
    return True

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

def _ram_pages() -> int: return _read_int("mm_stat") // PAGE_BYTES - _read_int("bd_stat")

def _budget_is_tight() -> bool: return CFG.wb_limit_mb > 0 and min(_wb_budget_pages(), PACER.available()) < _ram_pages()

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

def _writeback_cycle() -> None:
    _maybe_rearm_wb_budget()
    _ensure_wb_limit()
    with METRICS_LOCK: METRICS.last_cycle_pages_written = 0
    log.info("Marking pages idle (age >= %s) on %s …", f"{int(CFG.idle_age_sec)}s" if _idle_by_age else "all", CFG.zram_dev)
    if not _mark_idle():
        _bump("writebacks_failed")
        return
    if _stop_event.wait(CFG.idle_mark_sec):
        log.info("Shutdown requested mid-settle; aborting this writeback cycle.")
        return
    if _budget_is_tight():
        log.info("Writeback budget on %s cannot take every page in RAM; recompressing first.", CFG.zram_dev)
        _trigger_recompress("idle", RECOMP_THRESHOLD_BYTES)
        _mark_idle()
    _trigger_writeback("idle")
    _trigger_compact()

def _run_cycle(limiter: TokenBucket) -> None:
    if limiter.consume(): _writeback_cycle()
    else:
        _bump("writebacks_skipped_rate")
        log.debug("Rate-limited: skipping writeback.")
    _flush_metrics()

def _worker() -> None:
    limiter = TokenBucket()
    while not _stop_event.is_set():
        if not _psi_pending.wait(1.0) or _stop_event.is_set(): continue
        try:
            if _idle_by_age and _uptime() <= CFG.idle_age_sec: log.debug("Uptime not past idle_age_sec; no page can be idle yet, skipping cycle.")
            else: _run_cycle(limiter)
        except Exception:
            log.exception("Unhandled exception mid-cycle on %s; worker stays alive.", CFG.zram_dev)
            _bump("errors")
        _psi_pending.clear()
    log.info("Worker thread exiting.")

def _lock_memory() -> None:
    if ctypes.CDLL(None, use_errno=True).mlockall(MCL_CURRENT | MCL_FUTURE | MCL_ONFAULT): log.warning("mlockall failed (errno %s); the daemon can be swapped out.", ctypes.get_errno())
    else: log.info("Daemon memory locked in RAM.")

TUNABLES = {"idle_age_sec": float, "wb_interval_sec": float, "wb_burst": int, "idle_mark_sec": float, "recomp_enable": _flag}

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

def _open_psi(trigger: str):
    fh = open(CFG.psi_path, "r+b", buffering=0)
    try: fh.write(f"{trigger}\n".encode())
    except OSError:
        fh.close()
        raise
    return fh

def _apply_reload(psi_fh, poller):
    if not CFG.hot_reload_path:
        log.warning("Reload requested but ZRAM_WB_HOT_RELOAD_PATH is not set; nothing to reload.")
        return psi_fh
    was_recomp = CFG.recomp_enable
    trigger = _apply_reload_file(CFG)
    if CFG.recomp_enable != was_recomp or (CFG.recomp_enable and not _recomp_available): _register_recomp_algo()
    log.info("Reloaded tunables from %s (idle_age_sec=%s wb_interval_sec=%s wb_burst=%s idle_mark_sec=%s)", CFG.hot_reload_path, CFG.idle_age_sec, CFG.wb_interval_sec, CFG.wb_burst, CFG.idle_mark_sec)
    if not trigger or trigger == CFG.psi_trigger: return psi_fh
    try: new_fh = _open_psi(trigger)
    except OSError as exc:
        log.warning("Reload: new PSI trigger %r rejected by kernel, keeping old trigger %r: %s", trigger, CFG.psi_trigger, exc)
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
    log.info("Received termination signal; shutting down.")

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
        log.info("Pre-seeded tunables applied at startup from %s (idle_age_sec=%s wb_interval_sec=%s wb_burst=%s idle_mark_sec=%s psi_trigger=%s)", CFG.hot_reload_path, CFG.idle_age_sec, CFG.wb_interval_sec, CFG.wb_burst, CFG.idle_mark_sec, CFG.psi_trigger)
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
    if worker.is_alive(): log.warning("Worker still mid-writeback after grace period; process will remain alive until it finishes (not force-killed).")
    worker.join()
    log.info("Flushing final metrics…")
    _flush_metrics()
    psi_fh.close()
    os.close(wake_r)
    log.info("Exited cleanly.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
