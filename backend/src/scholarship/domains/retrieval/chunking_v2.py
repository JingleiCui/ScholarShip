"""Token-based sentence-boundary chunker and contextual multimodal indexing (v2)."""

from __future__ import annotations

from functools import lru_cache
import re
import tiktoken

# USER CONFIGURATION
TARGET_TOKENS = 384
MAX_TOKENS = 512
OVERLAP_TOKENS = 64
ENCODING_NAME = "cl100k_base"

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?。！？])\s+|\n+")


@lru_cache(maxsize=2)
def _encoder(name: str = ENCODING_NAME):
    return tiktoken.get_encoding(name)


def count_tokens(text: str, encoding: str = ENCODING_NAME) -> int:
    return len(_encoder(encoding).encode(text, disallowed_special=()))


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    """Return exact (start, end) character spans for sentences/lines without altering text."""
    spans: list[tuple[int, int]] = []
    pos = 0
    for match in _SENTENCE_SPLIT.finditer(text):
        end = match.start()
        if end > pos and text[pos:end].strip():
            spans.append((pos, end))
        pos = match.end()
    if pos < len(text) and text[pos:].strip():
        spans.append((pos, len(text)))
    return spans or ([(0, len(text))] if text.strip() else [])


def chunk_text_tokens(
    text: str,
    *,
    target_tokens: int = TARGET_TOKENS,
    max_tokens: int = MAX_TOKENS,
    overlap_tokens: int = OVERLAP_TOKENS,
    encoding: str = ENCODING_NAME,
) -> list[tuple[int, int, str, int]]:
    """Split prose on sentence boundaries using real tokenizer counts; preserves exact source slices."""
    if not text or not text.strip():
        return []
    spans = _sentence_spans(text)
    chunks: list[tuple[int, int, str, int]] = []
    idx = 0
    while idx < len(spans):
        start_char = spans[idx][0]
        end_idx = idx
        while end_idx < len(spans):
            candidate = text[start_char : spans[end_idx][1]]
            toks = count_tokens(candidate, encoding)
            if toks > target_tokens and end_idx > idx:
                break
            if toks > max_tokens:
                # Single sentence exceeds max_tokens: fall back to token-aligned char slice
                if end_idx == idx:
                    enc = _encoder(encoding)
                    ids = enc.encode(text[start_char : spans[idx][1]], disallowed_special=())[:max_tokens]
                    piece = enc.decode(ids)
                    end_char = start_char + len(piece)
                    if text[start_char:end_char].strip():
                        chunks.append((start_char, end_char, text[start_char:end_char], len(ids)))
                    idx += 1
                    end_idx = -1
                    break
                break
            end_idx += 1
        if end_idx == -1:
            continue
        end_char = spans[end_idx - 1][1]
        slice_text = text[start_char:end_char]
        if slice_text.strip():
            chunks.append((start_char, end_char, slice_text, count_tokens(slice_text, encoding)))
        if end_idx >= len(spans):
            break
        # Step back by overlap_tokens on sentence boundaries
        next_idx = end_idx
        while next_idx > idx + 1 and count_tokens(text[spans[next_idx - 1][0] : end_char], encoding) <= overlap_tokens:
            next_idx -= 1
        idx = max(idx + 1, next_idx)
    return chunks


def contextualize_chunk(
    section_path: list[str] | None,
    kind: str,
    text: str,
    *,
    structured_json: dict | None = None,
    neighbor_context: str = "",
) -> str:
    """Build Contextual Retrieval text for embedding/BM25 while keeping canonical_text immutable."""
    parts: list[str] = []
    if section_path:
        parts.append(f"[Section: {' > '.join(section_path)}]")
    if kind == "formula":
        parts.append(f"[Formula] {text}")
        if neighbor_context:
            parts.append(f"Context: {neighbor_context.strip()}")
    elif kind == "table":
        md = (structured_json or {}).get("table_markdown") or text
        parts.append(f"[Table]\n{md}")
    elif kind == "figure":
        desc = (structured_json or {}).get("figure_description") or {}
        ftype = desc.get("figure_type", "")
        summary = desc.get("summary", "")
        visible = ", ".join(desc.get("visible_text", [])[:25])
        node_labels = ", ".join(
            dict.fromkeys(
                n.get("text", "").strip()
                for n in (desc.get("nodes") or [])
                if isinstance(n, dict) and n.get("text", "").strip()
            )
        )
        header = f"[Figure:{ftype}] {text}" if ftype else f"[Figure] {text}"
        parts.append(header)
        if summary:
            parts.append(f"Summary: {summary}")
        if node_labels:
            parts.append(f"Components: {node_labels}")
        if visible:
            parts.append(f"Visible labels: {visible}")
    else:
        parts.append(text)
    return "\n".join(parts)


def index_multimodal_block(block: dict, *, neighbor_context: str = "") -> list[dict]:
    """Produce v2 retrieval chunks for paragraph, formula, table, and figure blocks."""
    kind = block.get("kind", "paragraph")
    text = block.get("canonical_text", "")
    meta = block.get("structured_json") or {}
    section_path = meta.get("section_path") or []

    if kind in {"heading", "other"}:
        return []
    if kind == "formula":
        if len(text.strip()) < 6:
            return []
        return [
            {
                "block_start": 0,
                "block_end": len(text),
                "canonical_text": text,
                "embedding_text": contextualize_chunk(
                    section_path, "formula", text, structured_json=meta, neighbor_context=neighbor_context
                ),
                "token_count": count_tokens(text),
            }
        ]
    if kind == "table":
        if len(text.strip()) < 20:
            return []
        return [
            {
                "block_start": 0,
                "block_end": len(text),
                "canonical_text": text,
                "embedding_text": contextualize_chunk(section_path, "table", text, structured_json=meta),
                "token_count": count_tokens(text),
            }
        ]
    if kind == "figure":
        desc = meta.get("figure_description") or {}
        if not text.strip() and not desc.get("summary"):
            return []
        return [
            {
                "block_start": 0,
                "block_end": len(text),
                "canonical_text": text,
                "embedding_text": contextualize_chunk(section_path, "figure", text, structured_json=meta),
                "token_count": count_tokens(text),
            }
        ]

    # Paragraph / reference prose
    return [
        {
            "block_start": start,
            "block_end": end,
            "canonical_text": slice_text,
            "embedding_text": contextualize_chunk(section_path, kind, slice_text),
            "token_count": toks,
        }
        for start, end, slice_text, toks in chunk_text_tokens(text)
    ]
