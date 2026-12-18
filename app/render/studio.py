"""Draw a story's card with the newsroom app's own designs (the SportFlux templates), headless.

The designs live in the web app (React components), not here. ``CARD_DESIGNS_DIR`` points at the
app's production build (its ``dist`` folder); Chromium loads the app's ``/render`` page from those
files under a private origin, asks it which card suits the story (the same pick Studio makes for a
new draft), and screenshots the card at each platform's size. Every other request is refused, so a
card can't reach the network.
"""
from __future__ import annotations

import io
import json
import mimetypes
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from PIL import Image

from app.config import settings

ORIGIN = "http://cards.invalid"
# Size each design is drawn at in the app, and the size posted (as Studio sends it).
NATIVE_SIZES = {"1:1": (1080, 1080), "4:5": (1080, 1350), "16:9": (1200, 675)}
POST_SIZES = {"1:1": (1080, 1080), "4:5": (1080, 1350), "16:9": (1600, 900)}
TIMEOUT_MS = 20000


class CardError(Exception):
    """The card couldn't be drawn; the message says why, for a person to read."""


def designs_dir() -> Path | None:
    raw = (settings.card_designs_dir or "").strip()
    if not raw:
        return None
    root = Path(raw).expanduser().resolve()
    return root if (root / "index.html").is_file() else None


def available() -> bool:
    return designs_dir() is not None


def _serve(root: Path):
    index = root / "index.html"

    def handle(route) -> None:
        url = route.request.url
        if not url.startswith(ORIGIN + "/"):
            return route.abort()
        path = urlparse(url).path
        if path.startswith("/api/"):
            return route.fulfill(status=404, content_type="application/json", body="{}")
        target = (root / path.lstrip("/")).resolve()
        if target.is_file() and target.is_relative_to(root):
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            return route.fulfill(status=200, content_type=ctype, body=target.read_bytes())
        if Path(path).suffix:  # a missing asset, not an app route
            return route.fulfill(status=404, body="")
        return route.fulfill(status=200, content_type="text/html", body=index.read_bytes())

    return handle


def _page(browser, root: Path, viewport: tuple[int, int], scale: float):
    ctx = browser.new_context(viewport={"width": viewport[0], "height": viewport[1]}, device_scale_factor=scale)
    ctx.route("**/*", _serve(root))
    page = ctx.new_page()
    page.set_default_timeout(TIMEOUT_MS)
    return ctx, page


def draw_cards(story: dict[str, Any], headline: str, brand: dict[str, Any] | None,
               ratios: list[str]) -> tuple[str, dict[str, str], dict[str, bytes]]:
    """Pick the card for ``story`` and draw it at each ratio.

    ``story`` is ``{"created_at": iso, "claims": [...]}`` in the API's claim shape. Returns the
    app's template id (e.g. ``sf_breaking``), the fields drawn, and one PNG per ratio at its
    posted size. Raises :class:`CardError` when it can't.
    """
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    root = designs_dir()
    if root is None:
        raise CardError("CARD_DESIGNS_DIR is not set to the web app's build folder.")
    bad = [r for r in ratios if r not in NATIVE_SIZES]
    if bad:
        raise CardError(f"No card size for {bad}.")
    brand_q = json.dumps(brand) if brand else None
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--disable-gpu", "--no-sandbox"])
            try:
                ctx, page = _page(browser, root, (1080, 1080), 1)
                page.goto(f"{ORIGIN}/render/sf_breaking")
                page.wait_for_function("() => typeof window.__autoCard === 'function'")
                pick = page.evaluate("([s, h]) => window.__autoCard(s, h)", [story, headline])
                ctx.close()
                if pick.get("missing"):
                    raise CardError(f"The {pick['templateId']} card needs {', '.join(pick['missing'])}.")
                template_id, fields = pick["templateId"], pick["fields"]
                images: dict[str, bytes] = {}
                for ratio in ratios:
                    native, out = NATIVE_SIZES[ratio], POST_SIZES[ratio]
                    ctx, page = _page(browser, root, native, out[0] / native[0])
                    q = {"ratio": ratio, "data": json.dumps(fields)}
                    if brand_q:
                        q["brand"] = brand_q
                    page.goto(f"{ORIGIN}/render/{template_id}?{urlencode(q)}")
                    page.wait_for_selector("html[data-render-ready='true']", state="attached")
                    page.wait_for_function("() => document.fonts.status === 'loaded'")
                    card = page.locator("main > :last-child")
                    png = card.screenshot(type="png", animations="disabled")
                    ctx.close()
                    img = Image.open(io.BytesIO(png))
                    if img.size != out:  # sub-pixel rounding at non-integer scales
                        img = img.convert("RGB").resize(out, Image.LANCZOS)
                        buf = io.BytesIO()
                        img.save(buf, format="PNG")
                        png = buf.getvalue()
                    images[ratio] = png
            finally:
                browser.close()
    except PlaywrightError as e:
        raise CardError(f"The browser couldn't draw the card: {str(e).splitlines()[0]}") from e
    return template_id, fields, images
