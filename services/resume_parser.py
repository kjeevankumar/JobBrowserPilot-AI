"""Resume parser supporting PDF (PyMuPDF) and DOCX (python-docx) without OCR."""

from __future__ import annotations

import io
import logging
import zipfile
from enum import Enum
from pathlib import Path
from xml.etree import ElementTree

import docx
from docx.opc.exceptions import PackageNotFoundError
import pymupdf
from pydantic import BaseModel, Field

logger = logging.getLogger("browserpilot.resume_parser")

MAX_RESUME_BYTES = 10 * 1024 * 1024  # 10 MB
_MIN_SCANNED_PDF_NON_WS_CHARS = 50
_MIN_TEXT_ONLY_PDF_NON_WS_CHARS = 30
_OLE2_MAGIC = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"

_ALLOWED_EXTENSIONS = {".pdf", ".docx"}
_ALLOWED_MIMES_BY_EXT: dict[str, set[str]] = {
    ".pdf": {"application/pdf"},
    ".docx": {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/octet-stream",
    },
}


class ResumeParseStatus(str, Enum):
    """Outcome status of resume text extraction."""

    SUCCESS = "SUCCESS"
    OCR_REQUIRED = "OCR_REQUIRED"
    EMPTY_DOCUMENT = "EMPTY_DOCUMENT"
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
    PASSWORD_PROTECTED = "PASSWORD_PROTECTED"
    CORRUPTED_FILE = "CORRUPTED_FILE"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"


class ResumeMetadata(BaseModel):
    """Non-sensitive metadata collected during resume parsing."""

    filename: str
    extension: str
    mime_type: str | None = None
    file_size_bytes: int = Field(ge=0)
    page_count: int | None = None
    paragraph_count: int | None = None
    table_count: int | None = None
    char_count: int = 0
    word_count: int = 0
    has_images: bool = False
    document_title: str | None = None


class ResumeParseResult(BaseModel):
    """Result contract returned by `ResumeParser`."""

    status: ResumeParseStatus
    success: bool
    text: str = ""
    metadata: ResumeMetadata
    warnings: list[str] = Field(default_factory=list)
    error_message: str | None = None


def _normalize_extracted_text(chunks: list[str]) -> str:
    lines: list[str] = []
    for chunk in chunks:
        for raw_line in chunk.splitlines():
            line = " ".join(raw_line.split())
            if line:
                lines.append(line)
    return "\n".join(lines).strip()


def _non_whitespace_len(text: str) -> int:
    return sum(1 for ch in text if not ch.isspace())


def _parse_pdf_bytes(
    file_bytes: bytes,
    filename: str,
    mime_type: str | None,
) -> ResumeParseResult:
    base_meta = ResumeMetadata(
        filename=filename,
        extension=".pdf",
        mime_type=mime_type,
        file_size_bytes=len(file_bytes),
    )

    try:
        doc = pymupdf.open(stream=file_bytes, filetype="pdf")
    except Exception:
        logger.warning("Failed to open PDF '%s' (size=%d bytes).", filename, len(file_bytes))
        return ResumeParseResult(
            status=ResumeParseStatus.CORRUPTED_FILE,
            success=False,
            metadata=base_meta,
            error_message="The PDF file appears to be corrupted or unreadable.",
        )

    try:
        if doc.needs_pass or doc.is_encrypted:
            logger.info("PDF '%s' is password-protected.", filename)
            return ResumeParseResult(
                status=ResumeParseStatus.PASSWORD_PROTECTED,
                success=False,
                metadata=base_meta.model_copy(update={"page_count": len(doc)}),
                error_message="This PDF is password-protected. Please upload an unlocked PDF.",
            )

        page_texts: list[str] = []
        has_images = False
        for page in doc:
            page_texts.append(page.get_text("text") or "")
            if not has_images and page.get_images(full=False):
                has_images = True

        extracted = _normalize_extracted_text(page_texts)
        non_ws = _non_whitespace_len(extracted)
        words = len(extracted.split()) if extracted else 0
        raw_title = (doc.metadata or {}).get("title") or None
        doc_title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None

        meta = base_meta.model_copy(
            update={
                "page_count": len(doc),
                "char_count": len(extracted),
                "word_count": words,
                "has_images": has_images,
                "document_title": doc_title,
            }
        )

        if non_ws == 0 and not has_images:
            return ResumeParseResult(
                status=ResumeParseStatus.EMPTY_DOCUMENT,
                success=False,
                metadata=meta,
                error_message="The uploaded PDF contains no extractable text.",
            )

        if (has_images and non_ws < _MIN_SCANNED_PDF_NON_WS_CHARS) or (
            0 < non_ws < _MIN_TEXT_ONLY_PDF_NON_WS_CHARS
        ):
            warning = (
                "This PDF appears to be scanned or image-based with insufficient extractable text. "
                "OCR is not supported in this MVP; please upload a text-based PDF or DOCX."
            )
            return ResumeParseResult(
                status=ResumeParseStatus.OCR_REQUIRED,
                success=False,
                text=extracted,
                metadata=meta,
                warnings=[warning],
                error_message=warning,
            )

        logger.info(
            "Parsed PDF '%s': pages=%d, chars=%d, words=%d.",
            filename,
            meta.page_count or 0,
            meta.char_count,
            meta.word_count,
        )
        return ResumeParseResult(
            status=ResumeParseStatus.SUCCESS,
            success=True,
            text=extracted,
            metadata=meta,
        )
    except Exception:
        logger.warning("Error extracting pages from PDF '%s'.", filename)
        return ResumeParseResult(
            status=ResumeParseStatus.CORRUPTED_FILE,
            success=False,
            metadata=base_meta,
            error_message="Unable to extract text from the PDF file; it may be corrupted.",
        )
    finally:
        doc.close()


def _parse_docx_bytes(
    file_bytes: bytes,
    filename: str,
    mime_type: str | None,
) -> ResumeParseResult:
    base_meta = ResumeMetadata(
        filename=filename,
        extension=".docx",
        mime_type=mime_type,
        file_size_bytes=len(file_bytes),
    )

    if file_bytes.startswith(_OLE2_MAGIC):
        if b"EncryptedPackage" in file_bytes:
            logger.info("DOCX '%s' is password-protected.", filename)
            return ResumeParseResult(
                status=ResumeParseStatus.PASSWORD_PROTECTED,
                success=False,
                metadata=base_meta,
                error_message="This DOCX file is password-protected. Please upload an unlocked DOCX.",
            )
        return ResumeParseResult(
            status=ResumeParseStatus.CORRUPTED_FILE,
            success=False,
            metadata=base_meta,
            error_message="Invalid DOCX structure (binary/legacy Office file is not supported).",
        )

    try:
        document = docx.Document(io.BytesIO(file_bytes))
    except (zipfile.BadZipFile, PackageNotFoundError, ValueError, KeyError, ElementTree.ParseError):
        logger.warning("Failed to open DOCX '%s' (size=%d bytes).", filename, len(file_bytes))
        return ResumeParseResult(
            status=ResumeParseStatus.CORRUPTED_FILE,
            success=False,
            metadata=base_meta,
            error_message="The DOCX file appears to be corrupted or not a valid Word document.",
        )
    except Exception:
        logger.warning("Unexpected error opening DOCX '%s'.", filename)
        return ResumeParseResult(
            status=ResumeParseStatus.CORRUPTED_FILE,
            success=False,
            metadata=base_meta,
            error_message="Unable to read the DOCX file.",
        )

    chunks: list[str] = []
    for paragraph in document.paragraphs:
        if paragraph.text and paragraph.text.strip():
            chunks.append(paragraph.text)

    for table in document.tables:
        for row in table.rows:
            seen_cells: set[int] = set()
            row_parts: list[str] = []
            for cell in row.cells:
                tc_id = id(cell._tc)
                if tc_id in seen_cells:
                    continue
                seen_cells.add(tc_id)
                cell_text = " ".join(cell.text.split())
                if cell_text:
                    row_parts.append(cell_text)
            if row_parts:
                chunks.append(" | ".join(row_parts))

    extracted = _normalize_extracted_text(chunks)
    non_ws = _non_whitespace_len(extracted)
    words = len(extracted.split()) if extracted else 0
    core_title = getattr(document.core_properties, "title", None) or None
    doc_title = core_title.strip() if isinstance(core_title, str) and core_title.strip() else None

    meta = base_meta.model_copy(
        update={
            "paragraph_count": len(document.paragraphs),
            "table_count": len(document.tables),
            "char_count": len(extracted),
            "word_count": words,
            "document_title": doc_title,
        }
    )

    if non_ws == 0:
        return ResumeParseResult(
            status=ResumeParseStatus.EMPTY_DOCUMENT,
            success=False,
            metadata=meta,
            error_message="The uploaded DOCX document contains no readable text.",
        )

    logger.info(
        "Parsed DOCX '%s': paragraphs=%d, tables=%d, chars=%d.",
        filename,
        meta.paragraph_count or 0,
        meta.table_count or 0,
        meta.char_count,
    )
    return ResumeParseResult(
        status=ResumeParseStatus.SUCCESS,
        success=True,
        text=extracted,
        metadata=meta,
    )


def parse_resume_bytes(
    file_bytes: bytes,
    filename: str,
    mime_type: str | None = None,
    max_bytes: int = MAX_RESUME_BYTES,
) -> ResumeParseResult:
    """Validate and extract readable text from uploaded PDF or DOCX bytes."""
    safe_name = Path(filename).name if filename else "unknown"
    ext = Path(safe_name).suffix.lower()
    normalized_mime = mime_type.split(";")[0].strip().lower() if mime_type else None

    base_meta = ResumeMetadata(
        filename=safe_name,
        extension=ext,
        mime_type=normalized_mime,
        file_size_bytes=len(file_bytes),
    )

    if ext not in _ALLOWED_EXTENSIONS:
        return ResumeParseResult(
            status=ResumeParseStatus.UNSUPPORTED_FORMAT,
            success=False,
            metadata=base_meta,
            error_message=(
                f"Unsupported file extension '{ext or 'none'}'. Only PDF and DOCX resumes are supported."
            ),
        )

    if normalized_mime and normalized_mime not in _ALLOWED_MIMES_BY_EXT[ext]:
        return ResumeParseResult(
            status=ResumeParseStatus.UNSUPPORTED_FORMAT,
            success=False,
            metadata=base_meta,
            error_message=(
                f"MIME type '{normalized_mime}' does not match expected format for '{ext}'."
            ),
        )

    if len(file_bytes) == 0:
        return ResumeParseResult(
            status=ResumeParseStatus.EMPTY_DOCUMENT,
            success=False,
            metadata=base_meta,
            error_message="The uploaded file is empty (0 bytes).",
        )

    if len(file_bytes) > max_bytes:
        return ResumeParseResult(
            status=ResumeParseStatus.FILE_TOO_LARGE,
            success=False,
            metadata=base_meta,
            error_message=f"File exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB.",
        )

    if ext == ".pdf":
        return _parse_pdf_bytes(file_bytes, safe_name, normalized_mime)
    return _parse_docx_bytes(file_bytes, safe_name, normalized_mime)


def parse_resume_file(
    file_path: Path | str,
    mime_type: str | None = None,
    max_bytes: int = MAX_RESUME_BYTES,
) -> ResumeParseResult:
    """Read a local PDF or DOCX file and parse it."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Resume file not found: {path}")
    return parse_resume_bytes(
        file_bytes=path.read_bytes(),
        filename=path.name,
        mime_type=mime_type,
        max_bytes=max_bytes,
    )
