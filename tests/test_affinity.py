"""The endpoint the Affinity script calls (fonthatch.web.affinity)."""

import http.client
import json
import shutil
import threading
from pathlib import Path
from urllib.parse import urlencode

import pytest

from fonthatch.web.server import make_server

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture()
def folder(tmp_path):
    for name in ("shapes.svg", "mixed.svg"):
        shutil.copy(FIXTURES / name, tmp_path / name)
    return tmp_path


@pytest.fixture()
def server(folder):
    srv = make_server("127.0.0.1", 0, affinity_folder=folder)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    srv.RequestHandlerClass.store.shutdown()


def _get(server, path, **params):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=120)
    url = path + ("?" + urlencode(params) if params else "")
    conn.request("GET", url, headers={"Host": f"localhost:{server.server_address[1]}"})
    res = conn.getresponse()
    data = json.loads(res.read())
    conn.close()
    return res.status, data


def _all_points(strokes):
    return [pt for stroke in strokes for pt in stroke]


def test_ping(server, folder):
    status, data = _get(server, "/api/affinity/ping")
    assert status == 200 and data["fonthatch"] is True and data["folder"] == str(folder)


def test_hatch_returns_strokes_in_user_units(server):
    status, data = _get(server, "/api/affinity/hatch", file="shapes.svg", settings=json.dumps({"fill_type": "lines"}))
    assert status == 200, data
    assert data["glyphs"] > 0 and data["hatched"]
    points = _all_points(data["hatched"])
    assert all(len(pt) == 2 for pt in points)
    assert data["viewbox"] == [0, 0, 200, 120]
    # In the SVG's own units: everything sits on its 200 x 120 page.
    assert all(-2 <= x <= 202 and -2 <= y <= 122 for x, y in points)
    # Only the text ("Hi" at x 80) is hatched; the red square at x 10..30 is
    # a shape, which is never turned into strokes.
    assert any(76 < x < 120 for x, y in points)
    assert not any(8 < x < 32 and 8 < y < 32 for x, y in points)
    assert data["contour"] == []  # merged into "hatched" unless asked otherwise


def test_dpi_sets_the_scale(server):
    # At 254 dpi, 10 user units make a millimetre: the 200 x 100 page is
    # 20 x 10 mm, and a 0.3 mm pen is 3 units wide.
    _, data = _get(server, "/api/affinity/hatch", file="mixed.svg", dpi="254", settings="{}")
    assert data["page_mm"] == pytest.approx([20, 10])
    assert data["pen_width"] == pytest.approx(3, rel=1e-3)
    _, plain = _get(server, "/api/affinity/hatch", file="mixed.svg", settings="{}")
    # The strokes stay where the text is, in the same units, whatever the dpi.
    xs = [x for x, _ in _all_points(data["hatched"])]
    plain_xs = [x for x, _ in _all_points(plain["hatched"])]
    assert min(xs) == pytest.approx(min(plain_xs), abs=1.5)
    assert max(xs) == pytest.approx(max(plain_xs), abs=1.5)


def test_separate_contour_and_colours(server):
    settings = {"contour_separate_layer": True, "color": "#112233", "contour_color": "#aa0000"}
    _, data = _get(server, "/api/affinity/hatch", file="mixed.svg", settings=json.dumps(settings))
    assert data["contour"] and data["hatched"]
    assert data["color"] == "#112233" and data["contour_color"] == "#aa0000"


def test_singleline_mode(server):
    _, data = _get(server, "/api/affinity/hatch", file="mixed.svg", settings=json.dumps({"mode": "singleline"}))
    assert data["hatched"] and data["contour"] == []


@pytest.mark.parametrize("name", ["../shapes.svg", "/etc/passwd", "sub/x.svg", "missing.svg", ""])
def test_only_files_in_the_export_folder(server, name):
    status, data = _get(server, "/api/affinity/hatch", file=name)
    assert status == 400 and "error" in data


def test_bad_settings_are_refused(server):
    status, _ = _get(server, "/api/affinity/hatch", file="shapes.svg", settings="[1]")
    assert status == 400
    status, _ = _get(server, "/api/affinity/hatch", file="shapes.svg", dpi="-3")
    assert status == 400


def test_non_svg_is_refused(server, folder):
    (folder / "notes.txt").write_text("hello")
    status, _ = _get(server, "/api/affinity/hatch", file="notes.txt")
    assert status == 400


def test_ping_creates_the_folder(tmp_path):
    folder = tmp_path / "Desktop" / "FontHatch"
    srv = make_server("127.0.0.1", 0, affinity_folder=folder)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        status, _ = _get(srv, "/api/affinity/ping")
        assert status == 200 and folder.is_dir()
    finally:
        srv.shutdown()
        srv.server_close()
        srv.RequestHandlerClass.store.shutdown()


def test_script_exports_are_deleted_once_read(server, folder):
    shutil.copy(folder / "mixed.svg", folder / "affinity-123.svg")
    status, _ = _get(server, "/api/affinity/hatch", file="affinity-123.svg")
    assert status == 200
    assert not (folder / "affinity-123.svg").exists()
    assert (folder / "mixed.svg").exists()  # not the script's: kept
