"""Image bytes: send the lane the pixels it actually uses.

Measured against the lane (upstream measurement; unverified offline), with an attested session and the prompt
cache defeated:

* The prompt cost of an image grows with pixel area up to a plateau of roughly 1.6 MP
  and then stops: 1024x1024 costs +468 tokens, 1600x1000 +778, 2000x1250 +778,
  3000x2000 +793 and 4000x3000 +817. Everything above the plateau is thrown away
  upstream.
* Upload time never plateaus: the same pixels as a 5.6 MB body take ~1.7 s longer to
  reach the upstream than as a 42 KB body (~3 MB/s).

So a 12 MP photo pays for pixels the model never sees. This module scales an image to
the plateau — or, for `detail: "low"`, to OpenAI's 512x512 budget — and leaves the
dimensions in a text note the way the desktop client does, so coordinates still map
back to the original. Encoding only happens when Pillow is installed; without it the
image is forwarded untouched.

Pure parsing (dimensions) has no dependency so the hot path can decide cheaply.
"""

from __future__ import annotations

import hashlib
import io
import math
import struct
import threading
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple

# Where the lane's token cost stops growing, in pixels: 1024 tokens x (14*3)^2 px,
# straight from the desktop client's tokeniser constants.
DEFAULT_MAX_PIXELS = 1024 * (14 * 3) ** 2
# Above this, decoding the source costs more than any resize could save.
MAX_SOURCE_PIXELS = 40_000_000
# `detail: "low"` means "you may lose detail": half a megapixel is plenty for layout,
# and it costs a fraction of the tokens (area is what the lane charges for).
LOW_DETAIL_MAX_PIXELS = 512 * 512
# Long-side safety net for extreme aspect ratios (the client's request cap is 3000).
DEFAULT_MAX_DIMENSION = 3000
JPEG_QUALITY = 85

# The same history image is re-sent on every turn of a conversation, so a resize is
# remembered instead of recomputed (a 12 MP photo costs ~250 ms to scale).
_CACHE_LIMIT = 64
_CACHE: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_CACHE_LOCK = threading.Lock()

# Pillow is optional: parsing below never needs it.
_PIL: Optional[Tuple[Any, Any, Any]] = None
_PIL_TRIED = False


def _pillow() -> Optional[Tuple[Any, Any, Any]]:
    """Pillow's (Image, ImageOps, UnidentifiedImageError), or None when absent."""
    global _PIL, _PIL_TRIED
    if _PIL_TRIED:
        return _PIL
    _PIL_TRIED = True
    try:  # pragma: no cover - depends on the install
        from PIL import Image, ImageOps
        from PIL import UnidentifiedImageError

        _PIL = (Image, ImageOps, UnidentifiedImageError)
    except Exception:  # pragma: no cover - depends on the install
        _PIL = None
    return _PIL


def available() -> bool:
    """True when images can actually be re-encoded here."""
    return _pillow() is not None


def reset() -> None:
    """Forget the import attempt and the resize cache (tests)."""
    global _PIL, _PIL_TRIED
    _PIL = None
    _PIL_TRIED = False
    with _CACHE_LOCK:
        _CACHE.clear()


def _jpeg_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    index = 2
    end = len(data)
    while index < end - 9:
        if data[index] != 0xFF:
            return None
        marker = data[index + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        length = struct.unpack(">H", data[index + 2 : index + 4])[0]
        if marker in {
            0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
        }:
            height, width = struct.unpack(">HH", data[index + 5 : index + 9])
            return (width, height) if width and height else None
        index += 2 + max(length, 2)
    return None


def _webp_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    kind = data[12:16]
    if kind == b"VP8X":
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        return width, height
    if kind == b"VP8 ":
        if data[23:26] != b"\x9d\x01\x2a":
            return None
        width, height = struct.unpack("<HH", data[26:30])
        return width & 0x3FFF, height & 0x3FFF
    if kind == b"VP8L":
        if data[20] != 0x2F:
            return None
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    return None


def image_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    """Width and height from the image header, or None for unknown formats."""
    if len(data) < 24:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        width, height = struct.unpack(">II", data[16:24])
        return (width, height) if width and height else None
    if data[:6] in (b"GIF87a", b"GIF89a"):
        width, height = struct.unpack("<HH", data[6:10])
        return (width, height) if width and height else None
    if data[:2] == b"\xff\xd8":
        return _jpeg_dimensions(data)
    if data[:4] == b"RIFF":
        return _webp_dimensions(data)
    return None


def dimension_note(original: Tuple[int, int], displayed: Tuple[int, int]) -> str:
    """The desktop client's own mapping hint, so coordinates survive a rescale."""
    scale = original[0] / displayed[0] if displayed[0] else 1.0
    return (
        f"[Image: original {original[0]}x{original[1]}, displayed at "
        f"{displayed[0]}x{displayed[1]}. Multiply coordinates by {scale:.2f} "
        f"to map to original image.]"
    )


def _target_size(
    size: Tuple[int, int], max_pixels: int, max_dimension: int
) -> Optional[Tuple[int, int]]:
    """The size to scale down to, or None when the image is already small enough."""
    width, height = size
    area = width * height
    scale = 1.0
    if max_pixels and area > max_pixels:
        scale = math.sqrt(max_pixels / area)
    if max_dimension and max(width, height) * scale > max_dimension:
        scale = min(scale, max_dimension / max(width, height))
    if scale >= 0.999:
        return None
    return max(1, round(width * scale)), max(1, round(height * scale))


def _encode(
    image: Any, max_bytes: Optional[int], lossless_source: bool
) -> Optional[Tuple[bytes, str]]:
    """Encode a resized image, preferring PNG for text and JPEG for photographs.

    PNG keeps letter forms crisp, which is what a screenshot is read for; it is only
    abandoned when it is much bigger than JPEG (photos, gradients) or cannot fit the
    byte cap. JPEG steps its quality down until it fits.
    """
    Image = _pillow()[0] if _pillow() else None
    if Image is None:  # pragma: no cover - guarded by the caller
        return None

    has_alpha = image.mode in {"RGBA", "LA", "PA"} or (
        image.mode == "P" and "transparency" in image.info
    )

    def to_png() -> bytes:
        buffer = io.BytesIO()
        image.save(buffer, format="PNG", compress_level=6)
        return buffer.getvalue()

    def to_jpeg(quality: int) -> bytes:
        buffer = io.BytesIO()
        frame = image
        if has_alpha or frame.mode not in {"RGB", "L"}:
            frame = image.convert("RGBA")
            backdrop = Image.new("RGB", frame.size, (255, 255, 255))
            backdrop.paste(frame, mask=frame.split()[-1])
            frame = backdrop
        frame.save(buffer, format="JPEG", quality=quality, optimize=True)
        return buffer.getvalue()

    def fits(payload: bytes) -> bool:
        return max_bytes is None or len(payload) <= max_bytes

    # Only a flat image (solid UI chrome, a terminal, a chart) is worth a lossless
    # encode; gradients and photographs are smaller as JPEG and PNG is slow to write.
    try:
        flat = image.convert("RGB").getcolors(256) is not None
    except Exception:  # pragma: no cover - exotic modes
        flat = False
    png = to_png() if (lossless_source and flat) else None
    jpegs = []
    # The ladder must reach low enough to actually meet a 120 KB cap on a dense
    # screenshot, or the cap becomes advisory.
    for quality in (JPEG_QUALITY, 75, 65, 55, 45, 35, 25):
        payload = to_jpeg(quality)
        jpegs.append(payload)
        if fits(payload):
            break

    if png is not None and fits(png):
        best_jpeg = jpegs[0] if jpegs else None
        # Keep the lossless version unless it is more than twice the JPEG it replaces.
        if best_jpeg is None or len(png) <= 2 * len(best_jpeg):
            return png, "image/png"
    fitting = [payload for payload in jpegs if fits(payload)]
    if fitting:
        return min(fitting, key=len), "image/jpeg"
    if png is not None and fits(png):
        return png, "image/png"
    # Nothing reaches the cap. Return the smallest encode anyway: the caller's budget
    # pass decides whether that is still too large to send, and dropping the image
    # here would lose a screenshot the lane could have accepted.
    smallest = min(
        (p for p in [png, *jpegs] if p is not None), key=len, default=None
    )
    if smallest is None:
        return None
    return smallest, ("image/png" if smallest is png else "image/jpeg")


def shrink(
    data: bytes,
    media_type: str,
    max_pixels: int = DEFAULT_MAX_PIXELS,
    max_bytes: Optional[int] = None,
    max_dimension: int = DEFAULT_MAX_DIMENSION,
) -> Optional[Dict[str, Any]]:
    """Scale an image down to the lane's plateau (and under `max_bytes` when given).

    Returns `{"data", "media_type", "size", "original_size", "note"}` when something
    changed, or None when the image is left alone (already small, unknown format, or
    Pillow missing). Never raises: a broken image is forwarded untouched.
    """
    original = image_dimensions(data)
    if original is None:
        return None
    # Refuse a decompression bomb before Pillow decodes the raster: a 12000x12000
    # PNG is 144 MP and would allocate ~430 MB just to be shrunk back down.
    if original[0] * original[1] > MAX_SOURCE_PIXELS:
        return None
    target = _target_size(original, max_pixels, max_dimension)
    oversized = max_bytes is not None and len(data) > max_bytes
    if target is None and not oversized:
        return None
    if _pillow() is None:  # pragma: no cover - depends on the install
        return None

    cache_key = (
        f"{hashlib.sha256(data).hexdigest()[:16]}:{max_pixels}:{max_bytes}:"
        f"{max_dimension}:{media_type}"
    )
    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
        if cached is not None:
            _CACHE.move_to_end(cache_key)
            return cached

    Image, ImageOps, UnidentifiedImageError = _pillow()
    try:
        with Image.open(io.BytesIO(data)) as opened:
            image = ImageOps.exif_transpose(opened)
            # EXIF rotation can change which side is long: recompute from the real size.
            target = _target_size(image.size, max_pixels, max_dimension)
            if target is not None:
                image = image.resize(target, Image.LANCZOS)
            displayed = image.size
            lossless = (media_type or "").lower() not in {"image/jpeg", "image/jpg"}
            encoded = _encode(image, max_bytes, lossless)
    except (UnidentifiedImageError, OSError, ValueError):
        return None
    except Exception:
        # `DecompressionBombError` and `MemoryError` are not ValueError subclasses, and
        # the documented contract is that a broken image is forwarded untouched.
        return None
    if encoded is None:
        return None

    payload, encoded_type = encoded
    # A re-encode that grows the image is not worth the change.
    if len(payload) >= len(data):
        return None
    result = {
        "data": payload,
        "media_type": encoded_type,
        "size": displayed,
        "original_size": original,
        "note": dimension_note(original, displayed),
    }
    with _CACHE_LOCK:
        _CACHE[cache_key] = result
        while len(_CACHE) > _CACHE_LIMIT:
            _CACHE.popitem(last=False)
    return result
