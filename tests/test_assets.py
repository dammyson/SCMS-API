import io

from PIL import Image


def _png_with_metadata() -> bytes:
    from PIL import PngImagePlugin

    info = PngImagePlugin.PngInfo()
    info.add_text("Author", "secret-gps-and-camera-data")
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), "red").save(buf, format="PNG", pnginfo=info)
    return buf.getvalue()


def _upload(actor, data: bytes, mime="image/png", rights=None):
    r = actor.post("/assets", {"mime": mime, "size_bytes": len(data), "alt_text": "Red square",
                               "rights_scope": rights or {"license": "owned", "commercial": True,
                                                          "holder": "Demo Desk"}})
    assert r.status_code == 201, r.text
    url = r.json()["upload_url"]
    path = "/" + url.split("://", 1)[1].split("/", 1)[1]
    assert actor.client.put(path, content=data, headers={"Content-Type": mime}).status_code == 204
    return r.json()["asset"]["id"]


def test_upload_finalize_strips_metadata(editor):
    aid = _upload(editor, _png_with_metadata())
    r = editor.post(f"/assets/{aid}/finalize", {"clearance": "cleared"})
    assert r.status_code == 200, r.text
    a = r.json()
    assert a["status"] == "ready" and a["clearance"] == "cleared" and (a["width"], a["height"]) == (64, 48)
    assert a["provenance"]["metadata_stripped"]
    preview = editor.get(f"/assets/{aid}").json()["preview_url"]
    data = editor.client.get("/" + preview.split("://", 1)[1].split("/", 1)[1]).content
    assert b"secret-gps" not in data and Image.open(io.BytesIO(data)).size == (64, 48)


def test_signature_mismatch_rejected(editor):
    aid = _upload(editor, b"GIF89a" + b"0" * 100)
    r = editor.post(f"/assets/{aid}/finalize", {})
    assert r.status_code == 422 and r.json()["error"]["code"] == "ASSET_SIGNATURE_MISMATCH"


def test_clearance_needs_complete_rights(editor):
    aid = _upload(editor, _png_with_metadata(), rights={"license": "unknown"})
    r = editor.post(f"/assets/{aid}/finalize", {"clearance": "cleared"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "RIGHTS_INCOMPLETE"


def test_signed_url_tampering_rejected(editor):
    r = editor.post("/assets", {"mime": "image/png", "size_bytes": 10})
    path = "/" + r.json()["upload_url"].split("://", 1)[1].split("/", 1)[1]
    tampered = path.replace("sig=", "sig=0")
    assert editor.client.put(tampered, content=b"x").status_code == 403


def test_template_versioning(admin):
    body = {"slug": "custom_v", "name": "Custom", "category": "news",
            "field_schema": {"fields": {"headline": {"type": "string", "required": True}}},
            "render_config": {"ratios": {"1:1": [400, 400]}, "layout": [{"field": "headline", "y": 0.4}]}}
    assert admin.post("/templates", body).json()["latest_version"] == 1
    t = admin.post("/templates", body).json()
    assert t["latest_version"] == 2 and [v["version"] for v in t["versions"]] == [1, 2]
