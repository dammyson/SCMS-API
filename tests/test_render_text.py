from app.render.engine import _drawable, _font


def test_undrawable_characters_get_plain_stand_ins():
    f = _font(40)
    assert _drawable(f, "2 – 1") == "2 - 1"
    assert _drawable(f, "North → South") == "North to South"
    assert _drawable(f, "“Reds” … ’") == '"Reds" ... \''
    # characters the font does have are kept
    assert _drawable(f, "Café · ü") == "Café · ü"
