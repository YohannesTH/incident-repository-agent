"""Pure-Python BM25 retriever over markdown runbooks (local RAG)."""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

DEFAULT_RUNBOOKS_DIR = Path(__file__).resolve().parent.parent / "runbooks"
_TOKEN_RE = re.compile(r"[a-zA-Z0-9_./:-]+")


def _tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text.lower()):
        cleaned = raw.strip(".,;:()[]{}\"'`")
        if not cleaned:
            continue
        tokens.append(cleaned)
        if "_" in cleaned:
            tokens.extend(part for part in cleaned.split("_") if part)
    return tokens


@dataclass(frozen=True)
class RunbookChunk:
    doc_id: str
    title: str
    section: str
    content: str
    source_path: str

    def to_dict(self, score: float | None = None) -> dict[str, object]:
        data: dict[str, object] = {
            "doc_id": self.doc_id,
            "title": self.title,
            "section": self.section,
            "content": self.content,
            "source_path": self.source_path,
        }
        if score is not None:
            data["score"] = round(score, 4)
        return data


def _split_markdown_sections(path: Path) -> list[RunbookChunk]:
    text = path.read_text(encoding="utf-8")
    title = path.stem.replace("_", " ").title()
    sections: list[tuple[str, list[str]]] = []
    current_heading = "Overview"
    current_lines: list[str] = []

    for line in text.splitlines():
        if line.startswith("# ") and not sections and not current_lines:
            title = line[2:].strip()
            continue
        if line.startswith("## "):
            if current_lines:
                body = "\n".join(current_lines).strip()
                if body:
                    sections.append((current_heading, [body]))
            current_heading = line[3:].strip()
            current_lines = []
            continue
        current_lines.append(line)

    if current_lines:
        body = "\n".join(current_lines).strip()
        if body:
            sections.append((current_heading, [body]))

    chunks: list[RunbookChunk] = []
    for idx, (heading, parts) in enumerate(sections, start=1):
        chunks.append(
            RunbookChunk(
                doc_id=f"{path.stem}#{idx}",
                title=title,
                section=heading,
                content="\n".join(parts).strip(),
                source_path=path.name,
            )
        )
    return chunks


class RunbookRetriever:
    """BM25 index over local markdown runbooks."""

    def __init__(
        self,
        runbooks_dir: Path = DEFAULT_RUNBOOKS_DIR,
        *,
        k1: float = 1.5,
        b: float = 0.75,
    ) -> None:
        self.runbooks_dir = Path(runbooks_dir)
        self.k1 = k1
        self.b = b
        self.chunks: list[RunbookChunk] = []
        self._doc_freqs: list[Counter[str]] = []
        self._doc_lens: list[int] = []
        self._avgdl: float = 0.0
        self._idf: dict[str, float] = {}
        self._build_index()

    def _build_index(self) -> None:
        if not self.runbooks_dir.is_dir():
            return
        for path in sorted(self.runbooks_dir.glob("*.md")):
            self.chunks.extend(_split_markdown_sections(path))

        df: Counter[str] = Counter()
        for chunk in self.chunks:
            text = f"{chunk.title} {chunk.section} {chunk.section} {chunk.content}"
            tokens = _tokenize(text)
            counts = Counter(tokens)
            self._doc_freqs.append(counts)
            self._doc_lens.append(len(tokens))
            for term in counts:
                df[term] += 1

        n_docs = len(self.chunks)
        if n_docs == 0:
            return
        self._avgdl = sum(self._doc_lens) / n_docs
        for term, freq in df.items():
            self._idf[term] = math.log(1.0 + (n_docs - freq + 0.5) / (freq + 0.5))

    def search(self, query: str, *, top_k: int = 3) -> list[dict[str, object]]:
        if not query.strip() or not self.chunks:
            return []
        k = max(1, min(10, int(top_k)))
        query_terms = _tokenize(query)
        if not query_terms:
            return []

        scored: list[tuple[float, int]] = []
        for idx, counts in enumerate(self._doc_freqs):
            score = 0.0
            dl = self._doc_lens[idx]
            denom_base = self.k1 * (1.0 - self.b + self.b * (dl / self._avgdl if self._avgdl > 0 else 1.0))
            for term in query_terms:
                tf = counts.get(term, 0)
                if tf == 0:
                    continue
                idf = self._idf.get(term, 0.0)
                score += idf * ((tf * (self.k1 + 1.0)) / (tf + denom_base))
            if score > 0.0:
                scored.append((score, idx))

        scored.sort(key=lambda item: (-item[0], item[1]))
        return [self.chunks[idx].to_dict(score=score) for score, idx in scored[:k]]
