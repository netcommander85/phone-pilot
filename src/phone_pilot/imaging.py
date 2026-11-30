"""Screenshot scaling, coordinate mapping and element annotation."""

from __future__ import annotations

import io
import math
import struct
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFont


@dataclass(frozen=True)
class Frame:
    """Maps between device pixels and the (smaller) screenshot pixels Claude sees."""

    device_w: int
    device_h: int
    shot_w: int
    shot_h: int

    def to_device(self, x: float, y: float) -> tuple[int, int]:
        dx = round(x * self.device_w / self.shot_w)
        dy = round(y * self.device_h / self.shot_h)
        return min(max(dx, 0), self.device_w - 1), min(max(dy, 0), self.device_h - 1)

    def to_shot(self, x: float, y: float) -> tuple[int, int]:
        return round(x * self.shot_w / self.device_w), round(y * self.shot_h / self.device_h)

    def contains_shot(self, x: float, y: float) -> bool:
        return 0 <= x <= self.shot_w and 0 <= y <= self.shot_h


def frame_for(device_w: int, device_h: int, max_edge: int, max_pixels: int) -> Frame:
    scale = min(1.0, max_edge / max(device_w, device_h), math.sqrt(max_pixels / (device_w * device_h)))
    return Frame(device_w, device_h, max(1, round(device_w * scale)), max(1, round(device_h * scale)))


def png_size(data: bytes) -> tuple[int, int]:
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        with Image.open(io.BytesIO(data)) as img:
            return img.size
    return struct.unpack(">II", data[16:24])


@dataclass
class Rendered:
    data: bytes
    mime: str
    blank: bool  # the whole image is a single dark colour (screen off or app blocks capture)


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow without FreeType sizing
        return ImageFont.load_default()


def render(
    png: bytes,
    frame: Frame,
    fmt: str = "jpeg",
    quality: int = 80,
    boxes: list[tuple[int, tuple[int, int, int, int]]] | None = None,
    max_bytes: int = 0,
) -> Rendered:
    """Scale the raw screenshot to the frame and optionally draw numbered element boxes.

    `boxes` holds (index, (left, top, right, bottom)) in screenshot pixels. With `max_bytes`, JPEG
    quality is lowered until the image fits; the result can still be larger, and the caller then
    retries with a smaller frame.
    """
    with Image.open(io.BytesIO(png)) as src:
        img = src.convert("RGB")
    lo, hi = img.convert("L").getextrema()
    blank = hi - lo < 8 and hi < 40
    if img.size != (frame.shot_w, frame.shot_h):
        img = img.resize((frame.shot_w, frame.shot_h), Image.LANCZOS)
    if boxes:
        draw = ImageDraw.Draw(img)
        font = _font(13)
        for index, (left, top, right, bottom) in boxes:
            draw.rectangle((left, top, right, bottom), outline=(255, 0, 170), width=2)
            label = str(index)
            tl, tt, tr, tb = draw.textbbox((0, 0), label, font=font)
            w, h = tr - tl + 6, tb - tt + 4
            x0, y0 = max(0, left), max(0, top - h if top - h >= 0 else top)
            draw.rectangle((x0, y0, x0 + w, y0 + h), fill=(255, 0, 170))
            draw.text((x0 + 3 - tl, y0 + 2 - tt), label, fill=(255, 255, 255), font=font)
    if fmt == "png":
        out = io.BytesIO()
        img.save(out, format="PNG", optimize=True)
        if not max_bytes or out.tell() <= max_bytes:
            return Rendered(out.getvalue(), "image/png", blank)
    # JPEG, stepping quality down until it fits the byte budget (if there is one).
    data = b""
    for q in [quality] + [q for q in (65, 55, 45, 35) if q < quality]:
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=q, optimize=True)
        data = out.getvalue()
        if not max_bytes or len(data) <= max_bytes:
            break
    return Rendered(data, "image/jpeg", blank)
