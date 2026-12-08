"""The card designed in Studio (captured in the browser) becomes the post image."""

from __future__ import annotations

import base64
import io
import uuid

from PIL import Image, PngImagePlugin

from app.db import SessionLocal
from app.models import Asset
from app.storage.base import get_storage
from tests.helpers import create_source, result_story, sync


def _png(w: int, h: int, *, with_text_chunk: bool = False) -> str:
    img = Image.new("RGB", (w, h), (11, 31, 58))
    buf = io.BytesIO()
    info = PngImagePlugin.PngInfo()
    if with_text_chunk:
        info.add_text("Author", "secret-location")
    img.save(buf, format="PNG", pnginfo=info)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _draft(admin, editor, platforms=("x", "instagram")) -> tuple[dict, str]:
    src = create_source(admin)
    sync(admin, src["id"])
    story = result_story(editor)
    r = editor.post(f"/stories/{story['id']}/drafts", {"category": "match_result", "platforms": list(platforms)})
    assert r.status_code == 202, r.text
    rev = editor.get(f"/drafts/{r.json()['draft_id']}").json()["revisions"][-1]
    tv = next(t for t in editor.get("/templates").json() if t["slug"] == "full_time_v1")["versions"][-1]["id"]
    return rev, tv


def test_studio_card_is_attached_per_platform(admin, editor):
    rev, tv = _draft(admin, editor)
    r = editor.post(f"/revisions/{rev['id']}/card", {
        "template_version_id": tv, "fields": {"home": "North City"},
        "images": {"16:9": _png(1600, 900, with_text_chunk=True), "4:5": _png(1080, 1350)}})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["attached_to_revision"] and set(out["assets"]) == {"16:9", "4:5"}
    fresh = editor.get(f"/revisions/{rev['id']}").json()
    media = {v["platform"]: v["media_asset_ids"] for v in fresh["variants"]}
    assert media["x"] == [out["assets"]["16:9"]] and media["instagram"] == [out["assets"]["4:5"]]
    with SessionLocal() as db:
        a = db.get(Asset, uuid.UUID(out["assets"]["16:9"]))
        assert a.kind == "render" and a.clearance == "cleared" and (a.width, a.height) == (1600, 900)
        assert a.provenance["renderer"] == "studio"
        stored = get_storage().get(a.object_key)
    assert b"secret-location" not in stored  # metadata stripped on re-encode


def test_studio_card_rejects_wrong_size_and_non_png(admin, editor):
    rev, tv = _draft(admin, editor)
    r = editor.post(f"/revisions/{rev['id']}/card", {"template_version_id": tv, "images": {"16:9": _png(1200, 675)}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "CARD_SIZE"
    fake = "data:image/png;base64," + base64.b64encode(b"<svg>not a png</svg>").decode()
    r = editor.post(f"/revisions/{rev['id']}/card", {"template_version_id": tv, "images": {"16:9": fake}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "CARD_INVALID"
    r = editor.post(f"/revisions/{rev['id']}/card", {"template_version_id": tv, "images": {"2:1": _png(10, 5)}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "RATIO_UNSUPPORTED"


def test_studio_card_needs_write_access_and_an_open_revision(admin, editor, viewer):
    rev, tv = _draft(admin, editor, platforms=("x",))
    body = {"template_version_id": tv, "images": {"16:9": _png(1600, 900)}}
    assert viewer.post(f"/revisions/{rev['id']}/card", body).status_code == 403
    assert editor.post(f"/revisions/{rev['id']}/submit").status_code == 200
    r = editor.post(f"/revisions/{rev['id']}/card", body)
    assert r.status_code == 409 and r.json()["error"]["code"] == "INVALID_STATE"
