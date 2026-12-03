"""Live progress output for a headless Claude CLI run.

``claude -p`` in plain text mode prints nothing until it has finished, which
can take many minutes on a slow model, so a release cut looks frozen. Running
it with ``--output-format stream-json --verbose --include-partial-messages``
makes it emit one JSON event per line instead. ``ClaudeProgress`` turns those
events into compact output: permanent lines for tool calls, replies and
failures, plus (on a terminal) a ticking status line. Thinking text is hidden
by the CLI, so long thinking produces no events at all - the ticking clock is
what shows the run is still alive.
"""

from __future__ import annotations

import contextlib
import json
import sys
import threading
import time
from collections.abc import Callable
from types import TracebackType
from typing import Any, TextIO

import click

KILO = 1000
CLEAR_LINE = "\r\033[K"
FILE_TOOLS = ("Read", "Write", "Edit", "NotebookEdit")
PATTERN_TOOLS = ("Grep", "Glob")


def _fmt_time(seconds: float) -> str:
    """Format seconds as ``m:ss``, or ``h:mm:ss`` from an hour up."""
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _truncate(text: str, limit: int) -> str:
    """Take the first line of ``text``, cut to ``limit`` characters with ``...``."""
    lines = text.strip().splitlines()
    first = lines[0] if lines else ""
    if len(first) > limit:
        return first[:limit] + "..."
    return first


def _fmt_chars(count: int) -> str:
    if count >= KILO:
        return f"{count / KILO:.1f}k chars"
    return f"{count} chars"


class ClaudeProgress:
    """Render stream-json events from the Claude CLI as progress output."""

    def __init__(
        self,
        stream: TextIO | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        interval: float = 1.0,
        heartbeat: float = 60.0,
    ) -> None:
        self._stream: TextIO = stream if stream is not None else sys.stdout
        self._clock = clock
        self._interval = interval
        self._heartbeat = heartbeat
        self._tty: bool = self._stream.isatty()
        self._lock = threading.Lock()
        self._start: float = clock()
        self._phase: str = "Starting"
        self._phase_start: float = self._start
        self._phase_chars: int = 0
        self._cwd: str = ""
        self._last_line: float = self._start
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run_ticker, daemon=True)

    def __enter__(self) -> ClaudeProgress:
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._stop.set()
        self._thread.join()
        if self._tty:
            with self._lock:
                self._stream.write(CLEAR_LINE)
                self._stream.flush()

    def _run_ticker(self) -> None:
        while not self._stop.wait(self._interval):
            self._tick()

    def _tick(self) -> None:
        with self._lock:
            if self._tty:
                self._draw_status()
            elif self._clock() - self._last_line >= self._heartbeat:
                phase = self._phase[0].lower() + self._phase[1:]
                self._emit(f"  [{self._stamp()}] Still {phase}...")

    def feed(self, line: str) -> None:
        """Handle one output line of the CLI."""
        text = line.strip()
        if not text:
            return
        with self._lock:
            try:
                event = json.loads(text)
            except ValueError:
                event = None
            if isinstance(event, dict):
                # Progress is best effort: an event shaped differently than
                # expected (a newer CLI, say) must not abort the cut. Skip it.
                with contextlib.suppress(AttributeError, KeyError, TypeError, ValueError):
                    self._handle(event)
            else:
                self._emit(text)

    def _stamp(self) -> str:
        return _fmt_time(self._clock() - self._start)

    def _set_phase(self, phase: str) -> None:
        self._phase = phase
        self._phase_start = self._clock()
        self._phase_chars = 0
        self._draw_status()

    def _draw_status(self) -> None:
        if not self._tty:
            return
        detail = _fmt_time(self._clock() - self._phase_start)
        if self._phase_chars > 0:
            detail += f", {_fmt_chars(self._phase_chars)}"
        self._stream.write(f"{CLEAR_LINE}  [{self._stamp()}] {self._phase} ({detail})")
        self._stream.flush()

    def _emit(self, text: str, fg: str | None = None) -> None:
        """Print a permanent line, keeping the status line below it."""
        if self._tty:
            self._stream.write(CLEAR_LINE)
        click.secho(text, fg=fg, file=self._stream)
        self._last_line = self._clock()
        self._draw_status()

    def _handle(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self._cwd = event.get("cwd") or ""
            if event.get("model"):
                self._emit(f"  Model: {event['model']}")
            self._set_phase("Waiting for Claude")
        elif kind == "stream_event":
            self._handle_stream(event.get("event") or {})
        elif kind == "assistant":
            self._handle_assistant(event.get("message", {}).get("content") or [])
        elif kind == "user":
            self._handle_user(event.get("message", {}).get("content") or [])
            self._set_phase("Waiting for Claude")
        elif kind == "result":
            self._handle_result(event)

    def _handle_stream(self, inner: dict[str, Any]) -> None:
        if inner.get("type") == "content_block_start":
            block = inner.get("content_block") or {}
            block_type = block.get("type")
            if block_type == "thinking":
                self._set_phase("Thinking")
            elif block_type == "text":
                self._set_phase("Writing the reply")
            elif block_type == "tool_use":
                self._set_phase(f"Preparing {block.get('name')}")
        elif inner.get("type") == "content_block_delta":
            delta = inner.get("delta") or {}
            piece = delta.get("partial_json") or delta.get("text") or delta.get("thinking") or ""
            self._phase_chars += len(piece)
            self._draw_status()

    def _tool_summary(self, block: dict[str, Any]) -> str:
        name = block.get("name") or "tool"
        tool_input = block.get("input") or {}
        if name in FILE_TOOLS and tool_input.get("file_path"):
            path = str(tool_input["file_path"])
            prefix = self._cwd + "/" if self._cwd else ""
            if prefix and path.startswith(prefix):
                path = path[len(prefix) :]
            return f"{name} {path}"
        if name == "Bash" and tool_input.get("command"):
            return f"Bash: {_truncate(str(tool_input['command']), 100)}"
        if name in PATTERN_TOOLS and tool_input.get("pattern"):
            return f"{name} {tool_input['pattern']}"
        return name

    def _handle_assistant(self, content: list[dict[str, Any]]) -> None:
        last_tool: str | None = None
        for block in content:
            if block.get("type") == "tool_use":
                self._emit(f"  [{self._stamp()}] {self._tool_summary(block)}")
                last_tool = block.get("name") or "tool"
            elif block.get("type") == "text" and (block.get("text") or "").strip():
                self._emit(f"  [{self._stamp()}] Claude: {_truncate(block['text'], 200)}")
        if last_tool is not None:
            self._set_phase(f"Running {last_tool}")

    def _handle_user(self, content: list[dict[str, Any]]) -> None:
        for block in content:
            if block.get("type") != "tool_result" or not block.get("is_error"):
                continue
            body = block.get("content")
            if isinstance(body, list):
                body = "\n".join(str(part.get("text", "")) for part in body)
            self._emit(f"  [{self._stamp()}] Tool failed: {_truncate(str(body or ''), 160)}", fg="yellow")

    def _handle_result(self, event: dict[str, Any]) -> None:
        if event.get("is_error"):
            reason = _truncate(str(event.get("result") or ""), 200)
            self._emit(f"  Claude failed: {event.get('subtype')}: {reason}", fg="red")
        else:
            parts = [f"Done in {_fmt_time(event.get('duration_ms', 0) / 1000)}"]
            if event.get("num_turns") is not None:
                parts.append(f"{event['num_turns']} turns")
            self._emit("  " + ", ".join(parts), fg="green")
        denials = event.get("permission_denials")
        if denials:
            self._emit(f"  {len(denials)} tool call(s) were refused", fg="yellow")
