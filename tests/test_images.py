"""Tests for image sizing: header parsing, downscaling and the dimension note.

Pillow is optional in production, so the tests that need it skip when it is missing —
the parsing, no-op and fallback paths never do.
"""

from __future__ import annotations

import base64
import io
import struct
import unittest
import zlib
from unittest import mock

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # Pillow is optional: skip the suite instead of failing import
    Image = ImageDraw = ImageFont = None

from src.proxy import images


def _png(size, colour=(20, 40, 90)):
    width, height = size
    image = Image.new("RGB", (width, height), colour)
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _jpeg(size, colour=(120, 80, 40)):
    width, height = size
    image = Image.new("RGB", (width, height), colour)
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=95)
    return buffer.getvalue()


def _screenshot(size=(2400, 1350)):
    """Anti-aliased text on a light background: what a coding agent actually sends."""
    width, height = size
    image = Image.new("RGB", (width, height), (248, 248, 250))
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.load_default(size=13)
    except Exception:  # older Pillow
        font = ImageFont.load_default()
    line = "def _apply_image_budgets(slots, settings, report):  # 0123456789 abcdefghij"
    for index, top in enumerate(range(4, height - 16, 15)):
        draw.text((16, top), f"{line} {index}", font=font, fill=(32, 32, 36))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _tiny_png(size=(320, 160)):
    width, height = size
    raw = bytearray()
    for _ in range(height):
        raw.append(0)
        raw += bytes([10, 20, 30]) * width

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b"")


_requires_pillow = unittest.skipIf(Image is None, "Pillow is not installed")


@_requires_pillow
class DimensionTests(unittest.TestCase):
    def test_png_dimensions(self) -> None:
        self.assertEqual(images.image_dimensions(_png((800, 600))), (800, 600))

    def test_jpeg_dimensions(self) -> None:
        self.assertEqual(images.image_dimensions(_jpeg((1024, 768))), (1024, 768))

    def test_gif_dimensions(self) -> None:
        self.assertEqual(images.image_dimensions(b"GIF89a" + struct.pack("<HH", 120, 90) + b"\x00" * 16), (120, 90))

    def test_webp_dimensions(self) -> None:
        buffer = io.BytesIO()
        Image.new("RGB", (640, 480)).save(buffer, "WEBP")
        self.assertEqual(images.image_dimensions(buffer.getvalue()), (640, 480))

    def test_unknown_bytes_have_no_size(self) -> None:
        self.assertIsNone(images.image_dimensions(b"not an image at all"))
        self.assertIsNone(images.image_dimensions(b""))

    def test_dimension_note_matches_the_client_wording(self) -> None:
        note = images.dimension_note((2560, 1440), (1687, 949))
        self.assertEqual(
            note,
            "[Image: original 2560x1440, displayed at 1687x949. "
            "Multiply coordinates by 1.52 to map to original image.]",
        )


@_requires_pillow
class ShrinkTests(unittest.TestCase):
    def setUp(self) -> None:
        images.reset()
        if not images.available():
            self.skipTest("Pillow is not installed")

    def tearDown(self) -> None:
        images.reset()

    def test_small_image_is_left_alone(self) -> None:
        # Under the pixel and byte budgets: nothing is re-encoded, nothing is returned.
        self.assertIsNone(images.shrink(_tiny_png(), "image/png", max_pixels=1_600_000))

    def test_large_pixels_are_scaled_to_the_budget(self) -> None:
        result = images.shrink(_png((3000, 2000)), "image/png")
        self.assertIsNotNone(result)
        width, height = result["size"]
        self.assertLessEqual(width * height, images.DEFAULT_MAX_PIXELS * 1.02)
        self.assertEqual(result["original_size"], (3000, 2000))
        self.assertIn("original 3000x2000", result["note"])

    def test_low_detail_budget_is_half_a_megapixel(self) -> None:
        result = images.shrink(_png((2560, 1440)), "image/png", max_pixels=images.LOW_DETAIL_MAX_PIXELS)
        width, height = result["size"]
        self.assertLessEqual(width * height, images.LOW_DETAIL_MAX_PIXELS * 1.02)

    def test_byte_cap_is_honoured(self) -> None:
        # A big screenshot shrinks under a byte cap it cannot meet at full size.
        result = images.shrink(_screenshot(), "image/png", max_bytes=120_000)
        self.assertIsNotNone(result)
        self.assertLessEqual(len(result["data"]), 120_000)

    def test_screenshot_keeps_a_lossless_or_small_encoding(self) -> None:
        result = images.shrink(_screenshot((2000, 1100)), "image/png")
        self.assertIn(result["media_type"], {"image/png", "image/jpeg"})
        self.assertLess(len(result["data"]), len(_screenshot((2000, 1100))))

    def test_unknown_format_is_forwarded(self) -> None:
        self.assertIsNone(images.shrink(b"\x00" * 64, "image/png"))

    def test_result_is_cached(self) -> None:
        raw = _png((3000, 2000))
        first = images.shrink(raw, "image/png")
        with mock.patch.object(images, "_encode", side_effect=AssertionError("re-encoded")):
            second = images.shrink(raw, "image/png")
        self.assertIs(second, first)

    def test_missing_pillow_is_not_fatal(self) -> None:
        images.reset()
        with mock.patch.object(images, "_pillow", return_value=None):
            self.assertIsNone(images.shrink(_png((3000, 2000)), "image/png"))
            self.assertFalse(images.available())
