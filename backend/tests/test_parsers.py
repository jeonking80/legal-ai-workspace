from __future__ import annotations

import io
import unicodedata

import docx
import pytest
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

from app.ingestion import parsers
from app.ingestion.parsers import FileTooLargeError, normalize, parse_file


def _pdf(*pages: str) -> bytes:
    pdfmetrics.registerFont(UnicodeCIDFont("HYSMyeongJo-Medium"))
    out = io.BytesIO()
    c = canvas.Canvas(out)
    for page in pages:
        c.setFont("HYSMyeongJo-Medium", 12)
        for i, line in enumerate(page.split("\n")):
            c.drawString(50, 780 - 20 * i, line)
        c.showPage()
    c.save()
    return out.getvalue()


BODY = (
    "제1조(목적) 이 계약은 가상 주택의 임대차에 관한 사항을 정한다.\n임대인은 주택을 인도한다. " * 2
)


def test_pdf_text_layer() -> None:
    parsed = parse_file("계약서.PDF", _pdf(BODY))
    assert "가상 주택의 임대차" in parsed.text and not parsed.warnings


@pytest.mark.parametrize("pages", [[""], ["", ""], ["짧은 글"]])
def test_scanned_pdf_is_rejected(pages: list[str]) -> None:
    with pytest.raises(parsers.ScannedPdfUnsupportedError) as e:
        parse_file("a.pdf", _pdf(*pages))
    assert e.value.http_status == 422


def test_partially_scanned_pdf_warns() -> None:
    parsed = parse_file("a.pdf", _pdf(BODY * 3, ""))
    assert "2" in parsed.warnings[0]


@pytest.mark.parametrize("name", ["a.hwp", "a.hwpx", "a.doc", "a", "a.pdf.exe"])
def test_unsupported_extension(name: str) -> None:
    with pytest.raises(parsers.UnsupportedFileFormatError) as e:
        parse_file(name, b"x")
    assert e.value.http_status == 415


@pytest.mark.parametrize("name", ["a.pdf", "a.docx"])
def test_corrupt_files(name: str) -> None:
    with pytest.raises(parsers.UnreadableFileError):
        parse_file(name, b"%PDF-1.7 broken" if name == "a.pdf" else b"PK broken")


def test_page_numbers_are_dropped() -> None:
    parsed = parse_file("a.pdf", _pdf(BODY + "\n- 1 / 2 -", BODY + "\n- 2 -"))
    assert "- 1 / 2 -" not in parsed.text and "- 2 -" not in parsed.text


def test_docx_header_is_reported() -> None:
    d = docx.Document()
    d.add_paragraph("본문")
    d.sections[0].header.paragraphs[0].text = "문서번호"
    out = io.BytesIO()
    d.save(out)
    assert "머리글" in parse_file("a.docx", out.getvalue()).warnings[0]


def test_docx_keeps_table_position() -> None:
    d = docx.Document()
    d.add_paragraph("앞 문단")
    t = d.add_table(rows=1, cols=3)
    t.cell(0, 0).text = "임대인"
    t.cell(0, 1).merge(t.cell(0, 2)).text = "가상인"
    d.add_paragraph("뒤 문단")
    out = io.BytesIO()
    d.save(out)
    assert parse_file("a.docx", out.getvalue()).text == "앞 문단\n임대인 | 가상인\n뒤 문단"


def test_text_encodings_and_normalization() -> None:
    assert parse_file("a.txt", "보증금 반환".encode("cp949")).text == "보증금 반환"
    assert parse_file("a.md", "\ufeff가\u200b나\r\n\u1112\u1161\u11ab".encode()).text == "가나\n한"
    with pytest.raises(parsers.UnreadableFileError):
        parse_file("a.txt", b"  \n ")


def test_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parsers, "MAX_FILE_BYTES", 3)
    with pytest.raises(parsers.FileTooLargeError):
        parse_file("a.txt", b"1234")


def test_lost_paragraph_breaks_are_restored() -> None:
    from app.ingestion.parsers import _restore_breaks

    text = (
        "청구한다. 제5조(해제) 갑은 제4조(목적)에 따라 한다. [특약사항]\n"
        "Ÿ 하나로 한다. Ÿ 둘로 한다."
    )
    assert _restore_breaks(text).split("\n") == [
        "청구한다.",
        "제5조(해제) 갑은 제4조(목적)에 따라 한다.",
        "[특약사항]",
        "• 하나로 한다.",
        "• 둘로 한다.",
    ]


def test_docx_header_table_is_reported() -> None:
    d = docx.Document()
    d.add_paragraph("임대차 계약서 본문입니다.")
    header = d.sections[0].header
    header.is_linked_to_previous = False
    header.add_table(1, 1, docx.shared.Cm(5)).cell(0, 0).text = "문서번호"
    out = io.BytesIO()
    d.save(out)
    assert "머리글" in parse_file("a.docx", out.getvalue()).warnings[0]


def test_normalize_is_stable_when_joiners_hide_syllables() -> None:
    hidden = "\u200b".join(unicodedata.normalize("NFD", "홍길동"))
    assert normalize(hidden) == "홍길동" == normalize(normalize(hidden))


def test_overlong_text_is_refused() -> None:
    with pytest.raises(FileTooLargeError):
        parse_file("a.txt", ("가" * 99 + "\n").encode() * 2_001)
