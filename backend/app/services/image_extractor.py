from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from PIL import Image, ImageChops

from app.models.article import Figure
from app.services.captions import is_caption, is_note, split_caption
from app.services.docx_parser import (
    DocumentBlock,
    ImageCrop,
    ParagraphBlock,
    ParsedDocument,
    TableBlock,
    block_has_media,
)
from app.utils.files import ensure_directory, ensure_within_directory
from app.utils.strings import clean_word_text, normalize_for_match

CAPTION_SEARCH_DISTANCE = 3
CAPTION_TITLE_MAX_WORDS = 40
VECTOR_RENDER_SCALE = 3
VECTOR_TRIM_PADDING = 12


@dataclass(frozen=True)
class ImageExtractionResult:
    figures: list[Figure]
    warnings: list[str] = field(default_factory=list)


class ImageExtractor:
    def extract_figures(
        self,
        parsed: ParsedDocument,
        output_dir: Path | None = None,
    ) -> ImageExtractionResult:
        figures: list[Figure] = []
        warnings: list[str] = []
        if output_dir:
            ensure_directory(output_dir)

        seen_relationship_ids: set[str] = set()
        claimed_captions: dict[int, int] = {}
        chart_exports = self._export_chart_images(parsed) if parsed.chart_relationships else []
        chart_export_index = 0
        for block_index, block in enumerate(parsed.blocks):
            if (
                not block.image_relationship_ids
                and not block.chart_relationship_ids
            ) or self._is_journal_header_image_block(block_index, block):
                continue

            own_caption = None
            if isinstance(block, ParagraphBlock):
                own_caption = self._caption_from_image_block(block)
            caption_match = (
                own_caption
                or self._find_caption(parsed, block_index, claimed_captions)
                or self._caption_from_image_block(block)
            )
            caption, caption_block_index = caption_match if caption_match else (None, None)
            if caption_block_index is not None:
                claimed_captions.setdefault(caption_block_index, block_index)
            caption_title_block_index = None
            if caption and (caption_block_index is None or caption_block_index > block_index):
                caption, caption_title_block_index = _with_following_title(
                    parsed,
                    caption,
                    block_index if caption_block_index is None else caption_block_index,
                )
            embedded_text = _block_text(block)
            image_relationship_ids = list(block.image_relationship_ids)
            table_captions = self._table_image_captions(block, caption, len(image_relationship_ids))
            table_positions = self._table_image_positions(block, len(image_relationship_ids))
            group_id = f"figure-table-{block_index}" if table_positions else None

            for image_index, relationship_id in enumerate(image_relationship_ids):
                if relationship_id in seen_relationship_ids:
                    continue
                seen_relationship_ids.add(relationship_id)

                relationship = parsed.image_relationships.get(relationship_id)
                if not relationship:
                    warnings.append(f"Image relationship not found: {relationship_id}")
                    continue

                figure_number = len(figures) + 1
                output_filename = f"Figure_{figure_number}.PNG"
                if output_dir:
                    try:
                        self._write_png(
                            parsed,
                            relationship.package_path,
                            output_dir / output_filename,
                            relationship.crop,
                        )
                    except OSError as exc:
                        warnings.append(f"Could not convert {relationship.package_path}: {exc}")

                figures.append(
                    Figure(
                        number=figure_number,
                        source=Path(relationship.package_path),
                        output_filename=output_filename,
                        caption=table_captions[image_index] if image_index < len(table_captions) else caption,
                        block_index=block_index,
                        caption_block_index=caption_block_index,
                        caption_title_block_index=caption_title_block_index,
                        group_id=group_id,
                        group_row=table_positions[image_index][0] if image_index < len(table_positions) else None,
                        group_col=table_positions[image_index][1] if image_index < len(table_positions) else None,
                    )
                )
                self._warn_if_complex_image_text(
                    warnings,
                    output_filename,
                    embedded_text,
                    caption,
                    handled=bool(table_captions),
                )

            for relationship_id in block.chart_relationship_ids:
                if relationship_id in seen_relationship_ids:
                    continue
                seen_relationship_ids.add(relationship_id)

                relationship = parsed.chart_relationships.get(relationship_id)
                if not relationship:
                    warnings.append(f"Chart relationship not found: {relationship_id}")
                    continue

                figure_number = len(figures) + 1
                output_filename = f"Figure_{figure_number}.PNG"
                if output_dir:
                    if chart_export_index >= len(chart_exports):
                        warnings.append(f"Could not export chart {relationship.package_path}.")
                    else:
                        chart_exports[chart_export_index].save(output_dir / output_filename, format="PNG")
                chart_export_index += 1

                figures.append(
                    Figure(
                        number=figure_number,
                        source=Path(relationship.package_path),
                        output_filename=output_filename,
                        caption=caption,
                        block_index=block_index,
                        caption_block_index=caption_block_index,
                        caption_title_block_index=caption_title_block_index,
                    )
                )
                self._warn_if_complex_image_text(warnings, output_filename, embedded_text, caption)

        return ImageExtractionResult(figures=figures, warnings=warnings)

    def _find_caption(
        self,
        parsed: ParsedDocument,
        block_index: int,
        claimed_captions: dict[int, int],
    ) -> tuple[str, int] | None:
        for direction in (-1, 1):
            for distance in range(1, CAPTION_SEARCH_DISTANCE + 1):
                candidate_index = block_index + direction * distance
                if candidate_index < 0 or candidate_index >= len(parsed.blocks):
                    break

                candidate = parsed.blocks[candidate_index]
                if not isinstance(candidate, ParagraphBlock) or block_has_media(candidate):
                    break
                if claimed_captions.get(candidate_index, block_index) != block_index:
                    continue
                if candidate.text and is_caption(candidate.text):
                    if _caption_introduces_other_block(parsed, candidate_index, block_index):
                        break
                    return candidate.text, candidate_index

        return None

    def _caption_from_image_block(self, block: DocumentBlock) -> tuple[str, int | None] | None:
        text = _block_text(block)
        if not text or not is_caption(text):
            return None
        return text, None

    def _table_image_captions(
        self,
        block: DocumentBlock,
        base_caption: str | None,
        image_count: int,
    ) -> list[str]:
        if not isinstance(block, TableBlock) or image_count <= 1:
            return []

        positioned_cells = self._table_positioned_image_cells(block, image_count)
        return [_join_caption(base_caption, cell) for cell in positioned_cells]

    def _table_image_positions(
        self,
        block: DocumentBlock,
        image_count: int,
    ) -> list[tuple[int, int]]:
        if not isinstance(block, TableBlock) or image_count <= 1:
            return []

        positions = list(block.image_cell_positions)
        if len(positions) != image_count:
            return []

        return positions

    def _table_positioned_image_cells(self, block: TableBlock, image_count: int) -> list[str]:
        positions = list(block.image_cell_positions)
        if len(positions) != image_count:
            return []

        cells: list[str] = []
        for row_index, col_index in positions:
            if row_index >= len(block.rows) or col_index >= len(block.rows[row_index]):
                return []
            cells.append(clean_word_text(block.rows[row_index][col_index]))

        return cells

    def _warn_if_complex_image_text(
        self,
        warnings: list[str],
        output_filename: str,
        embedded_text: str,
        caption: str | None,
        handled: bool = False,
    ) -> None:
        if handled:
            return
        if not embedded_text or is_caption(embedded_text):
            return
        if caption and normalize_for_match(embedded_text) == normalize_for_match(caption):
            return
        warnings.append(
            f"{output_filename} is embedded with extra text in the DOCX; review the figure placement/caption."
        )

    def _is_journal_header_image_block(self, block_index: int, block: DocumentBlock) -> bool:
        if block_index > 2:
            return False

        text = ""
        if isinstance(block, ParagraphBlock):
            text = block.text
        elif isinstance(block, TableBlock):
            text = " ".join(cell for row in block.rows for cell in row)

        normalized = normalize_for_match(text)
        if "mlsjournals" in normalized:
            return True
        return "issn" in normalized and ("mls" in normalized or "journal" in normalized)

    def _write_png(
        self,
        parsed: ParsedDocument,
        package_path: str,
        output_path: Path,
        crop: ImageCrop | None = None,
    ) -> None:
        suffix = Path(package_path).suffix.lower()
        with ZipFile(parsed.path) as archive:
            data = archive.read(package_path)

        if suffix in {".emf", ".wmf"}:
            self._convert_vector_with_libreoffice(data, suffix, output_path)
            return

        if suffix == ".png" and crop is None:
            output_path.write_bytes(data)
            return

        with Image.open(BytesIO(data)) as image:
            if image.mode == "CMYK":
                image = image.convert("RGB")
            _apply_crop(image, crop).save(output_path, format="PNG")

    def _convert_vector_with_libreoffice(self, data: bytes, suffix: str, output_path: Path) -> None:
        libreoffice = shutil.which("libreoffice")
        if not libreoffice:
            raise OSError("libreoffice is required to convert EMF/WMF images.")

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            input_path = temp_path / f"source{suffix}"
            input_path.write_bytes(data)
            ensure_within_directory(temp_path, input_path)

            page_path = _libreoffice_png(libreoffice, input_path, temp_path / "page")
            with Image.open(page_path) as page:
                width, height = page.size
            render_path = _libreoffice_png(
                libreoffice,
                input_path,
                temp_path / "render",
                (width * VECTOR_RENDER_SCALE, height * VECTOR_RENDER_SCALE),
            )
            with Image.open(render_path) as rendered:
                _trim_page_background(rendered).save(output_path, format="PNG")

    def _export_chart_images(self, parsed: ParsedDocument) -> list[Image.Image]:
        libreoffice = shutil.which("libreoffice")
        if not libreoffice:
            return []

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            subprocess.run(
                [
                    libreoffice,
                    "--headless",
                    "--convert-to",
                    "html",
                    "--outdir",
                    str(temp_path),
                    str(parsed.path),
                ],
                check=True,
                capture_output=True,
                timeout=60,
            )

            images: list[Image.Image] = []
            for path in sorted(temp_path.iterdir(), key=lambda item: item.stat().st_mtime_ns):
                if path.suffix.lower() not in {".gif", ".png", ".jpg", ".jpeg"}:
                    continue
                with Image.open(path) as image:
                    width, height = image.size
                    if width < 300 or height < 200:
                        continue
                   
                    images.append(image.convert("RGBA").copy())

            return images


def _libreoffice_png(
    libreoffice: str,
    input_path: Path,
    output_dir: Path,
    size: tuple[int, int] | None = None,
) -> Path:
    export_filter = "png"
    if size:
        export_filter = (
            'png:draw_png_Export:{"PixelWidth":{"type":"long","value":"%d"},'
            '"PixelHeight":{"type":"long","value":"%d"}}' % size
        )
    subprocess.run(
        [
            libreoffice,
            "--headless",
            "--convert-to",
            export_filter,
            "--outdir",
            str(output_dir),
            str(input_path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    converted_path = output_dir / f"{input_path.stem}.png"
    ensure_within_directory(output_dir, converted_path)
    if not converted_path.exists():
        raise OSError("libreoffice did not create a PNG file.")
    return converted_path


def _apply_crop(image: Image.Image, crop: ImageCrop | None) -> Image.Image:
    if crop is None:
        return image
    width, height = image.size
    box = (
        round(width * crop.left),
        round(height * crop.top),
        round(width * (1 - crop.right)),
        round(height * (1 - crop.bottom)),
    )
    if box[2] <= box[0] or box[3] <= box[1]:
        return image
    return image.crop(box)


def _trim_page_background(image: Image.Image) -> Image.Image:
    page = Image.new("RGB", image.size, "white")
    page.paste(image, mask=image.getchannel("A") if "A" in image.getbands() else None)
    content_box = ImageChops.difference(page, Image.new("RGB", page.size, "white")).getbbox()
    if not content_box:
        return page
    padding = VECTOR_TRIM_PADDING
    left, top, right, bottom = content_box
    return page.crop(
        (
            max(left - padding, 0),
            max(top - padding, 0),
            min(right + padding, page.width),
            min(bottom + padding, page.height),
        )
    )


def _block_text(block: DocumentBlock) -> str:
    if isinstance(block, ParagraphBlock):
        return clean_word_text(block.text)
    return clean_word_text(" ".join(cell for row in block.rows for cell in row if cell))


def _caption_introduces_other_block(
    parsed: ParsedDocument,
    caption_index: int,
    image_index: int,
) -> bool:
    caption_parts = split_caption(parsed.blocks[caption_index].text)
    expects_title = bool(caption_parts) and not caption_parts[1]
    has_title = False
    for next_index in range(caption_index + 1, len(parsed.blocks)):
        if next_index == image_index:
            return False
        block = parsed.blocks[next_index]
        if isinstance(block, TableBlock):
            return has_title or not block_has_media(block)
        if block_has_media(block):
            return has_title
        if not block.text:
            continue
        if has_title or not expects_title or not _looks_like_caption_title(block.text):
            return False
        has_title = True
    return False


def _with_following_title(
    parsed: ParsedDocument,
    caption: str,
    anchor_index: int,
) -> tuple[str, int | None]:
    parts = split_caption(caption)
    title_index = anchor_index + 1
    if not parts or parts[1] or title_index >= len(parsed.blocks):
        return caption, None
    block = parsed.blocks[title_index]
    if (
        not isinstance(block, ParagraphBlock)
        or block_has_media(block)
        or not _is_italic_paragraph(block)
        or not _looks_like_caption_title(block.text)
    ):
        return caption, None
    return f"{parts[0]}. {block.text}", title_index


def _is_italic_paragraph(block: ParagraphBlock) -> bool:
    html = block.html
    return html.startswith("<i>") and html.endswith("</i>") and html.count("<i>") == 1


def _looks_like_caption_title(text: str) -> bool:
    return (
        not is_caption(text)
        and not is_note(text)
        and len(text.split()) <= CAPTION_TITLE_MAX_WORDS
    )


def _join_caption(base_caption: str | None, detail: str) -> str:
    if not base_caption:
        return detail
    if not detail:
        return base_caption
    if normalize_for_match(detail).startswith(normalize_for_match(base_caption)):
        return detail
    return f"{base_caption}. {detail}"
