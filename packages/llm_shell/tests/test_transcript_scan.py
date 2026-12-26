"""claude_transcript_tokens reads each transcript once and then only what was appended (2026-12-24: full rereads cost ~0.6 of a core)."""
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from aorus_llm import collectors

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
DAY = NOW - timedelta(days=1)


def line(tokens, at=NOW - timedelta(hours=1), **usage):
    return json.dumps({"type": "assistant", "timestamp": at.isoformat().replace("+00:00", "Z"),
                       "message": {"usage": {"input_tokens": tokens, **usage}}}) + "\n"


@pytest.fixture
def log(tmp_path, monkeypatch):
    monkeypatch.setattr(collectors, "CLAUDE_PROJECTS", tmp_path)
    monkeypatch.setattr(collectors, "_transcripts", {})
    (tmp_path / "proj").mkdir()
    path = tmp_path / "proj" / "s.jsonl"

    def write(text, mode="a"):
        with path.open(mode, encoding="utf-8", newline="") as f:
            f.write(text)
        os.utime(path, (NOW.timestamp(), NOW.timestamp() + write.step))
        write.step += 1
    write.step = 1
    write.path = path
    return write


def parsed(monkeypatch):
    real, seen = collectors._usage_of, []
    monkeypatch.setattr(collectors, "_usage_of", lambda raw: seen.append(raw) or real(raw))
    return seen


def scan(since=DAY):
    return collectors.claude_transcript_tokens(since, NOW)


def test_counts_the_same_fields_and_window_as_before(log):
    log(line(1, cache_creation_input_tokens=10, output_tokens=100, cache_read_input_tokens=5000))
    log(line(7, at=NOW - timedelta(days=3)) + line(9, at=NOW) + '{"type":"user"}\nnot json "usage" "assistant"\n')
    assert scan() == 111
    assert scan(NOW - timedelta(days=7)) == 118


def test_only_appended_lines_are_parsed(log, monkeypatch):
    log(line(1) + line(2))
    assert scan() == 3
    seen = parsed(monkeypatch)
    assert scan() == 3 and scan(NOW - timedelta(days=7)) == 3 and seen == []
    log(line(40))
    assert scan() == 43
    assert len(seen) == 1


def test_half_written_line_is_counted_once_when_complete(log):
    text = line(5)
    log(line(1) + text[:30])
    assert scan() == 1
    log(text[30:-1])                       # complete, newline not written yet
    assert scan() == 6
    log("\n" + line(10))
    assert scan() == 16


def test_rewritten_or_truncated_file_is_read_afresh(log):
    log(line(1) + line(2))
    assert scan() == 3
    log(line(4), "w")                      # shorter
    assert scan() == 4
    log(line(5), "w")                      # same length
    assert scan() == 5
    log(line(600) + line(7000), "w")       # longer, but not an append
    assert scan() == 7600


def test_deleted_file_is_forgotten(log):
    log(line(1))
    assert scan() == 1
    log.path.unlink()
    assert scan() == 0 and collectors._transcripts == {}
