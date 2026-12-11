"""Tests for per-account vision detection and key ordering."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from src.proxy import deepai_headers, session, vision


def _body(with_image: bool) -> bytes:
    content = [{"type": "text", "text": "what number is in this image?"}]
    if with_image:
        content.append({"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}})
    return json.dumps(
        {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": content}]}
    ).encode()


class BodyInspectionTests(unittest.TestCase):
    def test_detects_image_parts(self) -> None:
        self.assertTrue(vision.body_has_images(_body(True)))
        self.assertFalse(vision.body_has_images(_body(False)))

    def test_ignores_text_only_and_garbage(self) -> None:
        self.assertFalse(vision.body_has_images(b"not json"))
        self.assertFalse(vision.body_has_images(b"{}"))

    def test_reads_model(self) -> None:
        self.assertEqual(vision.body_model(_body(True)), "deepseek-v4.1-flash")
        self.assertIsNone(vision.body_model(b"{}"))


class ProbeImageTests(unittest.TestCase):
    def test_probe_png_is_a_valid_png(self) -> None:
        data = vision._tiny_png()
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(data[16:24], (320).to_bytes(4, "big") + (160).to_bytes(4, "big"))

    def test_probe_data_url_is_base64_png(self) -> None:
        self.assertTrue(vision._PROBE_DATA_URL.startswith("data:image/png;base64,"))


class CapabilityProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        vision.clear_cache()

    def tearDown(self) -> None:
        vision.clear_cache()

    def _probe_with(self, plain: int, seeing: int):
        """Run probe_capability against a fake upstream returning fixed prompt sizes."""
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            user_message = payload["messages"][-1]
            content = user_message["content"]
            has_image = any(part.get("type") == "image_url" for part in content)
            calls.append(has_image)
            tokens = seeing if has_image else plain
            return httpx.Response(200, json={"usage": {"prompt_tokens": tokens}})

        transport = httpx.MockTransport(handler)
        real_client = httpx.Client

        def factory(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        with mock.patch.object(httpx, "Client", factory):
            verdict = vision.probe_capability(
                "https://upstream.test/deepai_code", "key-1", "deepseek-v4.1-flash", lane="9"
            )
        return verdict, calls

    def test_account_that_encodes_pixels_is_capable(self) -> None:
        verdict, calls = self._probe_with(plain=20, seeing=60)
        self.assertTrue(verdict)
        self.assertEqual(sorted(calls), [False, True])

    def test_placeholder_only_account_is_not_capable(self) -> None:
        verdict, _calls = self._probe_with(plain=20, seeing=23)
        self.assertFalse(verdict)

    def test_refused_probe_is_unknown(self) -> None:
        transport = httpx.MockTransport(lambda request: httpx.Response(403, json={"error": "x"}))
        real_client = httpx.Client

        def factory(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        with mock.patch.object(httpx, "Client", factory):
            verdict = vision.probe_capability(
                "https://upstream.test/deepai_code", "key-1", "model", lane="9"
            )
        self.assertIsNone(verdict)

    def test_capability_is_cached(self) -> None:
        vision._VISION_CACHE["key-1"] = True
        with mock.patch.object(vision, "probe_capability") as probe:
            self.assertTrue(vision.capability("https://x", "key-1", "model", {}, "9"))
        probe.assert_not_called()

    def test_probe_result_is_persisted_for_the_next_start(self) -> None:
        vision._VISION_CACHE["key-2"] = True
        with mock.patch.object(vision, "session") as session_stub:
            session_stub.vision_status.return_value = None
            self.assertTrue(vision.capability("https://x", "key-2", "model", {}, "9"))
        # already cached: no store lookup is needed, nothing to persist again
        with mock.patch.object(vision, "probe_capability", return_value=True) as probe:
            with mock.patch.object(vision, "session") as session_stub:
                session_stub.vision_status.return_value = None
                vision.forget("key-3")
                self.assertTrue(vision.capability("https://x", "key-3", "model", {}, "9"))
                session_stub.set_vision_status.assert_called_once_with("key-3", True)
        probe.assert_called_once()

    def test_probe_can_be_disabled(self) -> None:
        with mock.patch.object(vision, "probe_capability") as probe:
            self.assertIsNone(vision.capability("https://x", "key-4", "model", {}, "9", probe=False))
        probe.assert_not_called()

    def test_inconclusive_probe_is_not_repeated_immediately(self) -> None:
        with mock.patch.object(vision, "probe_capability", return_value=None) as probe:
            self.assertIsNone(vision.capability("https://x", "key-5", "model", {}, "9"))
            self.assertIsNone(vision.capability("https://x", "key-5", "model", {}, "9"))
        self.assertEqual(probe.call_count, 1)


class LaneShapeTests(unittest.TestCase):
    def test_upstream_user_agent_matches_the_desktop_client(self) -> None:
        # The lane only encodes image pixels for the client's own user agent.
        headers = deepai_headers.build_upstream_headers({}, "key", lane="9")
        self.assertEqual(headers["User-Agent"], "node")

    def test_configured_user_agent_wins(self) -> None:
        headers = deepai_headers.build_upstream_headers({"User-Agent": "custom"}, "key", lane="9")
        self.assertEqual(headers["User-Agent"], "custom")


class OrderingTests(unittest.TestCase):
    def _records(self, n: int):
        return [mock.Mock(id=i + 1, api_key=f"key-{i + 1}") for i in range(n)]

    def test_vision_keys_move_first_preserving_order(self) -> None:
        records = self._records(4)
        capable = {records[2].api_key}

        def capability_of(record, probe=False):
            return record.api_key in capable

        ordered = vision.order_for_vision(records, capability_of)
        self.assertEqual([record.id for record in ordered], [3, 1, 2, 4])

    def test_order_untouched_without_vision_keys(self) -> None:
        records = self._records(3)
        ordered = vision.order_for_vision(records, lambda _record, probe=False: False)
        self.assertEqual([record.id for record in ordered], [1, 2, 3])

    def test_order_untouched_when_probe_fails(self) -> None:
        records = self._records(3)

        def boom(_record, probe=False):
            raise RuntimeError("probe blew up")

        ordered = vision.order_for_vision(records, boom)
        self.assertEqual([record.id for record in ordered], [1, 2, 3])

    def test_unknown_keys_sort_after_known_vision(self) -> None:
        records = self._records(3)
        verdicts = {records[1].api_key: True, records[2].api_key: None}

        def capability_of(record, probe=False):
            return verdicts.get(record.api_key)

        ordered = vision.order_for_vision(records, capability_of)
        self.assertEqual([record.id for record in ordered], [2, 1, 3])

    def test_known_vision_key_costs_no_probe(self) -> None:
        records = self._records(6)
        probed = []

        def capability_of(record, probe=False):
            if not probe:
                return True if record.id == 4 else None
            probed.append(record.id)
            return False

        ordered = vision.order_for_vision(records, capability_of)
        self.assertEqual(probed, [])
        self.assertEqual(ordered[0].id, 4)

    def test_probes_are_budgeted_per_request(self) -> None:
        records = self._records(16)
        probed = []

        def capability_of(record, probe=False):
            if not probe:
                return None
            probed.append(record.id)
            return False

        ordered = vision.order_for_vision(records, capability_of, probe_budget=4)
        self.assertEqual(len(probed), 4)
        # Nothing was measured as capable, so the database order is untouched.
        self.assertEqual([record.id for record in ordered], list(range(1, 17)))

    def test_probe_budget_zero_never_probes(self) -> None:
        records = self._records(3)
        probed = []

        def capability_of(record, probe=False):
            if probe:
                probed.append(record.id)
            return None

        vision.order_for_vision(records, capability_of, probe_budget=0)
        self.assertEqual(probed, [])


class MeasurementTests(unittest.TestCase):
    """The background pass classifies unknown and stale keys, so no turn pays for it."""

    def setUp(self) -> None:
        vision.clear_cache()
        session.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "key_sessions.json"
        patcher = mock.patch.object(session, "SESSION_STORE_FILE", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.settings = mock.Mock()
        self.settings.upstream.base_url = "https://upstream.test/deepai_code"
        self.settings.upstream.static_headers = {}
        self.settings.lane_version = "9"

    def tearDown(self) -> None:
        session.clear()
        vision.clear_cache()

    def _age_verdict(self, api_key: str, checked_at: str) -> None:
        store = json.loads(self.path.read_text(encoding="utf-8"))
        store[session._entry_key(api_key)]["checked_at"] = checked_at
        self.path.write_text(json.dumps(store), encoding="utf-8")
        session.clear()

    def test_unknown_keys_are_measured_and_persisted(self) -> None:
        keys = [(1, "key-a"), (2, "key-b")]
        with mock.patch.object(
            vision, "probe_capability", side_effect=lambda *a, **k: True
        ) as probe:
            summary = vision.measure(self.settings, keys, ttl_seconds=3600)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(summary["checked"], 2)
        self.assertEqual(summary["capable"], 2)
        # Persisted for the next start, so a live turn finds the answer already there.
        self.assertTrue(session.vision_status("key-a"))

    def test_fresh_verdicts_cost_nothing(self) -> None:
        session.set_vision_status("key-a", False)
        with mock.patch.object(vision, "probe_capability") as probe:
            summary = vision.measure(self.settings, [(1, "key-a")], ttl_seconds=3600)
        probe.assert_not_called()
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["checked"], 0)

    def test_stale_verdicts_are_re_measured(self) -> None:
        session.set_vision_status("key-a", False)
        self._age_verdict("key-a", "2020-01-01T00:00:00+00:00")
        with mock.patch.object(
            vision, "probe_capability", return_value=True
        ) as probe:
            summary = vision.measure(self.settings, [(1, "key-a")], ttl_seconds=3600)
        probe.assert_called_once()
        self.assertEqual(summary["capable"], 1)
        self.assertTrue(session.vision_status("key-a"))

    def test_inconclusive_measurement_is_counted_not_persisted(self) -> None:
        with mock.patch.object(vision, "probe_capability", return_value=None):
            summary = vision.measure(self.settings, [(1, "key-a")], ttl_seconds=3600)
        self.assertEqual(summary["unknown"], 1)
        self.assertIsNone(session.vision_status("key-a"))

    def test_disabled_refresh_still_classifies_unknown_keys(self) -> None:
        with mock.patch.object(vision, "probe_capability", return_value=True):
            fresh = vision.measure(self.settings, [(1, "key-a")], ttl_seconds=0)
        self.assertEqual(fresh["capable"], 1)
        with mock.patch.object(vision, "probe_capability") as probe:
            vision.measure(self.settings, [(1, "key-a")], ttl_seconds=0)
        probe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
