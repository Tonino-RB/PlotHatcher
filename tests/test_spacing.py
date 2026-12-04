"""letter-spacing / word-spacing: parsed from attributes, style and CSS, and
applied by the shaper after every character (and every space)."""

import pytest

from fonthatch.core.shaping import shape_block
from fonthatch.core.svg_text import extract_text_blocks


def _blocks(tmp_path, body: str, style: str = ""):
    svg = tmp_path / "t.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="200" viewBox="0 0 800 200">'
        f"{f'<style>{style}</style>' if style else ''}{body}</svg>"
    )
    return extract_text_blocks(str(svg))


def _width(block) -> float:
    shaped = shape_block(block)
    return shaped.runs[-1].end_x - (block.runs[0].x or 0.0)


@pytest.mark.parametrize(
    ("attrs", "expected"),
    [
        ('letter-spacing="4"', 4.0),
        ('style="letter-spacing: 3px"', 3.0),
        ('font-size="20" letter-spacing="0.5em"', 10.0),
        ('letter-spacing="normal"', 0.0),
        ("", 0.0),
    ],
)
def test_letter_spacing_is_parsed(tmp_path, attrs, expected):
    (block,) = _blocks(tmp_path, f'<text x="10" y="50" font-family="Arial" {attrs}>Hi</text>')
    assert block.runs[0].letter_spacing == pytest.approx(expected)


def test_spacing_is_inherited_and_read_from_css(tmp_path):
    (block,) = _blocks(
        tmp_path,
        '<text class="t" x="10" y="50" font-family="Arial">A<tspan>B</tspan>'
        '<tspan letter-spacing="0">C</tspan></text>',
        style=".t { letter-spacing: 2px; word-spacing: 7px }",
    )
    assert [r.letter_spacing for r in block.runs] == [2.0, 2.0, 0.0]
    assert all(r.word_spacing == 7.0 for r in block.runs)


def test_letter_spacing_adds_after_every_character(tmp_path):
    plain, spaced = _blocks(
        tmp_path,
        '<text x="10" y="50" font-family="Arial" font-size="24">Hatch</text>'
        '<text x="10" y="90" font-family="Arial" font-size="24" letter-spacing="5">Hatch</text>',
    )
    assert _width(spaced) - _width(plain) == pytest.approx(5 * 5)
    # Each glyph moves by 5 more than the one before it.
    a, b = shape_block(plain).runs[0], shape_block(spaced).runs[0]
    scale = a.upem / 24
    shifts = [(gb.pen_x - ga.pen_x) / scale for ga, gb in zip(a.glyphs, b.glyphs)]
    assert shifts == pytest.approx([0, 5, 10, 15, 20])


def test_word_spacing_only_widens_spaces(tmp_path):
    plain, spaced = _blocks(
        tmp_path,
        '<text x="0" y="50" font-family="Arial">a b c</text>'
        '<text x="0" y="90" font-family="Arial" word-spacing="10">a b c</text>',
    )
    assert _width(spaced) - _width(plain) == pytest.approx(20)


def test_letter_spacing_breaks_ligatures_apart(tmp_path):
    """With tracking, "fi" must be two letters with the space between them,
    as browsers draw it — not one ligature glyph with the space after."""
    plain, block = _blocks(
        tmp_path,
        '<text x="0" y="20" font-family="Baskerville">fi</text>'
        '<text x="0" y="50" font-family="Baskerville" letter-spacing="3">fi</text>',
    )
    if len(shape_block(plain).runs[0].glyphs) != 1:
        pytest.skip("Baskerville with an fi ligature isn't installed")
    run = shape_block(block).runs[0]
    assert len(run.glyphs) == 2
    assert run.end_x == pytest.approx(run.glyphs[1].pen_x * 16 / run.upem + _advance(run) + 3, abs=1e-6)


def _advance(run) -> float:
    # Width of the last glyph alone: what's left after its pen position and
    # its trailing 3px of spacing.
    import uharfbuzz as hb

    from fonthatch.core.shaping import _load_face

    face, upem = _load_face(run.font.path, run.font.face_index)
    font = hb.Font(face)
    return font.get_glyph_h_advance(run.glyphs[-1].glyph_id) * run.run.font_size / upem
