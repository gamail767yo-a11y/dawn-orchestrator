"""Conservative streaming-output watchdog. No process control, network or model.

Use on ONE provider turn's authenticated, ordered transport events; the
adapter binds turn identity and labels assistant text vs terminal/tool output.
Untrusted text cannot label itself or authorize cancellation. A finding
requests supervisor attention only, never cancels/stops a worker.

By default generic consecutive repeated lines produce a single soft notify.
An adapter that independently knows an exact silent-turn protocol may opt into
a stronger hold: a leading silent marker followed immediately by repeated
known closing markers. Do not enable that rule for ordinary user content,
generated structured-data exercises, or unknown adapters. Exact same output
can be legitimate; never use this module as a universal semantic loop detector.

Only complete logical lines are examined, with bounded partial buffer and
bounded replay digests. A per-chunk line inspection budget bounds CPU for
pathological blank/short-line streams; exceeding it announces incomplete
coverage, breaks continuity, and discards any trailing partial line until the
next known line boundary. No raw completed lines are retained or returned.
Assistant bytes are measured; token counts are only the last trusted
provider-reported cumulative count, if any. Bytes are NOT converted to tokens
or billed money. Already-delivered chunks cannot be recalled or un-generated.

Motivation: Orca issue #76063 (21–22 Dec 2026), 
https://github.com/stablyai/orca/issues/76063 . The reporter described a
single 63,534-output-token repeated-wrapper turn. Orca explicitly declined a
general cutoff because legitimate repeated output is possible. This candidate
uses independently configured protocol metadata and avoids auto-cancellation.
Its tests are synthetic, not a measured replay of real provider output.

The detector is in-memory for a single active transport. An unconfirmed
reconnect/restart must hold that turn, reconcile it using the supervisor, then
use trusted replay or a newly bound turn; don't assume a fresh detector can
authorize redispatch. Non-contiguous sequences raise without advancing state.
"""

from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256


def _int(n, low, high):
    return type(n) is int and low <= n <= high


def _marker(line):
    return (type(line) is bytes and 1 <= len(line) <= 128 and
            all(32 <= byte <= 126 for byte in line))


@dataclass(frozen=True)
class StreamLimits:
    repeat_lines: int = 32
    min_line_bytes: int = 4
    min_repeated_bytes: int = 256
    marker_repeats: int = 8
    # Disabled unless a trusted protocol adapter opts in.
    silent_prefix: bytes | None = None
    closing_markers: tuple[bytes, ...] = ()
    max_line_bytes: int = 8192
    max_chunk_bytes: int = 262_144
    replay_window: int = 256
    max_inspected_lines_per_chunk: int = 4096

    def __post_init__(self):
        if not (_int(self.repeat_lines, 2, 4096) and
                _int(self.marker_repeats, 3, 4096) and
                _int(self.min_line_bytes, 1, 65536) and
                _int(self.min_repeated_bytes, 2, 16 * 1024 * 1024) and
                _int(self.max_line_bytes, 128, 65536) and
                _int(self.max_chunk_bytes, 1, 4 * 1024 * 1024) and
                _int(self.replay_window, 1, 4096) and
                _int(self.max_inspected_lines_per_chunk, 1, 16384)):
            raise ValueError("invalid bounded stream limits")
        if self.min_line_bytes > self.max_line_bytes:
            raise ValueError("minimum line size exceeds maximum inspected size")
        markers = self.closing_markers
        if type(markers) is not tuple or len(markers) > 8 or not all(_marker(x) for x in markers):
            raise ValueError("closing markers must be short single ASCII lines")
        if len(set(markers)) != len(markers):
            raise ValueError("duplicate markers")
        if bool(markers) != (self.silent_prefix is not None):
            raise ValueError("silent prefix and closing markers require explicit paired configuration")
        if self.silent_prefix is not None:
            if not _marker(self.silent_prefix) or self.silent_prefix in markers:
                raise ValueError("invalid silent prefix")
            if any(not (x.startswith(b"</") and x.endswith(b">")) for x in markers):
                raise ValueError("special markers must be closing delimiters")


@dataclass(frozen=True)
class StreamDecision:
    action: str              # continue / notify / hold_for_review
    reason: str
    repeated_lines: int
    assistant_bytes_received: int
    last_reported_output_tokens: int | None
    new_signal: bool = False
    replayed: bool = False
    replay_digest_verified: bool | None = None


class StreamGap(ValueError):
    """Transport sequence is missing; reconcile before using later chunks."""


class StreamGuard:
    def __init__(self, limits=None, *, expected_repetition=False):
        self.limits = limits if limits is not None else StreamLimits()
        if type(expected_repetition) is not bool:
            raise ValueError("expected_repetition must be a trusted boolean setting")
        if expected_repetition and self.limits.silent_prefix is not None:
            raise ValueError("expected repetition conflicts with silent protocol hold")
        self._expected_repetition = expected_repetition
        self._seq = 0
        self._replay = OrderedDict()
        self._bytes = 0
        self._tokens = None
        self._partial = bytearray()
        self._overflow = False
        self._discard_to_newline = False
        self._inspection_budget_notified = False
        self._lines_seen = 0
        self._quiet_candidate = False
        self._marker = None
        self._marker_count = 0
        self._last_line_hash = None
        self._repeat = 0
        self._generic_notified = False
        self._hold = False
        self._last_signal = ("continue", "no_repetition", 0)

    def _decision(self, signal, *, new=False, replay=False, replay_verified=None):
        action, reason, count = signal
        return StreamDecision(action, reason, count, self._bytes, self._tokens, new, replay,
                              replay_verified)

    def _break_sequence(self):
        self._partial.clear()
        self._overflow = False
        self._discard_to_newline = False
        self._lines_seen = max(1, self._lines_seen)
        self._quiet_candidate = False
        self._marker = None
        self._marker_count = 0
        self._last_line_hash = None
        self._repeat = 0
        self._generic_notified = False

    def _append(self, piece):
        if self._overflow:
            return
        size = len(self._partial) + len(piece)
        # Permit one pending CR beyond the line payload cap. It may turn out
        # to be the CR of a CRLF, including when the LF is in the next event.
        trailing_cr = (size == self.limits.max_line_bytes + 1 and
                       (piece[-1] if len(piece) else self._partial[-1]) == 13)
        if size > self.limits.max_line_bytes and not trailing_cr:
            # Don't hash or retain a truncated prefix as though it were the
            # entire line. Conservatively break repeat continuity instead.
            self._partial.clear()
            self._overflow = True
            return
        self._partial.extend(piece)

    def _line(self):
        if self._overflow:
            self._break_sequence()
            return None
        line = bytes(self._partial)
        self._partial.clear()
        if line.endswith(b"\r"):
            line = line[:-1]       # consistent treatment of LF and CRLF
        is_first = self._lines_seen == 0
        self._lines_seen += 1
        if is_first:
            self._quiet_candidate = (self.limits.silent_prefix is not None and
                                     line == self.limits.silent_prefix)
        elif self._quiet_candidate:
            if line not in self.limits.closing_markers or (self._marker is not None and
                                                            line != self._marker):
                self._quiet_candidate = False
            else:
                self._marker = line  # fixed configured marker, no arbitrary content
                self._marker_count += 1
                if self._marker_count >= self.limits.marker_repeats:
                    self._hold = True
                    return ("hold_for_review", "configured_silent_delimiter_loop", self._marker_count)
        hashed = sha256(line).digest()
        if hashed == self._last_line_hash:
            self._repeat += 1
        else:
            self._last_line_hash = hashed
            self._repeat = 1
            self._generic_notified = False
        if (not self._expected_repetition and not self._generic_notified and
                len(line) >= self.limits.min_line_bytes and
                self._repeat >= self.limits.repeat_lines and
                (len(line) + 1) * self._repeat >= self.limits.min_repeated_bytes):
            self._generic_notified = True
            return ("notify", "consecutive_identical_assistant_lines", self._repeat)
        return None

    def feed(self, sequence, chunk, *, source, output_tokens_total=None):
        """Observe a contiguous chunk; duplicate/truncated replay is never new work.

        sequence starts at 1 and increases by one per normalized transport
        event. source is trusted metadata, one of assistant_text, tool_output,
        other, metadata. Tool/other events break continuity; metadata is a
        passive usage-only observation and requires an empty chunk. Callers
        may emit an empty chunk for a real verified non-text event. Never pass text-based
        claims about source or usage as trusted metadata.
        """
        if not _int(sequence, 1, 2**63 - 1):
            raise ValueError("invalid transport sequence")
        if type(chunk) is not bytes or len(chunk) > self.limits.max_chunk_bytes:
            raise ValueError("bounded bytes chunk required")
        if source not in ("assistant_text", "tool_output", "other", "metadata"):
            raise ValueError("unknown transport source")
        if source == "metadata" and chunk:
            raise ValueError("passive usage metadata must not contain text")
        if output_tokens_total is not None and not _int(output_tokens_total, 0, 2**63-1):
            raise ValueError("invalid cumulative output usage")
        digest = sha256(source.encode("ascii") + b"\0" +
                        str(output_tokens_total).encode("ascii") + b"\0" + chunk).digest()
        if sequence <= self._seq:
            prior = self._replay.get(sequence)
            if prior is not None and prior != digest:
                raise ValueError("sequence replayed with conflicting payload")
            # A replay older than the digest window is ignored, never treated
            # as a fresh event; conflicting old content cannot inflate counts.
            reason = "replay_ignored" if prior is not None else "stale_sequence_unverifiable"
            signal = self._last_signal if self._hold else ("continue", reason, 0)
            return self._decision(signal, replay=True, replay_verified=prior is not None)
        if sequence != self._seq + 1:
            raise StreamGap("transport event gap; reconcile missing events")
        if (output_tokens_total is not None and self._tokens is not None and
                output_tokens_total < self._tokens):
            raise ValueError("cumulative output usage regressed")
        self._seq = sequence
        self._replay[sequence] = digest
        if len(self._replay) > self.limits.replay_window:
            self._replay.popitem(last=False)
        if output_tokens_total is not None:
            self._tokens = output_tokens_total
        if source == "assistant_text":
            self._bytes += len(chunk)
        if self._hold:
            # A hold is not a stop acknowledgement. Bytes already received and
            # usage reports still count until the trusted runtime confirms end.
            return self._decision(self._last_signal)
        if source == "metadata":
            # Pure meter event keeps the current partial line and repeat state.
            return self._decision(("continue", "passive_usage_metadata", self._repeat))
        if source != "assistant_text":
            self._break_sequence()
            self._last_signal = ("continue", "non_assistant_event", 0)
            return self._decision(self._last_signal)
        signal = None
        # Scan one line at a time without allocating a list of every line
        # in the chunk. A strong hold requires no further text processing.
        cursor = 0
        if self._discard_to_newline:
            end = chunk.find(b"\n")
            if end < 0:
                self._last_signal = ("continue", "awaiting_complete_line_boundary", 0)
                return self._decision(self._last_signal)
            self._discard_to_newline = False
            cursor = end + 1
        inspected = 0
        coverage_lost = False
        while not self._hold:
            if cursor == len(chunk):
                break
            if inspected >= self.limits.max_inspected_lines_per_chunk:
                # Do not mistake the skipped tail or the next chunk's suffix
                # for a known complete line; announce that coverage is partial.
                self._break_sequence()
                self._discard_to_newline = chunk[-1] != 10
                coverage_lost = True
                break
            end = chunk.find(b"\n", cursor)
            if end < 0:
                self._append(memoryview(chunk)[cursor:])
                break
            self._append(memoryview(chunk)[cursor:end])
            found = self._line()
            inspected += 1
            if found is not None:
                signal = found
            cursor = end + 1
        if coverage_lost:
            self._last_signal = ("notify", "inspection_budget_exceeded", 0)
            new = not self._inspection_budget_notified
            self._inspection_budget_notified = True
            return self._decision(self._last_signal, new=new)
        self._last_signal = signal or ("continue", "no_new_signal", self._repeat)
        return self._decision(self._last_signal, new=signal is not None)
