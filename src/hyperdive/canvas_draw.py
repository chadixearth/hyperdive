"""Deterministic declarative vector canvas renderer & Win32 CF_DIB bitmap encoder.

Implements the UFO2 / UI-TARS-2 hybrid GUI+programmatic insight: instead of forcing a
realtime reflex LLM to eyeball dozens of noisy mouse drags for chessboards, diagrams,
or illustrations, the model emits a compact, safe JSON vector spec (zero eval/exec).
HyperDive renders crisp anti-aliased art via Pillow in <15ms and pastes it straight
into Paint / Figma / Word / Slack via native Win32 CF_DIB clipboard + Ctrl+V.
"""

from __future__ import annotations

import io
import math
from typing import Any, Mapping, Sequence

from PIL import Image, ImageDraw, ImageFont

MAX_CANVAS_W = 1600
MAX_CANVAS_H = 1200


def _clamp_int(val: Any, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(hi, int(round(float(val)))))
    except (TypeError, ValueError):
        return default


def _parse_color(val: Any, default: str | None = None) -> str | None:
    if val is None or val == "":
        return default
    s = str(val).strip()
    return s if s else default


def _parse_points(raw: Any, w: int, h: int) -> list[tuple[int, int]]:
    pts: list[tuple[int, int]] = []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return pts
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            pts.append((_clamp_int(item[0], -w, w * 2, 0), _clamp_int(item[1], -h, h * 2, 0)))
        elif isinstance(item, Mapping) and "x" in item and "y" in item:
            pts.append((_clamp_int(item["x"], -w, w * 2, 0), _clamp_int(item["y"], -h, h * 2, 0)))
    return pts


def _draw_checkerboard(draw: ImageDraw.ImageDraw, el: Mapping[str, Any], w: int, h: int) -> None:
    rows = _clamp_int(el.get("rows", 8), 2, 24, 8)
    cols = _clamp_int(el.get("cols", 8), 2, 24, 8)
    size = _clamp_int(el.get("size", min(w, h) - 100), 64, min(w, h), min(w, h) - 100)
    bw = _clamp_int(el.get("w", el.get("width", size)), 64, w, size)
    bh = _clamp_int(el.get("h", el.get("height", size)), 64, h, size)
    x0 = _clamp_int(el.get("x", (w - bw) // 2), 0, max(0, w - 10), (w - bw) // 2)
    y0 = _clamp_int(el.get("y", (h - bh) // 2), 0, max(0, h - 10), (h - bh) // 2)
    light = _parse_color(el.get("light"), "#f0d9b5") or "#f0d9b5"
    dark = _parse_color(el.get("dark"), "#b58863") or "#b58863"
    border = _parse_color(el.get("border"), "#3e2723") or "#3e2723"
    show_labels = bool(el.get("labels", True))

    # Crisp outer frame
    pad = 22 if show_labels else 8
    draw.rectangle(
        [max(0, x0 - pad), max(0, y0 - pad), min(w - 1, x0 + bw + pad), min(h - 1, y0 + bh + pad)],
        fill=border,
    )

    cell_w = bw / float(cols)
    cell_h = bh / float(rows)
    for r in range(rows):
        for c in range(cols):
            cx1 = int(round(x0 + c * cell_w))
            cy1 = int(round(y0 + r * cell_h))
            cx2 = int(round(x0 + (c + 1) * cell_w))
            cy2 = int(round(y0 + (r + 1) * cell_h))
            color = light if (r + c) % 2 == 0 else dark
            draw.rectangle([cx1, cy1, cx2, cy2], fill=color, outline=border, width=1)

    if show_labels and rows == 8 and cols == 8:
        files = "abcdefgh"
        for c in range(cols):
            lx = int(round(x0 + (c + 0.5) * cell_w)) - 3
            draw.text((lx, min(h - 16, y0 + bh + 5)), files[c], fill="#f8f5f0")
        for r in range(rows):
            ly = int(round(y0 + (r + 0.5) * cell_h)) - 6
            draw.text((max(2, x0 - 15), ly), str(rows - r), fill="#f8f5f0")


def render_vector_scene(spec: Mapping[str, Any]) -> Image.Image:
    """Render a declarative JSON vector spec into a crisp RGB Pillow Image (zero eval/exec)."""
    width = _clamp_int(spec.get("width", 800), 64, MAX_CANVAS_W, 800)
    height = _clamp_int(spec.get("height", 600), 64, MAX_CANVAS_H, 600)
    bg = _parse_color(spec.get("bg", spec.get("background")), "#ffffff") or "#ffffff"

    img = Image.new("RGB", (width, height), color=bg)
    draw = ImageDraw.Draw(img)

    elements = spec.get("elements") or []
    if not isinstance(elements, list):
        return img

    for raw in elements[:200]:
        if not isinstance(raw, Mapping):
            continue
        kind = str(raw.get("type", raw.get("shape", ""))).strip().lower()
        stroke_w = _clamp_int(raw.get("width", raw.get("stroke_width", 3)), 1, 40, 3)

        if kind in ("checkerboard", "chessboard", "grid"):
            _draw_checkerboard(draw, raw, width, height)

        elif kind in ("rect", "rectangle", "box"):
            x = _clamp_int(raw.get("x", 0), -width, width * 2, 0)
            y = _clamp_int(raw.get("y", 0), -height, height * 2, 0)
            rw = _clamp_int(raw.get("w", raw.get("width_px", 100)), 1, width * 2, 100)
            rh = _clamp_int(raw.get("h", raw.get("height_px", 100)), 1, height * 2, 100)
            fill = _parse_color(raw.get("fill"))
            outline = _parse_color(raw.get("outline", raw.get("color")), "#111111" if fill is None else None)
            draw.rectangle([x, y, x + rw, y + rh], fill=fill, outline=outline, width=stroke_w)

        elif kind == "circle":
            cx = _clamp_int(raw.get("cx", raw.get("x", width // 2)), -width, width * 2, width // 2)
            cy = _clamp_int(raw.get("cy", raw.get("y", height // 2)), -height, height * 2, height // 2)
            r = _clamp_int(raw.get("r", raw.get("radius", 40)), 1, max(width, height), 40)
            fill = _parse_color(raw.get("fill"))
            outline = _parse_color(raw.get("outline", raw.get("color")), "#111111")
            draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=fill, outline=outline, width=stroke_w)

        elif kind == "ellipse":
            x = _clamp_int(raw.get("x", 0), -width, width * 2, 0)
            y = _clamp_int(raw.get("y", 0), -height, height * 2, 0)
            ew = _clamp_int(raw.get("w", 100), 2, width * 2, 100)
            eh = _clamp_int(raw.get("h", 60), 2, height * 2, 60)
            fill = _parse_color(raw.get("fill"))
            outline = _parse_color(raw.get("outline", raw.get("color")), "#111111")
            draw.ellipse([x, y, x + ew, y + eh], fill=fill, outline=outline, width=stroke_w)

        elif kind in ("line", "polyline"):
            pts = _parse_points(raw.get("points"), width, height)
            if not pts and raw.get("x1") is not None and raw.get("y1") is not None and raw.get("x2") is not None and raw.get("y2") is not None:
                pts = [
                    (_clamp_int(raw["x1"], -width, width * 2, 0), _clamp_int(raw["y1"], -height, height * 2, 0)),
                    (_clamp_int(raw["x2"], -width, width * 2, 0), _clamp_int(raw["y2"], -height, height * 2, 0)),
                ]
            if len(pts) >= 2:
                color = _parse_color(raw.get("color", raw.get("outline")), "#111111") or "#111111"
                draw.line(pts, fill=color, width=stroke_w, joint="curve")

        elif kind == "polygon":
            pts = _parse_points(raw.get("points"), width, height)
            if len(pts) >= 3:
                fill = _parse_color(raw.get("fill"))
                outline = _parse_color(raw.get("outline", raw.get("color")), "#111111")
                draw.polygon(pts, fill=fill, outline=outline)

        elif kind in ("arc", "smile"):
            if raw.get("cx") is not None and raw.get("cy") is not None:
                cx = _clamp_int(raw["cx"], -width, width * 2, width // 2)
                cy = _clamp_int(raw["cy"], -height, height * 2, height // 2)
                r = _clamp_int(raw.get("r", raw.get("radius", 24)), 2, max(width, height), 24)
                bbox = [cx - r, cy - r, cx + r, cy + r]
            else:
                x = _clamp_int(raw.get("x", 0), -width, width * 2, 0)
                y = _clamp_int(raw.get("y", 0), -height, height * 2, 0)
                aw = _clamp_int(raw.get("w", 50), 2, width * 2, 50)
                ah = _clamp_int(raw.get("h", 30), 2, height * 2, 30)
                bbox = [x, y, x + aw, y + ah]
            start = float(raw.get("start", 15))
            end = float(raw.get("end", 165))
            color = _parse_color(raw.get("color", raw.get("outline")), "#111111") or "#111111"
            draw.arc(bbox, start=start, end=end, fill=color, width=stroke_w)

        elif kind == "text":
            tx = _clamp_int(raw.get("x", 20), 0, width, 20)
            ty = _clamp_int(raw.get("y", 20), 0, height, 20)
            txt = str(raw.get("text", ""))[:120]
            color = _parse_color(raw.get("color", raw.get("fill")), "#111111") or "#111111"
            if txt:
                try:
                    size = _clamp_int(raw.get("size", 20), 10, 96, 20)
                    font = ImageFont.truetype("segoeui.ttf", size)
                except Exception:
                    font = ImageFont.load_default()
                draw.text((tx, ty), txt, fill=color, font=font)

    return img


def image_to_cf_dib(img: Image.Image) -> bytes:
    """Encode an RGB Pillow Image as Windows CF_DIB bytes (BMP minus the 14-byte BITMAPFILEHEADER)."""
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="BMP")
    bmp_bytes = buf.getvalue()
    if len(bmp_bytes) <= 14 or bmp_bytes[:2] != b"BM":
        raise ValueError("Failed to encode BMP/CF_DIB buffer")
    return bmp_bytes[14:]


def image_to_png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    return buf.getvalue()
