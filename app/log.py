"""统一日志输出（带时间戳，强制刷新，便于在管道/重定向中实时可见）。"""
import sys
import threading
import time

_lock = threading.Lock()


def log(msg: str) -> None:
    line = "[PhoneCam %s] %s" % (time.strftime("%H:%M:%S"), msg)
    with _lock:
        try:
            print(line, flush=True)
        except Exception:
            pass


def log_err(msg: str) -> None:
    line = "[PhoneCam %s] %s" % (time.strftime("%H:%M:%S"), msg)
    with _lock:
        try:
            print(line, file=sys.stderr, flush=True)
        except Exception:
            pass
