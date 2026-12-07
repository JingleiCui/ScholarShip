"""Loopback-only local MinerU-compatible Document AI parser service (port 18082)."""

from __future__ import annotations

import argparse
import base64
from collections import defaultdict
from html import escape
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import re
import shutil
from statistics import median
import tempfile

from fastapi import FastAPI, HTTPException
import pdfplumber
from pydantic import BaseModel, ConfigDict, Field

# USER CONFIGURATION
ROOT = Path(__file__).resolve().parents[1]
PORT = 18082
BACKEND = "auto"  # "auto" (use magic-pdf/mineru if installed, else builtin_layout) | "mineru" | "builtin_layout"
MAX_PDF_BYTES = 64 * 1024 * 1024
MAX_PAGES = 1000
MATH_FONT_HINTS = ("cmmi", "cmsy", "cmex", "msam", "msbm", "mt", "math", "symbol", "stix")
MATH_SYMBOLS = set("=+-*/<>≤≥≠≈∈∉⊂⊆∪∩∑∏∫∂∇√∞±×÷·αβγδεζηθικλμνξπρστυφχψωΓΔΘΛΞΠΣΦΨΩ")

app = FastAPI(title="ScholarShip local MinerU-compatible parser")


def _mineru_available() -> bool:
    try:
        import mineru.parser.mineru_parser  # noqa: F401
        return True
    except ImportError:
        return bool(shutil.which("magic-pdf") or shutil.which("mineru"))


@lru_cache(maxsize=1)
def _mineru_parser():
    from mineru.parser.mineru_parser import MinerUParser

    return MinerUParser(tier="basic", parse_mode="auto", image_analysis=False)


def _parse_with_mineru(raw: bytes) -> dict:
    from mineru.render import render_content_list

    with tempfile.TemporaryDirectory(prefix="scholarship-mineru-") as tmp:
        pdf_file = Path(tmp) / "input.pdf"
        pdf_file.write_bytes(raw)
        result = _mineru_parser().parse(pdf_file, page_range="all")
        content_list = render_content_list(result.middle_json)
        return {
            "backend": "mineru_4_basic",
            "mapping": "mineru-native-3.4.4-content1000-v2",
            "content_list": content_list,
        }


def _norm_box(box: list[float], width: float, height: float) -> list[int]:
    x0 = max(0, min(999, int(round(box[0] * 1000 / width))))
    y0 = max(0, min(999, int(round(box[1] * 1000 / height))))
    x1 = max(x0 + 1, min(1000, int(round(box[2] * 1000 / width))))
    y1 = max(y0 + 1, min(1000, int(round(box[3] * 1000 / height))))
    return [x0, y0, x1, y1]


def _union(boxes: list[list[float]]) -> list[float]:
    return [
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    ]


def _overlaps(a: list[float], b: list[float], pad: float = 2.0) -> bool:
    return not (a[2] + pad < b[0] or b[2] + pad < a[0] or a[3] + pad < b[1] or b[3] + pad < a[1])


def _xy_cut_order(blocks: list[dict]) -> list[dict]:
    """Recursive XY-cut reading order: column gutters first, then horizontal bands."""
    if len(blocks) < 2:
        return blocks
    for axis, gap_min in ((0, 12.0), (1, 10.0)):
        intervals = sorted((b["raw_bbox"][axis], b["raw_bbox"][axis + 2]) for b in blocks)
        edge = intervals[0][1]
        gaps = []
        for lo, hi in intervals[1:]:
            if lo - edge > gap_min:
                gaps.append((lo - edge, (lo + edge) / 2.0))
            edge = max(edge, hi)
        if gaps:
            _, cut = max(gaps)
            first = [b for b in blocks if b["raw_bbox"][axis + 2] <= cut]
            second = [b for b in blocks if b["raw_bbox"][axis] >= cut]
            if first and second and len(first) + len(second) == len(blocks):
                return _xy_cut_order(first) + _xy_cut_order(second)
    return sorted(blocks, key=lambda b: (round(b["raw_bbox"][1] / 4.0), b["raw_bbox"][0]))


def _extract_tables(page) -> list[dict]:
    """Detect ruled tables and academic 3-line borderless tables."""
    tables = []
    # 1. Ruled tables via pdfplumber
    for tbl in page.find_tables() or []:
        rows = [[(c or "").replace("\x00", "").strip() for c in row] for row in (tbl.extract() or [])]
        rows = [r for r in rows if any(r)]
        if len(rows) >= 2 and len(rows[0]) >= 2:
            tables.append({"raw_bbox": list(tbl.bbox), "rows": rows})

    # 2. Academic 3-line tables: horizontal rules spanning 22%..95% page width (ignore full-page frames)
    h_lines = [
        line
        for line in (page.lines or [])
        if abs(line["top"] - line["bottom"]) <= 2.5
        and page.width * 0.22 <= (line["x1"] - line["x0"]) <= page.width * 0.95
    ]
    h_lines.sort(key=lambda ln: ln["top"])
    groups: list[list[dict]] = []
    for line in h_lines:
        if (
            groups
            and abs(line["x0"] - groups[-1][0]["x0"]) <= 20
            and abs(line["x1"] - groups[-1][0]["x1"]) <= 20
            and (line["top"] - groups[-1][-1]["bottom"]) <= 220
        ):
            groups[-1].append(line)
        else:
            groups.append([line])
    used_spans = [t["raw_bbox"] for t in tables]
    for grp in groups:
        if len(grp) < 2:
            continue
        span = [
            min(ln["x0"] for ln in grp),
            grp[0]["top"] - 2,
            max(ln["x1"] for ln in grp),
            grp[-1]["bottom"] + 2,
        ]
        if 20 <= (span[3] - span[1]) <= page.height * 0.75 and not any(_overlaps(span, u, pad=4.0) for u in used_spans):
            words = [
                w
                for w in page.extract_words(x_tolerance=2, y_tolerance=3)
                if span[0] - 4 <= (w["x0"] + w["x1"]) / 2 <= span[2] + 4
                and span[1] <= (w["top"] + w["bottom"]) / 2 <= span[3]
            ]
            if len(words) >= 6:
                rows = _cluster_table_words(words)
                if len(rows) >= 2 and max(len(r) for r in rows) >= 2:
                    tables.append({"raw_bbox": span, "rows": rows})
                    used_spans.append(span)
    return tables


def _cluster_table_words(words: list[dict]) -> list[list[str]]:
    """Cluster words into rows and column buckets for borderless academic tables."""
    row_buckets: list[list[dict]] = []
    for w in sorted(words, key=lambda x: ((x["top"] + x["bottom"]) / 2, x["x0"])):
        cy = (w["top"] + w["bottom"]) / 2
        if row_buckets and abs(cy - median([(x["top"] + x["bottom"]) / 2 for x in row_buckets[-1]])) <= 4.5:
            row_buckets[-1].append(w)
        else:
            row_buckets.append([w])
    # Find column centers by projecting x-intervals across rows
    col_starts: list[float] = []
    for w in sorted(words, key=lambda x: x["x0"]):
        if not col_starts or w["x0"] - col_starts[-1] > 28:
            col_starts.append(w["x0"])
    if len(col_starts) < 2:
        return []
    grid = []
    for row in row_buckets:
        cells = [""] * len(col_starts)
        for w in sorted(row, key=lambda x: x["x0"]):
            idx = min(range(len(col_starts)), key=lambda i: abs(w["x0"] - col_starts[i]))
            cells[idx] = (cells[idx] + " " + w["text"]).strip()
        if any(cells):
            grid.append(cells)
    return grid


def _rows_to_markdown_and_html(rows: list[list[str]]) -> tuple[str, str]:
    cols = max(len(r) for r in rows)
    norm = [r + [""] * (cols - len(r)) for r in rows]
    md_lines = [
        "| " + " | ".join(norm[0]) + " |",
        "| " + " | ".join(["---"] * cols) + " |",
    ]
    for r in norm[1:]:
        md_lines.append("| " + " | ".join(r) + " |")
    html_rows = []
    for idx, r in enumerate(norm):
        tag = "th" if idx == 0 else "td"
        html_rows.append("<tr>" + "".join(f"<{tag}>{escape(c)}</{tag}>" for c in r) + "</tr>")
    return "\n".join(md_lines), "<table>" + "".join(html_rows) + "</table>"


def _is_formula_line(line_words: list[dict], text: str) -> bool:
    if re.search(r"\(\d+(?:\.\d+)?\)\s*$", text) and any(sym in text for sym in ("=", "+", "-", "∑", "∫")):
        return True
    math_chars = sum(1 for ch in text if ch in MATH_SYMBOLS)
    math_fonts = sum(1 for w in line_words if any(h in (w.get("fontname") or "").lower() for h in MATH_FONT_HINTS))
    if len(text) >= 4 and (math_chars / max(1, len(text.replace(" ", ""))) >= 0.22 or math_fonts >= max(1, len(line_words) // 2)):
        return True
    return False


def parse_pdf_layout(pdf_bytes: bytes) -> dict:
    """Run local multi-stage layout, formula, table, and figure extraction returning MinerU content_list schema."""
    if not pdf_bytes or len(pdf_bytes) > MAX_PDF_BYTES:
        raise ValueError("pdf_size_out_of_bounds")
    content_list: list[dict] = []
    pages_meta: list[dict] = []

    with pdfplumber.open(BytesIO(pdf_bytes)) as pdf:
        if not 1 <= len(pdf.pages) <= MAX_PAGES:
            raise ValueError("pdf_page_count_out_of_bounds")
        for page_idx, page in enumerate(pdf.pages):
            w, h = float(page.width), float(page.height)
            blocks: list[dict] = []
            tables = _extract_tables(page)
            table_boxes = [t["raw_bbox"] for t in tables]
            for t in tables:
                md, html = _rows_to_markdown_and_html(t["rows"])
                blocks.append(
                    {
                        "type": "table",
                        "raw_bbox": t["raw_bbox"],
                        "table_body": html,
                        "table_markdown": md,
                        "table_caption": [],
                        "table_footnote": [],
                    }
                )

            # Embedded images on the page
            figure_boxes: list[list[float]] = []
            for img in page.images or []:
                bx = [float(img["x0"]), float(img["top"]), float(img["x1"]), float(img["bottom"])]
                if bx[2] - bx[0] >= 24 and bx[3] - bx[1] >= 24:
                    figure_boxes.append(bx)
                    blocks.append({"type": "image", "raw_bbox": bx, "img_caption": []})

            # Group non-table words into lines
            words = [
                wd
                for wd in page.extract_words(extra_attrs=["size", "fontname"], x_tolerance=2, y_tolerance=3)
                if not any(_overlaps([wd["x0"], wd["top"], wd["x1"], wd["bottom"]], tb) for tb in table_boxes)
            ]
            line_groups: dict[int, list[dict]] = defaultdict(list)
            centers: list[float] = []
            for wd in sorted(words, key=lambda x: ((x["top"] + x["bottom"]) / 2, x["x0"])):
                cy = (wd["top"] + wd["bottom"]) / 2
                idx = next((i for i, c in reversed(list(enumerate(centers))) if abs(c - cy) <= 3.5), None)
                if idx is None:
                    idx = len(centers)
                    centers.append(cy)
                line_groups[idx].append(wd)

            # Detect column layout from word distribution
            mid = w / 2.0
            left_cnt = sum(wd["x1"] < mid - 8 for wd in words)
            right_cnt = sum(wd["x0"] > mid + 8 for wd in words)
            crossing = sum(wd["x0"] < mid - 8 and wd["x1"] > mid + 8 for wd in words)
            two_col = left_cnt > 25 and right_cnt > 25 and crossing < 6

            line_blocks: list[dict] = []
            for _, row in sorted(line_groups.items()):
                # Split line across column gutter if two-column
                pieces: list[list[dict]] = [[]]
                for wd in sorted(row, key=lambda x: x["x0"]):
                    if pieces[-1] and (wd["x0"] - pieces[-1][-1]["x1"] > max(20.0, 2.0 * (wd["bottom"] - wd["top"]))):
                        pieces.append([])
                    pieces[-1].append(wd)
                for piece in pieces:
                    text = " ".join(x["text"] for x in piece).replace("\x00", "").strip()
                    if not text:
                        continue
                    bx = _union([[x["x0"], x["top"], x["x1"], x["bottom"]] for x in piece])
                    if _is_formula_line(piece, text):
                        line_blocks.append({"type": "equation", "raw_bbox": bx, "text": f"$$ {text} $$", "text_format": "latex"})
                    else:
                        is_heading = bool(re.match(r"^(?:\d+(?:\.\d+)*\s+[A-Z]|Abstract|Introduction|Method|Experiments|Conclusion|References|Bibliography)\b", text))
                        item = {"type": "text", "raw_bbox": bx, "text": text}
                        if is_heading:
                            item["text_level"] = 1
                        line_blocks.append(item)

            # Merge consecutive paragraph lines in the same column
            ordered_lines = _xy_cut_order(line_blocks)
            merged_lines: list[dict] = []
            for blk in ordered_lines:
                prev = merged_lines[-1] if merged_lines else None
                same_col = (
                    not two_col
                    or (blk["raw_bbox"][2] <= mid + 6 and prev and prev["raw_bbox"][2] <= mid + 6)
                    or (blk["raw_bbox"][0] >= mid - 6 and prev and prev["raw_bbox"][0] >= mid - 6)
                )
                if (
                    prev
                    and blk["type"] == prev["type"] == "text"
                    and not blk.get("text_level")
                    and not prev.get("text_level")
                    and same_col
                    and abs(blk["raw_bbox"][0] - prev["raw_bbox"][0]) < 18
                    and -2 <= blk["raw_bbox"][1] - prev["raw_bbox"][3] <= 10
                    and len(prev["text"]) + len(blk["text"]) < 1400
                ):
                    prev["text"] += " " + blk["text"]
                    prev["raw_bbox"] = _union([prev["raw_bbox"], blk["raw_bbox"]])
                else:
                    merged_lines.append(blk)

            # Bind "Figure N:" captions to nearest image block
            for blk in merged_lines:
                if blk["type"] == "text" and re.match(r"^(?:Figure|Fig\.)\s*\d+[:.]", blk["text"], re.I):
                    img_candidates = [b for b in blocks if b["type"] == "image"]
                    if img_candidates:
                        nearest = min(
                            img_candidates,
                            key=lambda im: abs(im["raw_bbox"][3] - blk["raw_bbox"][1]),
                        )
                        nearest["img_caption"].append(blk["text"])
                        continue
                blocks.append(blk)

            ordered = _xy_cut_order(blocks)
            for blk in ordered:
                entry = {k: v for k, v in blk.items() if k != "raw_bbox"}
                entry["bbox"] = _norm_box(blk["raw_bbox"], w, h)
                entry["page_idx"] = page_idx
                content_list.append(entry)
            pages_meta.append({"page_idx": page_idx, "width": w, "height": h, "two_column": two_col})
            page.close()

    return {
        "backend": "builtin_layout",
        "mapping": "mineru-native-3.4.4-content1000-v2",
        "pages": pages_meta,
        "content_list": content_list,
    }


class ParseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pdf_base64: str | None = Field(default=None, max_length=90_000_000)
    pdf_path: str | None = Field(default=None, max_length=4096)
    backend: str = Field(default=BACKEND, pattern="^(auto|mineru|builtin_layout)$")


@app.get("/health")
def health():
    return {
        "configured": True,
        "port": PORT,
        "backend_policy": BACKEND,
        "mineru_cli_available": _mineru_available(),
        "builtin_layout_available": True,
    }


@app.post("/parse")
def parse_endpoint(body: ParseRequest):
    if bool(body.pdf_base64) == bool(body.pdf_path):
        raise HTTPException(422, "provide_exactly_one_of_pdf_base64_or_pdf_path")
    if body.pdf_path:
        path = Path(body.pdf_path).expanduser().resolve()
        if not path.is_file():
            raise HTTPException(404, "pdf_not_found")
        raw = path.read_bytes()
    else:
        try:
            raw = base64.b64decode(body.pdf_base64 or "", validate=True)
        except ValueError:
            raise HTTPException(422, "invalid_pdf_base64") from None

    has_mineru = _mineru_available()
    if body.backend == "mineru" and not has_mineru:
        raise HTTPException(503, "mineru_not_installed")
    if has_mineru and body.backend in {"auto", "mineru"}:
        return _parse_with_mineru(raw)
    try:
        return parse_pdf_layout(raw)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


if __name__ == "__main__":
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=PORT)
    uvicorn.run(app, host="127.0.0.1", port=parser.parse_args().port, workers=1, log_level="warning")
