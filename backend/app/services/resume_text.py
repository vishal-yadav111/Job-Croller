"""Read the text out of an uploaded resume (PDF, DOCX or plain text). No network, no LLM.

Scanned (image-only) PDFs have no text layer; they come back empty and the caller asks for a text PDF or DOCX.
"""

from __future__ import annotations

import io
import re
import zipfile
from xml.etree import ElementTree

MAX_BYTES = 8 * 1024 * 1024  # 8 MB is far above any real resume
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class ResumeReadError(ValueError):
    """The file can't be read as a resume (wrong type, corrupt, encrypted, image-only)."""


def kind_of(filename: str, data: bytes) -> str:
    name = (filename or "").lower()
    if data[:5] == b"%PDF-" or name.endswith(".pdf"):
        return "pdf"
    if data[:2] == b"PK" and (name.endswith(".docx") or not name):
        return "docx"
    if name.endswith((".txt", ".md")):
        return "txt"
    if name.endswith(".doc"):
        raise ResumeReadError("Old .doc files aren't supported: save it as PDF or .docx and upload again.")
    raise ResumeReadError("Upload a PDF, .docx or .txt resume.")


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception as exc:  # noqa: BLE001
                raise ResumeReadError("This PDF is password-protected: export it without a password.") from exc
        pages = [page.extract_text() or "" for page in reader.pages[:10]]
    except PdfReadError as exc:
        raise ResumeReadError(f"Couldn't read this PDF ({exc}).") from exc
    return "\n".join(pages)


def _docx_text(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            xml = z.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ResumeReadError("Couldn't read this .docx file.") from exc
    root = ElementTree.fromstring(xml)
    lines: list[str] = []
    for para in root.iter(f"{_W}p"):
        parts = []
        for node in para.iter():
            if node.tag == f"{_W}t" and node.text:
                parts.append(node.text)
            elif node.tag == f"{_W}tab":
                parts.append(" ")
            elif node.tag == f"{_W}br":
                parts.append("\n")
        lines.append("".join(parts))
    return "\n".join(lines)


def clean_text(text: str) -> str:
    text = text.replace("\r", "\n").replace("\u00a0", " ").replace("\uf0b7", "•").replace("\u2022", "•")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return "\n".join(line.strip() for line in text.splitlines()).strip()


def extract_resume_text(filename: str, data: bytes) -> tuple[str, str]:
    """Return (kind, text). Raises ResumeReadError with a message fit to show the user."""
    if not data:
        raise ResumeReadError("The file is empty.")
    if len(data) > MAX_BYTES:
        raise ResumeReadError("The file is larger than 8 MB: upload a smaller PDF.")
    kind = kind_of(filename, data)
    if kind == "pdf":
        text = _pdf_text(data)
    elif kind == "docx":
        text = _docx_text(data)
    else:
        text = data.decode("utf-8", errors="replace")
    text = clean_text(text)
    if len(text) < 80:
        raise ResumeReadError(
            "Almost no text could be read. If this is a scanned image, export the resume as a text PDF or .docx."
        )
    return kind, text
