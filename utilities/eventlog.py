"""Structured event log used to diagnose freezes and crashes.

Writes one line per event to ``events-YYYY-MM-DD.log`` in the working directory,
including a monotonic timestamp and the thread name. A background watchdog logs
a warning and dumps every thread's Python stack if the main thread stops sending
heartbeats, which makes deadlocks/freezes visible after the fact.
"""

import faulthandler
import os
import sys
import threading
import time
import traceback

_log_lock = threading.RLock()
_log_file = None
_start = time.monotonic()
_last_heartbeat = time.monotonic()
_last_dump = 0.0
_watchdog_started = False
_stopping = False


def _path():
    return 'events-' + time.strftime('%Y-%m-%d') + '.log'


def _file():
    global _log_file
    if _log_file is None:
        _log_file = open(_path(), 'ab', buffering=0)
    return _log_file


def _write_bytes(data):
    try:
        with _log_lock:
            _file().write(data)
    except Exception:
        pass


def event(name, **details):
    """Append a structured event line (thread-safe, flushed immediately)."""
    parts = [time.strftime('%H:%M:%S'),
             f'{time.monotonic() - _start:10.3f}',
             threading.current_thread().name,
             str(name)]
    for key, value in details.items():
        parts.append(f'{key}={value!r}')
    _write_bytes((' | '.join(parts) + '\n').encode('utf-8', 'replace'))


def heartbeat(**details):
    global _last_heartbeat
    _last_heartbeat = time.monotonic()
    details['threads'] = threading.active_count()
    event('heartbeat', **details)


def start_watchdog(stall_seconds=5.0, interval=1.0):
    """Start a daemon thread that reports when the main thread stops ticking."""
    global _watchdog_started, _last_heartbeat, _stopping
    if _watchdog_started:
        return
    _watchdog_started = True
    _stopping = False
    _last_heartbeat = time.monotonic()

    def run():
        global _last_heartbeat, _last_dump
        while True:
            time.sleep(interval)
            if _stopping:
                return
            stalled = time.monotonic() - _last_heartbeat
            if stalled > 120:
                # Almost certainly the machine slept/resumed, not a hang.
                event('WATCHDOG_clock_jump', seconds=round(stalled, 1))
                _last_heartbeat = time.monotonic()
            elif stalled > stall_seconds:
                event('WATCHDOG_main_thread_stalled', seconds=round(stalled, 1))
                now = time.monotonic()
                if now - _last_dump >= 30.0:
                    _last_dump = now
                    try:
                        with _log_lock:
                            faulthandler.dump_traceback(file=_file(), all_threads=True)
                    except Exception:
                        pass
                _last_heartbeat = now

    threading.Thread(target=run, name='EventLogWatchdog', daemon=True).start()


def install_excepthooks():
    """Record uncaught exceptions (main thread and worker threads)."""
    previous = sys.excepthook

    def handle(exc_type, exc, tb):
        event('uncaught_exception', type=exc_type.__name__, error=str(exc))
        _write_bytes(''.join(traceback.format_exception(exc_type, exc, tb)).encode('utf-8', 'replace'))
        try:
            previous(exc_type, exc, tb)
        except Exception:
            pass

    sys.excepthook = handle

    if hasattr(threading, 'excepthook'):
        def thread_hook(args):
            name = args.thread.name if args.thread else '?'
            event('thread_exception', thread=name,
                  type=args.exc_type.__name__, error=str(args.exc_value))
            _write_bytes(''.join(traceback.format_exception(
                args.exc_type, args.exc_value, args.exc_traceback)).encode('utf-8', 'replace'))

        threading.excepthook = thread_hook


def shutdown():
    global _log_file, _stopping
    _stopping = True
    with _log_lock:
        if _log_file is not None:
            try:
                _log_file.close()
            except Exception:
                pass
            _log_file = None
