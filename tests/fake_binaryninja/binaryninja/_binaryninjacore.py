"""Fake of the log listener part of ``binaryninja._binaryninjacore``.

``BNLogListener`` is a genuine :mod:`ctypes` structure with exactly the layout of
the real one (tests/test_api_parity.py compares the definitions), so when
:func:`dispatch` calls a registered listener the plugin's callbacks go through real
ctypes marshalling: ``char*`` arrives as ``bytes`` (or ``None`` for NULL), sizes and
levels as ``int``.  The registration functions keep the listeners in
:data:`listeners` and count their calls in :data:`calls`.
"""

from __future__ import annotations

import ctypes
import threading
from typing import Any

LogLevelEnum = ctypes.c_uint8


class BNLogListener(ctypes.Structure):
    pass


BNLogListener._fields_ = [
    ("context", ctypes.c_void_p),
    ("log", ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_ulonglong, LogLevelEnum, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulonglong)),
    ("logWithStackTrace", ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_ulonglong, LogLevelEnum, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulonglong)),
    ("close", ctypes.CFUNCTYPE(None, ctypes.c_void_p)),
    ("getLogLevel", ctypes.CFUNCTYPE(LogLevelEnum, ctypes.c_void_p)),
]

listeners: list[BNLogListener] = []
calls: dict[str, int] = {"register": 0, "unregister": 0, "update": 0, "close": 0}
_lock = threading.RLock()


def _check(listener: Any) -> BNLogListener:
    # The real functions declare POINTER(BNLogListener); ctypes rejects anything else.
    if not isinstance(listener, BNLogListener):
        raise ctypes.ArgumentError(f"argument 1: expected BNLogListener, got {type(listener).__name__}")
    return listener


def BNRegisterLogListener(listener: BNLogListener) -> None:
    _check(listener)
    with _lock:
        calls["register"] += 1
        if not any(item is listener for item in listeners):
            listeners.append(listener)


def BNUnregisterLogListener(listener: BNLogListener) -> None:
    _check(listener)
    with _lock:
        calls["unregister"] += 1
        listeners[:] = [item for item in listeners if item is not listener]


def BNUpdateLogListeners() -> None:
    with _lock:
        calls["update"] += 1


def BNCloseLogs() -> None:
    with _lock:
        calls["close"] += 1
        snapshot = list(listeners)
    for listener in snapshot:
        if listener.close:
            listener.close(listener.context)


def _encode(value: Any) -> bytes | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value
    return str(value).encode("utf-8", "surrogatepass")


def dispatch(session: int, level: int, logger: Any, tid: int, text: Any, stack_trace: Any = None) -> int:
    """Deliver one message to every registered listener like the core; returns the deliveries.

    A listener whose ``getLogLevel`` reports a higher level does not get the message.
    A message with a stack trace goes to ``logWithStackTrace`` when the listener sets it.
    """
    message, name, trace = _encode(text), _encode(logger), _encode(stack_trace)
    with _lock:
        snapshot = list(listeners)
    delivered = 0
    for listener in snapshot:
        if listener.getLogLevel and int(level) < listener.getLogLevel(listener.context):
            continue
        if trace is not None and listener.logWithStackTrace:
            listener.logWithStackTrace(listener.context, session, level, trace, message, name, tid)
        elif listener.log:
            listener.log(listener.context, session, level, message, name, tid)
        else:
            continue
        delivered += 1
    return delivered


# The parameter names (including ``str``) are the real ones.
def BNLogString(session: int, level: int, logger_name: Any, tid: int, str: Any) -> None:  # noqa: A002
    dispatch(session, level, logger_name, tid, str)


def BNLogStringWithStackTrace(
    session: int, level: int, logger_name: Any, tid: int, stackTrace: Any, str: Any  # noqa: A002
) -> None:
    dispatch(session, level, logger_name, tid, str, stackTrace)


def reset() -> None:
    with _lock:
        listeners.clear()
        for key in calls:
            calls[key] = 0
