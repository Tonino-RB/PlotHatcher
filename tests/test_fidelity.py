"""Text must land where the design app (and a browser) put it.

Each case here was a real misplacement found by comparing FontHatch's
layout, letter by letter, with Chrome's (``getStartPositionOfChar``) on
the same SVG: the Text studio and the hatching showed words spaced or
placed differently from the file.
"""

from __future__ import annotations

import pytest
from lxml import etree

from fonthatch.core.font_resolve import resolve_font
from fonthatch.core.outlines import extract_outlines
from fonthatch.core.shaping import shape_block
from fonthatch.core.svg_text import _blocks_from_root
from fonthatch.core.text_edit import read_model


def _svg(body: str) -> bytes:
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="400" viewBox="0 0 800 400">' + body + "</svg>"
    ).encode()


def _blocks(body: str):
    return _blocks_from_root(etree.fromstring(_svg(body)))


def _chars(body: str) -> list[tuple[str, float, float]]:
    """(character, x, y) of each character's pen position, in user units."""
    out = []
    for block in _blocks(body):
        for sr in shape_block(block).runs:
            seen = set()
            for g in sr.glyphs:
                if g.cluster in seen:
                    continue
                seen.add(g.cluster)
                scale = sr.run.font_size / (g.upem or sr.upem)
                out.append((sr.run.text[g.cluster], g.pen_x * scale, g.pen_y * scale))
    return out


def _text(body: str) -> str:
    return "".join(c for c, _x, _y in _chars(body))


ARIAL = 'font-family="Arial" font-size="30"'


def test_spaces_collapse_across_tspans():
    """``Hello <tspan> world</tspan>`` has one space, not two."""
    assert _text(f'<text x="20" y="90" {ARIAL}>Hello <tspan font-weight="bold"> world</tspan> again</text>') == (
        "Hello world again"
    )
    assert _text(f'<text x="20" y="90" {ARIAL}>a <tspan> </tspan> b<tspan>  c  </tspan> d</text>') == "a b c d"


def test_pretty_printed_text_keeps_one_space_between_lines():
    chars = _chars(
        f"""<text x="20" y="140" {ARIAL}>
             <tspan>Line one</tspan>
             <tspan x="20" dy="1.2em">Line two</tspan>
           </text>"""
    )
    assert "".join(c for c, *_ in chars) == "Line one Line two"
    assert chars[-1][2] == pytest.approx(140 + 36)  # dy="1.2em" of 30px — it used to crash the file


def test_em_font_size_is_relative_to_the_parent_group():
    chars = _chars('<g font-size="20"><text x="0" y="50" font-family="Arial" font-size="1.5em">mm</text></g>')
    plain = _chars('<text x="0" y="50" font-family="Arial" font-size="30">mm</text>')
    assert chars[1][1] == pytest.approx(plain[1][1])


def test_font_of_an_enclosing_group_applies():
    block = _blocks('<g style="font-family:Georgia;font-size:28px;font-weight:700"><text x="0" y="50">Hi</text></g>')[0]
    run = block.runs[0]
    assert (run.font_family, run.font_size, run.font_weight) == ("Georgia", 28.0, "700")


def test_per_character_x_list_places_every_listed_letter():
    """Illustrator and Affinity write manual kerning as one x per letter."""
    chars = _chars(f'<text x="20 45 70 95 120" y="310" {ARIAL}>ABCDE fg</text>')
    assert [round(x, 3) for _c, x, _y in chars[:5]] == [20, 45, 70, 95, 120]
    assert chars[5][1] > 120  # the rest flows on


def test_x_list_with_units():
    chars = _chars(f'<text x="10px 20px 1em" y="50" {ARIAL}>abc</text>')
    assert [round(x, 3) for _c, x, _y in chars] == [10, 20, 30]


def test_descendant_positions_win_and_ancestor_lists_skip_its_letters():
    chars = _chars(f'<text x="20 50" y="90" {ARIAL}>ab<tspan x="200">cd</tspan>ef</text>')
    assert [round(x, 2) for _c, x, _y in chars[:3]] == [20, 50, 200]


def test_nested_dx_is_the_innermost_not_the_sum():
    chars = _chars(f'<text x="20" y="90" dx="5" {ARIAL}><tspan dx="3">ab</tspan>cd</text>')
    assert chars[0][1] == pytest.approx(23)


def test_an_empty_tspan_positions_nothing():
    chars = _chars(f'<text x="20" y="40" {ARIAL}>Hi<tspan x="80" y="50"></tspan>End</text>')
    assert chars[2][2] == pytest.approx(40)
    assert chars[2][1] < 80


def test_dy_list_moves_each_letter():
    chars = _chars(f'<text x="20" y="100" dy="0 5 10" {ARIAL}>abcd</text>')
    assert [y for _c, _x, y in chars] == pytest.approx([100, 105, 115, 115])


def test_kerning_continues_across_a_tspan():
    """Colouring one letter must not unkern it from its neighbours."""
    whole = _chars(f'<text x="0" y="50" {ARIAL}>AVATAR</text>')
    split = _chars(f'<text x="0" y="50" {ARIAL}>AV<tspan fill="red">AT</tspan>AR</text>')
    assert [x for *_c, x, _y in split] == pytest.approx([x for *_c, x, _y in whole])


def test_ligature_continues_across_a_tspan():
    whole = _blocks(f'<text x="0" y="50" font-family="Georgia" font-size="30">office</text>')[0]
    split = _blocks(f'<text x="0" y="50" font-family="Georgia" font-size="30">o<tspan>ff</tspan>ice</text>')[0]
    assert sum(len(r.glyphs) for r in shape_block(split).runs) == sum(len(r.glyphs) for r in shape_block(whole).runs)


def test_preserved_tab_and_newline_are_spaces():
    chars = _chars(f'<text x="0" y="50" {ARIAL} xml:space="preserve">a\tb\nc</text>')
    assert "".join(c for c, *_ in chars) == "a b c"


def test_text_transform_uppercase():
    assert _text(f'<text x="0" y="50" {ARIAL} style="text-transform:uppercase">upper case</text>') == "UPPER CASE"


def test_font_shorthand():
    run = _blocks('<text x="0" y="50" style="font:italic bold 24px/1.2 Georgia, serif">Hi</text>')[0].runs[0]
    assert (run.font_style, run.font_weight, run.font_size, run.font_family) == ("italic", "bold", 24.0, "Georgia, serif")


def test_baseline_shift_moves_text_up_and_down():
    chars = _chars('<text x="20" y="190" font-family="Arial" font-size="20">H<tspan baseline-shift="50%">2</tspan>O'
                   '<tspan baseline-shift="sub">x</tspan>y<tspan baseline-shift="-4">z</tspan></text>')
    ys = {c: y for c, _x, y in chars}
    assert ys["2"] == pytest.approx(180)
    assert ys["x"] == pytest.approx(201, abs=0.5)  # half the font's height, as browsers do
    assert ys["z"] == pytest.approx(194)
    assert ys["O"] == ys["y"] == pytest.approx(190)


def test_rotate_list_turns_glyphs_not_the_advance():
    plain = _chars(f'<text x="0" y="50" {ARIAL}>ABC</text>')
    turned = _blocks(f'<text x="0" y="50" {ARIAL} rotate="0 90">ABC</text>')[0]
    shaped = shape_block(turned)
    xs = [g.pen_x * r.run.font_size / r.upem for r in shaped.runs for g in r.glyphs]
    assert xs == pytest.approx([x for _c, x, _y in plain])
    assert [g.rotate for r in shaped.runs for g in r.glyphs] == [0, 90, 90]  # the last value carries on
    outline = extract_outlines(shaped)[1].polygon.bounds
    upright = extract_outlines(shape_block(_blocks(f'<text x="0" y="50" {ARIAL}>ABC</text>')[0]))[1].polygon.bounds
    assert (outline[2] - outline[0]) == pytest.approx(upright[3] - upright[1], rel=0.05)


def test_combining_accent_sits_above_the_letter():
    """HarfBuzz's mark offset points up; adding it to SVG's downward y
    pushed accents down into the letter."""
    block = _blocks('<text x="20" y="60" font-family="Arial" font-size="40">x&#x302;q&#x301;</text>')[0]
    outlines = [o for o in extract_outlines(shape_block(block)) if o.polygon is not None and not o.polygon.is_empty]
    x_top = outlines[0].polygon.bounds[1]
    over_x, over_q = outlines[1].polygon.bounds, outlines[3].polygon.bounds
    assert over_x[3] < x_top and over_q[3] < x_top
    assert over_q[1] == pytest.approx(over_x[1], abs=1.0)


def test_postscript_font_names_resolve_to_that_face():
    """Illustrator writes font-family:'ArialMT' / 'Arial-BoldMT'."""
    regular = resolve_font("ArialMT")
    if regular.matched_family != "ArialMT":
        pytest.skip("Arial isn't installed")
    bold = resolve_font("'Arial-BoldMT'")
    assert "dejavu" not in regular.path.lower()
    assert bold.path != regular.path or bold.face_index != regular.face_index


def test_variable_font_gets_the_weight_asked_for():
    font = resolve_font("STIX Two Text", "700")
    if "stix" not in font.path.lower() or not font.variations:
        pytest.skip("no variable STIX Two Text installed")
    assert dict(font.variations)["wght"] == 700
    regular = _chars('<text x="0" y="50" font-family="STIX Two Text" font-size="30">mmmm</text>')
    bold = _chars('<text x="0" y="50" font-family="STIX Two Text" font-size="30" font-weight="700">mmmm</text>')
    assert bold[-1][1] > regular[-1][1]


def test_text_studio_keeps_a_kerned_line_as_one_line():
    """A line positioned letter by letter is still one paragraph to edit."""
    model = read_model(_svg(f'<text x="20 45 70" y="50" {ARIAL}>ABC def<tspan x="20" y="90">next</tspan></text>'))
    block = model["blocks"][0]
    assert ["".join(s["text"] for s in p) for p in block["paragraphs"]] == ["ABC def", "next"]
    assert block["line_height"] == pytest.approx(40 / 30, abs=1e-3)
    assert block["exact"] is False  # editing re-lays it out: the studio warns


_AFFINITY = (
    '<svg xmlns="http://www.w3.org/2000/svg" xmlns:affinity="https://www.affinity.studio/" '
    'width="800" height="400" viewBox="0 0 800 400" xml:space="preserve">{}</svg>'
)
_KERNED = (
    '<text x="45" y="66" style="font-family:Arial;font-size:50px;">'
    '<tspan style="letter-spacing:-5.54px">T</tspan><tspan style="letter-spacing:5.54px">o</tspan>ninosaurus</text>'
)


def test_affinity_letter_spacing_is_a_running_value():
    """Affinity writes a kerned pair as -k on the first letter and +k on the
    next, meaning "back to 0" — not 5.54px after the "o" (a gap Affinity
    doesn't draw)."""
    block = _blocks_from_root(etree.fromstring(_AFFINITY.format(_KERNED).encode()))[0]
    assert [(r.text, r.letter_spacing) for r in block.runs] == [("T", -5.54), ("o", 0.0), ("ninosaurus", 0.0)]


def test_the_same_markup_outside_affinity_is_read_as_css():
    block = _blocks(_KERNED)[0]
    assert [(r.text, r.letter_spacing) for r in block.runs] == [("T", -5.54), ("o", 5.54), ("ninosaurus", 0.0)]


def test_a_text_rewritten_by_the_text_studio_is_read_as_css():
    edited = _KERNED.replace("<text ", '<text xml:space="preserve" ')
    block = _blocks_from_root(etree.fromstring(_AFFINITY.format(edited).encode()))[0]
    assert block.runs[1].letter_spacing == 5.54


def test_affinity_preview_spells_out_the_running_values():
    from fonthatch.core.svg_text import resolve_affinity_letter_spacing

    root = etree.fromstring(_AFFINITY.format(_KERNED.replace("</tspan>ninosaurus", "</tspan>")
                                                .replace('5.54px">o', '2px">o') + "").encode())
    resolve_affinity_letter_spacing(root)
    spans = [el for el in root.iter() if isinstance(el.tag, str) and el.tag.endswith("}tspan")]
    assert [(el.text, el.get("style")) for el in spans] == [
        ("T", "letter-spacing:-5.54px"),
        ("o", "letter-spacing:-3.54px"),
    ]
    # Text after the last tspan keeps the running value, so it gets one of its own.
    root = etree.fromstring(_AFFINITY.format(_KERNED.replace('5.54px">o', '2px">o')).encode())
    resolve_affinity_letter_spacing(root)
    spans = [el for el in root.iter() if isinstance(el.tag, str) and el.tag.endswith("}tspan")]
    assert (spans[-1].text, spans[-1].get("style")) == ("ninosaurus", "letter-spacing:-3.54px")
