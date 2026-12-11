"""Tests for request shaping: vision, files, budgets and reasoning replay.

No network: remote image fetches are driven through a fake transport, and file
uploads use a temporary directory.
"""

from __future__ import annotations

import base64
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from flask import Flask, request

from src.config import DEFAULT_IMAGE_SYSTEM_PREAMBLE, Settings, UpstreamConfig
from src.files.store import FileStore
from src.keys.repository import ApiKeyRecord
from src.proxy import normalize, replay, upstream

# A real 2x2 PNG: the sniffing and budget paths want genuine magic bytes.
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAABytg0kAAAAFElEQVR4nGP8z8Dwn4GBgYkBBhgA"
    "iVYD/1l0Z0kAAAAASUVORK5CYII="
)
PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()


def make_settings(**overrides) -> Settings:
    settings = Settings(
        turso_database_url="file::memory:",
        turso_auth_token=None,
        host="127.0.0.1",
        port=8000,
        debug=False,
        models_json_path=Path("models.json"),
        dashboard_token=None,
        upstream=UpstreamConfig(
            name="DeepAI",
            base_url="https://upstream.test/deepai_code",
            api="openai-completions",
            static_headers={},
            compat={},
            models=[],
        ),
    )
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


def normalize_body(payload, settings=None, resolver=None):
    settings = settings or make_settings()
    body, report = normalize.normalize_chat_request(
        json.dumps(payload).encode(), settings, resolver=resolver
    )
    return json.loads(body), report


def lane_messages(body):
    """The client's own messages, minus a system preamble the proxy injected.

    Chat turns get a synthetic system message prepended when the client sent none
    (the lane's attested path refuses a chat body without one), so tests index
    through this helper to keep pointing at the messages the client wrote.
    """
    messages = body["messages"]
    if (
        messages
        and messages[0].get("role") == "system"
        and messages[0].get("content") == DEFAULT_IMAGE_SYSTEM_PREAMBLE
    ):
        return messages[1:]
    return messages


class ImageShapeTests(unittest.TestCase):
    def test_openai_image_url_object_passes_through(self):
        payload = {
            "model": "qwen-3.8-flash",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "what is this"},
                        {"type": "image_url", "image_url": {"url": PNG_DATA_URL}},
                    ],
                }
            ],
        }
        body, report = normalize_body(payload)
        part = lane_messages(body)[0]["content"][1]
        self.assertEqual(part, {"type": "image_url", "image_url": {"url": PNG_DATA_URL}})
        self.assertEqual(report.images_sent, 1)
        self.assertEqual(report.images_offloaded, 0)

    def test_image_url_as_bare_string_is_wrapped(self):
        payload = {
            "model": "m",
            "messages": [
                {"role": "user", "content": [{"type": "image_url", "image_url": PNG_DATA_URL}]}
            ],
        }
        body, _ = normalize_body(payload)
        self.assertEqual(
            lane_messages(body)[0]["content"][0],
            {"type": "image_url", "image_url": {"url": PNG_DATA_URL}},
        )

    def test_anthropic_image_block_becomes_image_url(self):
        # The lane rejects Anthropic blocks with a generic 400, so they must convert.
        payload = {
            "model": "m",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "hi"},
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": base64.b64encode(PNG_BYTES).decode(),
                            },
                        },
                    ],
                }
            ],
        }
        body, report = normalize_body(payload)
        self.assertEqual(lane_messages(body)[0]["content"][1], {"type": "image_url", "image_url": {"url": PNG_DATA_URL}})
        self.assertEqual(report.images_sent, 1)

    def test_responses_input_image_becomes_image_url(self):
        payload = {
            "model": "m",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "hi"},
                        {"type": "input_image", "image_url": PNG_DATA_URL},
                    ],
                }
            ],
        }
        body, report = normalize_body(payload)
        content = lane_messages(body)[0]["content"]
        self.assertEqual(content[0], {"type": "text", "text": "hi"})
        self.assertEqual(content[1]["type"], "image_url")
        self.assertEqual(report.images_sent, 1)

    def test_declared_mime_is_corrected_from_magic_bytes(self):
        mislabelled = "data:image/webp;base64," + base64.b64encode(PNG_BYTES).decode()
        payload = {
            "model": "m",
            "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": mislabelled}}]}],
        }
        body, _ = normalize_body(payload)
        self.assertTrue(lane_messages(body)[0]["content"][0]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_detail_is_preserved(self):
        payload = {
            "model": "m",
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": PNG_DATA_URL, "detail": "high"}}],
                }
            ],
        }
        body, _ = normalize_body(payload)
        self.assertEqual(lane_messages(body)[0]["content"][0]["image_url"]["detail"], "high")


class SystemMessageTests(unittest.TestCase):
    """The lane refuses attested chat turns without a system message (400 cannot be accepted)."""

    def _payload(self, messages):
        return {"model": "m", "messages": messages}

    def test_preamble_is_prepended_to_an_image_turn_without_a_system_message(self):
        payload = self._payload(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "what is this"},
                        {"type": "image_url", "image_url": {"url": PNG_DATA_URL}},
                    ],
                }
            ]
        )
        body, report = normalize_body(payload)
        self.assertEqual(body["messages"][0], {"role": "system", "content": "You are a helpful assistant."})
        self.assertEqual(body["messages"][1]["role"], "user")
        self.assertEqual(report.images_sent, 1)

    def test_existing_system_message_is_left_alone(self):
        payload = self._payload(
            [
                {"role": "system", "content": "be terse"},
                {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": PNG_DATA_URL}}],
                },
            ]
        )
        body, _ = normalize_body(payload)
        self.assertEqual(len(body["messages"]), 2)
        self.assertEqual(body["messages"][0]["content"], "be terse")

    def test_preamble_is_prepended_to_a_text_turn_without_a_system_message(self):
        payload = self._payload([{"role": "user", "content": "hello"}])
        body, report = normalize_body(payload)
        self.assertEqual(
            body["messages"],
            [
                {"role": "system", "content": "You are a helpful assistant."},
                {"role": "user", "content": "hello"},
            ],
        )
        self.assertIn("attested chat path", report.notes[0])

    def test_preamble_is_configurable(self):
        payload = self._payload(
            [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": PNG_DATA_URL}}]}]
        )
        body, _ = normalize_body(payload, make_settings(image_system_preamble="Be brief."))
        self.assertEqual(body["messages"][0]["content"], "Be brief.")


class ImageSizingTests(unittest.TestCase):
    """The lane tokenises ~1.6 MP and discards the rest, so larger images are scaled."""

    def _shot(self, size=(2400, 1350)):
        from src.proxy.images import _pillow  # noqa: F401  (skip cleanly when absent)

        from PIL import Image, ImageDraw, ImageFont

        image = Image.new("RGB", size, (248, 248, 250))
        draw = ImageDraw.Draw(image)
        try:
            font = ImageFont.load_default(size=13)
        except Exception:  # older Pillow
            font = ImageFont.load_default()
        line = "repr(part) -> {'type': 'image_url'}  # 0123456789"
        for index, top in enumerate(range(4, size[1] - 16, 15)):
            draw.text((16, top), f"{line} {index}", font=font, fill=(32, 32, 36))
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        return buffer.getvalue()

    def setUp(self) -> None:
        from src.proxy import images

        if not images.available():
            self.skipTest("Pillow is not installed")
        images.reset()

    def tearDown(self) -> None:
        from src.proxy import images

        images.reset()

    def _payload(self, raw, detail=None):
        part = {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64," + base64.b64encode(raw).decode()},
        }
        if detail:
            part["image_url"]["detail"] = detail
        return {"model": "m", "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}, part]}]}

    def test_large_image_is_scaled_and_annotated(self):
        raw = self._shot((2400, 1350))
        body, report = normalize_body(self._payload(raw))
        parts = lane_messages(body)[0]["content"]
        self.assertEqual(report.images_resized, 1)
        self.assertEqual(report.images_sent, 1)
        # A note with the mapping comes right before the image, as the client does.
        self.assertEqual(parts[1]["type"], "text")
        self.assertIn("original 2400x1350", parts[1]["text"])
        self.assertEqual(parts[2]["type"], "image_url")
        self.assertLess(len(parts[2]["image_url"]["url"]), len(base64.b64encode(raw).decode()))

    def test_low_detail_gets_the_cheaper_copy(self):
        raw = self._shot((2400, 1350))
        body, report = normalize_body(self._payload(raw, detail="low"))
        parts = lane_messages(body)[0]["content"]
        self.assertEqual(report.images_resized, 1)
        self.assertEqual(parts[2]["image_url"]["detail"], "low")
        # 2400x1350 scaled to a quarter-megapixel budget: a much bigger mapping factor.
        scale = float(re.search(r"Multiply coordinates by ([0-9.]+)", parts[1]["text"]).group(1))
        self.assertGreater(scale, 2.5)

    def test_small_image_is_left_exactly_as_sent(self):
        body, report = normalize_body(self._payload(PNG_BYTES))
        parts = lane_messages(body)[0]["content"]
        self.assertEqual(report.images_resized, 0)
        self.assertEqual(parts[1]["type"], "image_url")
        self.assertEqual(parts[1]["image_url"]["url"], PNG_DATA_URL)

    def _conversation(self, count=2):
        """`count` turns, each with one full-size screenshot, oldest first."""
        messages = []
        for index in range(count):
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"turn {index}"},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/png;base64,"
                                + base64.b64encode(self._shot((2400, 1350))).decode()
                            },
                        },
                    ],
                }
            )
        return {"model": "m", "messages": messages}

    def test_only_the_newest_image_keeps_full_detail(self):
        body, report = normalize_body(self._conversation(3))
        self.assertEqual(report.images_resized, 3)
        scales = [
            float(re.search(r"Multiply coordinates by ([0-9.]+)", part["text"]).group(1))
            for message in lane_messages(body)
            for part in message["content"]
            if part.get("type") == "text" and "Multiply coordinates" in part.get("text", "")
        ]
        self.assertEqual(len(scales), 3)
        # A bigger mapping factor means a smaller copy: history is cheap, the newest is full.
        self.assertGreater(scales[0], scales[2])
        self.assertAlmostEqual(scales[0], scales[1], places=2)

    def test_history_budget_can_be_disabled(self):
        settings = make_settings(request_image_history_pixels=0)
        body, report = normalize_body(self._conversation(2), settings)
        self.assertEqual(report.images_resized, 2)
        scales = {
            float(re.search(r"Multiply coordinates by ([0-9.]+)", part["text"]).group(1))
            for message in lane_messages(body)
            for part in message["content"]
            if part.get("type") == "text" and "Multiply coordinates" in part.get("text", "")
        }
        self.assertEqual(len(scales), 1)

    def test_resizing_saves_an_image_that_would_be_dropped(self):
        # Over the byte cap: without scaling this image is replaced by a placeholder.
        raw = self._shot((2400, 1350))
        self.assertGreater(len(raw), 100_000)
        settings = make_settings(request_image_max_bytes=200_000)
        body, report = normalize_body(self._payload(raw), settings)
        self.assertEqual(report.images_resized, 1)
        self.assertEqual(report.images_offloaded, 0)
        self.assertEqual(report.images_sent, 1)


class BudgetTests(unittest.TestCase):
    def test_oversized_image_is_offloaded_to_text(self):
        settings = make_settings(request_image_max_bytes=64)
        payload = {
            "model": "m",
            "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": PNG_DATA_URL}}]}],
        }
        body, report = normalize_body(payload, settings)
        part = lane_messages(body)[0]["content"][0]
        self.assertEqual(part["type"], "text")
        self.assertIn("image omitted to fit the request image budget", part["text"])
        self.assertEqual(report.images_offloaded, 1)
        self.assertEqual(report.images_sent, 0)

    def test_oldest_images_are_offloaded_first(self):
        settings = make_settings(request_images_total_bytes=len(PNG_BYTES) + 10, request_image_max_count=50)
        images = [{"type": "image_url", "image_url": {"url": PNG_DATA_URL}} for _ in range(3)]
        payload = {"model": "m", "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}] + images}]}
        body, report = normalize_body(payload, settings)
        parts = lane_messages(body)[0]["content"]
        self.assertEqual(parts[0], {"type": "text", "text": "hi"})
        # Oldest two are replaced by text placeholders, the newest stays an image.
        self.assertEqual(parts[1]["type"], "text")
        self.assertEqual(parts[2]["type"], "text")
        self.assertEqual(parts[3]["type"], "image_url")
        self.assertEqual(report.images_sent, 1)
        self.assertEqual(report.images_offloaded, 2)

    def test_image_count_budget_offloads_the_oldest(self):
        settings = make_settings(request_image_max_count=2)
        images = [{"type": "image_url", "image_url": {"url": PNG_DATA_URL}} for _ in range(4)]
        payload = {"model": "m", "messages": [{"role": "user", "content": images}]}
        body, report = normalize_body(payload, settings)
        types = [part["type"] for part in lane_messages(body)[0]["content"]]
        self.assertEqual(types, ["text", "text", "image_url", "image_url"])
        self.assertEqual(report.images_sent, 2)

    def test_remote_url_is_inlined_once_and_cached(self):
        settings = make_settings()
        normalize.clear_remote_image_cache()
        payload = {"model": "m", "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.test/a.png"}}]}]}
        transport = httpx.MockTransport(
            lambda req: httpx.Response(200, headers={"content-type": "image/png"}, content=PNG_BYTES)
        )
        with mock.patch.object(normalize, "_http_client", lambda _s: httpx.Client(transport=transport)):
            body, report = normalize_body(payload, settings)
            again, _ = normalize_body(payload, settings)
        self.assertTrue(lane_messages(body)[0]["content"][0]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertEqual(report.images_inlined, 1)
        # Second request reuses the cache: no second inline counted.
        self.assertTrue(lane_messages(again)[0]["content"][0]["image_url"]["url"].startswith("data:image/png;base64,"))
        normalize.clear_remote_image_cache()

    def test_unreachable_remote_url_keeps_the_url(self):
        settings = make_settings()
        normalize.clear_remote_image_cache()
        payload = {"model": "m", "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.test/gone.png"}}]}]}
        transport = httpx.MockTransport(lambda req: httpx.Response(404))
        with mock.patch.object(normalize, "_http_client", lambda _s: httpx.Client(transport=transport)):
            body, report = normalize_body(payload, settings)
        self.assertEqual(lane_messages(body)[0]["content"][0]["image_url"]["url"], "https://example.test/gone.png")
        self.assertIn("remote image not inlined", report.summary())
        normalize.clear_remote_image_cache()


class FileTests(unittest.TestCase):
    def test_text_file_is_inlined(self):
        payload = {
            "model": "m",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "file",
                            "file": {
                                "filename": "notes.md",
                                "file_data": "data:text/markdown;base64,"
                                + base64.b64encode(b"# Title\nbody").decode(),
                            },
                        }
                    ],
                }
            ],
        }
        body, report = normalize_body(payload)
        text = lane_messages(body)[0]["content"][0]["text"]
        self.assertIn("notes.md", text)
        self.assertIn("# Title\nbody", text)
        self.assertEqual(report.files_as_text, 1)

    def test_pdf_with_text_layer_is_extracted(self):
        import zlib

        compressed = zlib.compress(b"BT /F1 12 Tf (Hello PDF) Tj ET")
        pdf = (
            b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n4 0 obj<</Length "
            + str(len(compressed)).encode()
            + b" /Filter /FlateDecode>>\nstream\n"
            + compressed
            + b"\nendstream\nendobj\ntrailer<</Root 1 0 R>>\n%%EOF"
        )
        payload = {
            "model": "m",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "file",
                            "file": {
                                "filename": "doc.pdf",
                                "file_data": "data:application/pdf;base64," + base64.b64encode(pdf).decode(),
                            },
                        }
                    ],
                }
            ],
        }
        body, report = normalize_body(payload)
        text = lane_messages(body)[0]["content"][0]["text"]
        self.assertIn("Hello PDF", text)
        self.assertEqual(report.files_as_text, 1)

    def test_scanned_pdf_reports_no_text_layer(self):
        payload = {
            "model": "m",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "file",
                            "file": {
                                "filename": "scan.pdf",
                                "file_data": "data:application/pdf;base64,"
                                + base64.b64encode(b"%PDF-1.4\nno streams here\n%%EOF").decode(),
                            },
                        }
                    ],
                }
            ],
        }
        body, report = normalize_body(payload)
        text = lane_messages(body)[0]["content"][0]["text"]
        self.assertIn("no extractable text layer", text)
        self.assertEqual(report.files_unreadable, 1)

    def test_docx_is_extracted(self):
        import zipfile

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(
                "word/document.xml",
                '<w:document><w:body><w:p><w:r><w:t>Hello docx</w:t></w:r></w:p></w:body></w:document>',
            )
        payload = {
            "model": "m",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "file",
                            "file": {
                                "filename": "a.docx",
                                "file_data": "data:application/vnd.openxmlformats-officedocument.wordprocessingml.document;base64,"
                                + base64.b64encode(buffer.getvalue()).decode(),
                            },
                        }
                    ],
                }
            ],
        }
        body, _ = normalize_body(payload)
        self.assertIn("Hello docx", lane_messages(body)[0]["content"][0]["text"])

    def test_file_id_resolves_through_the_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = FileStore(Path(tmp))
            record = store.add("data.csv", "text/csv", b"a,b\n1,2\n")
            payload = {
                "model": "m",
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "file", "file": {"file_id": record.id, "filename": "data.csv"}}],
                    }
                ],
            }
            body, report = normalize_body(payload, resolver=store.resolve)
        self.assertIn("a,b", lane_messages(body)[0]["content"][0]["text"])
        self.assertEqual(report.files_as_text, 1)

    def test_unknown_file_id_is_reported_not_dropped(self):
        payload = {
            "model": "m",
            "messages": [{"role": "user", "content": [{"type": "file", "file": {"file_id": "file-0" * 1}}]}],
        }
        body, report = normalize_body(payload)
        self.assertIn("does not hold", lane_messages(body)[0]["content"][0]["text"])
        self.assertEqual(report.files_unreadable, 1)


class OtherContentTests(unittest.TestCase):
    def test_audio_part_is_replaced_because_the_lane_rejects_it(self):
        payload = {
            "model": "m",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "transcribe"},
                        {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}},
                    ],
                }
            ],
        }
        body, report = normalize_body(payload)
        self.assertIn("audio attachment omitted", lane_messages(body)[0]["content"][1]["text"])
        self.assertEqual(report.audio_dropped, 1)

    def test_unknown_part_type_is_replaced(self):
        payload = {"model": "m", "messages": [{"role": "user", "content": [{"type": "mystery", "x": 1}]}]}
        body, _ = normalize_body(payload)
        self.assertEqual(lane_messages(body)[0]["content"][0]["type"], "text")

    def test_unchanged_body_keeps_object_identity(self):
        payload = {
            "model": "m",
            "messages": [
                {"role": "system", "content": "be terse"},
                {"role": "user", "content": "plain text"},
            ],
        }
        raw = json.dumps(payload).encode()
        body, report = normalize.normalize_chat_request(raw, make_settings())
        self.assertIs(body, raw)
        self.assertFalse(report.changed)

    def test_empty_content_array_becomes_a_string(self):
        payload = {"model": "m", "messages": [{"role": "user", "content": []}]}
        body, _ = normalize_body(payload)
        self.assertEqual(lane_messages(body)[0]["content"], "")


class ReasoningReplayTests(unittest.TestCase):
    def setUp(self):
        # The cache is process-wide; another test may have left an entry in memory.
        replay.clear()

    def _payload(self, model):
        return {
            "model": model,
            "messages": [
                {"role": "user", "content": "plan"},
                {
                    "role": "assistant",
                    "content": "done",
                    "reasoning": "I considered the options.",
                },
                {"role": "user", "content": "next"},
            ],
        }

    def test_replay_model_gets_reasoning_content(self):
        body, report = normalize_body(self._payload("glm-5.3-flash"))
        self.assertEqual(lane_messages(body)[1]["reasoning_content"], "I considered the options.")
        self.assertEqual(report.replayed_reasoning, 1)

    def test_reasoning_details_are_joined(self):
        payload = self._payload("deepai-cyber")
        payload["messages"][1].pop("reasoning")
        payload["messages"][1]["reasoning_details"] = [{"type": "summary", "summary": "a"}, {"text": "b"}]
        body, _ = normalize_body(payload)
        self.assertEqual(lane_messages(body)[1]["reasoning_content"], "ab")

    def test_turn_without_reasoning_gets_a_non_empty_placeholder(self):
        # Measured 2026-12-11: an empty or missing reasoning_content on any assistant
        # turn makes the lane stop reasoning for the whole conversation.
        payload = self._payload("minimax-m3")
        payload["messages"][1].pop("reasoning")
        body, report = normalize_body(payload)
        value = lane_messages(body)[1]["reasoning_content"]
        self.assertTrue(value.strip() == "" and value != "")
        self.assertEqual(report.reasoning_placeholders, 1)
        self.assertTrue(report.changed)

    def test_tool_call_turn_without_reasoning_gets_a_non_empty_placeholder(self):
        payload = {
            "model": "deepai-cyber",
            "messages": [
                {"role": "system", "content": "s"},
                {"role": "user", "content": "list files"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "ls", "arguments": "{}"},
                        }
                    ],
                },
            ],
        }
        body, report = normalize_body(payload)
        value = lane_messages(body)[2]["reasoning_content"]
        self.assertEqual(value, replay.PLACEHOLDER)
        self.assertEqual(report.reasoning_placeholders, 1)

    def test_existing_reasoning_content_is_kept(self):
        payload = self._payload("deepai-cyber")
        payload["messages"][1]["reasoning_content"] = "already here"
        body, report = normalize_body(payload)
        self.assertEqual(lane_messages(body)[1]["reasoning_content"], "already here")
        self.assertEqual(report.replayed_reasoning, 0)

    def test_other_models_are_left_alone(self):
        body, report = normalize_body(self._payload("qwen-3.8-flash"))
        self.assertNotIn("reasoning_content", lane_messages(body)[1])
        self.assertEqual(report.replayed_reasoning, 0)

    def test_client_reasoning_effort_is_forwarded_unchanged(self):
        # The harness owns the effort level; `medium` must not be remapped to `high`.
        payload = self._payload("deepseek-v4.1-flash")
        payload["reasoning_effort"] = "medium"
        body, _ = normalize_body(payload)
        self.assertEqual(body["reasoning_effort"], "medium")

    def test_absent_reasoning_effort_is_not_added(self):
        body, _ = normalize_body(self._payload("deepseek-v4.1-flash"))
        self.assertNotIn("reasoning_effort", body)

    def test_client_reasoning_object_is_kept(self):
        payload = self._payload("deepseek-v4.1-flash")
        payload["reasoning"] = {"enabled": True}
        body, _ = normalize_body(payload)
        self.assertEqual(body["reasoning"], {"enabled": True})
        self.assertNotIn("reasoning_effort", body)


class ReasoningReplayCacheTests(unittest.TestCase):
    """The lane stops reasoning unless every assistant turn carries real text."""

    def setUp(self):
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

    def _payload(self, model="minimax-m3"):
        return {
            "model": model,
            "messages": [
                {"role": "user", "content": "plan"},
                {"role": "assistant", "content": "done"},
                {"role": "user", "content": "next"},
            ],
        }

    def test_cached_reasoning_is_replayed(self):
        replay.remember("minimax-m3", {"content": "done"}, "the real thought")
        body, report = normalize_body(self._payload())
        self.assertEqual(lane_messages(body)[1]["reasoning_content"], "the real thought")
        self.assertEqual(report.replayed_reasoning, 1)
        self.assertEqual(report.reasoning_placeholders, 0)

    def test_no_assistant_turn_gets_an_empty_field(self):
        body, _ = normalize_body(self._payload())
        for message in lane_messages(body):
            if message.get("role") == "assistant":
                self.assertNotEqual(message.get("reasoning_content"), "")

    def test_tool_call_message_matches_its_replay(self):
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "ls", "arguments": "{}"}}
            ],
        }
        replay.remember("deepai-cyber", message, "chose to list")
        body, _ = normalize_body(
            {
                "model": "deepai-cyber",
                "messages": [{"role": "user", "content": "list"}, dict(message)],
            }
        )
        self.assertEqual(lane_messages(body)[1]["reasoning_content"], "chose to list")

    def test_provider_prefix_does_not_split_the_cache(self):
        # The relay records with the raw body model; shaping strips `deepai/`.
        replay.remember("deepai/deepseek-v4.1-flash", {"content": "done"}, "real thought")
        body, _ = normalize_body(self._payload("deepseek-v4.1-flash"))
        self.assertEqual(lane_messages(body)[1]["reasoning_content"], "real thought")

    def test_cache_survives_a_reload(self):
        replay.remember("deepseek-v4.1-flash", {"content": "done"}, "kept")
        replay.flush()
        replay.clear()
        self.assertEqual(replay.lookup("deepseek-v4.1-flash", {"content": "done"}), "kept")


class FakeRepo:
    def __init__(self, keys):
        self._keys = keys

    def list_enabled_keys_in_order(self):
        return list(self._keys)


def call_proxy(settings, repo, payload, transport, file_resolver=None):
    app = Flask(__name__)
    with app.test_request_context(
        "/v1/chat/completions",
        method="POST",
        data=json.dumps(payload),
        content_type="application/json",
    ):
        return upstream.proxy_request(
            settings,
            repo,
            request,
            "v1/chat/completions",
            client_factory=lambda: httpx.Client(transport=transport),
            file_resolver=file_resolver,
        )


class ProxyIntegrationTests(unittest.TestCase):
    def test_proxy_forwards_a_converted_image_body(self):
        seen = {}

        def handler(req: httpx.Request) -> httpx.Response:
            seen["body"] = json.loads(req.content)
            seen["lane"] = req.headers.get("x-deepai-code-theos")
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n',
            )

        settings = make_settings()
        repo = FakeRepo([ApiKeyRecord(id=1, api_key="k1", label=None, enabled=1, created_at="now")])
        payload = {
            "model": "qwen-3.8-flash",
            "clarification": "model-agnostic fields are forwarded untouched",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "hi"},
                        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(PNG_BYTES).decode()}},
                    ],
                }
            ],
        }
        resp = call_proxy(settings, repo, payload, httpx.MockTransport(handler))
        body = b"".join(resp.response)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(lane_messages(seen["body"])[0]["content"][1]["type"], "image_url")
        self.assertEqual(seen["lane"], "9")
        # The stream terminator is added when the upstream omits it.
        self.assertIn(b"[DONE]", body)

    def test_non_chat_paths_are_not_reshaped(self):
        seen = {}
        settings = make_settings()
        repo = FakeRepo([ApiKeyRecord(id=1, api_key="k1", label=None, enabled=1, created_at="now")])

        def handler(req: httpx.Request) -> httpx.Response:
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, json={"ok": True})

        app = Flask(__name__)
        payload = {"model": "gpt-6.2-astra", "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}]}
        with app.test_request_context("/v1/responses", method="POST", data=json.dumps(payload), content_type="application/json"):
            upstream.proxy_request(
                settings, repo, request, "v1/responses", client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler))
            )
        self.assertEqual(seen["body"]["input"][0]["content"][0]["type"], "input_text")


if __name__ == "__main__":
    unittest.main()
