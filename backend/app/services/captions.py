from __future__ import annotations

import re
from html import escape

CAPTION_LABEL_PATTERN = re.compile(
    r"^((?:figura|figure|fig\.|tabla|table)\s*\d+[a-z]?)\b\s*(.*)$",
    re.IGNORECASE | re.DOTALL,
)
CAPTION_SEPARATORS = ".:-–—|"
FIGURE_LABEL_PREFIXES = ("figura", "figure", "fig.")
NOTE_PATTERN = re.compile(
    r"^(?:nota|note|notas|notes|fuente|source|elaboraci[oó]n propia)\b",
    re.IGNORECASE,
)


def split_caption(text: str) -> tuple[str, str] | None:
    match = CAPTION_LABEL_PATTERN.match(text.strip())
    if not match:
        return None
    label, rest = match.group(1), match.group(2).strip()
    if rest[:1] and rest[0] in CAPTION_SEPARATORS:
        return label, rest[1:].strip()
    if rest[:1].islower():
        return None
    return label, rest


def is_caption(text: str, figures_only: bool = False) -> bool:
    parts = split_caption(text)
    if parts is None:
        return False
    return not figures_only or parts[0].casefold().startswith(FIGURE_LABEL_PREFIXES)


def is_note(text: str) -> bool:
    return bool(NOTE_PATTERN.match(text.strip()))


def caption_html(text: str) -> str:
    parts = split_caption(text)
    label, title = parts if parts else (text.strip(), "")
    html = f'<p class="figure-caption"><strong>{escape(label, quote=False)}</strong></p>'
    if title:
        html += f'\n<p class="figure-subtitle"><i>{escape(title, quote=False)}</i></p>'
    return html
