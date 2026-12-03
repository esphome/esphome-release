"""Tests for the live progress renderer of the Claude CLI's stream-json output."""

import io
import json
import sys
import time
from typing import Any

import pytest

from esphomerelease.claude_progress import ClaudeProgress, _fmt_time

CLEAR = "\r\033[K"


class FakeStream(io.StringIO):
    """A text stream whose ``isatty`` answer is configurable."""

    def __init__(self, tty: bool) -> None:
        super().__init__()
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


class FakeClock:
    """A clock advanced by hand."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def make(tty: bool = False, **kwargs: Any) -> tuple[ClaudeProgress, FakeStream, FakeClock]:
    stream = FakeStream(tty)
    clock = FakeClock()
    return ClaudeProgress(stream, clock=clock, **kwargs), stream, clock


def feed(progress: ClaudeProgress, event: dict[str, Any]) -> None:
    progress.feed(json.dumps(event) + "\n")


def stream_event(inner: dict[str, Any]) -> dict[str, Any]:
    return {"type": "stream_event", "event": inner}


def assistant(*blocks: dict[str, Any]) -> dict[str, Any]:
    return {"type": "assistant", "message": {"content": list(blocks)}}


def tool_use(name: str, **tool_input: Any) -> dict[str, Any]:
    return {"type": "tool_use", "name": name, "input": tool_input}


def tool_result(content: Any, is_error: Any) -> dict[str, Any]:
    return {"type": "user", "message": {"content": [{"type": "tool_result", "is_error": is_error, "content": content}]}}


def lines(stream: FakeStream) -> list[str]:
    return stream.getvalue().splitlines()


def test_fmt_time() -> None:
    assert _fmt_time(0) == "0:00"
    assert _fmt_time(65.9) == "1:05"
    assert _fmt_time(3600) == "1:00:00"
    assert _fmt_time(3600 * 2 + 62) == "2:01:02"


def test_default_stream_is_stdout_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeStream(False)
    monkeypatch.setattr(sys, "stdout", fake)
    progress = ClaudeProgress()
    progress.feed("plain text")
    assert lines(fake) == ["plain text"]


def test_init_event_prints_model_and_sets_phase() -> None:
    progress, stream, _ = make()
    feed(progress, {"type": "system", "subtype": "init", "model": "claude-x", "cwd": "/docs"})
    assert lines(stream) == ["  Model: claude-x"]
    assert progress._phase == "Waiting for Claude"


def test_init_event_without_model_or_cwd_is_silent() -> None:
    progress, stream, _ = make()
    feed(progress, {"type": "system", "subtype": "init", "cwd": None})
    assert stream.getvalue() == ""
    assert progress._cwd == ""


def test_other_system_events_and_unknown_types_are_ignored() -> None:
    progress, stream, _ = make()
    feed(progress, {"type": "system", "subtype": "status"})
    feed(progress, {"type": "rate_limit_event"})
    feed(progress, {"type": "result_not_a_thing"})
    assert stream.getvalue() == ""
    assert progress._phase == "Starting"


def test_blank_non_json_and_non_object_lines() -> None:
    progress, stream, _ = make()
    progress.feed("   \n")
    progress.feed("")
    progress.feed("Error: not logged in\n")
    progress.feed("[1, 2]\n")
    progress.feed("42")
    assert lines(stream) == ["Error: not logged in", "[1, 2]", "42"]


def test_stream_phases_and_char_counts() -> None:
    progress, _, clock = make()
    feed(progress, stream_event({"type": "content_block_start", "content_block": {"type": "thinking"}}))
    assert progress._phase == "Thinking"
    clock.now += 5
    feed(
        progress,
        stream_event({"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "abc"}}),
    )
    assert progress._phase_chars == 3
    feed(progress, stream_event({"type": "content_block_start", "content_block": {"type": "text"}}))
    assert progress._phase == "Writing the reply"
    assert progress._phase_chars == 0
    assert progress._phase_start == clock.now
    feed(progress, stream_event({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hello"}}))
    assert progress._phase_chars == 5
    feed(progress, stream_event({"type": "content_block_start", "content_block": {"type": "tool_use", "name": "Read"}}))
    assert progress._phase == "Preparing Read"
    feed(
        progress,
        stream_event({"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": "{}"}}),
    )
    assert progress._phase_chars == 2
    feed(
        progress,
        stream_event({"type": "content_block_delta", "delta": {"type": "signature_delta", "signature": "sig"}}),
    )
    assert progress._phase_chars == 2
    # Unknown block types and other stream events change nothing.
    feed(progress, stream_event({"type": "content_block_start", "content_block": {"type": "other"}}))
    feed(progress, stream_event({"type": "message_stop"}))
    feed(progress, {"type": "stream_event"})
    assert progress._phase == "Preparing Read"
    assert progress._phase_chars == 2


def test_tool_summaries() -> None:
    progress, stream, clock = make()
    feed(progress, {"type": "system", "subtype": "init", "cwd": "/docs"})
    clock.now += 65
    feed(
        progress,
        assistant(
            {"type": "thinking", "thinking": ""},
            tool_use("Read", file_path="/docs/script/cache/prs/1.json"),
            tool_use("Write", file_path="/elsewhere/out.txt"),
            tool_use("Edit", file_path="/docs/a.md"),
            tool_use("NotebookEdit", file_path="/docs/n.ipynb"),
            tool_use("Bash", command="jq .a 2.json\nsecond line"),
            tool_use("Bash", command="x" * 120),
            tool_use("Bash", command="y" * 100),
            tool_use("Grep", pattern="foo"),
            tool_use("Glob", pattern="*.md"),
            tool_use("Read"),
            tool_use("Bash"),
            tool_use("Grep"),
            tool_use("WebFetch", url="https://example.com"),
            {"type": "tool_use"},
        ),
    )
    assert lines(stream) == [
        "  [1:05] Read script/cache/prs/1.json",
        "  [1:05] Write /elsewhere/out.txt",
        "  [1:05] Edit a.md",
        "  [1:05] NotebookEdit n.ipynb",
        "  [1:05] Bash: jq .a 2.json",
        "  [1:05] Bash: " + "x" * 100 + "...",
        "  [1:05] Bash: " + "y" * 100,
        "  [1:05] Grep foo",
        "  [1:05] Glob *.md",
        "  [1:05] Read",
        "  [1:05] Bash",
        "  [1:05] Grep",
        "  [1:05] WebFetch",
        "  [1:05] tool",
    ]
    assert progress._phase == "Running tool"


def test_file_path_without_cwd_is_kept_whole() -> None:
    progress, stream, _ = make()
    feed(progress, assistant(tool_use("Read", file_path="/docs/a.json")))
    assert lines(stream) == ["  [0:00] Read /docs/a.json"]
    assert progress._phase == "Running Read"


def test_assistant_text_blocks_and_hour_stamp() -> None:
    progress, stream, clock = make()
    clock.now += 3600 + 61
    feed(
        progress,
        assistant(
            {"type": "text", "text": "  "},
            {"type": "text"},
            {"type": "text", "text": "done\nmore"},
            {"type": "text", "text": "z" * 250},
        ),
    )
    assert lines(stream) == ["  [1:01:01] Claude: done", "  [1:01:01] Claude: " + "z" * 200 + "..."]
    # No tool_use in the message, so the phase is untouched.
    assert progress._phase == "Starting"


def test_assistant_without_content() -> None:
    progress, stream, _ = make()
    feed(progress, {"type": "assistant"})
    assert stream.getvalue() == ""


def test_tool_failures() -> None:
    progress, stream, _ = make()
    progress._phase = "Running Read"
    feed(progress, tool_result("File not found\nstack", True))
    feed(
        progress,
        tool_result([{"type": "text", "text": "bad"}, {"type": "text"}, {"type": "text", "text": "worse"}], True),
    )
    feed(progress, tool_result("e" * 200, True))
    feed(progress, tool_result("", True))
    feed(progress, tool_result(None, True))
    feed(progress, tool_result("fine", False))
    feed(progress, tool_result("fine", None))
    feed(progress, {"type": "user", "message": {"content": [{"type": "text", "text": "hi"}]}})
    feed(progress, {"type": "user"})
    assert lines(stream) == [
        "  [0:00] Tool failed: File not found",
        "  [0:00] Tool failed: bad",
        "  [0:00] Tool failed: " + "e" * 160 + "...",
        "  [0:00] Tool failed: ",
        "  [0:00] Tool failed: ",
    ]
    assert progress._phase == "Waiting for Claude"


def test_result_success_and_denials() -> None:
    progress, stream, _ = make()
    feed(
        progress,
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "duration_ms": 125000,
            "num_turns": 4,
            "total_cost_usd": 0.4655,
            "permission_denials": [{}, {}],
        },
    )
    assert lines(stream) == ["  Done in 2:05, 4 turns", "  2 tool call(s) were refused"]
    assert "$" not in stream.getvalue()


def test_result_success_with_missing_fields() -> None:
    progress, stream, _ = make()
    feed(progress, {"type": "result", "subtype": "success", "permission_denials": []})
    assert lines(stream) == ["  Done in 0:00"]


def test_result_failure() -> None:
    progress, stream, _ = make()
    feed(progress, {"type": "result", "subtype": "error_max_turns", "is_error": True, "result": "Too many\nturns"})
    feed(progress, {"type": "result", "subtype": "error_during_execution", "is_error": True})
    assert lines(stream) == [
        "  Claude failed: error_max_turns: Too many",
        "  Claude failed: error_during_execution: ",
    ]


def test_non_tty_never_draws_status() -> None:
    progress, stream, _ = make(tty=False)
    feed(progress, stream_event({"type": "content_block_start", "content_block": {"type": "thinking"}}))
    feed(progress, stream_event({"type": "content_block_delta", "delta": {"thinking": "x"}}))
    assert stream.getvalue() == ""
    assert "\r" not in stream.getvalue()


def test_tty_status_line_and_clearing() -> None:
    progress, stream, clock = make(tty=True)
    feed(progress, stream_event({"type": "content_block_start", "content_block": {"type": "thinking"}}))
    assert stream.getvalue() == f"{CLEAR}  [0:00] Thinking (0:00)"
    stream.truncate(0)
    stream.seek(0)
    clock.now += 75
    feed(progress, stream_event({"type": "content_block_delta", "delta": {"thinking": "a" * 12}}))
    assert stream.getvalue() == f"{CLEAR}  [1:15] Thinking (1:15, 12 chars)"
    stream.truncate(0)
    stream.seek(0)
    feed(progress, stream_event({"type": "content_block_delta", "delta": {"thinking": "a" * 12300}}))
    assert stream.getvalue().endswith("Thinking (1:15, 12.3k chars)")
    stream.truncate(0)
    stream.seek(0)
    feed(progress, assistant({"type": "text", "text": "hi"}))
    # Cleared, line printed, status redrawn.
    # (click adds a style reset after the text on a terminal.)
    assert stream.getvalue() == f"{CLEAR}  [1:15] Claude: hi\x1b[0m\n{CLEAR}  [1:15] Thinking (1:15, 12.3k chars)"


def test_tty_result_keeps_colour() -> None:
    progress, stream, _ = make(tty=True)
    feed(progress, {"type": "result", "is_error": False})
    assert "\x1b[32m" in stream.getvalue()


def test_tick_redraws_on_tty() -> None:
    progress, stream, clock = make(tty=True)
    clock.now += 10
    progress._tick()
    assert stream.getvalue() == f"{CLEAR}  [0:10] Starting (0:10)"


def test_tick_heartbeat_on_non_tty() -> None:
    progress, stream, clock = make(tty=False, heartbeat=60.0)
    clock.now += 59
    progress._tick()
    assert stream.getvalue() == ""
    clock.now += 1
    progress._tick()
    assert lines(stream) == ["  [1:00] Still starting..."]
    # The heartbeat timer was reset by that line.
    clock.now += 30
    progress._tick()
    assert len(lines(stream)) == 1
    # A permanent line also resets it.
    feed(progress, assistant({"type": "text", "text": "hi"}))
    clock.now += 59
    progress._tick()
    assert len(lines(stream)) == 2
    clock.now += 1
    progress._tick()
    assert lines(stream)[-1] == "  [2:30] Still starting..."


def test_context_manager_ticks_and_stops_on_tty() -> None:
    stream = FakeStream(True)
    with ClaudeProgress(stream, interval=0.01) as progress:
        deadline = time.monotonic() + 5
        while stream.getvalue().count("Starting") < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert stream.getvalue().count("Starting") >= 2
    assert not progress._thread.is_alive()
    assert stream.getvalue().endswith(CLEAR)


def test_context_manager_exit_on_non_tty_writes_nothing() -> None:
    stream = FakeStream(False)
    with ClaudeProgress(stream, interval=0.01, heartbeat=3600) as progress:
        assert progress._thread.is_alive()
    assert not progress._thread.is_alive()
    assert stream.getvalue() == ""


@pytest.mark.parametrize(
    "line",
    [
        '{"type":"assistant","message":null}',
        '{"type":"assistant","message":{"content":["oops"]}}',
        '{"type":"user","message":{"content":[{"type":"tool_result","is_error":true,"content":[5]}]}}',
        '{"type":"result","is_error":false,"duration_ms":null}',
    ],
)
def test_malformed_events_are_skipped(line: str) -> None:
    """Progress is best effort: a oddly shaped event never raises or breaks later output."""
    progress, stream, _ = make()
    progress.feed(line)
    feed(progress, assistant({"type": "text", "text": "still fine"}))
    assert lines(stream)[-1] == "  [0:00] Claude: still fine"
