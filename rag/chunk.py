"""Split a policy document into chunks: the pieces we embed and search.

Policy documents are written as titled sections ("Return window", "COD handling
fee"), and each section answers one kind of question. So we chunk BY HEADING: one
chunk per "##" section. That keeps a rule and its exceptions together, and gives
every chunk a human-readable name we can cite.

Two fallbacks:
- A section longer than MAX_WORDS is split by paragraph into pieces of about
  MAX_WORDS, each overlapping the previous by one paragraph (so a sentence that
  refers back still has its context).
- A document with no headings (most PDFs) is split into fixed windows of MAX_WORDS
  words with OVERLAP words of overlap.

Each chunk's embed_text starts with "Document > Section" so the vector knows where
it came from: "7 days" alone is ambiguous; "Returns policy > Return window: 7 days"
is not.
"""

import re
from dataclasses import dataclass

MAX_WORDS = 180
OVERLAP = 30


@dataclass
class Chunk:
    index: int
    title: str
    section: str
    text: str

    @property
    def embed_text(self) -> str:
        return f"{self.title} > {self.section}\n{self.text}"


def words(text: str) -> int:
    return len(text.split())


def split_sections(text: str) -> tuple[str, list[tuple[str, str]]]:
    """-> (document title, [(section heading, section body), ...])."""
    title = "Policy"
    sections: list[tuple[str, list[str]]] = [("Overview", [])]
    for line in text.splitlines():
        if m := re.match(r"^#\s+(.+)", line):
            title = m.group(1).strip()
        elif m := re.match(r"^#{2,6}\s+(.+)", line):
            sections.append((m.group(1).strip(), []))
        else:
            sections[-1][1].append(line)
    out = [(name, "\n".join(body).strip()) for name, body in sections]
    return title, [(name, body) for name, body in out if body]


def split_long(body: str) -> list[str]:
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
    pieces, current = [], []
    for p in paragraphs:
        if current and words("\n\n".join(current + [p])) > MAX_WORDS:
            pieces.append("\n\n".join(current))
            # Carry the last paragraph over as overlap, but only if the new piece still fits.
            last = current[-1]
            current = [last] if words(last) + words(p) <= MAX_WORDS else []
        current.append(p)
    if current:
        pieces.append("\n\n".join(current))
    return pieces


def fixed_windows(text: str) -> list[str]:
    tokens = text.split()
    step = MAX_WORDS - OVERLAP
    return [
        " ".join(tokens[i : i + MAX_WORDS]) for i in range(0, max(len(tokens) - OVERLAP, 1), step)
    ]


def chunk_document(text: str, fallback_title: str = "Policy") -> list[Chunk]:
    title, sections = split_sections(text)
    if title == "Policy":
        title = fallback_title
    has_headings = len(sections) > 1 or (sections and sections[0][0] != "Overview")
    chunks: list[Chunk] = []
    if not has_headings:
        for i, piece in enumerate(fixed_windows(text)):
            chunks.append(Chunk(i, title, f"Part {i + 1}", piece))
        return chunks
    for name, body in sections:
        pieces = [body] if words(body) <= MAX_WORDS else split_long(body)
        for n, piece in enumerate(pieces):
            section = name if len(pieces) == 1 else f"{name} (part {n + 1})"
            chunks.append(Chunk(len(chunks), title, section, piece))
    return chunks
