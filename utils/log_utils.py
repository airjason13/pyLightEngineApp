import collections
import datetime
import logging
from logging.handlers import RotatingFileHandler
import os
import platform
import signal
import sys
import threading
import time
import traceback

dir_path = os.path.dirname(os.path.realpath(__file__))

_main_mod = sys.modules.get('__main__')
_main_file = getattr(_main_mod, '__file__', None) or __file__
root_dir = os.path.dirname(os.path.realpath(_main_file))

IS_EMBEDDED = platform.machine() not in ('x86_64', 'AMD64')


def _parse_log_level(level_value, default_level):
    if isinstance(level_value, int):
        return level_value
    if not level_value:
        return default_level
    name = str(level_value).strip().upper()
    return getattr(logging, name, default_level)


def _env_bool(name, default):
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ('1', 'true', 'yes', 'on')


def _env_int(name, default, minimum=1):
    val = os.environ.get(name)
    if val is None:
        return default
    try:
        return max(minimum, int(val))
    except ValueError:
        return default


# Default policy:
# - Embedded (i.MX93): console/journald at INFO, zero SD writes during normal run;
#   in-memory DEBUG ring buffer auto-dumps to SD only on ERROR/CRITICAL or uncaught crash,
#   and snapshots to /tmp/ar_ring_dumps on SIGUSR1 for manual log collection.
# - x86_64 workstation: keep DEBUG and local file logging for convenience.
_DEFAULT_LEVEL = logging.INFO if IS_EMBEDDED else logging.DEBUG
log_level = _parse_log_level(os.environ.get('AR_LOG_LEVEL'), _DEFAULT_LEVEL)

LOG_TO_FILE = _env_bool('AR_LOG_TO_FILE', not IS_EMBEDDED)
RING_CAPACITY = _env_int('AR_RING_CAPACITY', 500, minimum=50)
RING_LEVEL = _parse_log_level(os.environ.get('AR_RING_LEVEL'), logging.DEBUG)
ERROR_DUMP_COOLDOWN_SEC = _env_int('AR_ERROR_DUMP_COOLDOWN', 30, minimum=0)
CRASH_MAX_BYTES = _env_int('AR_CRASH_MAX_BYTES', 1024 * 1024, minimum=64 * 1024)
CRASH_BACKUP_COUNT = _env_int('AR_CRASH_BACKUP_COUNT', 3, minimum=1)

CRASH_LOG_DIR = os.environ.get(
    'AR_CRASH_LOG_DIR',
    '/root/crash_logs' if IS_EMBEDDED else os.path.join(root_dir, 'log'),
)
RING_SNAPSHOT_DIR = os.environ.get('AR_RING_SNAPSHOT_DIR', '/tmp/ar_ring_dumps')

# Kept for backward compatibility; avoid creating SD directories at import time on embedded.
log_dir = CRASH_LOG_DIR if IS_EMBEDDED else os.path.join(root_dir, 'log')
if LOG_TO_FILE:
    os.makedirs(log_dir, exist_ok=True)

_registered_console_handlers = []
_registered_ring_handlers = []
_hooks_installed = False
_orig_sys_excepthook = sys.excepthook
_orig_threading_excepthook = getattr(threading, 'excepthook', None)


class _MemoryRingCrashHandler(logging.Handler):
    """RAM-only ring buffer that flushes context to SD only on ERROR/Crash,
    or snapshots to tmpfs on SIGUSR1."""

    def __init__(
        self,
        log_file_prefix,
        crash_dir=CRASH_LOG_DIR,
        capacity=RING_CAPACITY,
        cooldown_sec=ERROR_DUMP_COOLDOWN_SEC,
        max_bytes=CRASH_MAX_BYTES,
        backup_count=CRASH_BACKUP_COUNT,
    ):
        super().__init__(level=RING_LEVEL)
        self.log_file_prefix = log_file_prefix
        self.crash_dir = crash_dir
        self.cooldown_sec = cooldown_sec
        self.max_bytes = max_bytes
        self.backup_count = backup_count

        self._ring = collections.deque(maxlen=capacity)
        self._dump_lock = threading.Lock()
        self._file_handler = None
        self._last_dump_mono = 0.0
        self._suppressed_errors = 0

    def emit(self, record):
        try:
            formatted = self.format(record)
            self._ring.append(formatted)
            if record.levelno >= logging.ERROR:
                self.dump_to_sd(reason=record.levelname, force=(record.levelno >= logging.CRITICAL))
        except Exception:
            # Logging failures must never break the render/application loop.
            pass

    def _ensure_file_handler(self):
        if self._file_handler is None:
            os.makedirs(self.crash_dir, exist_ok=True)
            target_path = os.path.join(self.crash_dir, self.log_file_prefix)
            self._file_handler = RotatingFileHandler(
                target_path,
                maxBytes=self.max_bytes,
                backupCount=self.backup_count,
                encoding='utf-8',
                delay=True,
            )
            self._file_handler.setFormatter(logging.Formatter('%(message)s'))
        return self._file_handler

    def dump_to_sd(self, reason='ERROR', force=False, extra_lines=None):
        now_mono = time.monotonic()
        with self._dump_lock:
            if not force and self.cooldown_sec > 0 and (now_mono - self._last_dump_mono) < self.cooldown_sec:
                self._suppressed_errors += 1
                return False

            suppressed = self._suppressed_errors
            self._suppressed_errors = 0
            self._last_dump_mono = now_mono

            snapshot = list(self._ring)
            self._ring.clear()

            try:
                fh = self._ensure_file_handler()
                ts = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                header = (
                    f"\n========== [{ts}] TRIGGER={reason} PID={os.getpid()} "
                    f"BUFFERED={len(snapshot)} SUPPRESSED_IN_COOLDOWN={suppressed} =========="
                )
                lines = [header] + snapshot
                if extra_lines:
                    lines.extend(extra_lines)
                payload = '\n'.join(lines)
                rec = logging.LogRecord(
                    name='crash_dump',
                    level=logging.ERROR,
                    pathname=__file__,
                    lineno=0,
                    msg=payload,
                    args=(),
                    exc_info=None,
                )
                fh.emit(rec)
                fh.flush()
                return True
            except Exception as err:
                try:
                    sys.stderr.write(f"[log_utils] Failed to dump crash log to {self.crash_dir}: {err}\n")
                except Exception:
                    pass
                return False

    def dump_snapshot_to_tmpfs(self, snapshot_dir=RING_SNAPSHOT_DIR):
        """Write current RAM ring buffer to tmpfs without touching SD card."""
        if not self._dump_lock.acquire(blocking=False):
            return False
        try:
            snapshot = list(self._ring)
            os.makedirs(snapshot_dir, exist_ok=True)
            ts = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            dst = os.path.join(snapshot_dir, self.log_file_prefix)
            tmp_dst = f"{dst}.tmp.{os.getpid()}"
            with open(tmp_dst, 'w', encoding='utf-8') as f:
                f.write(
                    f"========== [{ts}] MANUAL_SNAPSHOT PID={os.getpid()} "
                    f"LINES={len(snapshot)} ==========\n"
                )
                if snapshot:
                    f.write('\n'.join(snapshot))
                    f.write('\n')
            os.replace(tmp_dst, dst)
            return True
        except Exception:
            return False
        finally:
            self._dump_lock.release()


def dump_all_crash_logs(reason='MANUAL', force=True, extra_lines=None):
    """Force-flush all registered RAM ring buffers to SD crash log directory."""
    dumped = False
    for handler in list(_registered_ring_handlers):
        if handler.dump_to_sd(reason=reason, force=force, extra_lines=extra_lines):
            dumped = True
    return dumped


def snapshot_all_ring_logs(snapshot_dir=RING_SNAPSHOT_DIR):
    """Snapshot all registered RAM ring buffers to tmpfs for gis-dump-logs."""
    for handler in list(_registered_ring_handlers):
        handler.dump_snapshot_to_tmpfs(snapshot_dir=snapshot_dir)


def _sys_excepthook(exc_type, exc_value, exc_tb):
    if not issubclass(exc_type, KeyboardInterrupt):
        tb_lines = ''.join(traceback.format_exception(exc_type, exc_value, exc_tb)).rstrip().splitlines()
        dump_all_crash_logs(reason='UNCAUGHT_EXCEPTION', force=True, extra_lines=tb_lines)
    _orig_sys_excepthook(exc_type, exc_value, exc_tb)


def _threading_excepthook(args):
    if not issubclass(args.exc_type, SystemExit):
        tb_lines = ''.join(
            traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)
        ).rstrip().splitlines()
        thread_name = getattr(args.thread, 'name', 'unknown')
        dump_all_crash_logs(
            reason=f'THREAD_EXCEPTION({thread_name})',
            force=True,
            extra_lines=tb_lines,
        )
    if _orig_threading_excepthook is not None:
        _orig_threading_excepthook(args)


def _sigusr1_handler(signum, frame):
    snapshot_all_ring_logs()


def _install_process_hooks():
    global _hooks_installed
    if _hooks_installed:
        return
    _hooks_installed = True
    sys.excepthook = _sys_excepthook
    if hasattr(threading, 'excepthook'):
        threading.excepthook = _threading_excepthook
    if hasattr(signal, 'SIGUSR1') and threading.current_thread() is threading.main_thread():
        try:
            signal.signal(signal.SIGUSR1, _sigusr1_handler)
        except Exception:
            pass


def set_logging_level(l):
    global log_level
    log_level = _parse_log_level(l, log_level)
    for h in _registered_console_handlers:
        h.setLevel(log_level)


def logging_init(s, log_file_prefix):
    global log_level
    log = logging.getLogger(s)
    if log.handlers:
        return log

    formatter = logging.Formatter(
        '%(asctime)s %(levelname)-8s[%(filename)s:%(lineno)d(%(funcName)s)] %(message)s'
    )

    if LOG_TO_FILE:
        os.makedirs(log_dir, exist_ok=True)
        file_handler = RotatingFileHandler(
            os.path.join(log_dir, log_file_prefix),
            maxBytes=1024 * 1024 * 5,
            backupCount=5,
            encoding='utf-8',
        )
        file_handler.setLevel(log_level)
        file_handler.setFormatter(formatter)
        log.addHandler(file_handler)
    else:
        ring_handler = _MemoryRingCrashHandler(log_file_prefix=log_file_prefix)
        ring_handler.setFormatter(formatter)
        log.addHandler(ring_handler)
        _registered_ring_handlers.append(ring_handler)
        _install_process_hooks()

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(log_level)
    stream_handler.setFormatter(formatter)
    log.addHandler(stream_handler)
    _registered_console_handlers.append(stream_handler)

    # Allow the RAM ring buffer to record DEBUG context while console stays at INFO.
    effective_level = min(log_level, RING_LEVEL) if not LOG_TO_FILE else log_level
    log.setLevel(effective_level)
    log.propagate = False
    return log
