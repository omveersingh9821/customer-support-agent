"""Read an uploaded policy file into text, keeping headings where the format has them.

.md / .txt   used as is (Markdown headings: "# Title", "## Section")
.docx        paragraphs; Word "Heading 1/2" styles become "#" / "##"
.pdf         text per page (pypdf). PDFs usually lose heading structure, so the
             chunker falls back to fixed-size pieces for them.
"""

import io
import re
from pathlib import Path


class UnsupportedFile(ValueError):
    pass


SUPPORTED = (".md", ".markdown", ".txt", ".pdf", ".docx")


def to_text(filename: str, data: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix in (".md", ".markdown", ".txt"):
        text = data.decode("utf-8", errors="replace")
    elif suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        text = "\n\n".join((page.extract_text() or "") for page in reader.pages)
    elif suffix == ".docx":
        import docx

        document = docx.Document(io.BytesIO(data))
        lines = []
        for p in document.paragraphs:
            style = (p.style.name or "").lower() if p.style is not None else ""
            if style.startswith("heading 1") or style == "title":
                lines.append(f"# {p.text}")
            elif style.startswith("heading"):
                lines.append(f"## {p.text}")
            else:
                lines.append(p.text)
        text = "\n\n".join(lines)
    else:
        raise UnsupportedFile(f"{suffix or 'no extension'}: upload one of {', '.join(SUPPORTED)}")
    return clean(text)


def clean(text: str) -> str:
    """Normalise whitespace and strip invisible characters; keep line structure."""
    text = text.replace("\r\n", "\n").replace("\u00a0", " ").replace("\u200b", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
