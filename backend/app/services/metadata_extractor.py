from __future__ import annotations

import re
from datetime import date

from app.exceptions import MetadataExtractionError
from app.models.article import Article, ArticleLanguage, Author
from app.services.docx_parser import ParagraphBlock, ParsedDocument, TableBlock
from app.utils.strings import normalize_for_match, normalize_whitespace

DOI_PATTERN = re.compile(r"\b(10\.\d{4,9}/[^\s)]+)", re.IGNORECASE)
EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
DATE_PATTERNS = {
    "received_date": re.compile(r"(?:Recibido|Received)\s*:?\s*(\d{2}/\d{2}/\d{2,4})", re.I),
    "reviewed_date": re.compile(r"(?:Revisado|Reviewed)\s*:?\s*(\d{2}/\d{2}/\d{2,4})", re.I),
    "accepted_date": re.compile(r"(?:Aceptado|Accepted)\s*:?\s*(\d{2}/\d{2}/\d{2,4})", re.I),
}
VOLUME_PATTERN = re.compile(
    r"\b(?P<volume>\d+)\((?P<issue>\d+)\)[\s,.;:]*(?:pp\.?)?[\s.]*(?P<pages>\d+\s*[-–—]\s*\d+)"
)
CITATION_PATTERN = re.compile(r"^\(\d{4}\)\s*MLS", re.IGNORECASE)
MANUSCRIPT_MARKERS = (
    "manuscript information",
    "informacion del manuscrito",
    "informacao do manuscrito",
)
INSTITUTION_TERMS = (
    "universidad",
    "university",
    "universidade",
    "universite",
    "instituto",
    "institute",
    "institucion",
    "college",
    "escuela",
    "school",
    "facultad",
    "faculty",
    "hospital",
)
AUTHOR_FOOTNOTE_PATTERN = re.compile(r"[\s\d*†‡]+$")


class MetadataExtractor:
    def extract(self, parsed: ParsedDocument) -> Article:
        paragraphs = [block for block in parsed.blocks if isinstance(block, ParagraphBlock) and block.text]
        header_article = self._extract_header_article(parsed, paragraphs)
        if header_article:
            return header_article

        doi = self._extract_doi(parsed.full_text)
        citation_index = self._find_citation_index(paragraphs, doi)

        first_title = self._paragraph_after(paragraphs, citation_index, offset=1)
        second_title = self._paragraph_after(paragraphs, citation_index, offset=2)
        author_name = self._paragraph_after(paragraphs, citation_index, offset=3)
        author_details = self._paragraph_after(paragraphs, citation_index, offset=4)
        author_extra_details = self._paragraph_after(paragraphs, citation_index, offset=5)
        if author_extra_details and ("@" in author_extra_details or "orcid" in author_extra_details.casefold()):
            author_details = f"{author_details or ''} {author_extra_details}".strip()

        if not first_title or not author_name:
            raise MetadataExtractionError("Could not identify article title and author.")

        dates = self._extract_dates(parsed.full_text)
        volume, issue, pages = self._extract_volume_issue_pages(
            paragraphs[citation_index].text if citation_index is not None else ""
        )
        abstract_es, keywords_es, abstract_en, keywords_en, language = self._extract_abstract_table(parsed)
        title_es, title_en = _assign_titles(first_title, second_title, language)

        return Article(
            language=language,
            journal=self._extract_journal_key(parsed.full_text),
            title_es=title_es,
            title_en=title_en,
            abstract_es=abstract_es,
            abstract_en=abstract_en,
            keywords_es=keywords_es,
            keywords_en=keywords_en,
            authors=[self._build_author(author_name, author_details)],
            doi=doi,
            volume=volume,
            issue=issue,
            pages=pages,
            **dates,
        )

    def _extract_doi(self, text: str) -> str | None:
        match = DOI_PATTERN.search(text)
        if not match:
            return None
        return match.group(1).rstrip(".,;")

    def _find_citation_index(
        self,
        paragraphs: list[ParagraphBlock],
        doi: str | None,
    ) -> int | None:
        if doi:
            for index, paragraph in enumerate(paragraphs):
                if doi in paragraph.text:
                    return index

        for index, paragraph in enumerate(paragraphs):
            if DOI_PATTERN.search(paragraph.text):
                return index
        return None

    def _paragraph_after(
        self,
        paragraphs: list[ParagraphBlock],
        citation_index: int | None,
        offset: int,
    ) -> str | None:
        if citation_index is None:
            return None
        target = citation_index + offset
        if target >= len(paragraphs):
            return None
        return paragraphs[target].text

    def _extract_header_article(
        self,
        parsed: ParsedDocument,
        paragraphs: list[ParagraphBlock],
    ) -> Article | None:
        front_end = self._front_matter_end(paragraphs)
        if front_end is None or front_end < 3:
            return None

        citation_index = self._find_header_citation_index(paragraphs[:front_end])
        title_start = citation_index + 1 if citation_index is not None else 0
        front_texts = [paragraph.text for paragraph in paragraphs[title_start:front_end]]
        author_start = _first_author_index(front_texts)
        if author_start is None or author_start == 0:
            return None

        first_title = front_texts[0]
        second_title = front_texts[1] if author_start > 1 else None
        authors = self._extract_header_authors(front_texts[author_start:])
        if not authors:
            return None

        front_text = self._front_matter_text(parsed)
        dates = self._extract_dates(front_text)
        volume, issue, pages = self._extract_volume_issue_pages(
            paragraphs[citation_index].text if citation_index is not None else ""
        )
        abstract_es, keywords_es, abstract_en, keywords_en, language = self._extract_abstract_table(parsed)
        title_es, title_en = _assign_titles(first_title, second_title, language)

        return Article(
            language=language,
            journal=self._extract_journal_key(front_text or parsed.full_text),
            title_es=title_es,
            title_en=title_en,
            abstract_es=abstract_es,
            abstract_en=abstract_en,
            keywords_es=keywords_es,
            keywords_en=keywords_en,
            authors=authors,
            doi=self._extract_doi(front_text),
            volume=volume,
            issue=issue,
            pages=pages,
            **dates,
        )

    def _front_matter_end(self, paragraphs: list[ParagraphBlock]) -> int | None:
        for index, paragraph in enumerate(paragraphs):
            normalized = normalize_for_match(paragraph.text)
            if normalized.startswith(MANUSCRIPT_MARKERS):
                return index
            if DATE_PATTERNS["received_date"].search(paragraph.text):
                return index
            if normalized.rstrip(":") in {"introduccion", "introduction", "introducao"}:
                return None
        return None

    def _extract_header_authors(self, author_texts: list[str]) -> list[Author]:
        lines = [line for text in author_texts for line in _split_trailing_author_name(text)]
        authors: list[Author] = []
        index = 0
        while index < len(lines):
            full_name = _clean_author_name(lines[index])
            index += 1
            detail_parts: list[str] = []

            while index < len(lines) and not _starts_author(lines, index):
                detail_parts.append(lines[index])
                index += 1

            if full_name and detail_parts:
                authors.append(self._build_author(full_name, " ".join(detail_parts)))

        return authors

    def _find_header_citation_index(self, paragraphs: list[ParagraphBlock]) -> int | None:
        for index, paragraph in enumerate(paragraphs[:3]):
            if VOLUME_PATTERN.search(paragraph.text) or CITATION_PATTERN.search(paragraph.text):
                return index
        return None

    def _front_matter_text(self, parsed: ParsedDocument) -> str:
        parts: list[str] = []
        for block in parsed.blocks:
            if isinstance(block, ParagraphBlock):
                if normalize_for_match(block.text) in {"introduction", "introduccion", "introducao"}:
                    break
                parts.append(block.text)
            else:
                parts.extend(cell for row in block.rows for cell in row)
        return "\n".join(part for part in parts if part)

    def _build_author(self, full_name: str | None, details: str | None) -> Author:
        details = details or ""
        email_match = EMAIL_PATTERN.search(details)
        institution, country = _parse_institution_country(details)

        return Author(
            full_name=full_name or "",
            email=email_match.group(0) if email_match else None,
            institution=institution,
            country=country,
            orcid=details,
        )

    def _extract_dates(self, text: str) -> dict[str, date | None]:
        values: dict[str, date | None] = {
            "received_date": None,
            "reviewed_date": None,
            "accepted_date": None,
        }

        for field_name, pattern in DATE_PATTERNS.items():
            match = pattern.search(text)
            if match:
                values[field_name] = _parse_short_date(match.group(1))

        return values

    def _extract_volume_issue_pages(self, citation: str) -> tuple[str | None, str | None, str | None]:
        match = VOLUME_PATTERN.search(citation)
        if not match:
            return None, None, None
        pages = re.sub(r"\s*[-–—]\s*", "-", match.group("pages"))
        return match.group("volume"), match.group("issue"), pages

    def _extract_abstract_table(
        self,
        parsed: ParsedDocument,
    ) -> tuple[str | None, list[str], str | None, list[str], ArticleLanguage]:
        abstract_es: str | None = None
        abstract_en: str | None = None
        keywords_es: list[str] = []
        keywords_en: list[str] = []
        first_abstract_label: str | None = None

        for block in parsed.blocks:
            if not isinstance(block, TableBlock):
                continue

            table_text = normalize_for_match(" ".join(cell for row in block.rows for cell in row))
            if "resumen" not in table_text or "abstract" not in table_text:
                continue

            for row in block.rows:
                if len(row) < 2:
                    continue

                label = normalize_for_match(row[0])
                if label.startswith("palabras clave"):
                    first_abstract_label = first_abstract_label or "es"
                    keywords_es = _split_keywords(row[0])
                    abstract_es = row[1]
                elif label.startswith("keywords"):
                    first_abstract_label = first_abstract_label or "en"
                    keywords_en = _split_keywords(row[0])
                    abstract_en = row[1]

        language = ArticleLanguage.ENGLISH if first_abstract_label == "en" else ArticleLanguage.SPANISH
        return abstract_es, keywords_es, abstract_en, keywords_en, language

    def _extract_journal_key(self, text: str) -> str:
        normalized = normalize_for_match(text)
        if "mlspci" in normalized or "pedagogy, culture and innovation" in normalized:
            return "mlspci"
        if "mls - educational research" in normalized or "mlser" in normalized:
            return "mlser"
        if "health" in normalized and "nutrition" in normalized:
            return "mlshnr"
        return "mlshnr"


def _parse_short_date(value: str) -> date:
    day, month, year_text = value.split("/")
    year = int(year_text)

    if len(year_text) == 2:
        year = 2000 + year if year < 70 else 1900 + year

    return date(year, int(month), int(day))


def _split_keywords(value: str) -> list[str]:
    if ":" not in value:
        return []
    raw_keywords = value.split(":", 1)[1].replace("|", " ")
    return [normalize_whitespace(keyword) for keyword in raw_keywords.split(",") if keyword.strip()]


def _parse_institution_country(details: str) -> tuple[str | None, str | None]:
    before_parentheses = normalize_whitespace(details.split("(", 1)[0])
    parenthetical_countries = [
        value
        for value in re.findall(r"\(([^()@]*?)\)", details)
        if "http" not in value.casefold() and "orcid" not in value.casefold()
    ]
    country = next((normalize_whitespace(value) for value in parenthetical_countries if value.strip()), None)
    institution = before_parentheses or None

    if before_parentheses and "," in before_parentheses:
        possible_institution, possible_country = before_parentheses.rsplit(",", 1)
        possible_country = normalize_whitespace(possible_country)
        if possible_country and len(possible_country.split()) <= 4:
            institution = normalize_whitespace(possible_institution) or institution
            country = country or possible_country

    return institution, country


def _looks_like_author_name(value: str) -> bool:
    name = _clean_author_name(value)
    normalized = normalize_for_match(name)
    if not normalized or name.isupper() or _has_contact(name):
        return False
    if any(char in normalized for char in ",:;()[]") or any(char.isdigit() for char in normalized):
        return False
    if any(term in normalized for term in INSTITUTION_TERMS):
        return False
    return 2 <= len(normalized.split()) <= 6


def _has_contact(value: str) -> bool:
    normalized = normalize_for_match(value)
    return "@" in normalized or "orcid" in normalized or "http" in normalized


def _looks_like_author_detail(value: str) -> bool:
    normalized = normalize_for_match(value)
    return _has_contact(value) or any(term in normalized for term in INSTITUTION_TERMS)


def _starts_author(lines: list[str], index: int) -> bool:
    return (
        index + 1 < len(lines)
        and _looks_like_author_name(lines[index])
        and _looks_like_author_detail(lines[index + 1])
        and any(_has_contact(line) for line in lines[index + 1 : index + 3])
    )


def _first_author_index(lines: list[str]) -> int | None:
    return next((index for index in range(len(lines)) if _starts_author(lines, index)), None)


def _clean_author_name(value: str) -> str:
    return normalize_whitespace(AUTHOR_FOOTNOTE_PATTERN.sub("", value))


def _split_trailing_author_name(text: str) -> list[str]:
    if ")" not in text or not _looks_like_author_detail(text):
        return [text]
    detail, trailing = text.rsplit(")", 1)
    trailing = trailing.strip()
    if trailing and _looks_like_author_name(trailing):
        return [f"{detail})", trailing]
    return [text]


def _assign_titles(
    first_title: str,
    second_title: str | None,
    language: ArticleLanguage,
) -> tuple[str | None, str | None]:
    if language == ArticleLanguage.ENGLISH:
        return second_title, first_title
    return first_title, second_title
