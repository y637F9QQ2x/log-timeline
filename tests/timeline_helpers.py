"""Shared builders for the tests (deterministic, seeded random data)."""

from __future__ import annotations

import random

from log_timeline.core.models import LEVELS, MAX_TIMESTAMP, MIN_TIMESTAMP, LogEntry

BASE_TIME = 1_700_000_000.0

# Characters that stress every format: separators, quotes, line breaks, controls,
# formula triggers, bidi controls, non-BMP characters and an unpaired surrogate.
TRICKY = [
    ",",
    '"',
    "'",
    "\r",
    "\n",
    "\r\n",
    "\t",
    "\x00",
    "\x1b",
    "\x7f",
    "\x85",
    "=",
    "+",
    "-",
    "@",
    "\u2028",
    "\u202e",
    "\ufeff",
    "\\",
    "\xe9",
    "\xdf",
    "\u4e2d",
    "\U0001f600",
    "\ud800",
    " ",
    "{",
    "}",
    "[",
    "]",
    ":",
]


def make_entry(index: int = 0, **changes: object) -> LogEntry:
    fields: dict[str, object] = {
        "timestamp": BASE_TIME + index * 0.5,
        "level": LEVELS[index % len(LEVELS)],
        "logger": f"logger{index % 3}",
        "message": f"message {index}",
        "session": str(index % 2),
    }
    fields.update(changes)
    return LogEntry(**fields)  # type: ignore[arg-type]


def random_text(rng: random.Random, max_length: int = 24) -> str:
    parts = []
    for _ in range(rng.randrange(max_length + 1)):
        roll = rng.random()
        if roll < 0.35:
            parts.append(rng.choice(TRICKY))
        elif roll < 0.85:
            parts.append(chr(rng.randrange(0x20, 0x7F)))
        else:
            code = rng.randrange(0xA0, 0x2FFFF)
            parts.append(chr(code) if not 0xD800 <= code <= 0xDFFF else "?")
    return "".join(parts)


def random_timestamp(rng: random.Random) -> float:
    roll = rng.random()
    if roll < 0.05:
        return rng.choice([MIN_TIMESTAMP, MAX_TIMESTAMP, 0.0, -0.0, 1e-05, -1.5])
    if roll < 0.15:
        return rng.uniform(MIN_TIMESTAMP, MAX_TIMESTAMP)
    if roll < 0.25:
        return float(rng.randrange(-(10**9), 10**10))
    return BASE_TIME + rng.uniform(-1e6, 1e6)


def random_entry(rng: random.Random) -> LogEntry:
    return LogEntry(
        random_timestamp(rng),
        rng.choice(LEVELS + ("warn", "Info", "errorlog")),
        random_text(rng, 12),
        random_text(rng, 40),
        random_text(rng, 6),
    )


def random_entries(rng: random.Random, maximum: int = 6) -> list[LogEntry]:
    return [random_entry(rng) for _ in range(rng.randrange(maximum + 1))]
