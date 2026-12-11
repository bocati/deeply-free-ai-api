"""Tests for deterministic key rotation and upstream capacity (409 session_busy) handling."""

from __future__ import annotations

import json
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx
from flask import Flask, request

from src.config import Settings, UpstreamConfig
from src.keys.repository import ApiKeyRecord
from src.proxy import deepai_headers, reasoning, upstream
from src.proxy.retry_policy import is_capacity_busy, quota_refresh_at_epoch, retry_after_seconds

BUSY_BODY = {
    "message": "Your coding requests are using the available capacity. Waiting for a slot.",
    "type": "session_busy",
    "code": "session_busy",
}
MACHINE_REQUIRED_BODY = {
    "message": "Free daily Theos are not available right now. Restart DeepAI Code to try again.",
    "type": "machine_required",
    "code": "machine_required",
}
THEOS_INSUFFICIENT_BODY = {
    "error": {
        "message": (
            "You do not have enough Theos left for this request. Start a new conversation, "
            "or wait for your Theos to refresh at 2026-11-19T20:36:09+00:00."
        ),
        "type": "theos_insufficient",
        "code": "theos_insufficient",
    }
}


def make_settings(busy_budget: float = 120.0) -> Settings:
    return Settings(
        db_path=Path(":memory:"),
        host="127.0.0.1",
        port=8000,
        debug=False,
        models_json_path=Path("models.json"),
        dashboard_token=None,
        upstream=UpstreamConfig(
            name="DeepAI",
            base_url="https://upstream.test/deepai_code",
            api="openai-completions",
            static_headers={"X-DeepAI-Code-Theos": "7", "X-DeepAI-Code-Instance": "a" * 32},
            compat={},
            models=[],
        ),
        upstream_busy_max_wait_seconds=busy_budget,
        # These tests assert on the reasoning log, which is now off by default.
        log_reasoning=True,
    )


class FakeRepo:
    def __init__(self, keys):
        self._keys = keys

    def list_enabled_keys_in_order(self):
        return list(self._keys)


def make_keys(count: int):
    return [
        ApiKeyRecord(id=i + 1, api_key=f"key-{i + 1}", label=None, enabled=1, created_at="now")
        for i in range(count)
    ]


def scripted_transport(script):
    """Return (calls, transport) where script items are (status, headers, payload)."""
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        idx = min(len(calls), len(script) - 1)
        status, headers, payload = script[idx]
        calls.append(
            {
                "api_key": req.headers.get("api-key"),
                "machine": req.headers.get("x-deepai-code-machine"),
                "body": req.content,
                "url": str(req.url),
            }
        )
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return httpx.Response(status, headers=headers, content=body)

    return calls, httpx.MockTransport(handler)


def call_proxy(settings, repo, payload=None, transport=None):
    app = Flask(__name__)
    payload = payload if payload is not None else {"model": "kimi-k3.1-pro", "messages": [{"role": "user", "content": "hi"}]}
    with app.test_request_context(
        "/v1/chat/completions",
        method="POST",
        data=json.dumps(payload),
        content_type="application/json",
    ):
        factory = (lambda: httpx.Client(transport=transport)) if transport else None
        resp = upstream.proxy_request(settings, repo, request, "v1/chat/completions", client_factory=factory)
        if resp.direct_passthrough:
            return resp, b"".join(resp.response)
        return resp, resp.get_data()


class DetectionTests(unittest.TestCase):
    def test_session_busy_409_is_capacity(self):
        self.assertTrue(is_capacity_busy(409, json.dumps(BUSY_BODY).encode()))
        self.assertTrue(is_capacity_busy(409, json.dumps({"error": BUSY_BODY}).encode()))

    def test_other_responses_are_not_capacity(self):
        self.assertFalse(is_capacity_busy(409, json.dumps({"code": "conflict"}).encode()))
        self.assertFalse(is_capacity_busy(403, json.dumps(BUSY_BODY).encode()))
        self.assertFalse(is_capacity_busy(409, b"not json"))
        self.assertFalse(is_capacity_busy(200, json.dumps(BUSY_BODY).encode()))

    def test_retry_after_parsing(self):
        self.assertEqual(retry_after_seconds({"Retry-After": "5"}), 5.0)
        self.assertEqual(retry_after_seconds({"retry-after": "120"}), 30.0)  # capped
        self.assertEqual(retry_after_seconds({"Retry-After": "-3"}), 0.25)  # floored
        self.assertEqual(retry_after_seconds(None), 2.0)  # default
        self.assertAlmostEqual(
            retry_after_seconds({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}), 0.25
        )

    def test_quota_refresh_at_epoch_parses_authoritative_timestamp(self):
        body = json.dumps({
            "error": {
                "code": "theos_insufficient",
                "message": "Wait for your Theos to refresh at 2026-11-24T08:11:20+00:00.",
            }
        }).encode()
        epoch = quota_refresh_at_epoch(body)
        self.assertIsNotNone(epoch)
        self.assertAlmostEqual(epoch, 1795507880.0, delta=1.0)

    def test_quota_refresh_at_epoch_returns_none_when_missing(self):
        self.assertIsNone(quota_refresh_at_epoch(b'{"error":{"code":"theos_insufficient","message":"no time"}}'))


class MachineFingerprintTests(unittest.TestCase):
    def test_fingerprint_is_stable_sha256(self):
        fingerprint = deepai_headers.machine_fingerprint()
        self.assertIsNotNone(fingerprint)
        self.assertRegex(fingerprint, r"^[0-9a-f]{64}$")
        self.assertEqual(fingerprint, deepai_headers.machine_fingerprint())

    def test_build_upstream_headers_adds_machine_and_key(self):
        with mock.patch.object(deepai_headers, "machine_fingerprint", return_value="c" * 64):
            headers = deepai_headers.build_upstream_headers(
                {"X-DeepAI-Code-Theos": "7"}, "secret-key"
            )
        self.assertEqual(headers["X-DeepAI-Code-Machine"], "c" * 64)
        self.assertEqual(headers["X-DeepAI-Code-Theos"], "7")
        self.assertEqual(headers["Api-Key"], "secret-key")

    def test_configured_machine_value_wins(self):
        with mock.patch.object(deepai_headers, "machine_fingerprint", return_value="c" * 64):
            headers = deepai_headers.build_upstream_headers(
                {"X-DeepAI-Code-Machine": "configured"}, "secret-key"
            )
        self.assertEqual(headers["X-DeepAI-Code-Machine"], "configured")

    def test_lane_and_instance_are_defaulted_here(self):
        with mock.patch.object(deepai_headers, "machine_fingerprint", return_value="c" * 64):
            headers = deepai_headers.build_upstream_headers({}, "secret-key")
            configured = deepai_headers.build_upstream_headers(
                {"X-DeepAI-Code-Theos": "3", "X-DeepAI-Code-Instance": "fixed"}, "secret-key"
            )
        self.assertEqual(headers["X-DeepAI-Code-Theos"], deepai_headers.DEEPAI_LANE_VERSION)
        self.assertRegex(headers["X-DeepAI-Code-Instance"], r"^[0-9a-f]{32}$")
        self.assertEqual(configured["X-DeepAI-Code-Theos"], "3")
        self.assertEqual(configured["X-DeepAI-Code-Instance"], "fixed")

    def test_proxy_attempts_carry_machine_fingerprint(self):
        calls, transport = scripted_transport(
            [(200, {"Content-Type": "application/json"}, {"id": "ok"})]
        )
        resp, _ = call_proxy(make_settings(), FakeRepo(make_keys(2)), transport=transport)
        self.assertEqual(resp.status_code, 200)
        self.assertRegex(calls[0]["machine"] or "", r"^[0-9a-f]{64}$")


REASONING_SSE = (
    b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
    b'data: {"choices":[{"delta":{"reasoning_content":"First, "}}]}\n\n'
    b'data: {"choices":[{"delta":{"reasoning_content":"check the pool."}}]}\n\n'
    b'data: {"choices":[{"delta":{"content":"42"}}]}\n\n'
    b"data: [DONE]\n\n"
)


class ReasoningLogTests(unittest.TestCase):
    def test_parser_reassembles_sse_events_split_across_chunks(self):
        sink = reasoning.ReasoningLog("text/event-stream", 4000)
        for start in range(0, len(REASONING_SSE), 7):
            sink.feed(REASONING_SSE[start : start + 7])
        sink.close()
        self.assertEqual(sink.text(), "First, check the pool.")
        self.assertEqual(sink.total_chars, len("First, check the pool."))
        self.assertEqual(sink.events, 2)

    def test_parser_accepts_crlf_sse_events(self):
        body = b'data: {"choices":[{"delta":{"reasoning_content":"a"}}]}\r\n\r\n'
        sink = reasoning.ReasoningLog("text/event-stream", 4000)
        sink.feed(body)
        sink.close()
        self.assertEqual(sink.text(), "a")

    def test_parser_reads_a_non_streamed_json_response(self):
        payload = json.dumps(
            {"choices": [{"message": {"reasoning_content": "quiet thought"}}]}
        ).encode()
        sink = reasoning.ReasoningLog("application/json", 4000)
        sink.feed(payload)
        sink.close()
        self.assertEqual(sink.text(), "quiet thought")

    def test_parser_reads_reasoning_details_when_reasoning_is_absent(self):
        payload = {
            "choices": [
                {
                    "delta": {
                        "reasoning_details": [
                            {"type": "reasoning.text", "text": "First, "},
                            {"type": "reasoning.text", "text": "check the pool."},
                        ]
                    }
                }
            ]
        }
        sink = reasoning.ReasoningLog("text/event-stream", 4000)
        sink.feed(b"data: " + json.dumps(payload).encode() + b"\n\n")
        sink.close()
        self.assertEqual(sink.text(), "First, check the pool.")
        self.assertEqual(sink.events, 1)
        self.assertEqual(sink.present, {"reasoning_details": 1})

    def test_parser_counts_details_text_once_when_reasoning_is_present(self):
        payload = {
            "choices": [
                {
                    "delta": {
                        "reasoning": "think",
                        "reasoning_details": [{"type": "reasoning.text", "text": "think"}],
                    }
                }
            ]
        }
        sink = reasoning.ReasoningLog("text/event-stream", 4000)
        sink.feed(b"data: " + json.dumps(payload).encode() + b"\n\n")
        sink.close()
        self.assertEqual(sink.text(), "think")
        self.assertEqual(sink.total_chars, len("think"))
        self.assertEqual(sink.present, {"reasoning": 1, "reasoning_details": 1})

    def test_parser_names_reasoning_when_only_reasoning_is_sent(self):
        payload = {"choices": [{"delta": {"reasoning": "think"}}]}
        sink = reasoning.ReasoningLog("text/event-stream", 4000)
        sink.feed(b"data: " + json.dumps(payload).encode() + b"\n\n")
        sink.close()
        self.assertEqual(sink.text(), "think")
        self.assertEqual(sink.present, {"reasoning": 1})

    def test_parser_reads_a_details_summary_and_ignores_encrypted_entries(self):
        payload = {
            "choices": [
                {
                    "message": {
                        "reasoning_details": [
                            {"type": "reasoning.encrypted", "data": "ZW5j"},
                            {"type": "reasoning.summary", "summary": "short summary"},
                        ]
                    }
                }
            ]
        }
        sink = reasoning.ReasoningLog("application/json", 4000)
        sink.feed(json.dumps(payload).encode())
        sink.close()
        self.assertEqual(sink.text(), "short summary")

    def test_parser_bounds_the_logged_text(self):
        payload = json.dumps(
            {"choices": [{"message": {"reasoning_content": "x" * 100}}]}
        ).encode()
        sink = reasoning.ReasoningLog("application/json", 10)
        sink.feed(payload)
        sink.close()
        self.assertEqual(sink.text(), "x" * 10)
        self.assertEqual(sink.total_chars, 100)

    def test_non_streamed_response_reasoning_is_logged(self):
        payload = {
            "choices": [
                {"message": {"reasoning_content": "quiet thought", "content": "ok"}}
            ]
        }
        _, transport = scripted_transport(
            [(200, {"Content-Type": "application/json"}, payload)]
        )
        with self.assertLogs("src.proxy", level="INFO") as captured:
            resp, body = call_proxy(make_settings(), FakeRepo(make_keys(1)), transport=transport)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(body), payload)
        self.assertIn("quiet thought", "\n".join(captured.output))

    def test_stream_is_byte_identical_and_reasoning_is_logged(self):
        _, transport = scripted_transport(
            [(200, {"Content-Type": "text/event-stream"}, REASONING_SSE)]
        )
        with self.assertLogs("src.proxy", level="INFO") as captured:
            resp, body = call_proxy(make_settings(), FakeRepo(make_keys(1)), transport=transport)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(body, REASONING_SSE)
        joined = "\n".join(captured.output)
        self.assertIn("Chat response accepted", joined)
        self.assertIn("Reasoning text received", joined)
        self.assertIn("First, check the pool.", joined)
        self.assertIn("from reasoning_content", joined)

    def test_mirror_adds_reasoning_content_to_streamed_events(self):
        sse = (
            b'data: {"choices":[{"delta":{"reasoning":"think"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            b"data: [DONE]\n\n"
        )
        out = b"".join(
            reasoning.mirror_reasoning_content(iter([sse]), "text/event-stream")
        )
        self.assertIn(b'"reasoning_content":"think"', out)
        self.assertIn(b'"reasoning":"think"', out)
        self.assertIn(b'"delta":{"content":"ok"}', out)

    def test_mirror_adds_reasoning_content_to_a_json_body(self):
        payload = {"choices": [{"message": {"reasoning": "quiet", "content": "ok"}}]}
        out = b"".join(
            reasoning.mirror_reasoning_content(
                iter([json.dumps(payload).encode()]), "application/json"
            )
        )
        data = json.loads(out)
        self.assertEqual(data["choices"][0]["message"]["reasoning_content"], "quiet")
        self.assertEqual(data["choices"][0]["message"]["reasoning"], "quiet")

    def test_mirror_fills_an_empty_reasoning_content(self):
        payload = {"choices": [{"delta": {"reasoning_content": "", "reasoning": "text"}}]}
        out = b"".join(
            reasoning.mirror_reasoning_content(
                iter([json.dumps(payload).encode()]), "application/json"
            )
        )
        data = json.loads(out)
        self.assertEqual(data["choices"][0]["delta"]["reasoning_content"], "text")

    def test_mirror_fills_reasoning_content_from_details(self):
        sse = (
            b'data: {"choices":[{"delta":{"reasoning_details":'
            b'[{"text":"think"}]}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            b"data: [DONE]\n\n"
        )
        out = b"".join(
            reasoning.mirror_reasoning_content(iter([sse]), "text/event-stream")
        )
        first = json.loads(out.split(b"\n\n")[0][len(b"data: ") :])
        delta = first["choices"][0]["delta"]
        self.assertEqual(delta["reasoning_content"], "think")
        self.assertNotIn("reasoning", delta)
        self.assertIn(b'"delta":{"content":"ok"}', out)

    def test_mirror_leaves_details_without_text_identical(self):
        line = (
            b'data: {"choices":[{"delta":{"reasoning_details":'
            b'[{"type":"reasoning.text","text":"","signature":"abc"}]}}]}'
        )
        out = b"".join(
            reasoning.mirror_reasoning_content(iter([line]), "text/event-stream")
        )
        self.assertEqual(out, line)

    def test_proxy_logs_and_mirrors_details_only_reasoning(self):
        sse = (
            b'data: {"choices":[{"delta":{"reasoning_details":'
            b'[{"type":"reasoning.text","text":"quiet"}]}}]}\n\n'
            b"data: [DONE]\n\n"
        )
        _, transport = scripted_transport(
            [(200, {"Content-Type": "text/event-stream"}, sse)]
        )
        with self.assertLogs("src.proxy", level="INFO") as captured:
            resp, body = call_proxy(
                make_settings(), FakeRepo(make_keys(1)), transport=transport
            )
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'"reasoning_content":"quiet"', body)
        joined = "\n".join(captured.output)
        self.assertIn("Reasoning text received", joined)
        self.assertIn("from reasoning_details", joined)
        self.assertIn("quiet", joined)

    def test_log_reads_the_raw_field_before_the_alias_is_added(self):
        sse = b'data: {"choices":[{"delta":{"reasoning":"think"}}]}\n\ndata: [DONE]\n\n'
        _, transport = scripted_transport(
            [(200, {"Content-Type": "text/event-stream"}, sse)]
        )
        with self.assertLogs("src.proxy", level="INFO") as captured:
            resp, body = call_proxy(
                make_settings(), FakeRepo(make_keys(1)), transport=transport
            )
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'"reasoning_content":"think"', body)
        joined = "\n".join(captured.output)
        # The mirror adds `reasoning_content`; the log must still name `reasoning`.
        self.assertIn("from reasoning)", joined)
        self.assertNotIn("from reasoning+", joined)

    def test_mirror_handles_events_split_across_chunks(self):
        sse = b'data: {"choices":[{"delta":{"reasoning":"think"}}]}\n\ndata: [DONE]\n\n'
        out = b"".join(
            reasoning.mirror_reasoning_content(
                iter([sse[:20], sse[20:]]), "text/event-stream"
            )
        )
        self.assertIn(b'"reasoning_content":"think"', out)

    def test_proxy_mirrors_non_streamed_reasoning(self):
        payload = {"choices": [{"message": {"reasoning": "quiet", "content": "ok"}}]}
        _, transport = scripted_transport(
            [(200, {"Content-Type": "application/json"}, payload)]
        )
        resp, body = call_proxy(make_settings(), FakeRepo(make_keys(1)), transport=transport)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            json.loads(body)["choices"][0]["message"]["reasoning_content"], "quiet"
        )

    def test_mirror_leaves_a_response_without_reasoning_identical(self):
        body = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'
        out = b"".join(
            reasoning.mirror_reasoning_content(iter([body]), "text/event-stream")
        )
        self.assertEqual(out, body)

    def test_proxy_mirrors_reasoning_to_reasoning_content(self):
        sse = b'data: {"choices":[{"delta":{"reasoning":"think"}}]}\n\ndata: [DONE]\n\n'
        _, transport = scripted_transport(
            [(200, {"Content-Type": "text/event-stream"}, sse)]
        )
        with self.assertLogs("src.proxy", level="INFO") as captured:
            resp, body = call_proxy(make_settings(), FakeRepo(make_keys(1)), transport=transport)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'"reasoning_content":"think"', body)
        self.assertIn("Reasoning text received", "\n".join(captured.output))

    def test_missing_reasoning_is_reported_for_a_replay_model(self):
        sse = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'
        _, transport = scripted_transport(
            [(200, {"Content-Type": "text/event-stream"}, sse)]
        )
        with self.assertLogs("src.proxy", level="INFO") as captured:
            call_proxy(make_settings(), FakeRepo(make_keys(1)), transport=transport)
        self.assertIn("No reasoning text", "\n".join(captured.output))

    def test_log_reasoning_can_be_disabled(self):
        _, transport = scripted_transport(
            [(200, {"Content-Type": "text/event-stream"}, REASONING_SSE)]
        )
        settings = make_settings()
        settings.log_reasoning = False
        with self.assertLogs("src.proxy", level="INFO") as captured:
            call_proxy(settings, FakeRepo(make_keys(1)), transport=transport)
        self.assertNotIn("Reasoning text received", "\n".join(captured.output))


class QuotaSkipIdentityTests(unittest.TestCase):
    """A cooldown belongs to a credential, not to a row id that `remove_key`
    renumbers. Keying it by id rested an innocent key and freed the cooling one."""

    def setUp(self) -> None:
        from src.db.sqlite import Database
        from src.keys.repository import KeyRepository

        self.addCleanup(upstream.clear_quota_skip_cache)
        upstream.clear_quota_skip_cache()
        self.db = Database(":memory:")
        self.db.connect()
        self.addCleanup(self.db.close)
        self.repo = KeyRepository(self.db)
        for i in range(1, 4):
            self.repo.add_key(f"prefix-secret-{i}", f"k{i}")

    def test_cooldown_follows_the_credential_across_id_compaction(self):
        keys = self.repo.list_enabled_keys_in_order()
        victim = keys[1]
        upstream._set_key_skip_until(victim.api_key, time.time() + 3600)

        # Deleting the first key renumbers the rest, so `victim` moves 2 -> 1.
        self.repo.remove_key(keys[0].id)
        after = self.repo.list_enabled_keys_in_order()
        self.assertEqual([k.id for k in after], [1, 2])

        self.assertIsNotNone(upstream._key_skip_until(victim.api_key))
        innocent = after[1]  # now holds the id the victim used to have
        self.assertIsNone(upstream._key_skip_until(innocent.api_key))
        self.assertIsNone(upstream._key_skip_until(keys[0].api_key))


class StreamTerminatorTests(unittest.TestCase):
    """A complete stream must not be reported as truncated just because a chunk
    boundary happened to split the `finish_reason` literal."""

    FINISHED = (
        b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n'
    )

    def _relay(self, chunks):
        return b"".join(
            upstream._ensure_stream_terminator(iter(chunks), "text/event-stream")
        )

    def test_finish_reason_split_across_chunks_is_still_complete(self):
        # Every split point inside the literal must still count as finished.
        for cut in range(10, len(self.FINISHED) - 1):
            out = self._relay([self.FINISHED[:cut], self.FINISHED[cut:]])
            self.assertNotIn(
                b"upstream_stream_error", out, f"split at {cut} looked truncated"
            )
            self.assertTrue(out.endswith(b"data: [DONE]\n\n"), f"split at {cut}")

    def test_null_finish_reason_is_truncated(self):
        chunk = b'data: {"choices":[{"delta":{},"finish_reason":null}]}\n\n'
        out = self._relay([chunk])
        self.assertIn(b'"finish_reason":"error"', out)

    def test_terminator_is_not_duplicated(self):
        out = self._relay([self.FINISHED, b"data: [DONE]\n\n"])
        self.assertEqual(out.count(b"[DONE]"), 1)


class ReasoningEffortTests(unittest.TestCase):
    def test_effort_is_forwarded_to_the_upstream_body(self):
        base = {
            "model": "deepseek-v4.1-flash",
            "messages": [{"role": "user", "content": "hi"}],
        }
        for extra, expected in (({"reasoning_effort": "medium"}, "medium"), ({}, None)):
            with self.subTest(expected=expected):
                payload = {**base, **extra}
                calls, transport = scripted_transport(
                    [(200, {"Content-Type": "application/json"}, {"id": "ok"})]
                )
                call_proxy(make_settings(), FakeRepo(make_keys(1)), payload=payload, transport=transport)
                sent = json.loads(calls[0]["body"])
                self.assertEqual(sent.get("reasoning_effort"), expected)


class RetryLoopTests(unittest.TestCase):
    def setUp(self):
        upstream.clear_quota_skip_cache()

    def tearDown(self):
        upstream.clear_quota_skip_cache()
    def test_capacity_wait_then_success_streams(self):
        calls, transport = scripted_transport(
            [
                (409, {"Retry-After": "1"}, BUSY_BODY),
                (409, {"Retry-After": "1"}, BUSY_BODY),
                (200, {"Content-Type": "application/json"}, {"id": "ok"}),
            ]
        )
        settings = make_settings()
        with mock.patch.object(upstream.time, "sleep") as sleeper:
            resp, body = call_proxy(settings, FakeRepo(make_keys(2)), transport=transport)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(body), {"id": "ok"})
        # Keys tried in DB order, then the first key again after the wait.
        self.assertEqual([c["api_key"] for c in calls], ["key-1", "key-2", "key-1"])
        # The exact same client payload is retried.
        self.assertEqual(calls[0]["body"], calls[1]["body"])
        self.assertEqual(calls[0]["body"], calls[2]["body"])
        self.assertEqual(calls[0]["url"], "https://upstream.test/deepai_code/chat/completions")
        sleeper.assert_called_once_with(1.0)

    def test_busy_budget_exhausted_returns_openai_429(self):
        calls, transport = scripted_transport([(409, {"Retry-After": "5"}, BUSY_BODY)])
        resp, body = call_proxy(make_settings(busy_budget=0.0), FakeRepo(make_keys(2)), transport=transport)

        self.assertEqual(resp.status_code, 429)
        # A top-level upstream error is wrapped in the OpenAI envelope.
        self.assertEqual(json.loads(body)["error"]["code"], "session_busy")
        self.assertEqual(resp.headers.get("Retry-After"), "5")
        self.assertEqual(resp.headers.get("X-Upstream-Status"), "409")
        self.assertEqual(len(calls), 2)  # one full pass, no wait

    def test_credit_403_rotates_keys_without_waiting(self):
        calls, transport = scripted_transport(
            [
                (403, {}, MACHINE_REQUIRED_BODY),
                (200, {"Content-Type": "application/json"}, {"id": "ok"}),
            ]
        )
        with mock.patch.object(upstream.time, "sleep") as sleeper:
            resp, _ = call_proxy(make_settings(), FakeRepo(make_keys(2)), transport=transport)
            sleeper.assert_not_called()

        self.assertEqual(resp.status_code, 200)
        self.assertEqual([c["api_key"] for c in calls], ["key-1", "key-2"])

    def test_all_credit_errors_return_openai_429_with_upstream_code(self):
        _, transport = scripted_transport([(403, {}, MACHINE_REQUIRED_BODY)])
        resp, body = call_proxy(make_settings(), FakeRepo(make_keys(2)), transport=transport)

        # The upstream rejection is preserved instead of a synthetic 503,
        # so the client sees the real code and message.
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(json.loads(body)["error"]["code"], "machine_required")
        self.assertEqual(resp.headers.get("X-Upstream-Status"), "403")

    def test_theos_insufficient_is_forwarded_with_refresh_time(self):
        calls, transport = scripted_transport([(403, {}, THEOS_INSUFFICIENT_BODY)])
        resp, body = call_proxy(make_settings(), FakeRepo(make_keys(3)), transport=transport)

        self.assertEqual(resp.status_code, 429)
        payload = json.loads(body)["error"]
        self.assertEqual(payload["code"], "theos_insufficient")
        self.assertEqual(resp.headers.get("X-Upstream-Status"), "403")
        self.assertIn("2026-11-19T20:36:09+00:00", payload["message"])
        self.assertEqual([c["api_key"] for c in calls], ["key-1", "key-2", "key-3"])

    def test_other_errors_pass_through_without_retry(self):
        error = {"error": {"message": "bad model", "type": "invalid_request_error", "code": "invalid_request_error"}}
        calls, transport = scripted_transport([(400, {}, error)])
        resp, body = call_proxy(make_settings(), FakeRepo(make_keys(3)), transport=transport)

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(json.loads(body), error)
        self.assertEqual(len(calls), 1)

    def test_incomplete_error_objects_are_completed_for_openai_clients(self):
        cases = [
            ({"detail": "bad model"}, "bad model"),
            ({"error": {"detail": "bad model"}}, "bad model"),
            ({"error": {}}, "Upstream error"),
        ]
        for upstream_error, expected_message in cases:
            with self.subTest(upstream_error=upstream_error):
                _, transport = scripted_transport([(400, {}, upstream_error)])
                resp, body = call_proxy(make_settings(), FakeRepo(make_keys(1)), transport=transport)

                self.assertEqual(resp.status_code, 400)
                payload = json.loads(body)["error"]
                self.assertEqual(payload["message"], expected_message)
                self.assertEqual(payload["type"], "upstream_error")
                self.assertEqual(payload["code"], "upstream_error")

    def test_plain_text_upstream_error_is_wrapped_for_openai_clients(self):
        _, transport = scripted_transport([(502, {}, b"bad gateway")])
        resp, body = call_proxy(make_settings(), FakeRepo(make_keys(2)), transport=transport)

        self.assertEqual(resp.status_code, 502)
        payload = json.loads(body)["error"]
        self.assertEqual(payload["message"], "bad gateway")
        self.assertEqual(payload["type"], "upstream_error")
        self.assertEqual(payload["code"], "upstream_error")

    def test_quota_refresh_skip_avoids_reprobing_key_on_next_request(self):
        future_quota = {
            "error": {
                "message": "Wait for your Theos to refresh at 2099-01-01T00:00:00+00:00.",
                "type": "theos_insufficient",
                "code": "theos_insufficient",
            }
        }
        calls, transport = scripted_transport(
            [
                (403, {}, future_quota),  # key 1 exhausted with authoritative refresh
                (200, {"content-type": "application/json"}, {"ok": 1}),  # key 2 success
                (200, {"content-type": "application/json"}, {"ok": 2}),  # next request should start at key 2
            ]
        )
        repo = FakeRepo(make_keys(2))
        settings = make_settings()

        resp1, body1 = call_proxy(settings, repo, transport=transport)
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(json.loads(body1)["ok"], 1)
        self.assertEqual(len(calls), 2)

        resp2, body2 = call_proxy(settings, repo, transport=transport)
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(json.loads(body2)["ok"], 2)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[2]["api_key"], "key-2")

    def test_all_keys_cooling_still_probes_the_pool(self):
        # Cooldowns may hide a key only while other keys are being tried. When every
        # key is cooling the proxy must still call upstream: the next request may be
        # cheaper (compaction, smaller model, new conversation) and must not be
        # answered with a synthetic 503 while the dashboard shows positive balances.
        future_quota = {
            "error": {
                "message": "Wait for your Theos to refresh at 2099-01-01T00:00:00+00:00.",
                "type": "theos_insufficient",
                "code": "theos_insufficient",
            }
        }
        calls, transport = scripted_transport(
            [
                (403, {}, future_quota),
                (403, {}, future_quota),
                (200, {"content-type": "application/json"}, {"ok": "recovered"}),
            ]
        )
        repo = FakeRepo(make_keys(2))
        settings = make_settings()

        resp1, _ = call_proxy(settings, repo, transport=transport)
        self.assertEqual(resp1.status_code, 429)
        self.assertEqual(len(calls), 2)

        resp2, body2 = call_proxy(settings, repo, transport=transport)
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(json.loads(body2)["ok"], "recovered")
        self.assertEqual([c["api_key"] for c in calls], ["key-1", "key-2", "key-1"])

    def test_request_shape_summarises_size_without_content(self):
        body = json.dumps(
            {
                "model": "kimi-k3.1-pro",
                "messages": [
                    {"role": "system", "content": "x" * 400},
                    {"role": "user", "content": "secret project text"},
                ],
                "max_tokens": 131072,
                "stream": True,
                "tools": [{"type": "function"}],
            }
        ).encode()

        shape = upstream._request_shape(body)

        self.assertIn("model='kimi-k3.1-pro'", shape)
        self.assertIn("messages=2", shape)
        self.assertIn("~prompt_tokens=", shape)
        self.assertIn("max_tokens=131072", shape)
        self.assertIn("stream=true", shape)
        self.assertIn("tools=1", shape)
        self.assertNotIn("secret project text", shape)

    def test_expired_quota_skip_is_cleared_and_key_retried(self):
        future_quota = {
            "error": {
                "message": "Wait for your Theos to refresh at 2099-01-01T00:00:00+00:00.",
                "type": "theos_insufficient",
                "code": "theos_insufficient",
            }
        }
        calls, transport = scripted_transport(
            [
                (403, {}, future_quota),
                (200, {"content-type": "application/json"}, {"ok": "after-skip"}),
                (200, {"content-type": "application/json"}, {"ok": "after-expiry"}),
            ]
        )
        repo = FakeRepo(make_keys(2))
        settings = make_settings()

        resp1, _ = call_proxy(settings, repo, transport=transport)
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(len(calls), 2)

        # Force expiry of key 1 skip, then confirm it is probed again.
        with upstream._QUOTA_SKIP_LOCK:
            upstream._QUOTA_SKIP_UNTIL[make_keys(2)[0].api_key] = 0.0
        resp2, body2 = call_proxy(settings, repo, transport=transport)
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(json.loads(body2)["ok"], "after-expiry")
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[2]["api_key"], "key-1")

    def test_far_future_refresh_is_capped_to_a_short_cooldown(self):
        # A key that still holds Theos must not be written off until a daily reset: the
        # refresh hint is clamped, so it returns to rotation within minutes.
        far_quota = {
            "error": {
                "message": "Wait for your Theos to refresh at 2099-01-01T00:00:00+00:00.",
                "type": "theos_insufficient",
                "code": "theos_insufficient",
            }
        }
        _, transport = scripted_transport(
            [
                (403, {}, far_quota),
                (200, {"content-type": "application/json"}, {"ok": 1}),
            ]
        )
        before = time.time()
        resp, _ = call_proxy(make_settings(), FakeRepo(make_keys(2)), transport=transport)
        self.assertEqual(resp.status_code, 200)

        skip_until = upstream._QUOTA_SKIP_UNTIL[make_keys(2)[0].api_key]
        self.assertLessEqual(skip_until, before + upstream.QUOTA_SKIP_MAX_SECONDS + 5.0)
        self.assertGreaterEqual(skip_until, before)

    def test_stale_refresh_timestamp_cools_key_instead_of_reprobing_it(self):
        # Observed in production: `theos_insufficient` names a refresh time that has
        # already passed while /theos still reports a positive balance. The key keeps
        # its place in rotation but is not re-probed on the very next request.
        stale_quota = {
            "error": {
                "message": (
                    "You do not have enough Theos left for this request. Start a new conversation, "
                    "or wait for your Theos to refresh at 2026-11-19T20:36:09+00:00."
                ),
                "type": "theos_insufficient",
                "code": "theos_insufficient",
            }
        }
        calls, transport = scripted_transport(
            [
                (403, {}, stale_quota),
                (200, {"content-type": "application/json"}, {"ok": 1}),
                (200, {"content-type": "application/json"}, {"ok": 2}),
            ]
        )
        repo = FakeRepo(make_keys(2))
        settings = make_settings()

        resp1, _ = call_proxy(settings, repo, transport=transport)
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual([c["api_key"] for c in calls], ["key-1", "key-2"])

        resp2, body2 = call_proxy(settings, repo, transport=transport)
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(json.loads(body2)["ok"], 2)
        # key-1 is resting briefly, so the pass goes straight to key-2.
        self.assertEqual([c["api_key"] for c in calls], ["key-1", "key-2", "key-2"])

    def test_no_keys_configured(self):
        resp, body = call_proxy(make_settings(), FakeRepo([]))
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(json.loads(body)["error"]["code"], "no_api_keys_configured")


class AllCoolingDownTests(unittest.TestCase):
    """A fully cooling pool must not pay a sixteen-key sweep on every single turn."""

    def setUp(self) -> None:
        upstream.reset_forced_probe_timer()
        self.addCleanup(upstream.reset_forced_probe_timer)
        for key in make_keys(4):
            upstream._set_key_skip_until(key.api_key, time.time() + 3600)
        self.addCleanup(self._clear)

    @staticmethod
    def _clear() -> None:
        for key in make_keys(8):
            upstream._clear_key_skip(key.api_key)

    def _repo(self):
        return FakeRepo(make_keys(4))

    def test_identical_retry_is_not_swept_twice(self) -> None:
        settings = make_settings()
        calls, transport = scripted_transport([(403, {}, THEOS_INSUFFICIENT_BODY)])
        first, _body = call_proxy(settings, self._repo(), transport=transport)
        after_first = len(calls)
        self.assertEqual(after_first, 4)  # the sweep probed every key once

        second, body = call_proxy(settings, self._repo(), transport=transport)
        # The retry of the same body answered from the cooldowns instead of sweeping.
        self.assertEqual(len(calls), after_first)
        self.assertEqual(first.status_code, 429)
        self.assertEqual(second.status_code, 503)
        self.assertEqual(json.loads(body)["error"]["code"], "all_keys_unavailable")

    def test_a_different_request_shape_sweeps_immediately(self) -> None:
        settings = make_settings()
        calls, transport = scripted_transport([(403, {}, THEOS_INSUFFICIENT_BODY)])
        call_proxy(settings, self._repo(), transport=transport)
        after_first = len(calls)
        call_proxy(
            settings,
            self._repo(),
            payload={"model": "kimi-k3.1-pro", "messages": [{"role": "user", "content": "x" * 400}]},
            transport=transport,
        )
        # A smaller conversation is exactly what the sweep exists for.
        self.assertEqual(len(calls), after_first + 4)


class SharedClientTests(unittest.TestCase):
    """One keep-alive client for the process: a handshake per turn is pure latency."""

    def setUp(self) -> None:
        upstream.close_shared_client()
        self.addCleanup(upstream.close_shared_client)
        self.created: list[httpx.Client] = []
        self.transport = httpx.MockTransport(
            lambda req: httpx.Response(200, json={"ok": True, "path": req.url.path})
        )

    def _patch_client(self):
        real = httpx.Client
        created = self.created

        def factory(*args, **kwargs):
            kwargs["transport"] = self.transport
            client = real(*args, **kwargs)
            created.append(client)
            return client

        return mock.patch.object(httpx, "Client", factory)

    def test_turns_share_one_client_and_connection(self) -> None:
        settings, repo = make_settings(), FakeRepo(make_keys(1))
        with self._patch_client():
            first, _body = call_proxy(settings, repo)
            second, _body = call_proxy(settings, repo)
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        # The second turn reused the first turn's client instead of paying a handshake.
        self.assertEqual(len(self.created), 1)
        # The client outlives the response stream instead of being closed per turn.
        self.assertFalse(self.created[0].is_closed)

    def test_stale_pooled_socket_is_retried_on_a_fresh_connection(self) -> None:
        settings, repo = make_settings(), FakeRepo(make_keys(1))
        with self._patch_client():
            client = upstream._shared_client()
            original = client.send
            state = {"calls": 0}

            def flaky(request, **kwargs):
                state["calls"] += 1
                if state["calls"] == 1:
                    raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
                return original(request, **kwargs)

            with mock.patch.object(client, "send", flaky):
                resp, body = call_proxy(settings, repo)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(body)["ok"], True)
        self.assertEqual(state["calls"], 1)
        # A second client was created for the retry, and it was closed with the response.
        self.assertEqual(len(self.created), 2)
        self.assertTrue(self.created[1].is_closed)


if __name__ == "__main__":
    unittest.main()
