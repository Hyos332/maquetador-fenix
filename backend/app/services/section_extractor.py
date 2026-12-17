from __future__ import annotations

from dataclasses import dataclass
from html import escape

from app.models.article import ArticleTable, Figure, Section
from app.services.captions import caption_html, is_caption
from app.services.docx_numbering import ListInfo
from app.services.docx_parser import (
    ParagraphBlock,
    ParsedDocument,
    TableBlock,
    TableCell,
    block_has_media,
)
from app.services.table_classifier import collect_split_data_table_blocks, merge_table_blocks
from app.utils.strings import clean_word_text, normalize_for_match

MAIN_SECTION_TITLES = {
    "introduccion": "Introducción",
    "introduction": "Introduction",
    "metodo": "Método",
    "method": "Method",
    "methods": "Methods",
    "resultados": "Resultados",
    "results": "Results",
    "discusion y conclusiones": "Discusión y conclusiones",
    "discussion and conclusions": "Discussion and Conclusions",
    "agradecimientos": "Agradecimientos",
    "acknowledgements": "Acknowledgements",
    "acknowledgments": "Acknowledgments",
    "conflicto de intereses": "Conflicto de intereses",
    "conflict of interest": "Conflict of Interest",
    "conflicts of interest": "Conflicts of Interest",
}


BULLET_STYLES = ("disc", "circle", "square")
_OpenList = tuple[int, tuple[str, str, str]]


@dataclass(frozen=True)
class _ListItem:
    info: ListInfo
    html: str


class SectionExtractor:
    def extract(
        self,
        parsed: ParsedDocument,
        figures: list[Figure] | None = None,
        tables: list[ArticleTable] | None = None,
    ) -> list[Section]:
        sections: list[Section] = []
        current_title: str | None = None
        current_html: list[str | _ListItem] = []
        figures_by_block = _figures_by_block_index(figures or [])
        tables_by_block = _tables_by_block_index(tables or [])
        caption_block_indexes = {
            index
            for figure in figures or []
            for index in (figure.caption_block_index, figure.caption_title_block_index)
            if index is not None
        }
        captions_in_text_flow = {
            figure.caption_block_index
            for figure in figures or []
            if figure.caption_block_index is not None
            and (figure.group_id or figure.caption_precedes_image)
        }
        figure_subtitle_block_indexes = _figure_subtitle_block_indexes(parsed, figures or [])
        consumed_split_table_indexes: set[int] = set()

        for block_index, block in enumerate(parsed.blocks):
            if block_index in consumed_split_table_indexes:
                continue

            if current_title and block_index in figures_by_block:
                if (
                    isinstance(block, ParagraphBlock)
                    and block.body_html
                    and not is_caption(block.text)
                ):
                    current_html.append(f"<p>{block.body_html}</p>")
                if isinstance(block, TableBlock):
                    before_table_text, after_table_text = _media_table_text(block)
                    current_html.extend(before_table_text)
                current_html.extend(
                    f"<!-- FIGURE:{figure.number} -->"
                    for figure in figures_by_block[block_index]
                )
                if isinstance(block, TableBlock):
                    current_html.extend(after_table_text)
                if isinstance(block, ParagraphBlock) or block_has_media(block):
                    continue

            if isinstance(block, ParagraphBlock):
                text = clean_word_text(block.text)
                normalized = normalize_for_match(text.rstrip(":"))
                if normalized in {"referencias", "references"}:
                    break

                if block_index in caption_block_indexes and block_index not in captions_in_text_flow:
                    continue

                if normalized in MAIN_SECTION_TITLES:
                    if current_title:
                        sections.append(Section(title=current_title, html_content=_join_section_html(current_html)))
                    current_title = MAIN_SECTION_TITLES[normalized]
                    current_html = []
                    continue

                inline_heading = self._split_inline_heading(text)
                if inline_heading:
                    title, content = inline_heading
                    if current_title:
                        sections.append(Section(title=current_title, html_content=_join_section_html(current_html)))
                    current_title = title
                    current_html = [f"<p>{escape(content)}</p>"] if content else []
                    continue

                if current_title and text:
                    if block_index in captions_in_text_flow:
                        current_html.append(caption_html(text))
                    elif block_index in figure_subtitle_block_indexes:
                        current_html.append(f'<p class="figure-subtitle"><i>{escape(text)}</i></p>')
                    elif block.list_info:
                        current_html.append(_ListItem(block.list_info, block.html or escape(text)))
                    else:
                        current_html.append(f"<p>{block.html or escape(text)}</p>")
            elif isinstance(block, TableBlock) and current_title and block.rows:
                if block_index in tables_by_block:
                    current_html.append(f"<!-- TABLE:{tables_by_block[block_index].number} -->")
                    continue
                split_data_tables = collect_split_data_table_blocks(
                    parsed.blocks,
                    block_index,
                    blocked_indexes=set(tables_by_block),
                )
                if split_data_tables:
                    merged_table = merge_table_blocks(split_data_tables)
                    current_html.append(_table_to_html(merged_table))
                    consumed_split_table_indexes.update(
                        range(block_index + 1, block_index + len(split_data_tables))
                    )
                    continue
                current_html.append(_table_to_html(block))

        if current_title:
            sections.append(Section(title=current_title, html_content=_join_section_html(current_html)))

        return sections

    def _split_inline_heading(self, text: str) -> tuple[str, str] | None:
        if ":" not in text:
            return None

        raw_heading, content = text.split(":", 1)
        normalized = normalize_for_match(raw_heading)
        if normalized not in MAIN_SECTION_TITLES:
            return None

        return MAIN_SECTION_TITLES[normalized], content.strip()


def _join_section_html(parts: list[str | _ListItem]) -> str:
    output: list[str] = []
    open_lists: list[_OpenList] = []
    for part in parts:
        if not isinstance(part, _ListItem):
            _close_lists(output, open_lists, level=-1)
            output.append(part)
            continue

        info = part.info
        tag = "ol" if info.ordered else "ul"
        identity = (info.key, tag, info.html_type)
        _close_lists(output, open_lists, level=info.level)
        if open_lists and open_lists[-1][0] == info.level and open_lists[-1][1] != identity:
            _close_lists(output, open_lists, level=info.level - 1)

        if open_lists and open_lists[-1][0] == info.level:
            output[-1] += "</li>"
        else:
            output.append(_open_list_tag(tag, info))
            open_lists.append((info.level, identity))
        output.append(f"<li>{part.html}")

    _close_lists(output, open_lists, level=-1)
    return "\n".join(output)


def _close_lists(output: list[str], open_lists: list[_OpenList], level: int) -> None:
    while open_lists and open_lists[-1][0] > level:
        _, (_, tag, _) = open_lists.pop()
        output[-1] += "</li>"
        output.append(f"</{tag}>")


def _open_list_tag(tag: str, info: ListInfo) -> str:
    attributes = ""
    if not info.ordered:
        attributes += f' style="list-style-type: {BULLET_STYLES[info.level % len(BULLET_STYLES)]};"'
    if info.html_type and info.html_type != "1":
        attributes += f' type="{info.html_type}"'
    if info.ordered and info.number != 1:
        attributes += f' start="{info.number}"'
    return f"<{tag}{attributes}>"


def _table_to_html(block: TableBlock) -> str:
    rows = _table_rows(block)
    if not rows:
        return ""

    has_header = _looks_like_header_row(
        [cell.text for cell in rows[0]],
        [[cell.text for cell in row] for row in rows[1:]],
    )
    table_style = (
        "width: 85%; margin: 12px auto; border-collapse: collapse; "
        "font-size: 12px; line-height: 1.18;"
    )

    parts = [f'<table class="data-table" style="{table_style}">']
    body_rows = rows
    if has_header:
        parts.append("<thead>")
        parts.append(_table_row_html(rows[0], "th"))
        parts.append("</thead>")
        body_rows = rows[1:]

    parts.append("<tbody>")
    parts.extend(_table_row_html(row, "td") for row in body_rows)
    parts.append("</tbody>")
    parts.append("</table>")
    return "\n".join(parts)


def _table_rows(block: TableBlock) -> list[tuple[TableCell, ...]]:
    rows = list(block.cells) or [
        tuple(_text_cell(clean_word_text(cell)) for cell in row)
        for row in block.rows
    ]
    if any(cell.rowspan > 1 for row in rows for cell in row):
        return [row for row in rows if row]
    return [row for row in rows if any(clean_word_text(cell.text) for cell in row)]


def _text_cell(text: str) -> TableCell:
    return TableCell(text=text, html=_render_cell_text(text))


def _table_row_html(row: tuple[TableCell, ...], tag: str) -> str:
    return "<tr>" + "".join(_table_cell_html(cell, tag) for cell in row) + "</tr>"


def _table_cell_html(cell: TableCell, tag: str) -> str:
    default_align = "center" if tag == "th" else "left"
    padding = "3px 8px" if tag == "th" else "4px 8px"
    style = (
        f"border: 1px solid #111; padding: {padding}; "
        f"text-align: {cell.align or default_align}; vertical-align: top;"
    )
    spans = ""
    if cell.colspan > 1:
        spans += f' colspan="{cell.colspan}"'
    if cell.rowspan > 1:
        spans += f' rowspan="{cell.rowspan}"'
    return f'<{tag}{spans} style="{style}">{cell.html}</{tag}>'


def _looks_like_header_row(first_row: list[str], body_rows: list[list[str]]) -> bool:
    if not body_rows or len(first_row) < 2:
        return False
    if any(not cell for cell in first_row):
        return False
    if any(len(cell) > 80 for cell in first_row):
        return False

    uppercase_cells = [
        cell
        for cell in first_row
        if any(character.isalpha() for character in cell) and cell.upper() == cell
    ]
    short_cells = [cell for cell in first_row if len(cell.split()) <= 5]
    return len(uppercase_cells) == len(first_row) or len(short_cells) == len(first_row)


def _render_cell_text(text: str) -> str:
    return "<br>".join(escape(part.strip()) for part in text.split(" | ") if part.strip())


def _figures_by_block_index(figures: list[Figure]) -> dict[int, list[Figure]]:
    figures_by_block: dict[int, list[Figure]] = {}
    for figure in figures:
        if figure.block_index is None:
            continue
        figures_by_block.setdefault(figure.block_index, []).append(figure)
    return figures_by_block


def _tables_by_block_index(tables: list[ArticleTable]) -> dict[int, ArticleTable]:
    tables_by_block: dict[int, ArticleTable] = {}
    for table in tables:
        if table.block_index is None:
            continue
        tables_by_block[table.block_index] = table
    return tables_by_block


def _figure_subtitle_block_indexes(parsed: ParsedDocument, figures: list[Figure]) -> set[int]:
    indexes: set[int] = set()
    for figure in figures:
        caption_index = figure.caption_block_index
        figure_index = figure.block_index
        if caption_index is None or figure_index is None:
            continue
        if figure_index <= caption_index + 1:
            continue

        for block_index in range(caption_index + 1, figure_index):
            block = parsed.blocks[block_index]
            if not isinstance(block, ParagraphBlock):
                continue
            text = clean_word_text(block.text)
            if not text or _looks_like_caption_or_note(text):
                continue
            indexes.add(block_index)
    return indexes


def _looks_like_caption_or_note(text: str) -> bool:
    normalized = normalize_for_match(text.rstrip(":"))
    return normalized.startswith(
        (
            "figura ",
            "figure ",
            "tabla ",
            "table ",
            "fig. ",
            "nota",
            "note",
        )
    )


def _media_table_text(block: TableBlock) -> tuple[list[str], list[str]]:
    if not block.image_cell_positions and not block.chart_relationship_ids:
        return [], []

    media_rows = {row for row, _ in block.image_cell_positions}
    if not media_rows:
        return [], []

    first_media_row = min(media_rows)
    last_media_row = max(media_rows)
    before: list[str] = []
    after: list[str] = []

    for row_index, row in enumerate(block.rows):
        if row_index in media_rows:
            continue

        text = clean_word_text(" ".join(cell for cell in row if clean_word_text(cell)))
        if not text:
            continue

        html_text = f'<p class="figure-subtitle"><i>{escape(text)}</i></p>'
        if row_index < first_media_row:
            before.append(html_text)
        elif row_index > last_media_row:
            after.append(html_text)
        else:
            after.append(html_text)

    return before, after
