"""Tests for reasoning intent, capability routing and the chat relay."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.proxy import attest, reasoning, replay, session
from tests.test_proxy_retries import (
    FakeRepo,
    call_proxy,
    make_keys,
    make_settings,
    scripted_transport,
)


def _body(**extra) -> bytes:
    payload = {
        "model": "deepseek-v4.1-flash",
        "messages": [{"role": "user", "content": "hi"}],
        **extra,
    }
    return json.dumps(payload).encode()


class ReasoningIntentTests(unittest.TestCase):
    def test_effort_requests_reasoning(self) -> None:
        self.assertTrue(reasoning.wants_reasoning(_body(reasoning_effort="high")))
        self.assertTrue(reasoning.wants_reasoning(_body(reasoning_effort="low")))

    def test_explicit_off_does_not(self) -> None:
        self.assertFalse(reasoning.wants_reasoning(_body(reasoning_effort="none")))
        self.assertFalse(reasoning.wants_reasoning(_body(reasoning_effort="off")))
        self.assertFalse(reasoning.wants_reasoning(_body(reasoning={"enabled": False})))
        self.assertFalse(reasoning.wants_reasoning(_body(thinking={"type": "disabled"})))

    def test_openrouter_and_native_shapes(self) -> None:
        self.assertTrue(reasoning.wants_reasoning(_body(reasoning={"enabled": True})))
        self.assertTrue(reasoning.wants_reasoning(_body(thinking=True)))
        self.assertTrue(reasoning.wants_reasoning(_body(thinking={"type": "enabled"})))

    def test_absent_and_garbage(self) -> None:
        self.assertFalse(reasoning.wants_reasoning(_body()))
        self.assertFalse(reasoning.wants_reasoning(b"not json"))

    def test_disabled_reads_the_same_fields(self) -> None:
        self.assertTrue(reasoning.reasoning_disabled(_body(reasoning_effort="none")))
        self.assertFalse(reasoning.reasoning_disabled(_body(reasoning_effort="high")))


class ReasoningOrderTests(unittest.TestCase):
    def _records(self, count: int):
        return make_keys(count)

    def test_capable_keys_first_in_database_order(self) -> None:
        records = self._records(4)
        capable = {"key-3", "key-4"}
        ordered = reasoning.order_for_reasoning(
            records, lambda record, probe=False: record.api_key in capable
        )
        self.assertEqual([record.id for record in ordered], [3, 4, 1, 2])

    def test_order_untouched_without_capable_keys(self) -> None:
        records = self._records(3)
        ordered = reasoning.order_for_reasoning(
            records, lambda _record, probe=False: False
        )
        self.assertEqual([record.id for record in ordered], [1, 2, 3])

    def test_unknown_keys_sort_after_known(self) -> None:
        records = self._records(3)
        verdicts = {"key-1": None, "key-2": True, "key-3": None}
        ordered = reasoning.order_for_reasoning(
            records, lambda record, probe=False: verdicts[record.api_key]
        )
        self.assertEqual([record.id for record in ordered], [2, 1, 3])

    def test_unmeasured_before_known_incapable(self) -> None:
        records = self._records(3)
        verdicts = {"key-1": False, "key-2": None, "key-3": True}
        ordered = reasoning.order_for_reasoning(
            records, lambda record, probe=False: verdicts[record.api_key]
        )
        self.assertEqual([record.id for record in ordered], [3, 2, 1])

    def test_no_probe_on_the_request_path(self) -> None:
        records = self._records(3)
        probed: list[str] = []

        def capability_of(record, probe=False):
            probed.append(record.api_key)
            return None

        reasoning.order_for_reasoning(records, capability_of)
        self.assertEqual(probed, ["key-1", "key-2", "key-3"])


class ChatReasoningRoutingTests(unittest.TestCase):
    """A reasoning turn must try the known-capable key first, not key 1."""

    def setUp(self) -> None:
        session.clear()
        self.settings = make_settings()
        self.settings.reasoning_key_routing = True
        self.settings.reasoning_session_bootstrap = True

    def tearDown(self) -> None:
        session.clear()

    def _run(self, payload, capability, script):
        calls, transport = script
        with (
            mock.patch.object(
                session, "reasoning_capability", side_effect=lambda _s, key, probe=True: capability.get(key)
            ),
            mock.patch.object(session, "ensure_established", return_value=True) as bootstrap,
        ):
            resp, data = call_proxy(
                self.settings, FakeRepo(make_keys(2)), payload=payload, transport=transport
            )
        return resp, data, calls, bootstrap

    def test_reasoning_turn_uses_the_capable_key(self) -> None:
        body = {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}],
                "reasoning_effort": "high"}
        calls, transport = scripted_transport(
            [(200, {"content-type": "application/json"}, {"choices": [{"message": {"role": "assistant", "content": "ok"}}]})]
        )
        resp, _data, calls, bootstrap = self._run(body, {"key-1": False, "key-2": True}, (calls, transport))
        self.assertEqual(calls[0]["api_key"], "key-2")
        self.assertEqual(resp.headers.get("X-Reasoning-Capable"), "yes")
        bootstrap.assert_any_call(self.settings, "key-2")

    def test_explicit_none_keeps_database_order(self) -> None:
        body = {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}],
                "reasoning_effort": "none"}
        calls, transport = scripted_transport(
            [(200, {"content-type": "application/json"}, {"choices": [{"message": {"role": "assistant", "content": "ok"}}]})]
        )
        resp, _data, calls, bootstrap = self._run(body, {"key-1": False, "key-2": True}, (calls, transport))
        self.assertEqual(calls[0]["api_key"], "key-1")
        self.assertNotIn("X-Reasoning-Capable", resp.headers)
        bootstrap.assert_not_called()

    def test_no_effort_does_not_spend_the_capable_key(self) -> None:
        body = {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]}
        calls, transport = scripted_transport(
            [(200, {"content-type": "application/json"}, {"choices": [{"message": {"role": "assistant", "content": "ok"}}]})]
        )
        resp, _data, calls, bootstrap = self._run(body, {"key-1": False, "key-2": True}, (calls, transport))
        self.assertEqual(calls[0]["api_key"], "key-1")
        self.assertNotIn("X-Reasoning-Capable", resp.headers)
        bootstrap.assert_not_called()

    def test_reasoning_turn_without_a_capable_key_is_marked(self) -> None:
        body = {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}],
                "reasoning_effort": "high"}
        calls, transport = scripted_transport(
            [(200, {"content-type": "application/json"}, {"choices": [{"message": {"role": "assistant", "content": "ok"}}]})]
        )
        resp, _data, calls, bootstrap = self._run(body, {"key-1": False, "key-2": False}, (calls, transport))
        self.assertEqual(calls[0]["api_key"], "key-1")
        self.assertEqual(resp.headers.get("X-Reasoning-Capable"), "no")
        bootstrap.assert_not_called()


class AgentLoopReasoningTests(unittest.TestCase):
    """A harness that drops thinking must still reason on every turn.

    The fake lane enforces the rule measured on the real one: a conversation with an
    assistant turn whose `reasoning_content` is missing or empty gets no reasoning at
    all, even with an explicit effort.
    """

    def setUp(self) -> None:
        session.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.patch = mock.patch.object(
            replay, "CACHE_FILE", Path(self.tmp.name) / "reasoning_cache.json"
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.enabled = mock.patch.object(replay, "enabled", return_value=True)
        self.enabled.start()
        self.addCleanup(self.enabled.stop)
        replay.reset_file()
        self.settings = make_settings()
        self.settings.reasoning_key_routing = True
        self.settings.reasoning_session_bootstrap = True

    def tearDown(self) -> None:
        session.clear()

    def _transport(self, gate: list[bool], counter: list[int]):
        import httpx

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assistants = [m for m in body.get("messages", []) if m.get("role") == "assistant"]
            passed = all(
                isinstance(m.get("reasoning_content"), str) and m["reasoning_content"]
                for m in assistants
            )
            gate.append(passed)
            counter[0] += 1
            message = {"role": "assistant", "content": f"answer {counter[0]}"}
            if passed:
                message["reasoning"] = f"thought {counter[0]}"
            return httpx.Response(200, json={"choices": [{"message": message}]})

        return httpx.MockTransport(handler)

    def _call(self, payload, transport):
        with (
            mock.patch.object(session, "reasoning_capability", return_value=True),
            mock.patch.object(session, "ensure_established", return_value=True),
            mock.patch.object(session, "proof_for", return_value="a" * 24),
            mock.patch.object(session, "set_reasoning_status"),
            mock.patch.object(attest, "available", return_value=True),
        ):
            return call_proxy(
                self.settings, FakeRepo(make_keys(1)), payload=payload, transport=transport
            )

    def test_five_turns_keep_reasoning_without_client_thinking(self) -> None:
        gate: list[bool] = []
        counter = [0]
        transport = self._transport(gate, counter)
        messages = [{"role": "system", "content": "You are a coding agent."}]
        for turn in range(5):
            messages.append({"role": "user", "content": f"compute {turn} * 7"})
            payload = {
                "model": "deepseek-v4.1-flash",
                "messages": list(messages),
                "reasoning_effort": "high",
            }
            _resp, raw = self._call(payload, transport)
            message = json.loads(raw)["choices"][0]["message"]
            self.assertTrue(message.get("reasoning"), f"turn {turn + 1} lost its reasoning")
            # The harness keeps only the answer, never the thinking.
            messages.append({"role": "assistant", "content": message["content"]})
        self.assertEqual(gate, [True] * 5)

    def test_reasoning_is_cached_even_when_the_log_is_silent(self) -> None:
        self.settings.log_reasoning = False
        gate: list[bool] = []
        counter = [0]
        transport = self._transport(gate, counter)
        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "one"},
        ]
        payload = {"model": "deepseek-v4.1-flash", "messages": messages, "reasoning_effort": "high"}
        self._call(payload, transport)
        messages.append({"role": "assistant", "content": "answer 1"})
        messages.append({"role": "user", "content": "two"})
        self._call(
            {"model": "deepseek-v4.1-flash", "messages": messages, "reasoning_effort": "high"},
            transport,
        )
        self.assertEqual(gate, [True, True])


class ReasoningReplayRoundTripTests(unittest.TestCase):
    """The reasoning a turn received must come back on the next turn's history."""

    def setUp(self) -> None:
        session.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.patch = mock.patch.object(
            replay, "CACHE_FILE", Path(self.tmp.name) / "reasoning_cache.json"
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.enabled = mock.patch.object(replay, "enabled", return_value=True)
        self.enabled.start()
        self.addCleanup(self.enabled.stop)
        replay.reset_file()
        self.settings = make_settings()
        self.settings.reasoning_key_routing = True
        self.settings.reasoning_session_bootstrap = True

    def tearDown(self) -> None:
        session.clear()

    def _call(self, payload, script):
        calls, transport = script
        with (
            mock.patch.object(session, "reasoning_capability", return_value=True),
            mock.patch.object(session, "ensure_established", return_value=True),
            mock.patch.object(session, "proof_for", return_value="a" * 24),
            mock.patch.object(session, "set_reasoning_status"),
            mock.patch.object(attest, "available", return_value=True),
        ):
            resp, data = call_proxy(
                self.settings, FakeRepo(make_keys(1)), payload=payload, transport=transport
            )
        return resp, data, calls

    def test_non_streamed_reasoning_is_replayed_on_the_next_turn(self) -> None:
        payload = {
            "model": "deepseek-v4.1-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "high",
        }
        answer = {"choices": [{"message": {"role": "assistant", "content": "answer", "reasoning": "because"}}]}
        _, _, _ = self._call(payload, scripted_transport([(200, {"content-type": "application/json"}, answer)]))
        self.assertEqual(replay.lookup("deepseek-v4.1-flash", {"content": "answer"}), "because")

        follow_up = {
            "model": "deepseek-v4.1-flash",
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "answer"},
                {"role": "user", "content": "again"},
            ],
            "reasoning_effort": "high",
        }
        _, _, calls = self._call(
            follow_up,
            scripted_transport([(200, {"content-type": "application/json"}, {"choices": [{"message": {"content": "ok"}}]})]),
        )
        sent = json.loads(calls[0]["body"])
        assistant = [m for m in sent["messages"] if m.get("role") == "assistant"][0]
        self.assertEqual(assistant["reasoning_content"], "because")

    def test_streamed_tool_call_is_recorded_with_its_reasoning(self) -> None:
        payload = {
            "model": "deepseek-v4.1-flash",
            "messages": [{"role": "user", "content": "list files"}],
            "reasoning_effort": "high",
            "stream": True,
        }
        sse = (
            b'data: {"choices":[{"delta":{"reasoning":"choose read_file"}}]}\n\n'
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"read_file","arguments":"{\\\"path\\\":"}}]}}]}\n\n'
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\\"a.py\\\"}"}}]}}]}\n\n'
            b'data: [DONE]\n\n'
        )
        self._call(payload, scripted_transport([(200, {"content-type": "text/event-stream"}, sse)]))
        message = {
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"a.py"}'},
                }
            ],
        }
        self.assertEqual(replay.lookup("deepseek-v4.1-flash", message), "choose read_file")

    def test_streamed_reasoning_and_text_are_recorded_together(self) -> None:
        payload = {
            "model": "deepseek-v4.1-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "high",
            "stream": True,
        }
        sse = (
            b'data: {"choices":[{"delta":{"reasoning":"step one "}}]}\n\n'
            b'data: {"choices":[{"delta":{"reasoning":"step two"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"the "}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"answer"}}]}\n\n'
            b'data: [DONE]\n\n'
        )
        self._call(payload, scripted_transport([(200, {"content-type": "text/event-stream"}, sse)]))
        self.assertEqual(
            replay.lookup("deepseek-v4.1-flash", {"content": "the answer"}),
            "step one step two",
        )


if __name__ == "__main__":
    unittest.main()
