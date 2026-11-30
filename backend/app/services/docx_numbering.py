from __future__ import annotations

import re
from dataclasses import dataclass

from lxml import etree

WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS = {"w": WORD_NS}
MAX_LEVELS = 9
BULLET_MARKERS = ("•", "◦", "▪")
HTML_LIST_TYPES = {
    "lowerLetter": "a",
    "upperLetter": "A",
    "lowerRoman": "i",
    "upperRoman": "I",
}
LEVEL_PLACEHOLDER_PATTERN = re.compile(r"%([1-9])")
ROMAN_NUMERALS = (
    (1000, "m"),
    (900, "cm"),
    (500, "d"),
    (400, "cd"),
    (100, "c"),
    (90, "xc"),
    (50, "l"),
    (40, "xl"),
    (10, "x"),
    (9, "ix"),
    (5, "v"),
    (4, "iv"),
    (1, "i"),
)


@dataclass(frozen=True)
class ListInfo:
    key: str
    level: int
    ordered: bool
    html_type: str
    number: int
    marker: str


@dataclass(frozen=True)
class _Level:
    number_format: str
    text: str
    start: int


class NumberingResolver:
    def __init__(
        self,
        numbering_root: etree._Element | None = None,
        styles_root: etree._Element | None = None,
    ) -> None:
        self._levels: dict[str, dict[int, _Level]] = {}
        self._instances: dict[str, tuple[str, dict[int, int]]] = {}
        self._style_numbering: dict[str, tuple[str | None, int | None, str | None]] = {}
        self._counters: dict[str, list[int | None]] = {}
        self._started_instances: set[str] = set()
        if numbering_root is not None:
            self._read_numbering(numbering_root)
        if styles_root is not None:
            self._read_style_numbering(styles_root)

    def list_info(self, paragraph: etree._Element) -> ListInfo | None:
        num_id, level_index = self._numbering_reference(paragraph)
        if not num_id or num_id == "0" or num_id not in self._instances:
            return None

        abstract_id, start_overrides = self._instances[num_id]
        levels = self._levels.get(abstract_id, {})
        level = levels.get(level_index)
        if level is None or level.number_format == "none":
            return None

        counters = self._counters.setdefault(abstract_id, [None] * MAX_LEVELS)
        if num_id not in self._started_instances:
            self._started_instances.add(num_id)
            for override_level, start in start_overrides.items():
                counters[override_level] = start - 1

        current = counters[level_index]
        number = level.start if current is None else current + 1
        counters[level_index] = number
        for deeper_level in range(level_index + 1, MAX_LEVELS):
            counters[deeper_level] = None

        ordered = level.number_format != "bullet"
        return ListInfo(
            key=abstract_id,
            level=level_index,
            ordered=ordered,
            html_type=HTML_LIST_TYPES.get(level.number_format, "1") if ordered else "",
            number=number,
            marker=(
                self._marker(level, level_index, levels, counters) if ordered else _bullet(level_index)
            ),
        )

    def _numbering_reference(self, paragraph: etree._Element) -> tuple[str | None, int]:
        numbering = paragraph.find("w:pPr/w:numPr", NS)
        num_id = _value(numbering.find("w:numId", NS)) if numbering is not None else None
        level = _int_value(numbering.find("w:ilvl", NS)) if numbering is not None else None

        style = paragraph.find("w:pPr/w:pStyle", NS)
        style_num_id, style_level = self._resolve_style_numbering(_value(style))
        num_id = num_id or style_num_id
        level = level if level is not None else style_level
        return num_id, min(max(level or 0, 0), MAX_LEVELS - 1)

    def _resolve_style_numbering(self, style_id: str | None) -> tuple[str | None, int | None]:
        num_id = None
        level = None
        visited: set[str] = set()
        while style_id and style_id not in visited and style_id in self._style_numbering:
            visited.add(style_id)
            style_num_id, style_level, based_on = self._style_numbering[style_id]
            num_id = num_id or style_num_id
            level = level if level is not None else style_level
            style_id = based_on
        return num_id, level

    def _marker(
        self,
        level: _Level,
        level_index: int,
        levels: dict[int, _Level],
        counters: list[int | None],
    ) -> str:
        def replace(match: re.Match[str]) -> str:
            referenced_index = int(match.group(1)) - 1
            referenced_level = levels.get(referenced_index, level)
            value = counters[referenced_index]
            if value is None:
                value = referenced_level.start
            return _format_number(value, referenced_level.number_format)

        text = level.text or f"%{level_index + 1}."
        return LEVEL_PLACEHOLDER_PATTERN.sub(replace, text)

    def _read_numbering(self, numbering_root: etree._Element) -> None:
        for abstract in numbering_root.findall("w:abstractNum", NS):
            abstract_id = abstract.get(_w("abstractNumId"))
            if abstract_id is None:
                continue
            levels: dict[int, _Level] = {}
            for level in abstract.findall("w:lvl", NS):
                level_index = _int_attribute(level, "ilvl")
                if level_index is None or level_index >= MAX_LEVELS:
                    continue
                start = _int_value(level.find("w:start", NS))
                levels[level_index] = _Level(
                    number_format=_value(level.find("w:numFmt", NS)) or "decimal",
                    text=_value(level.find("w:lvlText", NS)) or "",
                    start=start if start is not None else 1,
                )
            self._levels[abstract_id] = levels

        for instance in numbering_root.findall("w:num", NS):
            num_id = instance.get(_w("numId"))
            abstract_id = _value(instance.find("w:abstractNumId", NS))
            if num_id is None or abstract_id is None:
                continue
            start_overrides: dict[int, int] = {}
            for override in instance.findall("w:lvlOverride", NS):
                level_index = _int_attribute(override, "ilvl")
                start = _int_value(override.find("w:startOverride", NS))
                if level_index is not None and start is not None and level_index < MAX_LEVELS:
                    start_overrides[level_index] = start
            self._instances[num_id] = (abstract_id, start_overrides)

    def _read_style_numbering(self, styles_root: etree._Element) -> None:
        for style in styles_root.findall("w:style", NS):
            style_id = style.get(_w("styleId"))
            if not style_id:
                continue
            numbering = style.find("w:pPr/w:numPr", NS)
            based_on = _value(style.find("w:basedOn", NS))
            num_id = _value(numbering.find("w:numId", NS)) if numbering is not None else None
            level = _int_value(numbering.find("w:ilvl", NS)) if numbering is not None else None
            self._style_numbering[style_id] = (num_id, level, based_on)


def _format_number(value: int, number_format: str) -> str:
    if number_format in {"lowerLetter", "upperLetter"}:
        letters = _letters(value)
        return letters.upper() if number_format == "upperLetter" else letters
    if number_format in {"lowerRoman", "upperRoman"}:
        roman = _roman(value)
        return roman.upper() if number_format == "upperRoman" else roman
    if number_format == "decimalZero":
        return f"{value:02d}"
    return str(value)


def _letters(value: int) -> str:
    if value < 1:
        return str(value)
    letter = chr(ord("a") + (value - 1) % 26)
    return letter * ((value - 1) // 26 + 1)


def _roman(value: int) -> str:
    if value < 1:
        return str(value)
    parts = []
    for amount, numeral in ROMAN_NUMERALS:
        count, value = divmod(value, amount)
        parts.append(numeral * count)
    return "".join(parts)


def _bullet(level_index: int) -> str:
    return BULLET_MARKERS[level_index % len(BULLET_MARKERS)]


def _value(node: etree._Element | None) -> str | None:
    return node.get(_w("val")) if node is not None else None


def _int_value(node: etree._Element | None) -> int | None:
    return _int_attribute(node, "val") if node is not None else None


def _int_attribute(node: etree._Element, name: str) -> int | None:
    try:
        return int(node.get(_w(name), ""))
    except ValueError:
        return None


def _w(name: str) -> str:
    return f"{{{WORD_NS}}}{name}"
