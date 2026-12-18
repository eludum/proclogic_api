"""Text extraction for tender summaries. Needs no database."""

import io
import zipfile
from types import SimpleNamespace

from app.ai import document_text as dt
from app.ai import recommend

LINE = "De borgtocht bedraagt vijf procent van de opdrachtsom, exclusief btw, te stellen binnen dertig dagen."


def named(data: bytes, name: str) -> io.BytesIO:
    f = io.BytesIO(data)
    f.name = name
    return f


def docx(*paragraphs) -> bytes:
    out = io.BytesIO()
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("word/document.xml", f'<w:document xmlns:w="urn:w"><w:body>{body}</w:body></w:document>')
    return out.getvalue()


def pdf(text: str) -> bytes:
    stream = f"BT /F1 10 Tf 20 700 Td ({text}) Tj ET".encode()
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 900 800]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
            b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream),
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj" % i + o + b"endobj\n"
    xref = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % xref


def test_reads_pdf_and_docx():
    assert LINE in dt.extract_text(named(pdf(LINE), "a.pdf"), "a.pdf")
    text = dt.extract_text(named(docx(LINE, "Tweede alinea"), "a.docx"), "a.docx")
    assert text.splitlines() == [LINE, "Tweede alinea"]


def test_unreadable_files_are_named_not_fatal():
    files = [named(b"not a pdf", "kapot.pdf"), named(b"\xd0\xcf\x11\xe0", "oud.doc"),
             named(pdf(""), "scan.pdf"), named(docx(LINE), "bestek.docx")]
    block = dt.build_documents_block(files)
    assert LINE in block
    unread = block.split("Not readable")[1]
    assert all(n in unread for n in ("kapot.pdf", "oud.doc", "scan.pdf")) and "bestek" not in unread


def test_conditions_come_first_and_the_budget_holds(monkeypatch):
    monkeypatch.setattr(dt, "MAX_TOTAL_CHARS", 150)
    files = [named(docx(LINE + " PLAN"), "Inplantingsplan.docx"), named(docx(LINE + " ALG"), "x.docx"),
             named(docx(LINE + " BESTEK"), "Bestek 2026.docx")]
    block = dt.build_documents_block(files)
    assert "BESTEK" in block and "PLAN" not in block
    assert "Inplantingsplan.docx" in block.split("Not readable")[1]


def test_summary_prompt_contains_document_text(monkeypatch):
    sent = {}

    def create(**kw):
        sent.update(kw)
        msg = SimpleNamespace(content='{"summary": "ok", "estimated_value": 5}')
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(recommend.PublicationConverter, "to_ai_prompt_format", lambda **kw: "INFO")
    result = recommend.summarize_publication_with_files(
        SimpleNamespace(publication_workspace_id="1"), "<xml/>", {"bestek.docx": named(docx(LINE), "bestek.docx"), "meetstaat.xlsx": named(b"PK", "meetstaat.xlsx")}, client)
    assert result == (5, "ok", "")
    user = sent["messages"][1]["content"]
    assert LINE in user and user.count("<xml/>") == 1
    assert "meetstaat.xlsx" in user.split("Not readable")[1]
