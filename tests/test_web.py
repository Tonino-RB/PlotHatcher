"""The browser UI's HTTP API (fonthatch.web), exercised over a real socket."""

import http.client
import json
import threading
from pathlib import Path

import pytest
from lxml import etree

from fonthatch.cli.standalone import main as standalone_main
from fonthatch.web.server import make_server
from fonthatch.web.session import PX_PER_MM, BadRequest, render_params_from_json, validate_svg_bytes

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def server():
    srv = make_server("127.0.0.1", 0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    srv.RequestHandlerClass.store.shutdown()


def _request(server, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=120)
    headers = {"Host": f"localhost:{server.server_address[1]}", **(headers or {})}
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=body, headers=headers)
    res = conn.getresponse()
    data = res.read()
    conn.close()
    return res.status, res.getheader("Content-Type") or "", data


def _open(server, fixture="shapes.svg"):
    status, _, data = _request(server, "POST", f"/api/documents?name={fixture}", (FIXTURES / fixture).read_bytes())
    assert status == 201, data
    return json.loads(data)


def test_index_and_meta(server):
    status, ctype, data = _request(server, "GET", "/")
    assert status == 200 and "text/html" in ctype and b"FontHatch" in data
    status, _, data = _request(server, "GET", "/api/meta")
    meta = json.loads(data)
    assert status == 200
    assert {f["id"] for f in meta["fills"]} == {"spiraling", "concentric", "lines", "crosshatch", "zigzag", "glyph_fill"}
    assert all(f["fill"] for f in meta["fills"] if f["id"] != "glyph_fill")
    assert any(f["id"] == "futural" and f["accented"] for f in meta["fonts"])
    assert meta["defaults"]["pen_width"] == 0.3


def test_static_path_traversal_is_refused(server):
    status, _, _ = _request(server, "GET", "/static/../session.py")
    assert status == 404


def test_non_loopback_host_header_is_refused(server):
    status, _, _ = _request(server, "GET", "/api/meta", headers={"Host": "evil.example:80"})
    assert status == 403


def test_cross_origin_post_is_refused(server):
    status, _, _ = _request(
        server, "POST", "/api/documents?name=x.svg", (FIXTURES / "shapes.svg").read_bytes(),
        headers={"Origin": "http://evil.example"},
    )
    assert status == 403


def test_open_describes_layers_and_fonts(server):
    doc = _open(server)
    layers = {layer["id"]: layer for layer in doc["layers"]}
    assert 1 not in layers  # shapes only: nothing in it is ever hatched
    assert layers[2]["text"] == "Hi" and layers[2]["shapes"] == 0
    assert doc["viewbox"] == [0, 0, 200, 120]
    assert doc["fonts"] and doc["fonts"][0]["status"] in {"ok", "substituted", "missing"}


def _layer_text(document, layer_id):
    return {layer["id"]: layer["text"] for layer in document["layers"]}[layer_id]


def _render(server, doc, body):
    status, _, data = _request(server, "POST", f"/api/documents/{doc['id']}/render", body)
    assert status == 200, data
    return etree.fromstring(json.loads(data)["svg"].encode())


def test_render_marks_generated_layers_and_hidden_originals(server):
    doc = _open(server)
    root = _render(server, doc, {"defaults": {}, "layers": {"1": {}, "2": {}}})
    kinds = [(el.get("data-fh-kind"), el.get("data-fh-layer")) for el in root.iter() if el.get("data-fh-kind")]
    assert ("hatched", "2") in kinds and ("hatched", "1") not in kinds
    originals = [etree.QName(el).localname for el in root.iter() if el.get("data-fh-original")]
    assert originals == ["text"]  # shapes are never replaced
    # the hatching sits inside its source layer, which is marked as its host
    hosts = [el for el in root if el.get("data-fh-host")]
    assert len(hosts) == 1


def test_only_layers_with_their_own_settings_are_hatched(server):
    doc = _open(server)
    root = _render(server, doc, {"defaults": {"fill_type": "lines"}})
    assert not [el for el in root.iter() if el.get("data-fh-kind") or el.get("data-fh-original")]

    root = _render(server, doc, {"defaults": {}, "layers": {"2": {}}})
    assert {el.get("data-fh-layer") for el in root.iter() if el.get("data-fh-kind")} == {"2"}
    assert sorted(etree.QName(el).localname for el in root.iter() if el.get("data-fh-original")) == ["text"]


def _canonical(xml: bytes) -> bytes:
    return etree.tostring(etree.fromstring(xml), method="c14n")


def test_untouched_layers_export_exactly_as_they_were(server):
    doc = _open(server)
    source = (FIXTURES / "shapes.svg").read_bytes()
    status, _, data = _request(server, "POST", f"/api/documents/{doc['id']}/export", {"defaults": {"fill_type": "lines"}})
    assert status == 200
    assert _canonical(data) == _canonical(source)

    status, _, data = _request(server, "POST", f"/api/documents/{doc['id']}/export", {"defaults": {}, "layers": {"2": {}}})
    exported, original = etree.fromstring(data), etree.fromstring(source)
    assert etree.tostring(exported[0], method="c14n") == etree.tostring(original[0], method="c14n")  # layer 1 untouched
    layer2 = exported[1]
    assert layer2.get("{http://www.inkscape.org/namespaces/inkscape}label") == "2"  # replaced in place, same layer
    assert not [el for el in layer2.iter() if etree.QName(el).localname == "text"]
    assert [el for el in layer2.iter() if etree.QName(el).localname == "circle"]  # shapes stay
    assert [el.get("id") for el in layer2 if el.get("id")] == ["fonthatch-hatched-2"]
    assert len(exported) == len(original)  # no extra layers


def test_export_matches_the_cli(server, tmp_path):
    doc = _open(server)
    settings = {"fill_type": "lines", "spacing": 1.5, "pen_width": 0.4, "angle": 30}
    everything = {"1": {}, "2": {}}  # the CLI hatches every layer
    status, ctype, data = _request(server, "POST", f"/api/documents/{doc['id']}/export", {"defaults": settings, "layers": everything})
    assert status == 200 and "image/svg+xml" in ctype
    assert b"data-fh-" not in data

    out = tmp_path / "cli.svg"
    from click.testing import CliRunner

    result = CliRunner().invoke(
        standalone_main,
        [str(FIXTURES / "shapes.svg"), str(out), "--fill-type", "lines", "--spacing", "1.5mm", "--pen-width", "0.4mm", "--angle", "30"],
    )
    assert result.exit_code == 0, result.output
    assert data.decode() == out.read_text()


def test_layer_override_only_changes_that_layer(server):
    doc = _open(server)
    body = {"defaults": {"fill_type": "lines"}, "layers": {"1": {}, "2": {"mode": "singleline"}}}
    status, _, data = _request(server, "POST", f"/api/documents/{doc['id']}/export", body)
    assert status == 200
    root = etree.fromstring(data)
    kept = {etree.QName(el).localname + (el.get("fill") or "") for el in root.iter()}
    assert "rectred" in kept  # shapes are never replaced, even on a hatched layer
    assert "circleblue" in kept
    assert "text" not in kept


def test_bad_settings_are_a_400(server):
    doc = _open(server)
    status, _, data = _request(server, "POST", f"/api/documents/{doc['id']}/render", {"defaults": {"fill_type": "nope"}})
    assert status == 400 and b"fill_type" in data


def test_unknown_document_is_a_404(server):
    status, _, _ = _request(server, "POST", "/api/documents/doesnotexist/render", {})
    assert status == 404


def test_non_svg_upload_is_a_400(server):
    status, _, data = _request(server, "POST", "/api/documents?name=x.svg", b"<html></html>")
    assert status == 400 and b"<svg>" in data


def test_external_entities_are_refused():
    evil = b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY x SYSTEM "file:///etc/passwd">]><svg xmlns="http://www.w3.org/2000/svg"><text>&x;</text></svg>'
    with pytest.raises(BadRequest):
        validate_svg_bytes(evil)


def test_internal_entities_are_accepted():
    ok = b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY ns "http://www.w3.org/2000/svg">]><svg xmlns="http://www.w3.org/2000/svg"/>'
    validate_svg_bytes(ok)


def test_settings_are_converted_from_mm_and_clamped():
    params = render_params_from_json({"pen_width": 0.5, "spacing": 0, "fill_spacing": 0.8})
    assert params.hatch.pen_width == pytest.approx(0.5 * PX_PER_MM)
    assert params.hatch.spacing == pytest.approx(0.05 * PX_PER_MM)
    assert params.hatch.fill_spacing == pytest.approx(0.8 * PX_PER_MM)
    assert render_params_from_json({"fill_spacing": None}).hatch.fill_spacing is None


_INKSCAPE_LABEL = "{http://www.inkscape.org/namespaces/inkscape}label"


@pytest.mark.parametrize("occult", [False, True])
def test_layer_colours_reach_the_export(server, occult):
    doc = _open(server)
    body = {
        "defaults": {"contour_separate_layer": True},
        "layers": {"2": {"color": "#E0452B", "contour_color": "#123456"}},
        "occult": {"enabled": occult},
    }
    status, _, data = _request(server, "POST", f"/api/documents/{doc['id']}/export", body)
    assert status == 200, data
    strokes = [
        el.get("stroke") for el in etree.fromstring(data).iter() if el.get(_INKSCAPE_LABEL, "").endswith(("hatched", "hatching", "contour"))
    ]
    assert "#e0452b" in strokes and "#123456" in strokes


def test_contour_colour_follows_the_pen_colour():
    params = render_params_from_json({"color": "#AABBCC"})
    assert (params.color, params.contour_color) == ("#aabbcc", None)
    assert render_params_from_json({"color": ""}).color is None


def test_bad_colour_is_a_400(server):
    doc = _open(server)
    status, _, data = _request(server, "POST", f"/api/documents/{doc['id']}/render", {"defaults": {"color": "red"}})
    assert status == 400 and b"color" in data


def test_native_save_is_off_without_a_hook(server):
    assert json.loads(_request(server, "GET", "/api/meta")[2])["native_save"] is False
    status, _, _ = _request(server, "POST", "/api/save?name=x.svg", b"<svg/>")
    assert status == 404


def test_native_save_hands_the_file_to_the_hook():
    saved = []
    srv = make_server("127.0.0.1", 0, save_file=lambda name, text: saved.append((name, text)) or f"/tmp/{name}")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert json.loads(_request(srv, "GET", "/api/meta")[2])["native_save"] is True
        status, _, data = _request(srv, "POST", "/api/save?name=..%2F..%2Fevil%2Fcaf%C3%A9.svg", "<svg>é</svg>".encode())
        assert status == 200 and json.loads(data) == {"path": "/tmp/café.svg"}
        assert saved == [("café.svg", "<svg>é</svg>")]
        status, _, _ = _request(srv, "POST", "/api/save?name=x.svg", b"<svg/>", headers={"Origin": "http://evil.example"})
        assert status == 403 and len(saved) == 1
    finally:
        srv.shutdown()
        srv.server_close()
        srv.RequestHandlerClass.store.shutdown()


# --- projects ---------------------------------------------------------------------


class FakeDialogs:
    """Answers each dialog with the next queued path (None = cancelled)."""

    def __init__(self):
        self.answers = []
        self.asked = []

    def ask_open(self, suffixes, directory=None):
        self.asked.append(("open", tuple(suffixes), directory))
        return self.answers.pop(0)

    def ask_save(self, filename, directory=None):
        self.asked.append(("save", filename, directory))
        return self.answers.pop(0)


@pytest.fixture()
def dialog_server():
    dialogs = FakeDialogs()
    srv = make_server("127.0.0.1", 0, dialogs=dialogs)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv, dialogs
    srv.shutdown()
    srv.server_close()
    srv.RequestHandlerClass.store.shutdown()


def _post(server, path, body=None):
    status, _, data = _request(server, "POST", path, body)
    return status, json.loads(data)


def _save_project(srv, dialogs, svg, project_path, settings=None):
    dialogs.answers.append(str(svg))
    status, res = _post(srv, "/api/open")
    assert status == 201, res
    doc = res["document"]
    assert doc["source_path"] == str(svg.resolve())
    dialogs.answers.append(str(project_path))
    status, res = _post(srv, f"/api/documents/{doc['id']}/project", {"project": settings or {"defaults": {"pen_width": 0.5}}})
    assert status == 200, res
    return doc, res


def test_projects_need_dialogs(server):
    assert json.loads(_request(server, "GET", "/api/meta")[2])["dialogs"] is False
    assert _request(server, "POST", "/api/open")[0] == 404


def test_project_links_to_the_svg_without_copying_it(dialog_server, tmp_path):
    srv, dialogs = dialog_server
    assert json.loads(_request(srv, "GET", "/api/meta")[2])["dialogs"] is True
    art = tmp_path / "art"
    art.mkdir()
    svg = art / "poster.svg"
    svg.write_bytes((FIXTURES / "shapes.svg").read_bytes())
    # The dialog's answer gets the suffix even when the user leaves it off.
    _, res = _save_project(srv, dialogs, svg, tmp_path / "poster", {"defaults": {"pen_width": 0.5}, "source": "ignored"})
    assert res["path"] == str(tmp_path / "poster.fonthatch")
    saved = json.loads((tmp_path / "poster.fonthatch").read_text())
    assert saved["defaults"] == {"pen_width": 0.5}
    assert saved["source"]["path"] == str(svg.resolve())
    assert saved["source"]["relative"] == "art/poster.svg"
    assert b"<svg" not in (tmp_path / "poster.fonthatch").read_bytes()
    # The Save dialog starts beside the SVG.
    assert dialogs.asked[-1] == ("save", "poster.fonthatch", str(svg.resolve().parent))

    dialogs.answers.append(res["path"])
    status, opened = _post(srv, "/api/open")
    assert status == 200
    assert opened["document"]["source_path"] == str(svg.resolve())
    assert opened["project"]["defaults"] == {"pen_width": 0.5}
    assert opened["missing"] is None and opened["changed"] is False


def test_project_follows_its_svg_when_both_move(dialog_server, tmp_path):
    srv, dialogs = dialog_server
    (tmp_path / "a").mkdir()
    svg = tmp_path / "a" / "poster.svg"
    svg.write_bytes((FIXTURES / "shapes.svg").read_bytes())
    _save_project(srv, dialogs, svg, tmp_path / "a" / "poster.fonthatch")
    moved = tmp_path / "b"
    (tmp_path / "a").rename(moved)
    dialogs.answers.append(str(moved / "poster.fonthatch"))
    _, opened = _post(srv, "/api/open")
    assert opened["document"]["source_path"] == str((moved / "poster.svg").resolve())


def test_missing_svg_is_reported_and_can_be_relinked(dialog_server, tmp_path):
    srv, dialogs = dialog_server
    svg = tmp_path / "poster.svg"
    svg.write_bytes((FIXTURES / "shapes.svg").read_bytes())
    _, saved = _save_project(srv, dialogs, svg, tmp_path / "p.fonthatch")
    renamed = tmp_path / "elsewhere.svg"
    svg.rename(renamed)
    dialogs.answers.append(saved["path"])
    _, opened = _post(srv, "/api/open")
    assert opened["document"] is None
    assert opened["missing"] == {"name": "poster.svg", "path": str(svg.resolve()), "error": None}

    # Locating it is an SVG-only Open dialog; saving again records the new place.
    dialogs.answers.append(str(renamed))
    status, located = _post(srv, f"/api/open?kind=svg&near={saved['path']}")
    assert status == 201
    assert dialogs.asked[-1] == ("open", (".svg",), str(tmp_path))
    doc = located["document"]
    status, res = _post(srv, f"/api/documents/{doc['id']}/project", {"project": opened["project"], "path": saved["path"]})
    assert status == 200
    assert json.loads(Path(saved["path"]).read_text())["source"]["path"] == str(renamed.resolve())


def test_replaced_svg_is_flagged_as_changed(dialog_server, tmp_path):
    srv, dialogs = dialog_server
    svg = tmp_path / "poster.svg"
    svg.write_bytes((FIXTURES / "shapes.svg").read_bytes())
    _, saved = _save_project(srv, dialogs, svg, tmp_path / "p.fonthatch")
    svg.write_bytes((FIXTURES / "mixed.svg").read_bytes())
    dialogs.answers.append(saved["path"])
    _, opened = _post(srv, "/api/open")
    assert opened["changed"] is True and opened["document"]["name"] == "poster.svg"


def test_dropped_project_uses_the_absolute_path(dialog_server, tmp_path):
    srv, dialogs = dialog_server
    svg = tmp_path / "poster.svg"
    svg.write_bytes((FIXTURES / "shapes.svg").read_bytes())
    _, saved = _save_project(srv, dialogs, svg, tmp_path / "p.fonthatch")
    status, opened = _post(srv, "/api/projects", Path(saved["path"]).read_bytes())
    assert status == 200 and opened["path"] is None
    assert opened["document"]["source_path"] == str(svg.resolve())
    status, res = _post(srv, "/api/projects", b'{"not": "a project"}')
    assert status == 400


def test_uploaded_document_must_be_linked_to_the_same_file(dialog_server, tmp_path):
    srv, dialogs = dialog_server
    doc = _open(srv)
    assert doc["source_path"] is None
    other = tmp_path / "other.svg"
    other.write_bytes((FIXTURES / "mixed.svg").read_bytes())
    dialogs.answers.append(str(other))
    status, res = _post(srv, f"/api/documents/{doc['id']}/link")
    assert status == 400 and "isn't the same file" in res["error"]
    same = tmp_path / "shapes.svg"
    same.write_bytes((FIXTURES / "shapes.svg").read_bytes())
    dialogs.answers.append(str(same))
    status, res = _post(srv, f"/api/documents/{doc['id']}/link")
    assert status == 200 and res["source_path"] == str(same.resolve())


def test_project_save_only_writes_project_files(dialog_server, tmp_path):
    srv, dialogs = dialog_server
    svg = tmp_path / "poster.svg"
    svg.write_bytes((FIXTURES / "shapes.svg").read_bytes())
    doc, _ = _save_project(srv, dialogs, svg, tmp_path / "p.fonthatch")
    status, res = _post(srv, f"/api/documents/{doc['id']}/project", {"project": {}, "path": str(tmp_path / "evil.svg")})
    assert status == 400 and not (tmp_path / "evil.svg").exists()


def test_cancelled_dialogs(dialog_server):
    srv, dialogs = dialog_server
    dialogs.answers.append(None)
    assert _post(srv, "/api/open") == (200, {"cancelled": True})


def test_uploaded_document_saves_with_a_copy_of_its_svg(dialog_server, tmp_path):
    # Regression: saving a dropped/uploaded SVG used to show an Open dialog
    # (to locate the original) instead of a Save dialog, so it never saved.
    srv, dialogs = dialog_server
    doc = _open(srv)
    data = (FIXTURES / "shapes.svg").read_bytes()
    (tmp_path / "shapes.svg").write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'/>")  # never overwritten
    dialogs.answers.append(str(tmp_path / "poster.fonthatch"))
    status, res = _post(srv, f"/api/documents/{doc['id']}/project", {"project": {"defaults": {"pen_width": 0.5}}})
    assert status == 200, res
    copy = tmp_path / "shapes-2.svg"
    assert res["copied_svg"] == str(copy) and copy.read_bytes() == data
    assert res["document"]["source_path"] == str(copy.resolve())
    assert res["project"]["source"]["relative"] == "shapes-2.svg"
    assert (tmp_path / "poster.fonthatch").is_file()
    # Saving again links the same copy without writing another one.
    status, res = _post(srv, f"/api/documents/{doc['id']}/project", {"project": {}, "path": res["path"]})
    assert status == 200 and res["copied_svg"] is None
    assert sorted(p.name for p in tmp_path.glob("*.svg")) == ["shapes-2.svg", "shapes.svg"]


# --- Text studio ------------------------------------------------------------------


def _text_model(srv, doc):
    status, _, data = _request(srv, "GET", f"/api/documents/{doc['id']}/text")
    assert status == 200, data
    return json.loads(data)


def _set_text(srv, doc, edits):
    return _post(srv, f"/api/documents/{doc['id']}/text", {"edits": edits})


def _hi_fixed(model, text="Hey"):
    block = dict(model["blocks"][0])
    block["paragraphs"] = [[{**block["paragraphs"][0][0], "text": text}]]
    return block


def test_text_model_lists_blocks_glyphs_and_layers(server):
    doc = _open(server)
    model = _text_model(server, doc)
    (block,) = model["blocks"]
    assert block["id"] == "s1" and block["layer"] == 2 and block["exact"] is True
    assert block["paragraphs"][0][0]["text"] == "Hi"
    assert block["lines"][0]["pieces"] == [[0, "Hi"]]
    assert model["glyphs"]["s1"].startswith("M")
    x, y, w, h = block["bbox"]
    assert 78 <= x <= 84 and 10 <= y <= 20 and w > 5 and y + h <= 31
    assert block["view_matrix"] == [1, 0, 0, 1, 0, 0]
    assert [layer["id"] for layer in model["layers"]] == [1, 2]
    assert model["conflicts"] == []


def test_text_edit_changes_render_and_export_but_not_the_original(dialog_server, tmp_path):
    srv, dialogs = dialog_server
    svg = tmp_path / "poster.svg"
    svg.write_bytes((FIXTURES / "shapes.svg").read_bytes())
    dialogs.answers.append(str(svg))
    doc = _post(srv, "/api/open")[1]["document"]
    model = _text_model(srv, doc)
    status, res = _set_text(srv, doc, [_hi_fixed(model)])
    assert status == 200, res
    assert res["document"]["text_edited"] is True
    assert _layer_text(res["document"], 2) == "Hey"
    assert res["model"]["blocks"][0]["paragraphs"][0][0]["text"] == "Hey"
    # The export carries the edited text; the file on disk is untouched.
    status, _, out = _request(srv, "POST", f"/api/documents/{doc['id']}/export", {"defaults": {}, "layers": {}})
    assert status == 200 and b"Hey" in out
    assert svg.read_bytes() == (FIXTURES / "shapes.svg").read_bytes()
    # Download and Save as… give the edited SVG.
    status, ctype, data = _request(srv, "GET", f"/api/documents/{doc['id']}/text/svg")
    assert status == 200 and "svg" in ctype and b"Hey" in data
    dialogs.answers.append(str(tmp_path / "poster-edited"))
    status, res = _post(srv, f"/api/documents/{doc['id']}/text/save")
    assert status == 200 and res["path"] == str(tmp_path / "poster-edited.svg")
    assert b"Hey" in (tmp_path / "poster-edited.svg").read_bytes()
    assert dialogs.asked[-1] == ("save", "poster-edited.svg", str(tmp_path.resolve()))
    # Never over the original.
    dialogs.answers.append(str(svg))
    status, res = _post(srv, f"/api/documents/{doc['id']}/text/save")
    assert status == 400 and "original" in res["error"]
    # Clearing the edits brings the original back.
    status, res = _set_text(srv, doc, [])
    assert res["document"]["text_edited"] is False and _layer_text(res["document"], 2) == "Hi"


def test_new_text_block_appears_in_its_layer(server):
    doc = _open(server)
    new = {"layer": 1, "x": 20, "y": 80, "paragraphs": [[{"text": "Plot me", "font_family": "Arial", "font_size": 12}]]}
    status, res = _set_text(server, doc, [new])
    assert status == 200, res
    added = res["model"]["blocks"][-1]
    assert added["id"].startswith("n") and added["source"] is None
    assert res["model"]["glyphs"][added["id"]]
    assert {layer["id"]: layer["text"] for layer in res["document"]["layers"]}[1] == "Plot me"


def test_bad_text_edits_are_a_400_and_keep_the_previous_ones(server):
    doc = _open(server)
    model = _text_model(server, doc)
    assert _set_text(server, doc, [_hi_fixed(model)])[0] == 200
    status, res = _set_text(server, doc, [{"paragraphs": [[{"text": "x", "font_size": "huge"}]]}])
    assert status == 400 and "Font size" in res["error"]
    assert _text_model(server, doc)["blocks"][0]["paragraphs"][0][0]["text"] == "Hey"
    assert _set_text(server, doc, "nope")[0] == 400


def test_project_keeps_text_edits_and_reapplies_them(dialog_server, tmp_path):
    srv, dialogs = dialog_server
    svg = tmp_path / "poster.svg"
    svg.write_bytes((FIXTURES / "shapes.svg").read_bytes())
    dialogs.answers.append(str(svg))
    doc = _post(srv, "/api/open")[1]["document"]
    assert _set_text(srv, doc, [_hi_fixed(_text_model(srv, doc))])[0] == 200
    dialogs.answers.append(str(tmp_path / "p.fonthatch"))
    # Whatever the page sends as text_edits, the document's own are saved.
    status, res = _post(srv, f"/api/documents/{doc['id']}/project", {"project": {"text_edits": "junk"}})
    assert status == 200, res
    saved = json.loads((tmp_path / "p.fonthatch").read_text())
    assert saved["fonthatch_project"] == 2
    assert saved["text_edits"][0]["paragraphs"][0][0]["text"] == "Hey"

    dialogs.answers.append(str(tmp_path / "p.fonthatch"))
    status, opened = _post(srv, "/api/open")
    assert status == 200 and opened["document"]["text_edited"] is True
    assert _layer_text(opened["document"], 2) == "Hey" and opened["document"]["text_conflicts"] == 0

    # The SVG changed under the project: the edit is kept but reported.
    svg.write_bytes(svg.read_bytes().replace(b">Hi<", b">Ho<"))
    dialogs.answers.append(str(tmp_path / "p.fonthatch"))
    status, opened = _post(srv, "/api/open")
    assert status == 200 and opened["document"]["text_conflicts"] == 1
    assert _layer_text(opened["document"], 2) == "Ho"


def test_project_without_text_edits_stays_version_1(dialog_server, tmp_path):
    srv, dialogs = dialog_server
    svg = tmp_path / "poster.svg"
    svg.write_bytes((FIXTURES / "shapes.svg").read_bytes())
    _save_project(srv, dialogs, svg, tmp_path / "p.fonthatch")
    assert json.loads((tmp_path / "p.fonthatch").read_text())["fonthatch_project"] == 1


def test_uploaded_and_edited_document_saves_its_original_beside_the_project(dialog_server, tmp_path):
    srv, dialogs = dialog_server
    doc = _open(srv)
    assert _set_text(srv, doc, [_hi_fixed(_text_model(srv, doc))])[0] == 200
    dialogs.answers.append(str(tmp_path / "p.fonthatch"))
    status, res = _post(srv, f"/api/documents/{doc['id']}/project", {"project": {}})
    assert status == 200, res
    assert Path(res["copied_svg"]).read_bytes() == (FIXTURES / "shapes.svg").read_bytes()


def test_font_families_and_layer_matrices(server):
    status, _, data = _request(server, "GET", "/api/font-families")
    families = json.loads(data)["families"]
    assert status == 200 and families and families == sorted(families, key=str.casefold)
    doc = _open(server)
    model = _text_model(server, doc)
    assert model["edits"] == []
    assert all(layer["view_matrix"] == [1, 0, 0, 1, 0, 0] for layer in model["layers"])


def test_layer_summary_keeps_line_breaks_of_wrapped_text(server):
    doc = _open(server)
    block = dict(_text_model(server, doc)["blocks"][0])
    block["paragraphs"] = [[{**block["paragraphs"][0][0], "text": "one two three four"}]]
    block["width"] = 30
    status, res = _set_text(server, doc, [block])
    assert status == 200, res
    text = {layer["id"]: layer["text"] for layer in res["document"]["layers"]}[2]
    assert "\n" in text and text.replace("\n", " ") == "one two three four"
