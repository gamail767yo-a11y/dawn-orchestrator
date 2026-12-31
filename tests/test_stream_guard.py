import unittest
from dawn.stream_guard import StreamGap, StreamGuard, StreamLimits


class StreamGuardTests(unittest.TestCase):
    def feed(self, guard, n, data, **kw):
        return guard.feed(n, data, source="assistant_text", **kw)

    def special(self, **kw):
        return StreamGuard(StreamLimits(silent_prefix=b"NO_REPLY",
                                       closing_markers=(b"</USER_REQUEST>",), **kw))

    def test_configured_delimiter_breaker_before_fixture_limit(self):
        work = self.special()
        self.feed(work, 1, b"NO_REPLY\n")
        markers = 0
        for n in range(2, 10586):
            result = self.feed(work, n, b"</USER_REQUEST>\n")
            markers += 1
            if result.action == "hold_for_review":
                break
        self.assertEqual(markers, 8)
        self.assertTrue(result.new_signal)
        self.assertEqual(result.repeated_lines, 8)
        self.assertIsNone(result.last_reported_output_tokens)
        self.assertEqual(result.assistant_bytes_received, len(b"NO_REPLY\n")+8*len(b"</USER_REQUEST>\n"))
        later = self.feed(work, n+1, b"</USER_REQUEST>\n", output_tokens_total=61)
        self.assertFalse(later.new_signal)
        self.assertEqual(later.action, "hold_for_review")
        self.assertEqual(later.last_reported_output_tokens, 61)
        self.assertGreater(later.assistant_bytes_received, result.assistant_bytes_received)

    def test_arbitrary_chunk_boundaries_and_crlf(self):
        g = self.special()
        fixture = b"NO_REPLY\r\n" + b"</USER_REQUEST>\r\n"*8
        for n, byte in enumerate(fixture, 1):
            d = self.feed(g, n, bytes([byte]))
        self.assertEqual(d.action, "hold_for_review")
        self.assertEqual(d.assistant_bytes_received, len(fixture))

    def test_generic_repeat_is_only_notify_once_per_run(self):
        g = StreamGuard(StreamLimits(repeat_lines=3, min_repeated_bytes=12))
        d = self.feed(g, 1, b"same\nsame\nsame\n")
        self.assertEqual(d.action, "notify")
        self.assertTrue(d.new_signal)
        self.assertFalse(self.feed(g, 2, b"same\nsame\n").new_signal)
        self.assertEqual(self.feed(g, 3, b"other\nsame\nsame\nsame\n").action, "notify")

    def test_protocol_not_enabled_by_default_or_after_normal_text(self):
        g = StreamGuard()
        d = self.feed(g, 1, b"NO_REPLY\n" + b"</USER_REQUEST>\n"*32)
        self.assertEqual(d.action, "notify")
        special = self.special()
        d = self.feed(special, 1, b"Example:\nNO_REPLY\n" + b"</USER_REQUEST>\n"*32)
        self.assertEqual(d.action, "notify")

    def test_legitimate_repetition_setting_and_tool_output(self):
        g = StreamGuard(expected_repetition=True)
        self.assertEqual(self.feed(g, 1, b"generated row\n"*1000).action, "continue")
        special = self.special()
        d = special.feed(1, b"NO_REPLY\n"+b"</USER_REQUEST>\n"*1000, source="tool_output")
        self.assertEqual(d.action, "continue")
        self.assertEqual(d.assistant_bytes_received, 0)
        # A real external action interrupts repeated assistant output continuity.
        special = self.special()
        self.feed(special, 1, b"NO_REPLY\n"+b"</USER_REQUEST>\n"*7)
        special.feed(2, b"", source="other")
        d = self.feed(special, 3, b"</USER_REQUEST>\n"*8)
        self.assertNotEqual(d.action, "hold_for_review")

    def test_replay_gap_conflict_and_usage_regression(self):
        g = StreamGuard(StreamLimits(repeat_lines=3, min_repeated_bytes=12, replay_window=2))
        event1 = self.feed(g, 1, b"same\n", output_tokens_total=3)
        d = self.feed(g, 1, b"same\n", output_tokens_total=3)
        self.assertTrue(d.replayed)
        self.assertTrue(d.replay_digest_verified)
        self.assertFalse(d.new_signal)
        self.assertEqual(d.assistant_bytes_received, event1.assistant_bytes_received)
        with self.assertRaises(ValueError):
            self.feed(g, 1, b"different\n")
        with self.assertRaises(StreamGap):
            self.feed(g, 3, b"same\n")
        with self.assertRaises(ValueError):
            self.feed(g, 2, b"same\n", output_tokens_total=2)
        self.feed(g, 2, b"same\n")
        d = self.feed(g, 3, b"same\n", output_tokens_total=5)
        self.assertEqual(d.action, "notify")
        before = d.assistant_bytes_received
        d = self.feed(g, 1, b"unknown-old-payload")
        self.assertTrue(d.replayed)
        self.assertFalse(d.replay_digest_verified)
        self.assertEqual(d.reason, "stale_sequence_unverifiable")
        self.assertEqual(d.assistant_bytes_received, before)
        self.assertEqual(d.last_reported_output_tokens, 5)

    def test_bounded_line_storage_and_no_false_truncated_equality(self):
        g = self.special(max_line_bytes=128, repeat_lines=3, min_repeated_bytes=12)
        huge = b"large-line-secret" * 1000
        d = self.feed(g, 1, huge)
        self.assertLessEqual(len(g._partial), 128)
        self.assertEqual(d.action, "continue")
        d = self.feed(g, 2, b"\n" + huge + b"a\n" + huge + b"b\n" + huge + b"c\n")
        self.assertEqual(d.action, "continue")
        self.assertLessEqual(len(g._partial), 128)
        self.assertNotIn(b"large-line-secret", g._partial)
        self.assertEqual(self.feed(g, 3, b"repeat\n"*3).action, "notify")

    def test_large_received_chunk_does_not_claim_prevention(self):
        g = self.special(max_chunk_bytes=262144)
        chunk = b"NO_REPLY\n"+b"</USER_REQUEST>\n"*10584
        d = self.feed(g, 1, chunk, output_tokens_total=63534)
        self.assertEqual(d.action, "hold_for_review")
        self.assertEqual(d.repeated_lines, 8)
        self.assertEqual(d.assistant_bytes_received, len(chunk))
        self.assertEqual(d.last_reported_output_tokens, 63534)

    def test_blank_line_chunk_cpu_work_is_bounded(self):
        from unittest.mock import patch
        g = StreamGuard(StreamLimits(max_chunk_bytes=4*1024*1024,
                                     max_inspected_lines_per_chunk=16))
        payload = b"\n"*(4*1024*1024)
        with patch.object(g, "_line", wraps=g._line) as inspected:
            d = self.feed(g, 1, payload)
            self.assertEqual(inspected.call_count, 16)
        self.assertEqual(d.assistant_bytes_received,len(payload))
        self.assertEqual((d.action,d.reason,d.new_signal),
                         ("notify","inspection_budget_exceeded",True))
        self.assertFalse(self.feed(g, 2, payload).new_signal)

    def test_skipped_partial_tail_cannot_start_fake_repetition(self):
        g = StreamGuard(StreamLimits(max_inspected_lines_per_chunk=3,
                                     repeat_lines=3,min_repeated_bytes=12))
        d = self.feed(g,1,b"a\nb\nc\nskipped-tail")
        self.assertEqual(d.reason,"inspection_budget_exceeded")
        # "same" is a suffix of the unseen line, not a complete line.
        d=self.feed(g,2,b"same\nsame\nsame\n")
        self.assertEqual(d.action,"continue")
        self.assertEqual(self.feed(g,3,b"same\n").action,"notify")

    def test_crlf_payload_cap_and_utf8_chunk_boundaries(self):
        # A line exactly at the cap behaves the same for LF and CRLF.
        for newline in (b"\n",b"\r\n"):
            with self.subTest(newline=newline):
                g=StreamGuard(StreamLimits(max_line_bytes=128,repeat_lines=3,
                                           min_repeated_bytes=12))
                fixture=(b"x"*128+newline)*3
                for i,byte in enumerate(fixture,1):
                    d=self.feed(g,i,bytes([byte]))
                self.assertEqual(d.action,"notify")
        g=StreamGuard(StreamLimits(repeat_lines=3,min_repeated_bytes=12))
        fixture="снег\nснег\nснег\n".encode()
        for i,byte in enumerate(fixture,1):
            d=self.feed(g,i,bytes([byte]))
        self.assertEqual(d.action,"notify")
        self.assertEqual(d.assistant_bytes_received,len(fixture))

    def test_passive_meter_is_not_a_tool_and_preserves_partial_line(self):
        g=self.special()
        self.feed(g,1,b"NO_")
        d=g.feed(2,b"",source="metadata",output_tokens_total=3)
        self.assertEqual(d.reason,"passive_usage_metadata")
        with self.assertRaises(ValueError):
            g.feed(3,b"untrusted as passive",source="metadata")
        d=self.feed(g,3,b"REPLY\n"+b"</USER_REQUEST>\n"*8)
        self.assertEqual(d.action,"hold_for_review")
        self.assertEqual(d.last_reported_output_tokens,3)

    def test_configuration_validations(self):
        for kw in ({"silent_prefix": b"NO_REPLY"}, {"closing_markers": (b"</foo>",)},
                   {"repeat_lines": True}, {"max_chunk_bytes": 0},
                   {"silent_prefix":b"NO_REPLY","closing_markers":(b"text",)}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                StreamLimits(**kw)
        with self.assertRaises(ValueError):
            StreamGuard(StreamLimits(silent_prefix=b"NO_REPLY",closing_markers=(b"</X>",)),
                        expected_repetition=True)
        g = StreamGuard(StreamLimits(max_chunk_bytes=10))
        with self.assertRaises(ValueError):
            self.feed(g, 1, b"x"*11)
        self.assertEqual(self.feed(g, 1, b"okay").action, "continue")


if __name__ == "__main__":
    unittest.main()
