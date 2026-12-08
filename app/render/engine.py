"""Deterministic graphic rendering.

* ``playwright``: Jinja2 HTML/CSS screenshot in headless Chromium with ALL network blocked
  (assets are inlined as data: URIs, which is the only "controlled asset fetch").
* ``pillow``: layout-driven renderer with no browser dependency (dev/tests, fallback).

Output is re-encoded PNG with metadata stripped.
"""

from __future__ import annotations

import base64
import io
from typing import Any

from jinja2 import Environment, StrictUndefined, select_autoescape
from PIL import Image, ImageColor, ImageDraw, ImageFont

from app.config import settings

_jinja = Environment(autoescape=select_autoescape(default=True), undefined=StrictUndefined)


class RenderError(Exception):
    pass


class _Blank(dict):
    def __missing__(self, key):
        return ""


def strip_and_encode(img: Image.Image) -> bytes:
    clean = Image.new("RGB", img.size)
    clean.paste(img.convert("RGB"))
    buf = io.BytesIO()
    clean.save(buf, format="PNG", optimize=True)  # no EXIF/text chunks are written
    return buf.getvalue()


def _font(size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # very old Pillow
        return ImageFont.load_default()


# Plain stand-ins for characters the bundled fallback font can't draw (it shows a box instead).
_PLAIN = {"\u2013": "-", "\u2014": "-", "\u2212": "-", "\u2192": "to", "\u2018": "'", "\u2019": "'",
          "\u201c": '"', "\u201d": '"', "\u2026": "...", "\u2022": "·", "\u00a0": " "}


def _drawable(font, text: str) -> str:
    """Swap or drop characters the font has no glyph for, so the image never shows tofu boxes."""
    try:
        missing = font.getmask("\uffff").tobytes()
    except Exception:  # bitmap fonts: nothing to compare against
        return "".join(_PLAIN.get(ch, ch) for ch in text)
    out = []
    for ch in text:
        if ch.isspace() or ch.isascii():
            out.append(ch)
            continue
        if font.getmask(ch).tobytes() != missing:
            out.append(ch)
        else:
            out.append(_PLAIN.get(ch, ""))
    return "".join(out)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if draw.textlength(trial, font=font) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def render_pillow(config: dict, fields: dict[str, Any], brand: dict[str, Any], size: tuple[int, int],
                  images: dict[str, bytes]) -> bytes:
    w, h = size
    colors = brand.get("colors") or {}
    bg = ImageColor.getrgb(colors.get("primary", "#0B1F3A"))
    accent = ImageColor.getrgb(colors.get("accent", "#F2C200"))
    fg = ImageColor.getrgb(colors.get("text", "#FFFFFF"))
    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, int(h * 0.88), w, h], fill=accent)
    for el in config.get("layout", []):
        if el.get("type") == "image":
            data = images.get(el["field"])
            if data:
                pic = Image.open(io.BytesIO(data)).convert("RGB")
                bw, bh = int(w * el.get("w", 0.3)), int(h * el.get("h", 0.3))
                pic.thumbnail((bw, bh))
                img.paste(pic, (int(w * el.get("x", 0)), int(h * el.get("y", 0))))
            continue
        text = el.get("text") or ""
        if "field" in el:
            text = str(fields.get(el["field"], "") or "")
        if el.get("brand"):
            text = str(brand.get(el["brand"], "") or "")
        if "{" in text:
            text = text.format_map(_Blank({k: v for k, v in fields.items() if v is not None})).strip(" →-")
        if not text:
            continue
        font = _font(max(12, int(h * el.get("size", 0.05))))
        text = _drawable(font, text)
        color = accent if el.get("color") == "accent" else (bg if el.get("color") == "bg" else fg)
        max_w = int(w * el.get("max_w", 0.9))
        y = int(h * el.get("y", 0.1))
        for line in _wrap(draw, text, font, max_w)[: el.get("max_lines", 3)]:
            tw = draw.textlength(line, font=font)
            align = el.get("align", "center")
            x = (w - tw) / 2 if align == "center" else (int(w * el.get("x", 0.05)) if align == "left"
                                                        else w - tw - int(w * el.get("x", 0.05)))
            draw.text((x, y), line, font=font, fill=color)
            y += int(font.size * 1.2) if hasattr(font, "size") else 20
    return strip_and_encode(img)


def render_html(config: dict, fields: dict[str, Any], brand: dict[str, Any], size: tuple[int, int],
                images: dict[str, bytes]) -> bytes:
    from playwright.sync_api import sync_playwright

    data_uris = {k: "data:image/png;base64," + base64.b64encode(v).decode() for k, v in images.items()}
    html = _jinja.from_string(config["html"]).render(f=fields, brand=brand, img=data_uris,
                                                     width=size[0], height=size[1])
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu", "--no-sandbox"])
        try:
            ctx = browser.new_context(viewport={"width": size[0], "height": size[1]}, java_script_enabled=False,
                                      offline=True)
            page = ctx.new_page()
            page.route("**/*", lambda route: route.continue_() if route.request.url.startswith("data:")
                       else route.abort())
            page.set_content(html, wait_until="load", timeout=15000)
            png = page.screenshot(type="png", full_page=False)
        finally:
            browser.close()
    return strip_and_encode(Image.open(io.BytesIO(png)))


def render(config: dict, fields: dict[str, Any], brand: dict[str, Any], size: tuple[int, int],
           images: dict[str, bytes]) -> bytes:
    if settings.render_engine == "playwright" and config.get("html"):
        return render_html(config, fields, brand, size, images)
    if not config.get("layout"):
        raise RenderError("template has no pillow layout")
    return render_pillow(config, fields, brand, size, images)
