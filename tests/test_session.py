"""Tests for desktop-client attestation, check-in sessions and provisioning."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import httpx

from src.proxy import attest, session


class _FakeMinter:
    """Stand-in for the native helper: echoes deterministic tags."""

    def __init__(self, tag: str = "24hexsignature0000000000") -> None:
        self.tag = tag
        self.requests: list[dict] = []

    def __call__(self, request: dict):
        self.requests.append(request)
        return self.tag


class AttestTests(unittest.TestCase):
    def test_tag_shape_check(self) -> None:
        self.assertTrue(attest._looks_like_tag("a" * 24))
        self.assertTrue(attest._looks_like_tag("a" * 64))
        self.assertFalse(attest._looks_like_tag(""))
        self.assertFalse(attest._looks_like_tag("a" * 23))
        self.assertFalse(attest._looks_like_tag("a" * 65))
        self.assertFalse(attest._looks_like_tag("not-hex-at-all!!"))
        self.assertFalse(attest._looks_like_tag("a" * 200))

    def test_missing_helper_is_not_fatal(self) -> None:
        minter = attest.ProofMinter(helper=Path("does-not-exist"))
        with mock.patch.object(attest, "find_helper", return_value=None):
            self.assertIsNone(minter.tag({"n": "", "b": ""}))

    def test_a_failure_pauses_requests_instead_of_stalling_them(self) -> None:
        minter = attest.ProofMinter(helper=Path("does-not-exist"))
        with mock.patch.object(minter, "_ask_once", return_value=(None, "empty answer")) as ask:
            self.assertIsNone(minter.tag({"n": "0" * 32, "b": "0" * 64}))
            self.assertEqual(ask.call_count, 2)  # one retry on a fresh helper
            self.assertGreater(minter.status()["paused_for"], 0)
            # While paused no request waits on the helper at all.
            self.assertIsNone(minter.tag({"n": "0" * 32, "b": "0" * 64}))
            self.assertEqual(ask.call_count, 2)

    def test_helper_path_from_environment(self) -> None:
        with mock.patch.dict("os.environ", {"DEEPAI_ATTEST_HELPER": "C:/x/helper.exe"}):
            self.assertIn(Path("C:/x/helper.exe"), attest._candidate_helpers())


class CheckInTests(unittest.TestCase):
    def setUp(self) -> None:
        session.clear()
        self.settings = mock.Mock()
        self.settings.upstream.base_url = "https://api.deepai.org/deepai_code"
        self.settings.upstream.static_headers = {}
        self.settings.lane_version = "9"
        self.settings.deepai_app_version = "0.3.58"

    def tearDown(self) -> None:
        session.clear()

    def _client(self, handler) -> tuple[mock._patch, list]:
        """Patch the module's keep-alive client with a MockTransport one."""
        calls: list[httpx.Request] = []

        def record(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return handler(len(calls))

        client = httpx.Client(transport=httpx.MockTransport(record))
        self.addCleanup(client.close)
        return mock.patch.object(session, "_HTTP", client), calls

    def _theos(self, payload: dict, status: int = 200):
        client_patch, calls = self._client(lambda _n: httpx.Response(status, json=payload))
        return [
            mock.patch.object(attest, "available", return_value=True),
            mock.patch.object(attest, "tag_for", side_effect=lambda r: "a" * 24),
            client_patch,
        ], calls

    def test_check_in_returns_and_caches_nonce(self) -> None:
        patches, calls = self._theos({"check_in": {"nonce": "n" * 32}})
        with patches[0], patches[1] as tag, patches[2]:
            first = session.nonce_for(self.settings, "key-1")
            second = session.nonce_for(self.settings, "key-1")
        self.assertEqual(first, "n" * 32)
        self.assertEqual(second, "n" * 32)
        # The nonce is cached: one /theos call, and the proof payload carries the
        # api-key digest and app version the helper signs.
        self.assertEqual(len(calls), 1)
        payload = tag.call_args[0][0]
        self.assertEqual(payload["v"], "0.3.58")
        self.assertEqual(payload["n"], "")
        self.assertIn("a", payload)

    def test_refused_check_in_yields_no_nonce(self) -> None:
        patches, _calls = self._theos({"error": {"code": "check_in_refused"}}, status=403)
        with patches[0], patches[1], patches[2]:
            self.assertIsNone(session.nonce_for(self.settings, "key-2"))

    def test_refused_check_in_backs_off(self) -> None:
        # A refused /theos must not be retried on every image turn.
        patches, calls = self._theos({"error": {"code": "check_in_refused"}}, status=403)
        with patches[0], patches[1], patches[2]:
            for _ in range(4):
                self.assertIsNone(session.nonce_for(self.settings, "key-backoff"))
        self.assertEqual(len(calls), 1)

    def test_no_helper_means_no_proof(self) -> None:
        with mock.patch.object(attest, "available", return_value=False):
            self.assertIsNone(session.proof_for(self.settings, "key-3", b"{}"))

    def test_proof_signs_nonce_and_body_digest(self) -> None:
        patches, _calls = self._theos({"check_in": {"nonce": "m" * 32}})
        with patches[0], patches[1] as tag, patches[2]:
            session.nonce_for(self.settings, "key-4")
            proof = session.proof_for(self.settings, "key-4", b'{"a":1}')
        self.assertEqual(proof, "a" * 24)
        payload = tag.call_args[0][0]
        self.assertEqual(payload["n"], "m" * 32)
        import hashlib

        self.assertEqual(payload["b"], hashlib.sha256(b'{"a":1}').hexdigest())

    def test_concurrent_proofs_share_one_check_in(self) -> None:
        # Start the second turn while the first check-in is still in flight: a forked
        # chain loses the attested path, and with it the reasoning text.
        entered = threading.Event()
        release = threading.Event()
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            entered.set()
            release.wait(1.0)
            return httpx.Response(200, json={"check_in": {"nonce": "n" * 32}})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(client.close)
        with (
            mock.patch.object(attest, "available", return_value=True),
            mock.patch.object(attest, "tag_for", side_effect=lambda _r: "a" * 24),
            mock.patch.object(session, "_HTTP", client),
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(session.proof_for, self.settings, "key-cold", b'{"a":1}')
                self.assertTrue(entered.wait(2.0))
                second = pool.submit(session.proof_for, self.settings, "key-cold", b'{"a":1}')
                release.set()
                self.assertEqual(first.result(), "a" * 24)
                self.assertEqual(second.result(), "a" * 24)
        self.assertEqual(len(calls), 1)


class ProvisionTests(unittest.TestCase):
    def setUp(self) -> None:
        session.clear()
        self.settings = mock.Mock()
        self.settings.upstream.base_url = "https://api.deepai.org/deepai_code"
        self.settings.upstream.static_headers = {}
        self.settings.lane_version = "9"
        self.settings.deepai_app_version = "0.3.58"

    def tearDown(self) -> None:
        session.clear()

    def test_reports_missing_helper(self) -> None:
        with mock.patch.object(attest, "find_helper", return_value=None):
            report = session.provision(self.settings, "key-x")
        self.assertFalse(report["ok"])
        self.assertIsNone(report["vision"])
        self.assertEqual(report["reason"], "attest_helper_missing")

    def test_green_handshake_and_vision(self) -> None:
        helper = Path("C:/helper/t3-resource-monitor.exe")
        ok = httpx.Response(200, json={"check_in": {"nonce": "k" * 32}})

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={})
            if request.url.path == "/deepai_code/models":
                return httpx.Response(200, json={"data": [{"id": "m"}]})
            if request.url.path.endswith("/theos"):
                return ok
            return httpx.Response(200, json={})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(client.close)
        with (
            mock.patch.object(attest, "find_helper", return_value=helper),
            mock.patch.object(attest, "available", return_value=True),
            mock.patch.object(attest, "tag_for", side_effect=lambda r: "b" * 24),
            mock.patch.object(session, "_HTTP", client),
            mock.patch.object(
                session, "set_vision_status"
            ) as set_status,
            mock.patch(
                "src.proxy.vision.probe_capability", return_value=True
            ) as probe,
        ):
            report = session.provision(self.settings, "key-y", model="m")
        names = [step["step"] for step in report["steps"]]
        self.assertIn("/privacy-preferences/get", names)
        self.assertIn("check-in #1", names)
        self.assertIn("session_turn (viewing client)", names)
        self.assertIn("vision probe", names)
        self.assertTrue(report["ok"])
        self.assertTrue(report["vision"])
        probe.assert_called_once()
        set_status.assert_called_once_with("key-y", True, check_ins=3)


class EstablishTests(unittest.TestCase):
    """The lane only publishes reasoning after the app's start-up handshake."""

    def setUp(self) -> None:
        session.clear()
        self.settings = mock.Mock()
        self.settings.upstream.base_url = "https://api.deepai.org/deepai_code"
        self.settings.upstream.static_headers = {}
        self.settings.lane_version = "9"
        self.settings.deepai_app_version = "0.3.58"
        self.settings.reasoning_session_bootstrap = True

    def tearDown(self) -> None:
        session.clear()

    def test_establish_replays_the_startup_handshake(self) -> None:
        with (
            mock.patch.object(attest, "find_helper", return_value=Path("C:/helper.exe")),
            mock.patch.object(session, "_get", return_value=(True, "HTTP 200")) as get,
            mock.patch.object(
                session,
                "check_in_chain",
                return_value=[
                    ("check-in #1", "nonce a"),
                    ("check-in #2", "nonce b"),
                    ("check-in #3", "nonce c"),
                ],
            ),
            mock.patch.object(session, "_post", return_value=(True, "HTTP 202")) as post,
        ):
            report = session.establish(self.settings, "key-e")
        self.assertTrue(report["ok"])
        names = [step["step"] for step in report["steps"]]
        self.assertIn("/privacy-preferences/get", names)
        self.assertIn("check-in #1", names)
        self.assertIn("session_turn (viewing client)", names)
        self.assertEqual(get.call_count, 3)
        post.assert_called_once()

    def test_partial_check_in_chain_is_not_a_session(self) -> None:
        with (
            mock.patch.object(attest, "find_helper", return_value=Path("C:/helper.exe")),
            mock.patch.object(session, "_get", return_value=(True, "HTTP 200")),
            mock.patch.object(
                session,
                "check_in_chain",
                return_value=[
                    ("check-in #1", "nonce a"),
                    ("check-in #2", "refused"),
                    ("check-in #3", "nonce c"),
                ],
            ),
            mock.patch.object(session, "_post", return_value=(True, "HTTP 202")),
        ):
            report = session.establish(self.settings, "key-partial")
        self.assertFalse(report["ok"])

    def test_missing_helper_reports_before_any_call(self) -> None:
        with (
            mock.patch.object(attest, "find_helper", return_value=None),
            mock.patch.object(session, "_get") as get,
        ):
            report = session.establish(self.settings, "key-e")
        self.assertFalse(report["ok"])
        self.assertEqual(report["reason"], "attest_helper_missing")
        get.assert_not_called()

    def test_ensure_established_runs_once_per_process(self) -> None:
        with (
            mock.patch.object(attest, "available", return_value=True),
            mock.patch.object(
                session, "establish", return_value={"ok": True, "steps": []}
            ) as establish,
        ):
            self.assertTrue(session.ensure_established(self.settings, "key-once"))
            self.assertTrue(session.ensure_established(self.settings, "key-once"))
        establish.assert_called_once()

    def test_bootstrap_can_be_disabled(self) -> None:
        self.settings.reasoning_session_bootstrap = False
        with mock.patch.object(session, "establish") as establish:
            self.assertFalse(session.ensure_established(self.settings, "key-off"))
        establish.assert_not_called()


class ReasoningProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        session.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.object(
            session, "SESSION_STORE_FILE", Path(self._tmp.name) / "key_sessions.json"
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.settings = mock.Mock()
        self.settings.upstream.base_url = "https://api.deepai.org/deepai_code"
        self.settings.upstream.static_headers = {}
        self.settings.lane_version = "9"
        self.settings.deepai_app_version = "0.3.58"
        self.settings.reasoning_session_bootstrap = True

    def tearDown(self) -> None:
        session.clear()

    def _probe(self, response: httpx.Response):
        with (
            mock.patch.object(session, "ensure_established", return_value=True),
            mock.patch.object(session, "proof_for", return_value="a" * 24),
            mock.patch.object(httpx, "post", return_value=response),
        ):
            return session.probe_reasoning(self.settings, "key-probe")

    def test_probe_records_text(self) -> None:
        response = httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "reasoning": "19 x 23 = 437",
                            "reasoning_details": [
                                {"type": "reasoning.text", "text": "19 x 23 = 437"}
                            ],
                        }
                    }
                ]
            },
        )
        self.assertTrue(self._probe(response))
        self.assertTrue(session.reasoning_status("key-probe"))

    def test_probe_records_absence(self) -> None:
        response = httpx.Response(200, json={"choices": [{"message": {"content": "437"}}]})
        self.assertFalse(self._probe(response))
        self.assertFalse(session.reasoning_status("key-probe"))

    def test_refused_probe_is_inconclusive(self) -> None:
        self.assertIsNone(self._probe(httpx.Response(500, json={"error": {}})))
        self.assertIsNone(session.reasoning_status("key-probe"))

    def test_vision_capability_is_a_reasoning_hint(self) -> None:
        session.set_vision_status("key-vision", True)
        with mock.patch.object(session, "probe_reasoning") as probe:
            self.assertTrue(session.reasoning_capability(self.settings, "key-vision"))
        probe.assert_not_called()

    def test_measure_skips_keys_that_cannot_see(self) -> None:
        session.set_vision_status("key-blind", False)
        session.set_vision_status("key-app", True)
        with (
            mock.patch.object(attest, "available", return_value=True),
            mock.patch.object(session, "probe_reasoning", return_value=True) as probe,
        ):
            summary = session.measure_reasoning(
                self.settings,
                [(1, "key-blind"), (2, "key-app")],
            )
        # vision False is skipped; the app key has no reasoning verdict yet.
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(probe.call_args.args[1], "key-app")
        self.assertEqual(summary["skipped"], 1)

    def test_store_keeps_vision_and_reasoning_together(self) -> None:
        session.set_vision_status("key-both", True)
        session.set_reasoning_status("key-both", True, model="deepseek-v4.1-flash")
        summary = session.session_summary("key-both")
        self.assertTrue(summary["vision"])
        self.assertTrue(summary["reasoning"])
        raw = (Path(self._tmp.name) / "key_sessions.json").read_text(encoding="utf-8")
        self.assertNotIn("key-both", raw)


class VisionStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        session.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.object(
            session, "SESSION_STORE_FILE", Path(self._tmp.name) / "key_sessions.json"
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        session.clear()

    def test_verdict_round_trips_through_the_store(self) -> None:
        self.assertIsNone(session.vision_status("secret-key"))
        session.set_vision_status("secret-key", True)
        session.clear()  # drop the in-memory copy, keep the file
        self.assertTrue(session.vision_status("secret-key"))

    def test_store_does_not_contain_the_raw_key(self) -> None:
        session.set_vision_status("super-secret-key", False)
        raw = (Path(self._tmp.name) / "key_sessions.json").read_text(encoding="utf-8")
        self.assertNotIn("super-secret-key", raw)
        self.assertIn('"vision": false', raw)

    def test_concurrent_verdict_writes_leave_valid_json(self) -> None:
        # Probes record their verdicts from several threads at once; the file must stay
        # parseable and must not lose an entry.
        keys = [f"key-concurrent-{i}" for i in range(16)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda key: session.set_vision_status(key, True), keys))
        raw = (Path(self._tmp.name) / "key_sessions.json").read_text(encoding="utf-8")
        self.assertEqual(len(json.loads(raw)), len(keys))

    def test_summary_includes_session_counters(self) -> None:
        session.set_vision_status("k", True)
        summary = session.session_summary("k")
        self.assertTrue(summary["vision"])
        self.assertEqual(summary["check_ins"], 0)
        self.assertIn("checked_at", summary)


class ChatRequestAttestationTests(unittest.TestCase):
    """Every chat turn carries a proof header, like the desktop app."""

    def setUp(self) -> None:
        session.clear()
        # Keep the capability store out of the real data/ directory: a stored verdict
        # for the literal test key would add a bootstrap call this test does not expect.
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.object(
            session, "SESSION_STORE_FILE", Path(self._tmp.name) / "key_sessions.json"
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        session.clear()

    def _call(self, payload: dict):
        from flask import Flask, request

        from src.proxy import upstream
        from tests.test_proxy_retries import FakeRepo, make_keys, make_settings

        settings = make_settings()
        settings.vision_key_routing = False
        calls: list[dict] = []

        def handler(req: httpx.Request) -> httpx.Response:
            calls.append({"body": req.content, "headers": dict(req.headers)})
            return httpx.Response(200, json={"ok": True})

        transport = httpx.MockTransport(handler)
        app = Flask(__name__)
        with app.test_request_context(
            "/v1/chat/completions", method="POST", data=json.dumps(payload), content_type="application/json"
        ):
            factory = lambda: httpx.Client(transport=transport)  # noqa: E731
            resp = upstream.proxy_request(
                settings, FakeRepo(make_keys(1)), request, "v1/chat/completions", client_factory=factory
            )
            b"".join(resp.response) if resp.direct_passthrough else resp.get_data()
        return calls

    def test_image_turn_carries_the_proof_header(self) -> None:
        payload = {
            "model": "deepseek-v4.1-flash",
            "messages": [
                {"role": "system", "content": "hi"},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "what number"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}},
                    ],
                },
            ],
        }
        with mock.patch.object(session, "proof_for", return_value="d" * 24) as proof:
            calls = self._call(payload)
        proof.assert_called_once()
        # The tag signs exactly the bytes that were sent.
        self.assertEqual(proof.call_args[0][2], calls[0]["body"])
        self.assertEqual(calls[0]["headers"].get("x-deepai-code-proof"), "d" * 24)

    def test_text_turn_carries_the_proof_header(self) -> None:
        payload = {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]}
        with mock.patch.object(session, "proof_for", return_value="d" * 24) as proof:
            calls = self._call(payload)
        proof.assert_called_once()
        # The proxy adds the system preamble, then signs exactly the bytes that are sent.
        self.assertEqual(proof.call_args[0][2], calls[0]["body"])
        self.assertEqual(calls[0]["headers"].get("x-deepai-code-proof"), "d" * 24)
        sent = json.loads(calls[0]["body"])
        self.assertEqual(sent["messages"][0]["role"], "system")


if __name__ == "__main__":
    unittest.main()
