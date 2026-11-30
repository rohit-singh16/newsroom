from __future__ import annotations

import hashlib
import importlib.metadata
import unicodedata
from typing import Protocol


class ExtractorUnavailable(RuntimeError):
    pass


class ArticleTextExtractor(Protocol):
    name: str
    version: str | None

    def extract(self, page: bytes) -> str | None: ...


class TrafilaturaTextExtractor:
    """Trafilatura adapter over already-fetched HTML; it performs no downloads."""

    name = "trafilatura"

    def __init__(self) -> None:
        try:
            self.version = importlib.metadata.version("trafilatura")
        except importlib.metadata.PackageNotFoundError:
            self.version = None

    def extract(self, page: bytes) -> str | None:
        try:
            import trafilatura
        except ImportError as exc:
            raise ExtractorUnavailable("Trafilatura is not installed.") from exc
        return trafilatura.extract(
            page,
            output_format="txt",
            include_comments=False,
            include_tables=False,
            favor_precision=True,
        )


def normalize_extracted_text(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = unicodedata.normalize("NFKC", value).replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = [" ".join(line.split()) for line in normalized.split("\n")]
    compact = "\n".join(paragraph for paragraph in paragraphs if paragraph)
    return compact or None


def fingerprint_extracted_text(value: str) -> str:
    normalized = normalize_extracted_text(value)
    if normalized is None:
        raise ValueError("Cannot fingerprint empty extracted text.")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
