"""Tests for the awakening lane: device identities, the boot sequence and its timer."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from src.keys import profiles as profiles_module
from src.keys.profiles import (
    BootRecord,
    GrantRecord,
    ProfileStore,
    digest_matches,
    digest_of,
    generate_machine,
    key_id,
    random_instance_id,
)
from src.proxy import awaken


def make_settings() -> mock.Mock:
    settings = mock.Mock()
    settings.upstream.base_url = "https://api.deepai.org/deepai_code"
    settings.upstream.static_headers = {}
    settings.lane_version = "9"
    settings.deepai_app_version = "0.3.58"
    return settings


THEOS_BODY = {
    "enabled": True,
    "balance": "58.31324",
    "granted": "79",
    "refresh_at": "2026-12-07T20:55:19+00:00",
    "lane_version": 9,
    "check_in": {"nonce": "a" * 32, "seconds": 600},
}
USAGE_BODY = {"is_pro": False, "is_authenticated": True}
CATALOG_BODY = {
    "models": [
        {"id": "kimi-k3.1-pro", "theosPerRequest": "2"},
        {"id": "deepseek-v4.1-flash", "theosPerRequest": 0},
        {"id": "gpt-oss-120b"},
        {"id": "kimi-k3.1-pro", "theosPerRequest": "2"},
    ]
}


class MachineIdentityTests(unittest.TestCase):
    def test_digest_is_sha256_of_the_lowercased_identifier(self) -> None:
        self.assertEqual(
            digest_of("031D0200-042F-05A4-2606-990700080009"),
            "042c32df31c4290c09d93838a0e849a995b273b4f5a8bd944dc63d3851fbbe19",
        )
        self.assertEqual(digest_of("ABC"), digest_of(" abc "))

    def test_digest_matches(self) -> None:
        raw = "031d0200-042f-05a4-2606-990700080009"
        self.assertTrue(digest_matches(raw, digest_of(raw)))
        self.assertFalse(digest_matches(raw, digest_of("other")))
        self.assertFalse(digest_matches(raw, "nothex"))
        self.assertFalse(digest_matches(raw, "0" * 63))

    def test_styles_are_well_formed(self) -> None:
        uuidv4 = generate_machine("uuidv4")
        self.assertEqual(len(uuidv4), 36)
        self.assertEqual(uuidv4[14], "4")  # RFC 4122 version
        smbios = generate_machine("smbios")
        self.assertEqual(len(smbios), 36)
        self.assertEqual(smbios, smbios.upper())
        self.assertNotIn(smbios.lower(), profiles_module.PLACEHOLDER_UUIDS)
        linux = generate_machine("linux")
        self.assertEqual(len(linux), 32)
        self.assertTrue(all(c in "0123456789abcdef" for c in linux))
        self.assertNotEqual(linux, "0" * 32)

    def test_instance_id_is_16_bytes_of_hex(self) -> None:
        value = random_instance_id()
        self.assertEqual(len(value), 32)
        self.assertTrue(all(c in "0123456789abcdef" for c in value))
        self.assertNotEqual(value, random_instance_id())


class ProfileStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "key_profiles.json"

    def test_identity_is_created_once_and_reloaded(self) -> None:
        store = ProfileStore(self.path)
        first = store.ensure("sk-key-one")
        self.assertEqual(len(first.machine_digest), 64)
        self.assertTrue(digest_matches(first.machine_raw, first.machine_digest))
        second = store.ensure("sk-key-one")
        self.assertEqual(first.machine_raw, second.machine_raw)
        self.assertEqual(first.instance_id, second.instance_id)

        reloaded = ProfileStore(self.path)
        again = reloaded.ensure("sk-key-one")
        self.assertEqual(first.machine_digest, again.machine_digest)
        self.assertEqual(first.instance_id, again.instance_id)

    def test_each_key_gets_a_distinct_device(self) -> None:
        store = ProfileStore(self.path)
        one = store.ensure("sk-one")
        two = store.ensure("sk-two")
        self.assertNotEqual(one.machine_digest, two.machine_digest)
        self.assertNotEqual(one.instance_id, two.instance_id)

    def test_store_never_holds_the_raw_key(self) -> None:
        store = ProfileStore(self.path)
        store.ensure("super-secret-key")
        store.save()
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn("super-secret-key", raw)
        self.assertIn(key_id("super-secret-key"), raw)

    def test_broken_digest_is_healed(self) -> None:
        store = ProfileStore(self.path)
        profile = store.ensure("sk-heal")
        profile.machine_digest = "0" * 64
        store.save()
        healed = ProfileStore(self.path).ensure("sk-heal")
        self.assertTrue(digest_matches(healed.machine_raw, healed.machine_digest))

    def test_boot_and_error_records_are_persisted(self) -> None:
        store = ProfileStore(self.path)
        store.ensure("sk-boot")
        store.record_boot(
            "sk-boot",
            BootRecord(at="2026-12-07T00:00:00+00:00", balance="1", granted="2", check_in_nonce="b" * 32),
            GrantRecord(at="2026-12-07T00:00:00+00:00", day="2026-12-07", amount="2", balance="1"),
        )
        store.record_error("sk-boot", "HTTP 500")
        profile = ProfileStore(self.path).ensure("sk-boot")
        self.assertEqual(profile.boots, 1)
        self.assertEqual(profile.last_boot.granted, "2")
        self.assertEqual(profile.last_grant.amount, "2")
        self.assertEqual(profile.last_error, "HTTP 500")


def lane_transport(
    calls: list[dict],
    *,
    theos=None,
    usage=None,
    catalog=None,
):
    theos_payload = THEOS_BODY if theos is None else theos
    usage_payload = USAGE_BODY if usage is None else usage
    catalog_payload = CATALOG_BODY if catalog is None else catalog

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({"url": str(request.url), "headers": dict(request.headers)})
        path = request.url.path
        if path.endswith("/deepai_code/theos"):
            if isinstance(theos_payload, httpx.Response):
                return theos_payload
            return httpx.Response(200, json=theos_payload)
        if path.endswith("/get_usage_summary"):
            return httpx.Response(200, json=usage_payload)
        if path.endswith("/deepai_code/models"):
            return httpx.Response(200, json=catalog_payload)
        return httpx.Response(404, json={"error": {"message": "not found"}})

    return httpx.MockTransport(handler)


class BootTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = ProfileStore(Path(self._tmp.name) / "key_profiles.json")
        self.settings = make_settings()

    def boot(self, transport, api_key="sk-boot", **kwargs):
        with httpx.Client(transport=transport, timeout=5.0) as client:
            return awaken.boot_key(self.settings, api_key, self.store, client=client, **kwargs)

    def test_green_boot_records_balance_grant_and_nonce(self) -> None:
        calls: list[dict] = []
        outcome = self.boot(lane_transport(calls))
        self.assertEqual(outcome.status, "booted")
        self.assertEqual(outcome.balance, "58.31324")
        self.assertEqual(outcome.granted, "79")
        self.assertEqual(outcome.check_in_seconds, 600)
        # kimi is listed twice and gpt-oss-120b is bundled/unmetered: 2 unique models.
        self.assertEqual((outcome.models, outcome.metered_models), (2, 1))

        profile = self.store.get("sk-boot")
        assert profile is not None
        self.assertEqual(profile.boots, 1)
        self.assertEqual(profile.last_boot.check_in_nonce, "a" * 32)
        self.assertEqual(profile.last_grant.day, profile.last_boot.at[:10])

    def test_requests_carry_the_profile_identity_and_beacon(self) -> None:
        calls: list[dict] = []
        profile = self.store.ensure("sk-boot")
        self.boot(lane_transport(calls))
        theos = calls[0]["headers"]
        self.assertEqual(theos["x-deepai-code-machine"], profile.machine_digest)
        self.assertEqual(theos["x-deepai-code-instance"], profile.instance_id)
        self.assertNotIn("x-deepai-code-check-in", theos)  # first boot has no nonce yet
        self.assertIn("v=0.3.58", theos["x-deepai-code-beacon"])
        self.assertEqual(theos["user-agent"], "node")
        self.assertEqual(theos["api-key"], "sk-boot")
        self.assertEqual(theos["x-deepai-code-theos"], "9")

    def test_second_boot_presents_the_previous_nonce(self) -> None:
        calls: list[dict] = []
        transport = lane_transport(calls)
        self.boot(transport)
        self.boot(transport)
        self.assertEqual(calls[3]["headers"]["x-deepai-code-check-in"], "a" * 32)

    def test_stale_nonce_is_not_presented(self) -> None:
        calls: list[dict] = []
        transport = lane_transport(calls)
        self.boot(transport)
        profile = self.store.ensure("sk-boot")
        profile.last_boot.check_in_at = time.time() - awaken.NONCE_TTL_SECONDS - 1
        self.boot(transport)
        self.assertNotIn("x-deepai-code-check-in", calls[3]["headers"])

    def test_allowance_disabled_and_unauthenticated_statuses(self) -> None:
        disabled = self.boot(lane_transport([], theos={**THEOS_BODY, "enabled": False}), api_key="sk-a")
        self.assertEqual(disabled.status, "booted, allowance disabled")
        anonymous = self.boot(
            lane_transport([], usage={"is_authenticated": False}), api_key="sk-b"
        )
        self.assertEqual(anonymous.status, "booted, not authenticated")

    def test_refusal_is_recorded_with_its_message(self) -> None:
        refusal = httpx.Response(
            403, json={"error": {"code": "machine_required", "message": "not available"}}
        )
        calls: list[dict] = []
        outcome = self.boot(lane_transport(calls, theos=refusal))
        self.assertEqual(outcome.status, "failed")
        self.assertIn("HTTP 403 machine_required: not available", outcome.error or "")
        profile = self.store.get("sk-boot")
        assert profile is not None
        self.assertEqual(profile.last_error, outcome.error)

    def test_server_errors_are_flagged_retryable(self) -> None:
        outcome = self.boot(lane_transport([], theos=httpx.Response(503, json={})))
        self.assertEqual(outcome.status, "failed (retryable)")

    def test_garbage_catalog_is_ignored_not_fatal(self) -> None:
        outcome = self.boot(lane_transport([], catalog={"models": []}))
        self.assertEqual(outcome.status, "booted")
        self.assertIsNone(outcome.models)


class AwakenPoolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = ProfileStore(Path(self._tmp.name) / "key_profiles.json")
        self.settings = make_settings()

    def test_pool_summary_counts_each_key(self) -> None:
        calls: list[dict] = []
        transport = lane_transport(calls)
        summary = awaken.awaken_pool(
            self.settings,
            [(1, "sk-one"), (2, "sk-two")],
            self.store,
            concurrency=1,
            delay_ms=0,
            client_factory=lambda: httpx.Client(transport=transport, timeout=5.0),
        )
        self.assertEqual(summary["keys"], 2)
        self.assertEqual(summary["booted"], 2)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual([row["key_id"] for row in summary["results"]], [1, 2])
        self.assertEqual(len(self.store.profiles()), 2)

    def test_one_broken_key_does_not_stop_the_others(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if "sk-bad" in request.headers.get("api-key", ""):
                raise httpx.ConnectError("boom", request=request)
            return httpx.Response(200, json=THEOS_BODY)

        summary = awaken.awaken_pool(
            self.settings,
            [(1, "sk-bad"), (2, "sk-good")],
            self.store,
            concurrency=2,
            delay_ms=0,
            client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler), timeout=5.0),
        )
        self.assertEqual(summary["booted"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertIn("transport", summary["results"][0]["error"])
        self.assertEqual(summary["results"][1]["status"], "booted")

    def test_empty_pool_is_not_an_error(self) -> None:
        summary = awaken.awaken_pool(self.settings, [], self.store)
        self.assertEqual((summary["keys"], summary["booted"], summary["failed"]), (0, 0, 0))


class AwakenerTimerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = ProfileStore(Path(self._tmp.name) / "key_profiles.json")
        self.settings = make_settings()

    def awakener(self, keys=None, **kwargs):
        transport = lane_transport([])
        return awaken.Awakener(
            self.settings,
            keys_provider=lambda: list(keys or []),
            profiles=self.store,
            interval_seconds=kwargs.pop("interval_seconds", 600),
            concurrency=1,
            delay_ms=0,
            client_factory=lambda: httpx.Client(transport=transport, timeout=5.0),
            **kwargs,
        )

    def test_state_shape_before_the_first_pass(self) -> None:
        state = self.awakener().state()
        self.assertTrue(state["enabled"])
        self.assertFalse(state["running"])
        self.assertIsNone(state["next_run_at"])
        self.assertIsNone(state["last"])
        self.assertEqual(state["interval"], 600)

    def test_manual_pass_records_the_summary(self) -> None:
        awakener = self.awakener([(1, "sk-one")])
        summary = awakener.awaken_now()
        assert summary is not None
        self.assertEqual(summary["booted"], 1)
        state = awakener.state()
        self.assertEqual(state["passes"], 1)
        self.assertEqual(state["last"]["keys"], 1)
        self.assertFalse(state["running"])

    def test_pass_measures_vision_for_the_pool(self) -> None:
        awakener = self.awakener([(1, "sk-one")])
        counted = {"checked": 1, "capable": 1, "blind": 0, "unknown": 0, "skipped": 0}
        with mock.patch.object(awaken.vision, "measure", return_value=counted) as measure:
            summary = awakener.awaken_now()
        assert summary is not None
        measure.assert_called_once()
        self.assertEqual(summary["vision"], counted)

    def test_vision_refresh_can_be_disabled(self) -> None:
        awakener = self.awakener([(1, "sk-one")], vision_refresh_seconds=0)
        with mock.patch.object(awaken.vision, "measure") as measure:
            summary = awakener.awaken_now()
        assert summary is not None
        measure.assert_not_called()
        self.assertNotIn("vision", summary)

    def test_a_failing_measurement_does_not_stop_the_pass(self) -> None:
        awakener = self.awakener([(1, "sk-one")])
        with mock.patch.object(awaken.vision, "measure", side_effect=RuntimeError("boom")):
            summary = awakener.awaken_now()
        assert summary is not None
        self.assertEqual(summary["booted"], 1)
        self.assertEqual(summary["vision"], {})

    def test_empty_pool_pass_is_recorded_and_reports_zero(self) -> None:
        awakener = self.awakener()
        summary = awakener.awaken_now()
        assert summary is not None
        self.assertEqual((summary["keys"], summary["booted"]), (0, 0))
        self.assertEqual(awakener.state()["passes"], 1)

    def test_reset_timer_moves_the_deadline(self) -> None:
        awakener = self.awakener()
        before = awakener.reset_timer()
        after = awakener.reset_timer(30)
        self.assertLess(after, before + 1)
        self.assertLessEqual(awakener.state()["seconds_left"], 30.5)

    def test_thread_boots_immediately_and_stops(self) -> None:
        awakener = self.awakener([(1, "sk-one")], interval_seconds=60)
        awakener.start()
        try:
            deadline = time.time() + 5
            while awakener.state()["passes"] == 0 and time.time() < deadline:
                time.sleep(0.02)
            state = awakener.state()
            self.assertEqual(state["passes"], 1)
            self.assertIsNotNone(state["next_run_at"])
            self.assertLessEqual(state["seconds_left"], 60)
        finally:
            awakener.stop()
        self.assertIsNone(awakener._thread)

    def test_disabled_awakener_does_not_start(self) -> None:
        awakener = self.awakener([(1, "sk-one")], enabled=False)
        awakener.start()
        time.sleep(0.1)
        self.assertEqual(awakener.state()["passes"], 0)
        self.assertFalse(awakener.state()["enabled"])

    def test_concurrent_pass_is_not_duplicated(self) -> None:
        held = threading.Event()
        released = threading.Event()

        def slow_handler(request: httpx.Request) -> httpx.Response:
            held.set()
            released.wait(1.0)
            return httpx.Response(200, json=THEOS_BODY)

        awakener = awaken.Awakener(
            self.settings,
            keys_provider=lambda: [(1, "sk-one")],
            profiles=self.store,
            interval_seconds=600,
            concurrency=1,
            delay_ms=0,
            client_factory=lambda: httpx.Client(
                transport=httpx.MockTransport(slow_handler), timeout=5.0
            ),
        )
        thread = threading.Thread(target=awakener.awaken_now)
        thread.start()
        self.assertTrue(held.wait(2.0))
        self.assertIsNone(awakener.awaken_now())  # already running
        released.set()
        thread.join(2.0)
        self.assertEqual(awakener.state()["passes"], 1)


class CountdownFormatTests(unittest.TestCase):
    def test_formats_like_a_countdown(self) -> None:
        self.assertEqual(awaken.format_seconds(0), "0:00")
        self.assertEqual(awaken.format_seconds(59.4), "0:59")
        self.assertEqual(awaken.format_seconds(599), "9:59")
        self.assertEqual(awaken.format_seconds(3661), "1:01:01")


if __name__ == "__main__":
    unittest.main()
