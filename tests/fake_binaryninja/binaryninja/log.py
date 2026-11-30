"""Fake ``binaryninja.log``.

Every message is recorded in :data:`messages` and then handed to the fake core's
``BNLogString`` exactly like the real module does, so registered log listeners
(the plugin's capture) receive it synchronously on the logging thread.
"""

from __future__ import annotations

import threading
from typing import Any

from . import _binaryninjacore as core
from .enums import LogLevel

messages: list[tuple[str, str, str]] = []
"""``(level, logger_name, text)`` of every message logged."""

_NAMES = {0: "debug", 1: "info", 2: "warn", 3: "error", 4: "alert"}


def log(level: LogLevel, text: Any, logger: str = "", session: int = 0) -> None:
    if not isinstance(text, str):
        text = str(text)
    messages.append((_NAMES.get(int(level), str(int(level))), logger, text))
    core.BNLogString(session, level, logger, threading.current_thread().ident, text)


def log_debug(text: Any, logger: str = "") -> None:
    log(LogLevel.DebugLog, text, logger)


def log_info(text: Any, logger: str = "") -> None:
    log(LogLevel.InfoLog, text, logger)


def log_warn(text: Any, logger: str = "") -> None:
    log(LogLevel.WarningLog, text, logger)


def log_error(text: Any, logger: str = "") -> None:
    log(LogLevel.ErrorLog, text, logger)


def log_alert(text: Any, logger: str = "") -> None:
    log(LogLevel.AlertLog, text, logger)


def log_with_traceback(
    level: LogLevel, text: Any, logger: str = "", session: int = 0, stack_trace: str | None = None
) -> None:
    if not isinstance(text, str):
        text = str(text)
    messages.append((_NAMES.get(int(level), str(int(level))), logger, text))
    trace = stack_trace if stack_trace is not None else "Traceback (fake)"
    core.BNLogStringWithStackTrace(session, level, logger, threading.current_thread().ident, trace, text)


def close_logs() -> None:
    core.BNCloseLogs()


class Logger:
    """Mirror of ``binaryninja.log.Logger(session_id, logger_name)``."""

    def __init__(self, session_id: int, logger_name: str, handle: Any = None) -> None:
        self.session_id = session_id
        self.logger_name = logger_name

    def log(self, level: LogLevel, message: str) -> None:
        log(level, message, self.logger_name, self.session_id)

    def log_debug(self, message: str) -> None:
        log(LogLevel.DebugLog, message, self.logger_name, self.session_id)

    def log_info(self, message: str) -> None:
        log(LogLevel.InfoLog, message, self.logger_name, self.session_id)

    def log_warn(self, message: str) -> None:
        log(LogLevel.WarningLog, message, self.logger_name, self.session_id)

    def log_error(self, message: str) -> None:
        log(LogLevel.ErrorLog, message, self.logger_name, self.session_id)

    def log_alert(self, message: str) -> None:
        log(LogLevel.AlertLog, message, self.logger_name, self.session_id)


def reset() -> None:
    messages.clear()


def find(level: str | None = None, contains: str = "") -> list[str]:
    """Texts of the recorded messages, filtered by level name and substring."""
    return [text for lvl, _, text in messages if (level is None or lvl == level) and contains in text]
