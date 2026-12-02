"""Minimal ``<style>`` stylesheet support for the properties fonthatch reads.

Illustrator's default SVG export ("CSS Properties: Style Elements") puts
every element's styling in a ``<style>`` block and gives the element only a
``class`` — ``.st0{fill:none;stroke:#000}``, ``.st1{font-family:'Georgia';
font-size:40px}``. Reading nothing but ``style=""`` and presentation
attributes, a stroke-only frame looked unstyled (so filled, so hatched and
hidden) and every text run fell back to 16px sans-serif.

Supported: simple selectors — ``tag``, ``.class``, ``#id``, ``tag.class``,
``.a.b`` — in comma-separated lists, ordered by specificity and then source
order. Combinators, pseudo-classes, attribute selectors and ``@media`` are
ignored rather than guessed at. Cascade order, per CSS: presentation
attribute < stylesheet < inline ``style``.
"""

from __future__ import annotations

import re
from collections import OrderedDict

_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_AT_BLOCK_RE = re.compile(r"@[^{;]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}|@[^{;]*;", re.DOTALL)
_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_SIMPLE_SELECTOR_RE = re.compile(r"^([A-Za-z][\w-]*|\*)?((?:[.#][\w-]+)*)$")

_MAX_CACHED_DOCUMENTS = 8

# id(root) -> (root, rules). The root is held strongly so its id can't be
# reused by another document while the entry exists; bounded LRU.
_cache: OrderedDict[int, tuple[object, list]] = OrderedDict()


def _local_name(tag) -> str:
    return tag.split("}", 1)[-1] if isinstance(tag, str) else ""


def _parse_declarations(block: str) -> dict[str, str]:
    props = {}
    for decl in block.split(";"):
        if ":" not in decl:
            continue
        key, value = decl.split(":", 1)
        value = value.replace("!important", "").strip()
        if key.strip():
            props[key.strip().lower()] = value
    return props


def _parse_selector(text: str):
    text = text.strip()
    match = _SIMPLE_SELECTOR_RE.match(text)
    if not match or not text:
        return None
    tag = match.group(1) if match.group(1) not in (None, "*") else None
    classes = re.findall(r"\.([\w-]+)", match.group(2))
    ids = re.findall(r"#([\w-]+)", match.group(2))
    if len(ids) > 1:
        return None
    specificity = (len(ids), len(classes), 1 if tag else 0)
    return tag, set(classes), ids[0] if ids else None, specificity


def parse_stylesheet(css: str) -> list:
    css = _AT_BLOCK_RE.sub("", _COMMENT_RE.sub("", css))
    rules = []
    for order, (selectors, block) in enumerate(_RULE_RE.findall(css)):
        props = _parse_declarations(block)
        if not props:
            continue
        for selector in selectors.split(","):
            parsed = _parse_selector(selector)
            if parsed is not None:
                tag, classes, el_id, specificity = parsed
                rules.append((specificity, order, tag, classes, el_id, props))
    rules.sort(key=lambda rule: (rule[0], rule[1]))
    return rules


def _rules_for(el) -> list:
    root = el.getroottree().getroot()
    key = id(root)
    entry = _cache.get(key)
    if entry is not None and entry[0] is root:
        _cache.move_to_end(key)
        return entry[1]
    css = "\n".join(
        "".join(style.itertext()) for style in root.iter() if _local_name(style.tag) == "style"
    )
    rules = parse_stylesheet(css) if css.strip() else []
    _cache[key] = (root, rules)
    while len(_cache) > _MAX_CACHED_DOCUMENTS:
        _cache.popitem(last=False)
    return rules


def stylesheet_props(el) -> dict[str, str]:
    """Properties the document's ``<style>`` blocks assign to ``el`` itself
    (not inherited from ancestors — callers handle inheritance)."""
    rules = _rules_for(el)
    if not rules:
        return {}
    tag = _local_name(el.tag)
    classes = set((el.get("class") or "").split())
    el_id = el.get("id")
    props: dict[str, str] = {}
    for _specificity, _order, rule_tag, rule_classes, rule_id, rule_props in rules:
        if rule_tag is not None and rule_tag != tag:
            continue
        if rule_id is not None and rule_id != el_id:
            continue
        if not rule_classes <= classes:
            continue
        props.update(rule_props)
    return props
