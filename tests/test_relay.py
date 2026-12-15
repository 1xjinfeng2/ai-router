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
