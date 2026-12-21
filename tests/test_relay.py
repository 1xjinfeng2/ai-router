#!/usr/bin/env python3
"""Tests for the organizer streaming pass in relay.py (offline, no network)."""
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import privacy  # noqa: E402
import relay  # noqa: E402
import usage  # noqa: E402


class RelayTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_privacy_db = privacy.DB_PATH
        self._old_usage_db = usage.DB_PATH
        privacy.DB_PATH = Path(self._tmp.name) / "vault.db"
        usage.DB_PATH = Path(self._tmp.name) / "usage.db"
        self._old_env = {}
        for key, value in {
            "AI_ROUTER_NO_TIPS": "1",
            "AI_ROUTER_USAGE_TTL_DAYS": "0",
        }.items():
            self._old_env[key] = os.environ.get(key)
            os.environ[key] = value
        self._old_pass = os.environ.pop("AI_ROUTER_VAULT_PASSPHRASE", None)

    def tearDown(self):
        privacy.DB_PATH = self._old_privacy_db
        usage.DB_PATH = self._old_usage_db
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if self._old_pass is not None:
            os.environ["AI_ROUTER_VAULT_PASSPHRASE"] = self._old_pass
        self._tmp.cleanup()


class OrganizePromptTests(unittest.TestCase):
    def test_prompt_contains_request_and_both_answers(self):
        results = [
            {"provider": "th-flash", "text": "回答甲",
             "sanitized_prompt": "请求<X>"},
            {"provider": "doubao", "text": None, "error": "402 no balance",
             "sanitized_prompt": "请求<X>"},
        ]
        prompt = relay._organize_prompt(results)
        self.assertIn("请求<X>", prompt)
        self.assertIn("回答甲", prompt)
        self.assertIn("调用失败：402 no balance", prompt)
        self.assertNotIn("权重", prompt)

    def test_prompt_annotates_weights_and_guides_merge(self):
        results = [
            {"provider": "th-flash", "text": "甲", "sanitized_prompt": "请求"},
            {"provider": "doubao", "text": "乙", "sanitized_prompt": "请求"},
        ]
        weighted = relay.vote_weights(results, [
            {"provider": "th-flash", "score": 9},
            {"provider": "doubao", "score": 3},
        ])
        prompt = relay._organize_prompt(results, weighted)
        self.assertIn("评审 9/10 · 权重 75%", prompt)
        self.assertIn("评审 3/10 · 权重 25%", prompt)
        self.assertIn("以高分回复为主体", prompt)


class VoteWeightTests(unittest.TestCase):
    def _results(self):
        return [
            {"provider": "th-flash", "text": "甲", "sanitized_prompt": "p"},
            {"provider": "doubao", "text": "乙", "sanitized_prompt": "p"},
            {"provider": "th-glm", "text": None, "error": "429",
             "sanitized_prompt": "p"},
        ]

    def test_weights_are_normalised_sorted_and_ignore_failed(self):
        weighted = relay.vote_weights(self._results(), [
            {"provider": "doubao", "score": 6},
            {"provider": "th-flash", "score": 9},
        ])
        self.assertEqual([w["provider"] for w in weighted],
                         ["th-flash", "doubao"])
        self.assertAlmostEqual(weighted[0]["weight"], 0.6)
        self.assertAlmostEqual(weighted[1]["weight"], 0.4)
        self.assertEqual(weighted[0]["text"], "甲")

    def test_missing_score_is_floored_and_out_of_range_is_clamped(self):
        weighted = relay.vote_weights(self._results(), [
            {"provider": "th-flash", "score": 8},
        ])
        # doubao was not listed by the judge -> floored to the lowest real
        # score (8), so it keeps a small share rather than disappearing.
        self.assertEqual([w["score"] for w in weighted], [8.0, 8.0])
        self.assertAlmostEqual(sum(w["weight"] for w in weighted), 1.0)
        clamped = relay.vote_weights(self._results(), [
            {"provider": "th-flash", "score": 90},
            {"provider": "doubao", "score": -999},
        ])
        self.assertEqual([w["score"] for w in clamped], [10.0, 0.0])

    def test_unparsable_scores_give_uniform_weights(self):
        weighted = relay.vote_weights(self._results(), [
            {"provider": "th-flash", "score": "n/a"},
        ])
        self.assertEqual([w["score"] for w in weighted], [1.0, 1.0])
        self.assertAlmostEqual(weighted[0]["weight"], 0.5)

    def test_no_successful_results_returns_empty(self):
        results = [{"provider": "th-flash", "text": None, "error": "x"}]
        self.assertEqual(relay.vote_weights(results, []), [])


class WeightedBlendTests(unittest.TestCase):
    def test_blend_orders_labels_and_drops_zero_weight(self):
        blended = relay.weighted_blend([
            {"provider": "a", "text": "AAA", "score": 9, "weight": 0.75},
            {"provider": "b", "text": "BBB", "score": 3, "weight": 0.25},
            {"provider": "c", "text": "CCC", "score": 0, "weight": 0.0},
        ])
        self.assertIn("[a · 9/10 · 75%]", blended)
        self.assertIn("[b · 3/10 · 25%]", blended)
        self.assertLess(blended.index("[a ·"), blended.index("[b ·"))
        self.assertNotIn("CCC", blended)

    def test_all_zero_weights_still_render_answers(self):
        blended = relay.weighted_blend([
            {"provider": "a", "text": "AAA", "score": 0, "weight": 0.0},
        ])
        self.assertIn("AAA", blended)

    def test_empty_blend_is_empty_string(self):
        self.assertEqual(relay.weighted_blend([]), "")


class StreamOrganizeTests(RelayTestBase):
    def _redacted_results(self):
        red = privacy.redact("客户电话13800138000，请写跟进邮件")
        session = red["session_id"]
        results = [
            {"provider": "th-flash", "text": "已收到回执<PII_PHONE_1>",
             "sanitized_prompt": red["text"]},
            {"provider": "doubao", "text": "邮件草稿", "error": None,
             "sanitized_prompt": red["text"]},
        ]
        return session, results

    def test_streams_and_restores_placeholder_split_across_chunks(self):
        session, results = self._redacted_results()
        out, err = io.StringIO(), io.StringIO()
        calls = []

        def fake_stream(provider, prompt, system, temperature, max_tokens,
                        top_p, timeout):
            calls.append((provider, prompt, system, max_tokens))
            yield "整理：联系 "
            yield "<PII_PHO"
            yield "NE_1>"
            yield " 确认"

        with mock.patch.object(relay, "stream_text", fake_stream):
            text, meta = relay.stream_organize(
                results, "th-deepseek", session, 2048, 30,
                out=out, err=err)

        self.assertEqual(text, "整理：联系 13800138000 确认")
        self.assertEqual(out.getvalue(), text)
        self.assertNotIn("PII_", out.getvalue())
        self.assertIsNone(meta["error"])
        self.assertEqual(meta["provider"], "th-deepseek")
        self.assertEqual(calls[0][0], "th-deepseek")
        self.assertEqual(calls[0][2], relay.ORGANIZE_SYSTEM)
        self.assertIn("邮件草稿", calls[0][1])

    def test_no_restore_keeps_placeholders(self):
        session, results = self._redacted_results()
        out, err = io.StringIO(), io.StringIO()

        def fake_stream(*args, **kwargs):
            yield "保留占位符 <PII_PHONE_1>"

        with mock.patch.object(relay, "stream_text", fake_stream):
            text, meta = relay.stream_organize(
                results, "th-deepseek", session, 2048, 30,
                no_restore=True, out=out, err=err)

        self.assertEqual(text, "保留占位符 <PII_PHONE_1>")
        self.assertEqual(out.getvalue(), text)
        self.assertIsNone(meta["error"])

    def test_failure_before_output_returns_none_for_buffered_fallback(self):
        session, results = self._redacted_results()
        out, err = io.StringIO(), io.StringIO()

        def boom(*args, **kwargs):
            raise RuntimeError("missing key")
            yield ""  # pragma: no cover - makes this a generator

        with mock.patch.object(relay, "stream_text", boom):
            text, meta = relay.stream_organize(
                results, "th-deepseek", session, 2048, 30,
                out=out, err=err)

        self.assertIsNone(text)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("missing key", meta["error"])
        self.assertIn("falling back", err.getvalue())

    def test_failure_after_output_returns_partial_text(self):
        session, results = self._redacted_results()
        out, err = io.StringIO(), io.StringIO()

        def partial(*args, **kwargs):
            yield "已输出<PII_PHONE_1>"
            raise ConnectionResetError("peer reset")

        with mock.patch.object(relay, "stream_text", partial):
            text, meta = relay.stream_organize(
                results, "th-deepseek", session, 2048, 30,
                out=out, err=err)

        self.assertEqual(text, "已输出13800138000")
        self.assertEqual(out.getvalue(), text)
        self.assertIn("peer reset", meta["error"])
        self.assertIn("interrupted", err.getvalue())

    def test_empty_stream_returns_none_for_buffered_fallback(self):
        session, results = self._redacted_results()
        out, err = io.StringIO(), io.StringIO()

        def empty(*args, **kwargs):
            if False:
                yield ""

        with mock.patch.object(relay, "stream_text", empty):
            text, meta = relay.stream_organize(
                results, "th-deepseek", session, 2048, 30,
                out=out, err=err)

        self.assertIsNone(text)
        self.assertEqual(meta["error"], "empty body")
        self.assertIn("falling back", err.getvalue())


class VoteBlendCliTests(RelayTestBase):
    JUDGE_JSON = (
        '{"scores":[{"provider":"th-flash","score":9,"reason":"完整"},'
        '{"provider":"doubao","score":3,"reason":"简略"}],"best":"th-flash"}'
    )

    def _run_main(self, argv, organizer_text="融合稿：请拨<PII_PHONE_1>",
                  organizer_fail=False):
        calls = []

        def fake_call(provider, prompt, system, max_tokens, timeout=60, **kw):
            calls.append({"provider": provider, "prompt": prompt,
                          "system": system})
            reply = {
                "error": None,
                "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                          "total_tokens": 15},
                "provider": provider, "model": "test-model",
                "fallback_from": None, "retried": False, "cache_hit": False,
                "latency_ms": 7,
            }
            if system == relay.VOTE_SYSTEM:
                reply["text"] = self.JUDGE_JSON
            elif system == relay.ORGANIZE_SYSTEM:
                if organizer_fail:
                    reply["text"] = None
                    reply["error"] = "organizer down"
                else:
                    reply["text"] = organizer_text
            elif provider == "th-flash":
                reply["text"] = "甲稿联系<PII_PHONE_1>"
            else:
                reply["text"] = "乙稿联系<PII_PHONE_1>"
            return reply

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(relay, "call_provider", side_effect=fake_call), \
                mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "stderr", err):
            relay.main()
        return out.getvalue(), err.getvalue(), calls

    def _base_argv(self, *extra):
        return ["relay.py", "--prompt", "电话13800138000，写跟进邮件",
                "--providers", "th-flash,doubao", *extra]

    def test_plain_vote_still_returns_best_without_organizer_call(self):
        out, err, calls = self._run_main(self._base_argv("--vote"))
        self.assertEqual(out, "甲稿联系13800138000\n")
        self.assertFalse(
            any(c["system"] == relay.ORGANIZE_SYSTEM for c in calls))

    def test_vote_blend_feeds_weights_to_organizer(self):
        out, err, calls = self._run_main(
            self._base_argv("--vote", "--vote-blend"))
        org = [c for c in calls if c["system"] == relay.ORGANIZE_SYSTEM]
        self.assertEqual(len(org), 1)
        self.assertIn("评审 9/10 · 权重 75%", org[0]["prompt"])
        self.assertIn("评审 3/10 · 权重 25%", org[0]["prompt"])
        self.assertEqual(out, "融合稿：请拨13800138000\n")
        self.assertIn("blend weights: th-flash 9/10 (75%), doubao 3/10 (25%)",
                      err)

    def test_vote_blend_implies_vote_with_no_organize(self):
        out, err, calls = self._run_main(
            self._base_argv("--vote-blend", "--no-organize"))
        self.assertFalse(
            any(c["system"] == relay.ORGANIZE_SYSTEM for c in calls))
        self.assertIn("[th-flash · 9/10 · 75%]", out)
        self.assertIn("[doubao · 3/10 · 25%]", out)
        self.assertLess(out.index("[th-flash ·"), out.index("[doubao ·"))
        self.assertIn("13800138000", out)
        self.assertNotIn("<PII_PHONE", out)

    def test_vote_blend_falls_back_when_organizer_fails(self):
        out, err, calls = self._run_main(
            self._base_argv("--vote-blend"), organizer_fail=True)
        self.assertIn("weighted organizer failed", err)
        self.assertIn("[th-flash · 9/10 · 75%]", out)
        self.assertIn("[doubao · 3/10 · 25%]", out)
        self.assertIn("13800138000", out)
        self.assertNotIn("<PII_PHONE", out)


class StreamCliIntegrationTests(RelayTestBase):
    def test_stream_without_no_organize_streams_organizer_and_restores(self):
        worker_reply = {
            "text": "草稿联系<PII_PHONE_1>",
            "error": None,
            "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                      "total_tokens": 15},
            "provider": "th-flash", "model": "deepseek-v4.1-flash",
            "fallback_from": None, "retried": False, "cache_hit": False,
            "latency_ms": 12,
        }

        def fake_organizer_stream(*args, **kwargs):
            yield "最终稿：电话"
            yield "<PII_PHO"
            yield "NE_1>"

        out, err = io.StringIO(), io.StringIO()
        argv = ["relay.py", "--prompt", "电话13800138000，写跟进邮件",
                "--providers", "th-flash", "--stream"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(relay, "call_provider",
                                  return_value=dict(worker_reply)), \
                mock.patch.object(relay, "stream_text", fake_organizer_stream), \
                mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "stderr", err):
            relay.main()

        self.assertEqual(out.getvalue(), "最终稿：电话13800138000\n")
        logs = err.getvalue()
        self.assertIn("streaming organizer (th-deepseek)", logs)
        self.assertNotIn("requires --no-organize", logs)


if __name__ == "__main__":
    unittest.main()
