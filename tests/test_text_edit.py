"""The Text studio's model: reading blocks, laying them out, writing edits."""

import copy
from pathlib import Path

import pytest
from lxml import etree

from fonthatch.core.shaping import shape_block
from fonthatch.core.svg_text import _blocks_from_root
from fonthatch.core.text_edit import (
    EditError,
    apply_edits,
    layout_block,
    measure,
    normalize_block,
    read_model,
)

FIXTURES = Path(__file__).parent / "fixtures"
SVG = "http://www.w3.org/2000/svg"


def _svg(body: str) -> bytes:
    return (
        f'<svg xmlns="{SVG}" xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
        f'width="800" height="400" viewBox="0 0 800 400">{body}</svg>'
    ).encode()


def _blocks(svg_bytes: bytes):
    return _blocks_from_root(etree.fromstring(svg_bytes))


def _glyph_xs(svg_bytes: bytes) -> list[list[float]]:
    """Every glyph's pen position (user units), per block."""
    out = []
    for block in _blocks(svg_bytes):
        xs = []
        for run in shape_block(block).runs:
            for g in run.glyphs:
                upem = g.upem or run.upem
                xs.append((round(g.pen_x * run.run.font_size / upem, 3), round(g.pen_y * run.run.font_size / upem, 3)))
        out.append(xs)
    return out


def _texts(svg_bytes: bytes) -> list[str]:
    return ["".join(r.text for r in b.runs) for b in _blocks(svg_bytes)]


@pytest.mark.parametrize("fixture", sorted(p.name for p in FIXTURES.glob("*.svg")))
def test_no_edits_leaves_the_svg_alone(fixture):
    data = (FIXTURES / fixture).read_bytes()
    applied = apply_edits(data, [])
    out, conflicts = applied.svg, applied.conflicts
    assert conflicts == []
    assert _texts(out) == _texts(data)


@pytest.mark.parametrize("fixture", sorted(p.name for p in FIXTURES.glob("*.svg")))
def test_rewriting_an_exact_block_keeps_every_glyph_in_place(fixture):
    """Re-writing a block the reader marked ``exact`` must not move a single
    glyph — that's the promise behind "editing won't shift anything"."""
    data = (FIXTURES / fixture).read_bytes()
    model = read_model(data)
    edits = [normalize_block(b) for b in model["blocks"] if b["exact"]]
    if not edits:
        pytest.skip("no exact blocks")
    applied = apply_edits(data, edits)
    out, conflicts = applied.svg, applied.conflicts
    assert conflicts == []
    before, after = _glyph_xs(data), _glyph_xs(out)
    for b, a in zip(before, after):
        assert a == pytest.approx(b, abs=0.01)


def test_typo_fix_changes_only_that_block():
    data = _svg(
        '<text x="10" y="40" font-family="Arial" font-size="20">Helo world</text>'
        '<text x="10" y="90" font-family="Arial" font-size="20">Untouched</text>'
    )
    block = read_model(data)["blocks"][0]
    block["paragraphs"][0][0]["text"] = "Hello world"
    out = apply_edits(data, [normalize_block(block)]).svg
    assert _texts(out) == ["Hello world", "Untouched"]
    assert b'<text x="10" y="90" font-family="Arial" font-size="20">Untouched</text>' in out


def test_bold_word_mid_line():
    data = _svg('<text x="10" y="40" font-family="Arial" font-size="20">one two three</text>')
    block = read_model(data)["blocks"][0]
    plain = block["paragraphs"][0][0]
    block["paragraphs"][0] = [
        {**plain, "text": "one "},
        {**plain, "text": "two", "font_weight": "bold"},
        {**plain, "text": " three"},
    ]
    out = apply_edits(data, [normalize_block(block)]).svg
    runs = [r for r in _blocks(out)[0].runs if r.text]
    assert [(r.text, r.font_weight) for r in runs] == [("one ", "normal"), ("two", "bold"), (" three", "normal")]
    # The words still follow each other on one baseline.
    assert {r.y for r in _blocks(out)[0].runs if r.y is not None} == {40.0}


def test_wrap_to_width_breaks_between_words():
    span = {"text": "the quick brown fox jumps over the lazy dog", "font_family": "Arial", "font_size": 20}
    block = normalize_block({"x": 0, "y": 30, "width": 120, "paragraphs": [[span]], "line_height": 1.5})
    lines = layout_block(block)
    assert len(lines) > 2
    assert all(line["width"] <= 120 + 1e-6 for line in lines)
    words = " ".join("".join(t for _, t in line["pieces"]) for line in lines)
    assert words == span["text"]
    assert [line["y"] for line in lines] == pytest.approx([30 + 30 * k for k in range(len(lines))])


def test_a_word_longer_than_the_width_gets_its_own_line():
    span = {"text": "a extraordinarily b", "font_family": "Arial", "font_size": 20}
    block = normalize_block({"width": 40, "paragraphs": [[span]]})
    assert ["".join(t for _, t in line["pieces"]) for line in layout_block(block)] == ["a", "extraordinarily", "b"]


def test_alignment_and_paragraphs_are_written_per_line():
    span = {"text": "Title", "font_family": "Arial", "font_size": 30}
    small = {"text": "subtitle", "font_family": "Arial", "font_size": 12}
    block = normalize_block(
        {"x": 400, "y": 100, "align": "middle", "line_height": 2, "paragraphs": [[span], [small]]}
    )
    out = apply_edits(_svg(""), [block]).svg
    (parsed,) = _blocks(out)
    starts = [r for r in parsed.runs if r.y is not None]
    assert [(r.x, r.y, r.text_anchor) for r in starts] == [(400, 100, "middle"), (400, 124, "middle")]
    # Centred: the shaped line is split evenly around x = 400.
    first = shape_block(parsed).runs[0]
    left = first.glyphs[0].pen_x * 30 / first.upem
    assert left == pytest.approx(400 - measure(block["paragraphs"][0][0], "Title") / 2, abs=0.01)


def test_new_block_goes_into_its_layer():
    data = _svg(
        '<g id="layer1" inkscape:label="1"><text x="1" y="20">a</text></g>'
        '<g id="layer2" inkscape:label="2" transform="translate(100 0)"><rect width="5" height="5"/></g>'
    )
    block = normalize_block(
        {"layer": 2, "x": 5, "y": 50, "paragraphs": [[{"text": "New", "font_family": "Arial", "font_size": 10}]]}
    )
    model = read_model(data, [block])
    assert model["blocks"][-1]["matrix"] == [1, 0, 0, 1, 100, 0]
    out = apply_edits(data, [block]).svg
    blocks = _blocks(out)
    assert [("".join(r.text for r in b.runs), b.runs[0].layer_index) for b in blocks] == [("a", 1), ("New", 2)]
    assert blocks[1].runs[0].transform.e == 100


def test_new_block_on_a_missing_layer_creates_it():
    block = normalize_block({"layer": 3, "paragraphs": [[{"text": "x"}]]})
    out = apply_edits(_svg('<text y="9">a</text>'), [block]).svg
    assert [b.runs[0].layer_index for b in _blocks(out)] == [1, 3]


def test_delete_and_empty_text_remove_the_block():
    data = _svg('<text x="0" y="10">one</text><text x="0" y="30">two</text><text x="0" y="50">three</text>')
    blocks = read_model(data)["blocks"]
    deleted = {**blocks[0], "deleted": True}
    emptied = copy.deepcopy(blocks[1])
    emptied["paragraphs"][0][0]["text"] = "  "
    out = apply_edits(data, [normalize_block(deleted), normalize_block(emptied)]).svg
    assert _texts(out) == ["three"]


def test_edit_of_a_changed_source_is_a_conflict():
    data = _svg('<text x="0" y="10">one</text><text x="0" y="30">two</text>')
    edit = normalize_block(read_model(data)["blocks"][1])
    edit["paragraphs"][0][0]["text"] = "TWO"
    changed = _svg('<text x="0" y="10">one</text><text x="0" y="30">deux</text>')
    applied = apply_edits(changed, [edit])
    out, conflicts = applied.svg, applied.conflicts
    assert conflicts == [edit] and _texts(out) == ["one", "deux"]
    assert read_model(changed, [edit])["conflicts"] == [edit]


def test_multiline_inkscape_text_reads_as_paragraphs():
    data = _svg(
        '<text x="10" y="40" style="font-size:20px;font-family:Arial" xml:space="preserve">'
        '<tspan x="10" y="40">first line</tspan><tspan x="10" y="65">second line</tspan></text>'
    )
    (block,) = read_model(data)["blocks"]
    assert [[s["text"] for s in p] for p in block["paragraphs"]] == [["first line"], ["second line"]]
    assert block["line_height"] == pytest.approx(1.25)
    assert block["exact"]


def test_per_character_positions_are_not_exact():
    data = _svg('<text x="10 20 30" y="40" font-family="Arial">abc</text>')
    assert read_model(data)["blocks"][0]["exact"] is False


def test_rewrite_drops_old_positions_and_font_props_but_keeps_the_rest():
    data = _svg(
        '<text id="t1" class="c" x="1 2 3" y="9" transform="rotate(5)" '
        'style="font-size:12px;fill:red;letter-spacing:3px" font-weight="bold">abc</text>'
    )
    edit = normalize_block(read_model(data)["blocks"][0])
    out = apply_edits(data, [edit]).svg
    el = etree.fromstring(out).find(f"{{{SVG}}}text")
    assert el.get("id") == "t1" and el.get("class") == "c" and el.get("transform") == "rotate(5)"
    assert el.get("style") == "fill:red"
    assert el.get("x") is None and el.get("font-weight") is None


@pytest.mark.parametrize(
    "bad",
    [
        {"paragraphs": []},
        {"paragraphs": [[{"text": "a", "font_size": -1}]]},
        {"paragraphs": [[{"text": "a", "font_family": "x;}<script>"}]]},
        {"paragraphs": [[{"text": "a", "font_weight": "heavy"}]]},
        {"paragraphs": [[{"text": "a"}]], "align": "justify"},
        {"paragraphs": [[{"text": "a"}]], "layer": 0},
        {"paragraphs": [[{"text": "a"}]], "source": {"index": "1", "hash": "x"}},
    ],
)
def test_bad_blocks_are_refused(bad):
    with pytest.raises(EditError):
        normalize_block(bad)


def test_newlines_in_span_text_become_spaces():
    block = normalize_block({"paragraphs": [[{"text": "a\nb"}]]})
    assert block["paragraphs"][0][0]["text"] == "a b"


def test_order_names_the_block_of_every_working_text():
    data = _svg('<g id="a"><text x="0" y="10">one</text></g><g id="b"><text x="0" y="30">two</text></g>')
    blocks = read_model(data)["blocks"]
    new = normalize_block({"layer": 1, "paragraphs": [[{"text": "new"}]]})
    applied = apply_edits(data, [normalize_block({**blocks[0], "deleted": True}), new])
    assert len(applied.order) == len(_blocks(applied.svg))
    # The new block went into the last group of layer 1 ("a"), before "b".
    assert applied.order == [new["id"], "s2"]


def test_no_edits_returns_the_original_bytes():
    data = _svg('<text x="0" y="10">one</text>')
    assert apply_edits(data, []).svg is data
