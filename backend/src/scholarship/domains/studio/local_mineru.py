"""Bridge between local MinerU-compatible parser output and ScholarShip document_blocks."""

from __future__ import annotations

from io import BytesIO
import pypdf
from scholarship.domains.mineru_native import KINDS, geometry, map_box


def to_document_blocks(pdf_bytes: bytes, content_list: list[dict]) -> list[dict]:
    """Convert MinerU content1000 items into normalized document_blocks with PDF user-unit bboxes."""
    reader = pypdf.PdfReader(BytesIO(pdf_bytes))
    geometries = {}
    for idx, page in enumerate(reader.pages):
        crop = [float(v) for v in page.cropbox]
        rotation = int(page.get("/Rotate", 0) or 0) % 360
        w = crop[2] - crop[0]
        h = crop[3] - crop[1]
        dw, dh = (h, w) if rotation in (90, 270) else (w, h)
        geometries[idx] = geometry(crop, rotation, [dw, dh])

    blocks: list[dict] = []
    section_path: list[str] = []
    for ordinal, item in enumerate(content_list):
        page_idx = int(item.get("page_idx", 0))
        if page_idx not in geometries:
            continue
        raw_type = item.get("type", "text")
        if item.get("text_level"):
            kind = "heading"
        else:
            kind = KINDS.get(raw_type, "paragraph")

        if raw_type == "table":
            text = (item.get("table_markdown") or item.get("table_body") or "").strip()
        elif raw_type in {"image", "chart"}:
            captions = item.get("img_caption") or []
            text = " ".join(captions).strip() or f"[Figure on page {page_idx + 1}]"
        else:
            text = (item.get("text") or "").strip()
        if not text:
            continue
        if kind == "heading":
            section_path = [text[:120]]

        displayed, pdf_box = map_box(item["bbox"], geometries[page_idx])
        blocks.append(
            {
                "page_no": page_idx + 1,
                "ordinal": ordinal,
                "kind": kind,
                "canonical_text": text,
                "bbox": displayed,
                "pdf_bbox": pdf_box,
                "structured_json": {
                    "mineru_type": raw_type,
                    "section_path": list(section_path),
                    "table_body": item.get("table_body"),
                    "table_markdown": item.get("table_markdown"),
                    "img_caption": item.get("img_caption"),
                    "text_format": item.get("text_format"),
                },
            }
        )
    return blocks
