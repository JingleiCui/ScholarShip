"""CV closed-box structural pre-gate, Set-of-Mark (SoM) grounding, and [0..1] grid overlay."""

from __future__ import annotations

import base64
import csv
from io import BytesIO
from pathlib import Path
import shutil
import subprocess
import tempfile

import numpy as np
from PIL import Image, ImageDraw, UnidentifiedImageError

# USER CONFIGURATION
MIN_STRUCTURAL_BOXES = 2  # Diagrams require >= 2 closed component boxes; 0-1 routes to plot/unreadable
LOW_CONTRAST_STD = 4.0  # Near-blank or solid-color images route directly to unreadable
EDGE_GRADIENT_THRESHOLD = 26.0
MAX_SOM_ANCHORS = 40
UPSCALE_MIN_EDGE = 900


def detect_closed_boxes(img: Image.Image) -> list[list[float]]:
    """Detect closed rectangular / rounded-rectangular component boxes using pure PIL + NumPy."""
    w0, h0 = img.size
    if w0 < 24 or h0 < 24:
        return []
    scale = min(1.0, 900.0 / max(w0, h0, 1))
    w, h = max(32, int(w0 * scale)), max(32, int(h0 * scale))
    gray = np.asarray(img.resize((w, h), Image.Resampling.BILINEAR).convert("L"), dtype=np.float32)

    gx = np.abs(np.diff(gray, axis=1, prepend=gray[:, :1]))
    gy = np.abs(np.diff(gray, axis=0, prepend=gray[:1, :]))
    edge = (gx + gy) > EDGE_GRADIENT_THRESHOLD

    # 1px morphological dilation bridges anti-aliased or slightly skewed scanned borders
    dil = edge.copy()
    dil[1:, :] |= edge[:-1, :]
    dil[:-1, :] |= edge[1:, :]
    dil[:, 1:] |= edge[:, :-1]
    dil[:, :-1] |= edge[:, 1:]

    min_w = max(24, int(w * 0.055))
    min_h = max(14, int(h * 0.022))

    def _extract_runs(mask_2d: np.ndarray, min_len: int) -> list[list[int]]:
        segs: list[tuple[int, int, int]] = []
        for r in range(mask_2d.shape[0]):
            row = mask_2d[r]
            if not row.any():
                continue
            padded = np.concatenate(([False], row, [False]))
            diff = np.diff(padded.astype(np.int8))
            starts = np.where(diff == 1)[0]
            ends = np.where(diff == -1)[0]
            for s, e in zip(starts, ends):
                if e - s >= min_len:
                    segs.append((r, int(s), int(e)))
        merged: list[list[int]] = []
        for r, s, e in segs:
            placed = False
            for m in merged[-12:]:
                if abs(r - m[0]) <= 3 and min(e, m[2]) - max(s, m[1]) >= min_len * 0.7:
                    m[0] = (m[0] + r) // 2
                    m[1] = min(m[1], s)
                    m[2] = max(m[2], e)
                    placed = True
                    break
            if not placed:
                merged.append([r, s, e])
        return merged

    h_segs = _extract_runs(dil, min_w)  # [y, x0, x1]
    v_segs = _extract_runs(dil.T, min_h)  # [x, y0, y1]
    if len(h_segs) < 2 or len(v_segs) < 2:
        return []

    boxes: list[list[float]] = []
    for i, (yt, xt0, xt1) in enumerate(h_segs):
        for yb, xb0, xb1 in h_segs[i + 1 :]:
            bh = yb - yt
            if bh < min_h or bh > h * 0.75:
                continue
            x0, x1 = max(xt0, xb0), min(xt1, xb1)
            bw = x1 - x0
            if bw < min_w or bw > w * 0.85:
                continue
            area_frac = (bw * bh) / float(w * h)
            if not (0.002 <= area_frac <= 0.45):
                continue
            if not (0.22 <= bw / float(bh) <= 14.0):
                continue
            tol = max(4, int(min(bw, bh) * 0.12))
            has_left = any(
                abs(vx - x0) <= tol and (min(vy1, yb) - max(vy0, yt)) >= bh * 0.55 for vx, vy0, vy1 in v_segs
            )
            if not has_left:
                continue
            has_right = any(
                abs(vx - x1) <= tol and (min(vy1, yb) - max(vy0, yt)) >= bh * 0.55 for vx, vy0, vy1 in v_segs
            )
            if not has_right:
                continue
            boxes.append([x0 / w, yt / h, x1 / w, yb / h])

    # Deduplicate overlapping double-border detections
    boxes.sort(key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
    kept: list[list[float]] = []
    for b in boxes:
        dup = False
        ab = (b[2] - b[0]) * (b[3] - b[1])
        for k in kept:
            ix0, iy0 = max(b[0], k[0]), max(b[1], k[1])
            ix1, iy1 = min(b[2], k[2]), min(b[3], k[3])
            inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
            ak = (k[2] - k[0]) * (k[3] - k[1])
            if inter / max(1e-6, min(ab, ak)) > 0.75 and abs(ab - ak) / max(ab, ak) < 0.35:
                dup = True
                break
        if not dup:
            kept.append([round(v, 3) for v in b])

    # Guard against bordered heatmap / confusion-matrix grids (many identical touching grid cells)
    if len(kept) >= 9:
        ws = np.array([b[2] - b[0] for b in kept], dtype=np.float32)
        hs = np.array([b[3] - b[1] for b in kept], dtype=np.float32)
        cv_w = float(np.std(ws) / max(1e-5, float(np.mean(ws))))
        cv_h = float(np.std(hs) / max(1e-5, float(np.mean(hs))))
        # A regular R x C matrix grid has near-zero size variance and >= 3 distinct columns & rows
        distinct_x = len({round(b[0], 1) for b in kept})
        distinct_y = len({round(b[1], 1) for b in kept})
        if cv_w < 0.12 and cv_h < 0.12 and distinct_x >= 3 and distinct_y >= 3:
            return []

    return kept


def inspect_figure_cv_gate(raw: bytes, mime: str) -> dict:
    """Run deterministic CV structural pre-gate before VLM dispatch."""
    try:
        img = Image.open(BytesIO(raw)).convert("RGB")
    except (UnidentifiedImageError, OSError):
        return {
            "decodable": False,
            "closed_box_count": 0,
            "boxes": [],
            "contrast_std": 0.0,
            "has_box_structure": True,
            "routed_type": "bypass_fixture",
        }
    gray = np.asarray(img.convert("L"), dtype=np.float32)
    contrast_std = float(np.std(gray))
    if contrast_std < LOW_CONTRAST_STD:
        return {
            "decodable": True,
            "closed_box_count": 0,
            "boxes": [],
            "contrast_std": round(contrast_std, 2),
            "has_box_structure": False,
            "routed_type": "unreadable",
        }
    boxes = detect_closed_boxes(img)
    has_boxes = len(boxes) >= MIN_STRUCTURAL_BOXES
    return {
        "decodable": True,
        "closed_box_count": len(boxes),
        "boxes": boxes[:MAX_SOM_ANCHORS],
        "contrast_std": round(contrast_std, 2),
        "has_box_structure": has_boxes,
        "routed_type": "diagram" if has_boxes else "plot",
    }


def _group_ocr_boxes(words: list[dict], width: int, height: int) -> list[dict]:
    """Merge nearby horizontal OCR words into component-level label boxes."""
    if not words:
        return []
    words = sorted(words, key=lambda w: (round(w["top"] / 12), w["x0"]))
    groups: list[dict] = []
    for w in words:
        prev = groups[-1] if groups else None
        if (
            prev
            and abs((w["top"] + w["bottom"]) / 2 - (prev["top"] + prev["bottom"]) / 2)
            <= max(14, (w["bottom"] - w["top"]) * 0.8)
            and 0 <= w["x0"] - prev["x1"] <= max(24, (w["bottom"] - w["top"]) * 1.4)
        ):
            prev["text"] += " " + w["text"]
            prev["x1"] = max(prev["x1"], w["x1"])
            prev["top"] = min(prev["top"], w["top"])
            prev["bottom"] = max(prev["bottom"], w["bottom"])
        else:
            groups.append(dict(w))

    # Second pass: merge vertically stacked 2-line centered box labels (e.g. "Multi-Head" + "Attention")
    groups.sort(key=lambda g: (g["top"], g["x0"]))
    merged_v: list[dict] = []
    used = [False] * len(groups)
    for i, g1 in enumerate(groups):
        if used[i]:
            continue
        cur = dict(g1)
        h1 = max(1.0, cur["bottom"] - cur["top"])
        w1 = max(1.0, cur["x1"] - cur["x0"])
        cx1 = (cur["x0"] + cur["x1"]) / 2.0
        for j in range(i + 1, len(groups)):
            if used[j]:
                continue
            g2 = groups[j]
            v_gap = g2["top"] - cur["bottom"]
            if v_gap > h1 * 0.75:
                break
            h2 = max(1.0, g2["bottom"] - g2["top"])
            w2 = max(1.0, g2["x1"] - g2["x0"])
            cx2 = (g2["x0"] + g2["x1"]) / 2.0
            if -4.0 <= v_gap <= max(10.0, h1 * 0.65) and abs(cx1 - cx2) <= max(w1, w2) * 0.35 and abs(h1 - h2) <= max(h1, h2) * 0.6:
                cur["text"] = f"{cur['text']} {g2['text']}"
                cur["x0"] = min(cur["x0"], g2["x0"])
                cur["x1"] = max(cur["x1"], g2["x1"])
                cur["bottom"] = max(cur["bottom"], g2["bottom"])
                used[j] = True
                break
        merged_v.append(cur)

    anchors = []
    for idx, g in enumerate(merged_v[:MAX_SOM_ANCHORS], 1):
        anchors.append(
            {
                "id": f"M{idx}",
                "text": g["text"][:80],
                "bbox": [
                    round(max(0.0, g["x0"] / width), 3),
                    round(max(0.0, g["top"] / height), 3),
                    round(min(1.0, g["x1"] / width), 3),
                    round(min(1.0, g["bottom"] / height), 3),
                ],
                "px": [g["x0"], g["top"], g["x1"], g["bottom"]],
            }
        )
    return anchors


def _detect_anchors(img: Image.Image) -> list[dict]:
    cmd = shutil.which("tesseract")
    if not cmd:
        return []
    with tempfile.TemporaryDirectory(prefix="scholarship-som-") as tmp:
        p = Path(tmp) / "fig.png"
        img.save(p)
        try:
            res = subprocess.run(
                [cmd, str(p), "stdout", "-l", "eng", "--psm", "11", "tsv"],
                capture_output=True,
                timeout=15,
                env={**__import__("os").environ, "OMP_THREAD_LIMIT": "1"},
                check=False,
            )
        except subprocess.TimeoutExpired:
            return []
    if res.returncode != 0:
        return []
    words = []
    for row in csv.DictReader(
        res.stdout.decode("utf-8", errors="replace").splitlines(), delimiter="\t", quoting=csv.QUOTE_NONE
    ):
        if row.get("level") != "5" or not (row.get("text") or "").strip():
            continue
        try:
            conf = float(row["conf"])
            if conf < 25:
                continue
            x, y, w, h = float(row["left"]), float(row["top"]), float(row["width"]), float(row["height"])
        except (ValueError, KeyError):
            continue
        if w < 4 or h < 4:
            continue
        words.append({"text": row["text"].strip(), "x0": x, "top": y, "x1": x + w, "bottom": y + h})
    return _group_ocr_boxes(words, img.width, img.height)


def prepare_figure_visual(raw: bytes, mime: str) -> dict:
    """Run CV pre-gate and conditionally render Set-of-Mark overlay only for box-structured diagrams."""
    cv_gate = inspect_figure_cv_gate(raw, mime)
    if not cv_gate["decodable"]:
        return {
            "image_base64": base64.b64encode(raw).decode(),
            "mime": mime,
            "anchor_summary": "",
            "cv_gate": cv_gate,
        }
    img = Image.open(BytesIO(raw)).convert("RGB")
    if max(img.width, img.height) < UPSCALE_MIN_EDGE:
        scale = min(2.0, UPSCALE_MIN_EDGE / max(1, max(img.width, img.height)))
        img = img.resize((int(img.width * scale), int(img.height * scale)), Image.Resampling.LANCZOS)

    # Non-diagram figures (heatmaps, plots, pure-text, unreadable) MUST NOT get word-box [M1] node tags
    if not cv_gate["has_box_structure"]:
        buf = BytesIO()
        img.save(buf, format="PNG")
        return {
            "image_base64": base64.b64encode(buf.getvalue()).decode(),
            "mime": "image/png",
            "anchor_summary": "",
            "cv_gate": cv_gate,
        }

    anchors = _detect_anchors(img)
    overlay = img.copy()
    draw = ImageDraw.Draw(overlay)

    for step in range(1, 10):
        frac = step / 10.0
        gx, gy = int(overlay.width * frac), int(overlay.height * frac)
        draw.line([(gx, 0), (gx, overlay.height)], fill=(210, 225, 245), width=1)
        draw.line([(0, gy), (overlay.width, gy)], fill=(210, 225, 245), width=1)

    for a in anchors:
        x0, y0, x1, y1 = a["px"]
        draw.rectangle([x0, y0, x1, y1], outline=(37, 99, 235), width=2)
        draw.text((x0 + 2, max(0, y0 - 11)), f"[{a['id']}]", fill=(220, 38, 38))

    buf = BytesIO()
    overlay.save(buf, format="PNG")
    summary = "\n".join(f'{a["id"]}: "{a["text"]}" bbox={a["bbox"]}' for a in anchors)
    return {
        "image_base64": base64.b64encode(buf.getvalue()).decode(),
        "mime": "image/png",
        "anchor_summary": summary,
        "cv_gate": cv_gate,
    }


def annotate_figure_som(raw: bytes, mime: str) -> tuple[str, str, str]:
    """Backwards-compatible tuple wrapper returning (base64_png, mime, anchor_summary_text)."""
    prepared = prepare_figure_visual(raw, mime)
    return prepared["image_base64"], prepared["mime"], prepared["anchor_summary"]
