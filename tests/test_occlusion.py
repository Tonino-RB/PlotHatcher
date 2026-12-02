"""Hidden-line removal: core.occlusion, plus the --occult/-i/-a/-k options
the standalone CLI and the vpype plugin expose it through.

The core tests build their documents by hand rather than hatching a fixture:
occlusion is entirely a question of what is closed and what is drawn first,
and hand-built squares and rules make both readable — and the expected
lengths exact — in a way a glyph outline never can.
"""

from pathlib import Path

import click
import numpy as np
import pytest
import vpype
import vpype_cli
from click.testing import CliRunner
from lxml import etree

from fonthatch.cli.standalone import main as standalone_main
from fonthatch.core import occlusion
from fonthatch.core.occlusion import (
    OCCULTED_LAYER_NAME,
    OccultParams,
    OccultUnavailable,
    apply_occlusion,
    occult_available,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _line(*points: complex) -> np.ndarray:
    return np.array(points)


def _square(x0: float, y0: float, x1: float, y1: float) -> np.ndarray:
    """A *closed* path — which is the only thing occult occults with."""
    return _line(complex(x0, y0), complex(x1, y0), complex(x1, y1), complex(x0, y1), complex(x0, y0))


def _doc(*layers: tuple[int, list[np.ndarray]]) -> vpype.Document:
    """A Document whose layers are added in the order given — which is the
    draw order occlusion goes by, deliberately independent of the layer ids
    (see `test_draw_order_comes_from_insertion_order_not_layer_id`)."""
    document = vpype.Document()
    document.page_size = (200.0, 100.0)
    for layer_id, lines in layers:
        document.add(vpype.LineCollection(lines), layer_id=layer_id)
    return document


def _lengths(document: vpype.Document) -> dict[int, float]:
    return {layer_id: round(float(lc.length()), 3) for layer_id, lc in document.layers.items()}


def _named(document: vpype.Document, name: str) -> int:
    return next(
        layer_id
        for layer_id, lc in document.layers.items()
        if lc.property(vpype.METADATA_FIELD_NAME) == name
    )


# A full-width rule (layer 1), a mask square over its middle (layer 2), and a
# larger square swallowing both (layer 3) — enough to pin down every flag.
_RULE = _line(0 + 50j, 200 + 50j)
_MASK = _square(25, 25, 75, 75)
_COVER = _square(10, 10, 90, 90)


def _scene() -> vpype.Document:
    return _doc((1, [_RULE]), (2, [_MASK]), (3, [_COVER]))


# --- core.occlusion --------------------------------------------------------


def test_disabled_returns_the_very_same_document():
    """Callers pass OccultParams through unconditionally, so "off" has to be
    free and has to be a no-op — not a copy that quietly drops metadata."""
    document = _scene()
    assert apply_occlusion(document, OccultParams()) is document


def test_occult_available_is_true_here():
    """vpype-occult is a declared dependency; if this fails the rest of the
    module's failures are all the same one missing package."""
    assert occult_available()


def test_missing_plugin_raises_occult_unavailable(monkeypatch):
    def _boom():
        raise ImportError("no module named 'occult'")

    monkeypatch.setattr(occlusion, "_occult_function", _boom)
    with pytest.raises(OccultUnavailable):
        apply_occlusion(_scene(), OccultParams(enabled=True))


def test_a_closed_path_hides_the_line_behind_it():
    """The rule runs 0..200 at y=50 and the mask covers x 25..75, so 50 of
    rule goes and 150 is left."""
    result = apply_occlusion(_doc((1, [_RULE]), (2, [_MASK])), OccultParams(enabled=True))
    assert _lengths(result)[1] == 150.0


def test_occlusion_is_across_layers_by_default_not_within_one():
    """occult's own default is per-layer, which would remove nothing at all
    here — the mask is always on a layer of its own. So --occult on its own
    means across-layers, and -a says the same thing explicitly."""
    same_layer = _doc((1, [_RULE, _MASK]))
    assert _lengths(apply_occlusion(same_layer, OccultParams(enabled=True)))[1] == 400.0
    assert _lengths(apply_occlusion(same_layer, OccultParams(enabled=True, across_layers=True)))[1] == 400.0

    across_layers = _doc((1, [_RULE]), (2, [_MASK]))
    assert _lengths(apply_occlusion(across_layers, OccultParams(enabled=True)))[1] == 150.0


def test_ignore_layers_also_occults_within_a_layer():
    """-i is the widening flag: it drops layer boundaries, so the mask now
    also cuts the rule it shares a layer with."""
    same_layer = _doc((1, [_RULE, _MASK]))
    result = apply_occlusion(same_layer, OccultParams(enabled=True, ignore_layers=True))
    assert _lengths(result)[1] == 400.0 - 50.0


def test_across_layers_overrides_ignore_layers():
    """occult documents -a as winning over -i; fonthatch passes both straight
    through rather than second-guessing which the user meant."""
    same_layer = _doc((1, [_RULE, _MASK]))
    both = OccultParams(enabled=True, ignore_layers=True, across_layers=True)
    assert _lengths(apply_occlusion(same_layer, both))[1] == 400.0


def test_mask_layer_is_put_back_exactly_as_it_came_in():
    """The mask is fonthatch's hidden "text" layer — it is in the document to
    occult *with*, never to be plotted. Unprotected it would be swallowed
    whole by the cover square drawn over it."""
    unprotected = apply_occlusion(_scene(), OccultParams(enabled=True))
    assert _lengths(unprotected)[2] == 0.0

    protected = apply_occlusion(_scene(), OccultParams(enabled=True), mask_layer_ids=[2])
    assert _lengths(protected)[2] == 200.0


def test_keep_occulted_collects_what_was_cut_without_the_masks_own_remains():
    """-k's layer is what a user actually plots or inspects, so the mask's
    own perimeter — put straight back above, and never really hidden by
    anything — must not turn up in it."""
    params = OccultParams(enabled=True, keep_occulted=True)
    without_mask = apply_occlusion(_scene(), params)
    with_mask = apply_occlusion(_scene(), params, mask_layer_ids=[2])

    # occult measures each cut against the *original* line, so the rule's
    # middle is counted once per occluder: 50 for the mask, 80 for the cover.
    assert _lengths(with_mask)[_named(with_mask, OCCULTED_LAYER_NAME)] == 130.0
    # ... plus the mask's own 200 of perimeter, when it isn't protected.
    assert _lengths(without_mask)[_named(without_mask, OCCULTED_LAYER_NAME)] == 330.0


def test_keep_occulted_layer_is_named_and_id_d_above_every_input_layer():
    result = apply_occlusion(_scene(), OccultParams(enabled=True, keep_occulted=True), mask_layer_ids=[2])
    occulted_id = _named(result, OCCULTED_LAYER_NAME)
    assert occulted_id > max(_scene().ids())


def test_nothing_extra_is_added_without_keep_occulted():
    result = apply_occlusion(_scene(), OccultParams(enabled=True), mask_layer_ids=[2])
    assert set(result.ids()) == set(_scene().ids())


def test_draw_order_comes_from_insertion_order_not_layer_id():
    """vpype reads layer ids out of the digits in each layer's label, so they
    are not a draw order — a document drawn 5-then-1 with fonthatch's mask
    landing on the free id 2 would, going by sorted ids alone, leave layer 5
    completely unoccluded."""
    document = _doc((5, [_RULE]), (1, [_line(0 + 80j, 200 + 80j)]), (2, [_square(25, 25, 75, 95)]))
    result = apply_occlusion(document, OccultParams(enabled=True), mask_layer_ids=[2])
    assert _lengths(result)[5] == 150.0
    assert _lengths(result)[1] == 150.0


def test_layer_and_document_metadata_survive():
    document = _doc((1, [_RULE]), (2, [_MASK]))
    document.layers[1].set_property(vpype.METADATA_FIELD_NAME, "artwork")
    document.layers[1].set_property(vpype.METADATA_FIELD_PEN_WIDTH, 0.35)
    document.set_property(vpype.METADATA_FIELD_SOURCE, "/somewhere/in.svg")

    result = apply_occlusion(document, OccultParams(enabled=True), mask_layer_ids=[2])

    assert result.layers[1].property(vpype.METADATA_FIELD_NAME) == "artwork"
    assert result.layers[1].property(vpype.METADATA_FIELD_PEN_WIDTH) == 0.35
    assert str(result.property(vpype.METADATA_FIELD_SOURCE)) == "/somewhere/in.svg"
    assert result.page_size == (200.0, 100.0)


def test_unknown_mask_layer_id_is_ignored():
    result = apply_occlusion(_doc((1, [_RULE]), (2, [_MASK])), OccultParams(enabled=True), mask_layer_ids=[2, 99])
    assert _lengths(result)[1] == 150.0


# --- standalone `fonthatch --occult` ---------------------------------------


def _layers_by_label(svg_text: str) -> dict[str, etree._Element]:
    root = etree.fromstring(svg_text.encode("utf-8"))
    return {
        el.get("{http://www.inkscape.org/namespaces/inkscape}label"): el
        for el in root.iter()
        if el.get("{http://www.inkscape.org/namespaces/inkscape}label")
    }


def _run_standalone(tmp_path, *args) -> str:
    out_path = tmp_path / "out.svg"
    result = CliRunner().invoke(standalone_main, [str(FIXTURES / "occlusion.svg"), str(out_path), *args])
    assert result.exit_code == 0, result.output
    return out_path.read_text()


def _artwork_length(path: Path) -> float:
    """Total length left on the fixture's source layer, read back through
    vpype so the comparison is over real geometry rather than markup."""
    document = vpype.read_multilayer_svg(str(path), quantization=vpype.convert_length("0.1mm"))
    return round(float(document.layers[1].length()), 1)


def test_standalone_occult_cuts_the_artwork_behind_the_text(tmp_path):
    plain = tmp_path / "plain.svg"
    occulted = tmp_path / "occulted.svg"
    for path, extra in ((plain, []), (occulted, ["--occult"])):
        result = CliRunner().invoke(
            standalone_main, [str(FIXTURES / "occlusion.svg"), str(path), *extra]
        )
        assert result.exit_code == 0, result.output

    assert _artwork_length(occulted) < _artwork_length(plain)


def test_standalone_occult_ignore_layers_cuts_more_than_across_layers(tmp_path):
    """The fixture's rectangle shares a layer with the rules it overlaps, so
    it only starts occulting them once -i drops layer boundaries."""
    across = tmp_path / "across.svg"
    ignore = tmp_path / "ignore.svg"
    for path, extra in ((across, ["--occult"]), (ignore, ["--occult", "-i"])):
        result = CliRunner().invoke(standalone_main, [str(FIXTURES / "occlusion.svg"), str(path), *extra])
        assert result.exit_code == 0, result.output

    assert _artwork_length(ignore) < _artwork_length(across)


def test_standalone_occult_hides_the_text_mask_and_keeps_the_hatch(tmp_path):
    layers = _layers_by_label(_run_standalone(tmp_path, "--occult"))
    assert "display:none" in layers["text"].get("style", "")
    hatched = [el for label, el in layers.items() if label.endswith(" hatched")]
    assert hatched and all("display:none" not in el.get("style", "") for el in hatched)
    assert any(len(el) for el in hatched)


def test_standalone_occult_names_layers_after_their_source_layer(tmp_path):
    """Flattening for hidden-line removal keeps "<source label> hatched", as
    the normal export does, so each pen's layer is still identifiable."""
    labels = set(_layers_by_label(_run_standalone(tmp_path, "--occult")))
    assert "hatched" not in labels
    assert any(label.endswith(" hatched") and label != " hatched" for label in labels)


def test_standalone_keep_occulted_writes_a_visible_occulted_layer(tmp_path):
    assert OCCULTED_LAYER_NAME not in _layers_by_label(_run_standalone(tmp_path, "--occult"))

    layers = _layers_by_label(_run_standalone(tmp_path, "--occult", "-k"))
    assert OCCULTED_LAYER_NAME in layers
    assert "display:none" not in layers[OCCULTED_LAYER_NAME].get("style", "")
    assert len(layers[OCCULTED_LAYER_NAME])


def test_standalone_occult_flattens_while_the_default_still_passes_through(tmp_path):
    """The documented trade: occlusion needs line geometry, so the original
    markup compose.py carries through — here the frame's real <rect> —
    cannot survive it."""
    def rects(svg_text: str) -> int:
        root = etree.fromstring(svg_text.encode("utf-8"))
        return sum(1 for el in root.iter() if el.tag.endswith("}rect"))

    assert rects(_run_standalone(tmp_path)) == 1
    assert rects(_run_standalone(tmp_path, "--occult")) == 0


def test_standalone_occult_refuses_to_overwrite_input(tmp_path):
    src = tmp_path / "mine.svg"
    src.write_text((FIXTURES / "occlusion.svg").read_text())
    original_contents = src.read_text()

    result = CliRunner().invoke(standalone_main, [str(src), str(src), "--occult"])
    assert result.exit_code != 0
    assert src.read_text() == original_contents


# --- `vpype ... fonthatch --occult ...` ------------------------------------


def _plugin(pipeline: str) -> vpype.Document:
    return vpype_cli.execute(f'read "{FIXTURES / "occlusion.svg"}" {pipeline}')


def test_plugin_occult_cuts_the_source_layer_and_spares_the_hatch():
    plain = _plugin("fonthatch")
    occulted = _plugin("fonthatch --occult")

    assert occulted.layers[1].length() < plain.layers[1].length()
    hatched = _named(plain, "hatched")
    assert occulted.layers[hatched].length() == plain.layers[hatched].length()


def test_plugin_occult_leaves_the_text_mask_intact():
    plain = _plugin("fonthatch")
    occulted = _plugin("fonthatch --occult")
    text = _named(plain, "text")
    assert occulted.layers[text].length() == plain.layers[text].length()


def test_plugin_ignore_layers_cuts_more_than_the_default():
    assert _plugin("fonthatch --occult -i").layers[1].length() < _plugin("fonthatch --occult").layers[1].length()


def test_plugin_keep_occulted_adds_the_occulted_layer():
    with pytest.raises(StopIteration):
        _named(_plugin("fonthatch --occult"), OCCULTED_LAYER_NAME)

    kept = _plugin("fonthatch --occult -k")
    assert kept.layers[_named(kept, OCCULTED_LAYER_NAME)].length() > 0


def test_plugin_without_occult_leaves_every_source_layer_untouched():
    """Regression guard for the default path: --occult is opt-in, and off it
    must still be true that `read` + `fonthatch` only ever *adds* layers."""
    before = vpype_cli.execute(f'read "{FIXTURES / "occlusion.svg"}"')
    after = _plugin("fonthatch")
    for layer_id, lc in before.layers.items():
        assert after.layers[layer_id].segment_count() == lc.segment_count()


def test_plugin_occult_writes_through_fonthatch_write(tmp_path):
    out_path = tmp_path / "out.svg"
    vpype_cli.execute(
        f'read "{FIXTURES / "occlusion.svg"}" fonthatch --occult -k fonthatch-write "{out_path}"'
    )
    layers = _layers_by_label(out_path.read_text())
    assert "display:none" in layers["text"].get("style", "")
    assert OCCULTED_LAYER_NAME in layers


def test_plugin_reports_a_usage_error_when_the_plugin_is_missing(monkeypatch):
    def _boom():
        raise ImportError("no module named 'occult'")

    monkeypatch.setattr(occlusion, "_occult_function", _boom)
    with pytest.raises(click.UsageError):
        _plugin("fonthatch --occult")
