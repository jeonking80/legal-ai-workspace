"""업로드 파일 → 정규화된 텍스트.

이후의 모든 오프셋(청크·인용 단위·PII)은 여기서 만든 정규화 텍스트를 기준으로 한다.
"""

from __future__ import annotations

import io
import re
import unicodedata
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field

import docx
import pypdf
import pypdfium2 as pdfium
from docx.document import Document as DocxDocument
from docx.oxml.ns import qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph

from app.core.errors import AppError

SUPPORTED = (".pdf", ".docx", ".md", ".txt")
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TEXT_CHARS = 200_000  # 로컬 개인정보 탐지가 CPU 를 독차지하지 않는 범위(약 20초)
_MAX_UNZIPPED_BYTES = 200 * 1024 * 1024
_MIN_CHARS_PER_PAGE = 30
_MIN_CHARS_TOTAL = 50


class UnsupportedFileFormatError(AppError):
    code = "UNSUPPORTED_FILE_FORMAT"
    http_status = 415


class ScannedPdfUnsupportedError(AppError):
    code = "SCANNED_PDF_UNSUPPORTED"
    http_status = 422


class FileTooLargeError(AppError):
    code = "FILE_TOO_LARGE"
    http_status = 413


class UnreadableFileError(AppError):
    code = "UNREADABLE_FILE"
    http_status = 422


@dataclass(frozen=True)
class ParsedFile:
    text: str
    # 내용이 일부 빠졌을 수 있음을 검수 화면에 알리는 안내(원문 내용은 담지 않는다).
    warnings: list[str] = field(default_factory=list)


def _visible(text: str) -> int:
    return len(re.sub(r"\s", "", text))


def normalize(text: str) -> str:
    """NFC, 줄바꿈 통일, 제어·폭 없는 문자 제거, 줄 끝 공백 제거. 두 번 적용해도 결과가 같다."""
    text = re.sub(r"\r\n?|\u2028|\u2029|\f|\v", "\n", text)
    text = text.replace("\u00a0", " ").replace("\u3000", " ")
    text = "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in {"Cc", "Cf"})
    # 낱자 사이에 낀 폭 없는 문자를 먼저 없애야 글자가 합쳐져 개인정보 탐지에 걸린다.
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


_PAGE_NUMBER = re.compile(
    r"[ \t]*(?:-[ \t]*\d+[ \t]*(?:/[ \t]*\d+[ \t]*)?-|\d+[ \t]*/[ \t]*\d+)[ \t]*"
)


def _drop_page_number(page: str) -> str:
    """쪽의 첫 줄·끝 줄에 있는 `- 2 / 4 -` 꼴 쪽 번호를 뺀다."""
    lines = page.strip().splitlines()
    for i in (-1, 0):
        if lines and _PAGE_NUMBER.fullmatch(lines[i]):
            lines.pop(i)
    return "\n".join(lines)


# 한글에서 만든 PDF 는 문단 사이 줄바꿈이 사라져 `…한다. 제5조(해제) …`처럼 이어지곤 한다.
_LOST_BREAK = re.compile(
    r"(?<=[.)])[ \t]+(?=제\d+조(?:의\d+)?\([^)\n]{1,30}\)(?!에|의|를|을|및|와|과|부터|까지)"
    r"|\[특약사항\]|•[ \t])"
)


def _restore_breaks(text: str) -> str:
    # Symbol 글꼴의 글머리표가 `Ÿ`(U+0178)로 나온다.
    return _LOST_BREAK.sub("\n", text.replace("\u0178 ", "• "))


def _pdfium_pages(data: bytes) -> list[str]:
    pdf = pdfium.PdfDocument(data)
    try:
        pages = []
        for page in pdf:
            text_page = page.get_textpage()
            pages.append(text_page.get_text_bounded())
            text_page.close()
            page.close()
        return pages
    finally:
        pdf.close()


def _pypdf_pages(data: bytes) -> list[str]:
    return [page.extract_text() or "" for page in pypdf.PdfReader(io.BytesIO(data)).pages]


def _is_scanned(pages: list[str]) -> bool:
    total = sum(map(_visible, pages))
    return total < _MIN_CHARS_TOTAL or total / max(1, len(pages)) < _MIN_CHARS_PER_PAGE


def _parse_pdf(data: bytes) -> ParsedFile:
    pages: list[str] | None = None
    for extract in (_pdfium_pages, _pypdf_pages):
        try:
            candidate = extract(data)
        except Exception:  # noqa: BLE001, S112 - 손상·암호 PDF 는 라이브러리마다 예외가 다르다
            continue
        if pages is None or sum(map(_visible, candidate)) > sum(map(_visible, pages)):
            pages = candidate
        if not _is_scanned(pages):
            break
    if pages is None:
        raise UnreadableFileError("PDF 를 열 수 없습니다(손상되었거나 암호가 걸려 있음)")
    if _is_scanned(pages):
        raise ScannedPdfUnsupportedError(
            "텍스트가 없는 스캔 PDF 입니다. 문자 인식(OCR)을 거친 파일로 다시 올려 주세요"
        )
    # 평균은 넘겨도 일부 쪽만 스캔본이면 그 내용이 조용히 빠지므로 알린다.
    sparse = [str(i) for i, page in enumerate(pages, 1) if _visible(page) < _MIN_CHARS_PER_PAGE]
    warnings = (
        [f"글자가 거의 없는 쪽: {', '.join(sparse)} (스캔 이미지일 수 있음)"] if sparse else []
    )
    return ParsedFile(_restore_breaks("\n".join(map(_drop_page_number, pages))), warnings)


def _docx_blocks(parent: DocxDocument | _Cell) -> Iterator[str]:
    for block in parent.iter_inner_content():
        if isinstance(block, Paragraph):
            yield block.text
        elif isinstance(block, Table):
            for row in block.rows:
                cells: list[str] = []
                seen: set[int] = set()
                for cell in row.cells:  # 병합 셀은 같은 요소가 반복된다
                    if id(cell._tc) not in seen:
                        seen.add(id(cell._tc))
                        cells.append(" ".join(t for t in _docx_blocks(cell) if t.strip()))
                yield " | ".join(cells)


def _parse_docx(data: bytes) -> ParsedFile:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(i.file_size for i in archive.infolist()) > _MAX_UNZIPPED_BYTES:
                raise FileTooLargeError("압축을 풀면 너무 큰 파일입니다")
        document = docx.Document(io.BytesIO(data))
        text = "\n".join(_docx_blocks(document))
    except AppError:
        raise
    except Exception as err:  # python-docx 는 손상 파일에 여러 예외를 낸다
        raise UnreadableFileError("DOCX 를 열 수 없습니다(손상되었거나 암호가 걸려 있음)") from err
    warnings = []
    if document.element.body.xpath(".//w:txbxContent"):
        warnings.append("글상자 안의 내용은 읽지 못했습니다")
    if any(
        "".join(t.text or "" for t in part._element.iter(qn("w:t"))).strip()
        for section in document.sections
        for part in (section.header, section.footer)
    ):
        warnings.append("머리글·바닥글의 내용은 포함하지 않았습니다")
    return ParsedFile(text, warnings)


def _parse_text(data: bytes) -> ParsedFile:
    for encoding in ("utf-8-sig", "cp949"):
        try:
            return ParsedFile(data.decode(encoding))
        except UnicodeDecodeError:
            continue
    raise UnreadableFileError("글자 인코딩을 알 수 없습니다(UTF-8 또는 CP949 로 저장해 주세요)")


def parse_file(filename: str, data: bytes) -> ParsedFile:
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in SUPPORTED:
        raise UnsupportedFileFormatError(
            "PDF, DOCX, MD, TXT 만 지원합니다. HWP/HWPX 는 변환한 뒤 등록해 주세요"
        )
    if len(data) > MAX_FILE_BYTES:
        raise FileTooLargeError(f"파일은 {MAX_FILE_BYTES // 1024 // 1024}MB 까지 올릴 수 있습니다")
    if ext == ".pdf":
        if b"%PDF-" not in data[:1024]:
            raise UnreadableFileError("PDF 형식이 아닙니다")
        parsed = _parse_pdf(data)
    elif ext == ".docx":
        parsed = _parse_docx(data)
    else:
        parsed = _parse_text(data)
    text = normalize(parsed.text)
    if not text:
        raise UnreadableFileError("내용이 비어 있습니다")
    if len(text) > MAX_TEXT_CHARS:
        raise FileTooLargeError(f"본문은 {MAX_TEXT_CHARS:,}자까지 올릴 수 있습니다")
    return ParsedFile(text, parsed.warnings)
