"""Fill rules, output simplification, stroke ordering, render caches and the
desktop app's startup path."""

import subprocess
import sys
import threading
from pathlib import Path

import numpy as np
import pytest
import vpype
from click.testing import CliRunner
from lxml import etree

from fonthatch.cli.standalone import main as standalone_main
from fonthatch.core.geometry import combine_contours
from fonthatch.core.layers import OUTPUT_SIMPLIFY_TOLERANCE, _simplify_lines, add_text_hatched_layers
from fonthatch.core.pipeline import extract_all_outlines
from fonthatch.core.shapes import extract_shape_outlines
from fonthatch.web.server import make_server
from fonthatch.web.session import (
    RECENT_SETTINGS_KEPT,
    SessionStore,
    layer_params_from_json,
    occult_params_from_json,
    render_params_from_json,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _square(x, y, size, clockwise=False):
    pts = [(x, y), (x + size, y), (x + size, y + size), (x, y + size)]
    return pts[::-1] if clockwise else pts


# --- fill rules -----------------------------------------------------------------


def test_overlapping_contours_fill_solid_under_nonzero():
    """Variable fonts overlap a letter's strokes on purpose; even-odd turned
    every overlap into a hole."""
    geom = combine_contours([_square(0, 0, 10), _square(5, 0, 10)])
    assert geom.area == pytest.approx(150)
    assert combine_contours([_square(0, 0, 10), _square(5, 0, 10)], "evenodd").area == pytest.approx(100)


def test_counters_wound_the_other_way_stay_holes():
    geom = combine_contours([_square(0, 0, 10), _square(3, 3, 4, clockwise=True)])
    assert geom.area == pytest.approx(100 - 16)


def test_self_intersecting_star_fills_its_centre_under_nonzero():
    angles = np.radians(90 + 144 * np.arange(5))
    star = list(zip(np.cos(angles), np.sin(angles)))
    nonzero, evenodd = combine_contours([star]), combine_contours([star], "evenodd")
    assert nonzero.area > evenodd.area * 1.3


def _shape_svg(tmp_path, rule_attr):
    path = tmp_path / "rule.svg"
    d = "M0 0H10V10H0Z M5 0H15V10H5Z"
    path.write_text(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 20 20">'
        f'<g id="layer1"><path d="{d}" fill="black" {rule_attr}/></g></svg>'
    )
    return str(path)


@pytest.mark.parametrize(("rule_attr", "area"), [("", 150), ('fill-rule="evenodd"', 100), ('style="fill-rule:evenodd"', 100)])
def test_shapes_follow_their_fill_rule(tmp_path, rule_attr, area):
    [outline] = extract_shape_outlines(_shape_svg(tmp_path, rule_attr))
    assert outline.polygon.area == pytest.approx(area, rel=1e-6)


# --- output geometry --------------------------------------------------------------


def test_simplify_drops_redundant_vertices_within_tolerance():
    t = np.linspace(0, 2 * np.pi, 2000)
    circle = 50 * np.exp(1j * t)
    [simplified] = _simplify_lines([circle])
    assert len(simplified) < len(circle) / 4
    assert np.abs(np.abs(simplified) - 50).max() <= OUTPUT_SIMPLIFY_TOLERANCE + 1e-9
    assert simplified[0] == pytest.approx(simplified[-1])  # still closed


def _travel(lc):
    return sum(abs(lc[i][0] - lc[i - 1][-1]) for i in range(1, len(lc)))


def test_optimize_travel_reorders_without_changing_what_is_drawn():
    outlines = extract_all_outlines(str(FIXTURES / "mixed.svg"))
    results = {}
    for flag in (False, True):
        params = render_params_from_json({"fill_type": "lines", "optimize_travel": flag})
        doc = vpype.Document()
        _, hatched_id, _ = add_text_hatched_layers(doc, outlines, params, include_text_layer=False)
        results[flag] = doc.layers[hatched_id]
    plain, sorted_ = results[False], results[True]
    assert len(sorted_) == len(plain)
    assert sorted_.length() == pytest.approx(plain.length())
    assert _travel(sorted_) < _travel(plain)


# --- sessions: caches -------------------------------------------------------------


@pytest.fixture
def session():
    store = SessionStore()
    yield store.open("shapes.svg", (FIXTURES / "shapes.svg").read_bytes())
    store.shutdown()


EVERY_LAYER = {"1": {}, "2": {}}


def test_render_cache_keeps_only_recent_settings(session):
    occult = occult_params_from_json({})
    for i in range(RECENT_SETTINGS_KEPT + 6):
        defaults = {"pen_width": 0.2 + 0.01 * i}
        layers = layer_params_from_json(EVERY_LAYER, defaults)
        session.render(None, render_params_from_json(defaults), layers, occult, preview=True)
    assert len({key[1] for key in session.render_cache}) <= RECENT_SETTINGS_KEPT


def test_recolouring_reuses_the_hatching_and_matches_a_fresh_render(session):
    occult = occult_params_from_json({})
    base = render_params_from_json({})
    session.render(None, base, layer_params_from_json(EVERY_LAYER, {}), occult, preview=False)
    assert session.render_cache
    cached_glyphs = dict(session.render_cache)
    recoloured = render_params_from_json({"color": "#aa3300"})
    layers = layer_params_from_json(EVERY_LAYER, {"color": "#aa3300"})
    svg = session.render(None, recoloured, layers, occult, preview=False).svg
    assert session.render_cache.keys() == cached_glyphs.keys()  # nothing re-hatched

    fresh_store = SessionStore()
    try:
        fresh = fresh_store.open("shapes.svg", (FIXTURES / "shapes.svg").read_bytes())
        assert fresh.render(None, recoloured, layers, occult, preview=False).svg == svg
    finally:
        fresh_store.shutdown()
    assert 'stroke="#aa3300"' in svg


def test_closing_an_unknown_document_succeeds():
    import http.client

    srv = make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
        conn.request("POST", "/api/documents/doesnotexist/close", headers={"Host": "localhost"})
        assert conn.getresponse().status == 200
    finally:
        srv.shutdown()
        srv.server_close()
        srv.RequestHandlerClass.store.shutdown()


# --- CLI and startup ----------------------------------------------------------------


def test_cli_colours_the_generated_layers(tmp_path):
    out = tmp_path / "out.svg"
    result = CliRunner().invoke(
        standalone_main,
        [str(FIXTURES / "shapes.svg"), str(out), "--color", "#E0452B", "--contour-separate-layer", "--contour-color", "#123456"],
    )
    assert result.exit_code == 0, result.output
    label = "{http://www.inkscape.org/namespaces/inkscape}label"
    groups = [el for el in etree.parse(str(out)).getroot().iter() if el.get("id", "").startswith("fonthatch-")]
    strokes = {el.get(label).rsplit(" ", 1)[-1]: el.get("stroke") for el in groups}
    assert strokes == {"hatching": "#e0452b", "contour": "#123456"}


def test_cli_rejects_a_bad_colour(tmp_path):
    result = CliRunner().invoke(standalone_main, [str(FIXTURES / "shapes.svg"), str(tmp_path / "o.svg"), "--color", "red"])
    assert result.exit_code != 0 and "#rrggbb" in result.output


def test_desktop_entry_point_does_not_load_the_font_manager():
    """The app window goes up before matplotlib scans the installed fonts."""
    code = "import sys, fonthatch.web.desktop; print('matplotlib.font_manager' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_package_exports_still_resolve():
    import fonthatch

    assert fonthatch.process_svg.__module__ == "fonthatch.core.pipeline"
    assert "futural*" in fonthatch.HERSHEY_FONT_NAMES
    with pytest.raises(AttributeError):
        fonthatch.not_a_thing  # noqa: B018


# --- replacing a layer in place -------------------------------------------------------


def _hatch_bounds(svg_path: Path) -> tuple[float, float, float, float]:
    """Bounds, in the root's user space, of every stroke fonthatch drew —
    through every transform above them, as a renderer would place them."""
    import svgelements as se

    xs, ys = [], []

    def walk(el, matrix, inside):
        matrix = se.Matrix(el.get("transform") or "") * matrix
        inside = inside or (el.get("id") or "").startswith("fonthatch-")
        tag = etree.QName(el).localname
        if inside and tag in ("polyline", "polygon"):
            nums = [float(v) for v in el.get("points").replace(",", " ").split()]
            for x, y in zip(nums[::2], nums[1::2]):
                p = se.Point(x, y) * matrix
                xs.append(p.x)
                ys.append(p.y)
        for child in el:
            if isinstance(child.tag, str):
                walk(child, matrix, inside)

    for child in etree.parse(str(svg_path)).getroot():
        walk(child, se.Matrix(), False)
    return min(xs), min(ys), max(xs), max(ys)


def _layer_svg(path: Path, layer_transform: str, text_x: float, text_y: float) -> None:
    path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
        'width="100mm" height="50mm" viewBox="0 0 100 50">'
        f'<g inkscape:label="1" inkscape:groupmode="layer" {layer_transform}>'
        f'<text x="{text_x}" y="{text_y}" font-family="Arial" font-size="12">Ab</text></g></svg>'
    )


def test_hatching_inside_a_transformed_layer_lands_where_the_text_was(tmp_path):
    """The hatch group sits inside the (transformed) layer it replaces, so it
    must undo that transform as well as the viewBox mapping."""
    moved, plain = tmp_path / "moved.svg", tmp_path / "plain.svg"
    _layer_svg(moved, 'transform="translate(10,5) scale(1.5)"', 10, 20)
    _layer_svg(plain, "", 10 * 1.5 + 10, 20 * 1.5 + 5)  # the same spot, reached without a transform
    outputs = []
    for src in (moved, plain):
        out = tmp_path / f"out_{src.name}"
        font = "12" if src is moved else "18"
        src.write_text(src.read_text().replace('font-size="12"', f'font-size="{font}"'))
        assert CliRunner().invoke(standalone_main, [str(src), str(out), "--fill-type", "lines"]).exit_code == 0
        outputs.append(_hatch_bounds(out))
    assert outputs[0] == pytest.approx(outputs[1], abs=0.05)
