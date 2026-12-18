"""Plain text out of tender documents, for the summary prompt.

Everything is bounded: a tender can carry hundreds of megabytes of plans, and the
scraper handles it in one process. Files are read in order of how likely they are to
hold the conditions (bestek first, plans last) until the character or time budget is
spent. Scans and legacy .doc files yield no text and are reported as unread, so the
model can say so instead of guessing.
"""

import logging
import re
import time
import zipfile
from typing import IO, List, Sequence
from xml.etree import ElementTree

from bs4 import BeautifulSoup
from pypdf import PdfReader

MAX_TOTAL_CHARS = 400_000  # ~100k tokens
MAX_FILE_CHARS = 200_000
MAX_FILE_BYTES = 60 * 1024 * 1024
MAX_XML_PART_BYTES = 50 * 1024 * 1024
MAX_PDF_PAGES = 400
MAX_SECONDS = 180.0
# Less text than this from a whole file is a scan's stray header, not its content.
MIN_USEFUL_CHARS = 80

_FIRST = re.compile(
    r"bestek|lastenboek|cahier|csc|\bcdc\b|leidraad|opdrachtdocument|selectie|gunning"
    r"|voorwaarden|conditions|clauses|specifications|lastenheft", re.I)
_LAST = re.compile(
    r"\bplan|inplanting|tekening|foto|photo|espd|dume|uea|certifica|asbest|sondering"
    r"|offerteformulier|inschrijvingsbiljet|formulaire|gdpr|avg", re.I)


def _priority(name: str) -> int:
    return 0 if _FIRST.search(name) else 2 if _LAST.search(name) else 1


def _pdf(f: IO[bytes], limit: int, deadline: float) -> str:
    reader = PdfReader(f, strict=False)
    if reader.is_encrypted:
        reader.decrypt("")
    parts, size = [], 0
    for number, page in enumerate(reader.pages):
        if number >= MAX_PDF_PAGES or size >= limit or time.monotonic() > deadline:
            break
        text = page.extract_text() or ""
        parts.append(text)
        size += len(text)
    return "\n".join(parts)


def _office(f: IO[bytes], members: str, limit: int) -> str:
    """Text of the matching XML parts of a .docx/.pptx, one line per paragraph."""
    lines, size = [], 0
    with zipfile.ZipFile(f) as zf:
        infos = [i for i in zf.infolist() if re.fullmatch(members, i.filename)]
        infos.sort(key=lambda i: [int(n) for n in re.findall(r"\d+", i.filename)])
        for info in infos:
            if info.file_size > MAX_XML_PART_BYTES:
                continue
            with zf.open(info) as part:
                for _, el in ElementTree.iterparse(part):
                    if el.tag.rsplit("}", 1)[-1] != "p":
                        continue
                    line = "".join(t.text or "" for t in el.iter()
                                   if t.tag.rsplit("}", 1)[-1] == "t")
                    el.clear()
                    if line.strip():
                        lines.append(line)
                        size += len(line) + 1
                        if size >= limit:
                            return "\n".join(lines)
    return "\n".join(lines)


def extract_text(f: IO[bytes], name: str, limit: int = MAX_FILE_CHARS,
                 deadline: float = float("inf")) -> str:
    """Text of one document, or "" when it has none we can read. Never raises."""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    try:
        f.seek(0, 2)
        if f.tell() > MAX_FILE_BYTES:
            return ""
        f.seek(0)
        if ext == "pdf":
            text = _pdf(f, limit, deadline)
        elif ext == "docx":
            text = _office(f, r"word/document\.xml", limit)
        elif ext == "pptx":
            text = _office(f, r"ppt/slides/slide\d+\.xml", limit)
        elif ext in ("txt", "md"):
            text = f.read(limit * 4).decode("utf-8", errors="replace")
        elif ext == "html":
            text = BeautifulSoup(f.read(limit * 8), "html.parser").get_text("\n")
        else:
            return ""
    except Exception as e:
        logging.warning("No text from document %s: %s: %s", name, type(e).__name__, e)
        return ""
    finally:
        try:
            f.seek(0)
        except Exception:  # noqa: BLE001 - a closed file has nothing left to rewind
            pass
    # Lone surrogates come out of broken PDF fonts and cannot be sent as JSON.
    text = text.encode("utf-8", errors="ignore").decode("utf-8")
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    return text[:limit] if len(text) >= MIN_USEFUL_CHARS else ""


def build_documents_block(files: List[IO[bytes]], skipped: Sequence[str] = ()) -> str:
    """The prompt section with the documents' text, and the names of those not read."""
    if not files and not skipped:
        return ""
    deadline = time.monotonic() + MAX_SECONDS
    left, parts, unread = MAX_TOTAL_CHARS, [], list(skipped)
    names = [getattr(f, "name", None) or f"Document {i}" for i, f in enumerate(files, 1)]
    for name, f in sorted(zip(names, files), key=lambda nf: _priority(nf[0])):
        text = ""
        if left >= MIN_USEFUL_CHARS and time.monotonic() < deadline:
            text = extract_text(f, name, min(MAX_FILE_CHARS, left), deadline)
        if text:
            parts.append(f'<document name="{name}">\n{text}\n</document>')
            left -= len(text)
        else:
            unread.append(name)
    logging.info("Summary input: %d documents read (%d chars), %d not read",
                 len(parts), MAX_TOTAL_CHARS - left, len(unread))
    block = f"Attached documents ({len(files) + len(skipped)}):\n" + "\n".join(parts)
    if unread:
        block += "\nNot readable as text (scan, plan, other format or over budget): "
        block += "; ".join(unread[:40])
    return block
