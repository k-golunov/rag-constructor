import re
from collections import deque
from hashlib import sha256
from itertools import chain

from backend.core.Document import Document
from backend.core.ingestion.base import BaseSplitter

SEPARATORS = ("\n\n", "\n", ". ", " ", "")


class RecursiveCharacterTextSplitter(BaseSplitter):
    def __init__(self, chunk_size: int = 1000, chunk_overlap: int = 200) -> None:
        if not 0 <= chunk_overlap < chunk_size:
            raise ValueError("chunk_overlap должен быть меньше chunk_size")
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def _merge(self, spans):
        window = deque()
        for start, end in spans:
            if window and end - window[0][0] > self.chunk_size:
                yield window[0][0], window[-1][1]
                while window and (
                    window[-1][1] - window[0][0] > self.chunk_overlap
                    or end - window[0][0] > self.chunk_size
                ):
                    window.popleft()
            window.append((start, end))
        if window:
            yield window[0][0], window[-1][1]

    def _split(self, text, start, end, separators):
        # A separator belongs to the piece after it. Carry offsets through
        # splitting and overlap instead of finding a repeated chunk by its text.
        finer = ()
        for i, separator in enumerate(separators):
            if not separator:
                boundaries = range(start, end)
                break
            matches = list(re.compile(re.escape(separator)).finditer(text, start, end))
            if matches:
                finer = separators[i + 1 :]
                boundaries = [
                    start,
                    *(match.start() for match in matches if match.start() > start),
                ]
                break

        pieces = iter(boundaries)
        left = next(pieces, end)
        short_spans = []
        for right in chain(pieces, (end,)):
            if left == right:
                continue
            if right - left < self.chunk_size:
                short_spans.append((left, right))
            else:
                yield from self._merge(short_spans)
                short_spans.clear()
                if finer:
                    yield from self._split(text, left, right, finer)
                else:
                    yield left, right
            left = right
        yield from self._merge(short_spans)

    def split_text(self, text: str, metadata: dict) -> list[Document]:
        digest = sha256(text.encode("utf-8")).hexdigest()
        docs = []
        for start, end in self._split(text, 0, len(text), SEPARATORS):
            raw = text[start:end]
            chunk = raw.strip()
            if not chunk:
                continue
            start += len(raw) - len(raw.lstrip())
            docs.append(
                Document(
                    text=chunk,
                    metadata={
                        **(metadata or {}),
                        "chunk_index": len(docs),
                        "start_char": start,
                        "end_char": start + len(chunk),
                        "source_text_sha256": digest,
                    },
                )
            )
        return docs
