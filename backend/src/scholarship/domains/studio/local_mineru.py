"""Bridge between local MinerU-compatible parser output and ScholarShip document_blocks."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
import httpx
import pypdf
import pypdfium2 as pdfium
from scholarship.domains.mineru_native import KINDS, geometry, map_box


PARSER_URL = "http://127.0.0.1:18082"


def extract_via_mineru_service(path: Path, policy: dict, progress=lambda *_: None) -> tuple[list[dict], dict] | None:
    """Call local MinerU 4.3 service on 18082 if running with MinerU weights; return (pages, assets) or None."""
    try:
        with httpx.Client(trust_env=False, timeout=1.0) as client:
            health = client.get(f"{PARSER_URL}/health")
            if health.status_code != 200 or not health.json().get("mineru_cli_available"):
                return None
        progress("page_start", {"page": 1, "total": "?"})
        with httpx.Client(trust_env=False, timeout=300.0) as client:
            resp = client.post(f"{PARSER_URL}/parse", json={"pdf_path": str(path), "backend": "mineru"})
            resp.raise_for_status()
            payload = resp.json()
    except (httpx.HTTPError, ValueError):
        return None

    content_list = payload.get("content_list") or []
    pdf_bytes = path.read_bytes()
    reader = pypdf.PdfReader(BytesIO(pdf_bytes))
    num_pages = len(reader.pages)
    geometries = {}
    page_crops = {}
    for idx, page in enumerate(reader.pages):
        crop = [float(v) for v in page.cropbox]
        rotation = int(page.get("/Rotate", 0) or 0) % 360
        w, h = crop[2] - crop[0], crop[3] - crop[1]
        dw, dh = (h, w) if rotation in (90, 270) else (w, h)
        geometries[idx] = geometry(crop, rotation, [dw, dh])
        page_crops[idx] = (crop, rotation, dw, dh)

    by_page: dict[int, list[dict]] = {idx: [] for idx in range(num_pages)}
    assets: dict[str, bytes] = {}
    rendered = None
    try:
        for item in content_list:
            page_idx = int(item.get("page_idx", 0))
            if page_idx not in geometries:
                continue
            raw_type = item.get("type", "text")
            kind = "heading" if item.get("text_level") else KINDS.get(raw_type, "paragraph")
            if raw_type == "table":
                text = (item.get("table_markdown") or item.get("table_body") or "").strip()
            elif raw_type in {"image", "chart"}:
                caps = item.get("img_caption") or item.get("image_caption") or item.get("caption") or []
                text = (" ".join(caps) if isinstance(caps, list) else str(caps)).strip() or f"Figure on page {page_idx + 1}"
            else:
                text = (item.get("text") or "").strip()
            if not text:
                continue
            displayed, pdf_box = map_box(item["bbox"], geometries[page_idx])
            asset_key = None
            if kind == "figure":
                if rendered is None:
                    rendered = pdfium.PdfDocument(path)
                _, _, pw, ph = page_crops[page_idx]
                scale = min(policy["ocr_dpi"] / 72, (policy["max_page_pixels"] / (pw * ph)) ** 0.5)
                rp = rendered[page_idx]
                bitmap = rp.render(scale=scale)
                img = bitmap.to_pil().convert("RGB")
                bitmap.close()
                rp.close()
                crop_img = img.crop(
                    (
                        max(0, int(displayed[0] * img.width / pw)),
                        max(0, int(displayed[1] * img.height / ph)),
                        min(img.width, int(displayed[2] * img.width / pw)),
                        min(img.height, int(displayed[3] * img.height / ph)),
                    )
                )
                img.close()
                crop_img.thumbnail((1500, 1500))
                raw = BytesIO()
                crop_img.save(raw, format="PNG")
                asset_key = f"page-{page_idx + 1}-figure-{len(assets)}"
                assets[asset_key] = raw.getvalue()
            by_page[page_idx].append(
                {
                    "kind": kind,
                    "text": text,
                    "bbox": displayed,
                    "pdf_bbox": pdf_box,
                    "asset": asset_key,
                    "method": "mineru-local-4.3",
                    "confidence": None,
                    "missing_glyphs": text.count("\ufffd"),
                }
            )
    finally:
        if rendered is not None:
            rendered.close()

    pages = []
    for idx in range(num_pages):
        crop, rotation, pw, ph = page_crops[idx]
        pages.append(
            {
                "number": idx + 1,
                "width": pw,
                "height": ph,
                "rotation": rotation,
                "crop_box": crop,
                "ocr_performed": True,
                "blocks": by_page[idx],
            }
        )
        progress("page_done", {"page": idx + 1, "blocks": len(by_page[idx]), "ocr": True})
    return pages, assets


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
