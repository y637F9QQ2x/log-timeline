"""The bounded, thread-safe entry store."""

from __future__ import annotations

import threading

import pytest
from timeline_helpers import make_entry

from log_timeline.core.models import LogEntry
from log_timeline.core.ringbuffer import MAX_CAPACITY, RingBuffer, check_capacity


def test_append_beyond_capacity_wraps_and_keeps_order():
    buffer = RingBuffer(3)
    entries = [make_entry(index) for index in range(7)]
    for entry in entries:
        buffer.append(entry)
    assert buffer.entries() == entries[-3:]
    assert len(buffer) == 3
    assert buffer.max_size == 3
    assert buffer.total_appended == 7
    assert buffer.evicted == 4


def test_order_is_preserved_below_capacity():
    buffer = RingBuffer(10)
    entries = [make_entry(index) for index in range(5)]
    buffer.extend(entries)
    assert buffer.entries() == entries
    assert buffer.evicted == 0


def test_capacity_of_one_keeps_the_newest_entry():
    buffer = RingBuffer(1)
    for index in range(4):
        buffer.append(make_entry(index))
        assert buffer.entries() == [make_entry(index)]


def test_entries_returns_independent_copies():
    buffer = RingBuffer(4)
    buffer.append(make_entry(0))
    snapshot = buffer.entries()
    snapshot.clear()
    assert len(buffer) == 1
    assert buffer.entries() is not buffer.entries()


def test_iteration_is_a_snapshot():
    buffer = RingBuffer(4)
    buffer.extend([make_entry(0), make_entry(1)])
    seen = []
    for entry in buffer:
        seen.append(entry)
        buffer.append(make_entry(9))  # must not disturb the iteration
    assert seen == [make_entry(0), make_entry(1)]


def test_extend_appends_nothing_when_an_item_is_invalid():
    buffer = RingBuffer(4)
    with pytest.raises(TypeError):
        buffer.extend([make_entry(0), "not an entry"])  # type: ignore[list-item]
    assert len(buffer) == 0 and buffer.total_appended == 0


@pytest.mark.parametrize("bad", [None, "entry", 1, (1.0, "INFO")])
def test_append_requires_log_entries(bad):
    with pytest.raises(TypeError):
        RingBuffer(2).append(bad)


def test_clear_keeps_the_statistics():
    buffer = RingBuffer(2)
    buffer.extend(make_entry(index) for index in range(3))
    buffer.clear()
    assert len(buffer) == 0 and buffer.entries() == [] and buffer.chars == 0
    assert buffer.total_appended == 3 and buffer.evicted == 1
    buffer.append(make_entry(5))
    assert buffer.entries() == [make_entry(5)]


def test_resize():
    buffer = RingBuffer(5)
    entries = [make_entry(index) for index in range(5)]
    buffer.extend(entries)
    buffer.resize(2)
    assert buffer.entries() == entries[-2:] and buffer.evicted == 3 and buffer.max_size == 2
    buffer.resize(10)
    assert buffer.entries() == entries[-2:]
    buffer.extend(entries)
    assert len(buffer) == 7
    buffer.resize(10)
    assert len(buffer) == 7


@pytest.mark.parametrize("bad", [0, -1, MAX_CAPACITY + 1])
def test_capacity_range(bad):
    with pytest.raises(ValueError):
        RingBuffer(bad)
    with pytest.raises(ValueError):
        RingBuffer(5).resize(bad)


@pytest.mark.parametrize("bad", [True, 1.5, "3", None])
def test_capacity_type(bad):
    with pytest.raises(TypeError):
        RingBuffer(bad)
    with pytest.raises(TypeError):
        check_capacity(bad)


def test_largest_capacity_is_accepted():
    assert RingBuffer(MAX_CAPACITY).max_size == MAX_CAPACITY


def test_character_budget_evicts_the_oldest_entries():
    buffer = RingBuffer(100, max_chars=10)
    for index in range(5):
        buffer.append(LogEntry(float(index), "info", message="abcd"))
    assert [entry.timestamp for entry in buffer.entries()] == [3.0, 4.0]
    assert buffer.chars == 8 and buffer.max_chars == 10 and buffer.evicted == 3


def test_an_entry_larger_than_the_budget_is_kept_alone():
    buffer = RingBuffer(100, max_chars=10)
    buffer.append(LogEntry(0.0, "info", message="ab"))
    big = LogEntry(1.0, "info", message="x" * 50)
    buffer.append(big)
    assert buffer.entries() == [big] and buffer.chars == 50
    buffer.append(LogEntry(2.0, "info", message="cd"))
    assert [entry.timestamp for entry in buffer.entries()] == [2.0]


def test_chars_counts_message_logger_and_session():
    buffer = RingBuffer(3)
    buffer.append(LogEntry(0, "info", "ab", "cde", "f"))
    buffer.append(LogEntry(0, "info", "", "", ""))
    assert buffer.chars == 6
    buffer.resize(1)
    assert buffer.chars == 0


@pytest.mark.parametrize("bad, error", [(0, ValueError), (-5, ValueError), (True, TypeError), (1.5, TypeError)])
def test_budget_validation(bad, error):
    with pytest.raises(error):
        RingBuffer(3, max_chars=bad)


def test_concurrent_appends_lose_nothing_and_keep_per_thread_order():
    buffer = RingBuffer(1000)
    threads_count, per_thread = 8, 500

    def produce(thread: int) -> None:
        for index in range(per_thread):
            buffer.append(LogEntry(float(index), "info", session=str(thread)))

    threads = [threading.Thread(target=produce, args=(number,)) for number in range(threads_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert buffer.total_appended == threads_count * per_thread
    assert len(buffer) == 1000 and buffer.evicted == threads_count * per_thread - 1000
    for number in range(threads_count):
        stamps = [entry.timestamp for entry in buffer.entries() if entry.session == str(number)]
        assert stamps == sorted(stamps)
