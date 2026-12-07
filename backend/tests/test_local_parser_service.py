"""Tests for local MinerU-style parser service (single/double column, formulas, 3-line tables)."""

from __future__ import annotations

import base64
from io import BytesIO

from fastapi.testclient import TestClient
from matplotlib.figure import Figure
from matplotlib.backends.backend_pdf import PdfPages

from local_services.parser_server import app, parse_pdf_layout
from scholarship.domains.studio.local_mineru import to_document_blocks


def _make_academic_pdf() -> bytes:
    buf = BytesIO()
    with PdfPages(buf) as pdf:
        fig = Figure(figsize=(8.27, 11.69))
        ax = fig.add_axes([0, 0, 1, 1])
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 1)
        ax.set_axis_off()
        # Title spanning top
        ax.text(0.5, 0.94, "1 Introduction and Attention", ha="center", va="top", fontsize=14, weight="bold")
        # Left column
        for i in range(18):
            ax.text(0.08, 0.88 - i * 0.025, f"Left column paragraph line {i} explains encoder design.", fontsize=9)
        # Right column
        for i in range(18):
            ax.text(0.54, 0.88 - i * 0.025, f"Right column paragraph line {i} discusses decoder setup.", fontsize=9)
        # Display formula
        ax.text(0.5, 0.36, "Attention(Q, K, V) = softmax(Q * K^T / sqrt(d_k)) * V  (1)", ha="center", fontsize=10)
        # Academic 3-line borderless table
        ax.plot([0.15, 0.85], [0.28, 0.28], color="black", linewidth=1.2)
        ax.text(0.20, 0.255, "Model", fontsize=9, weight="bold")
        ax.text(0.48, 0.255, "BLEU", fontsize=9, weight="bold")
        ax.text(0.70, 0.255, "Params", fontsize=9, weight="bold")
        ax.plot([0.15, 0.85], [0.245, 0.245], color="black", linewidth=0.8)
        ax.text(0.20, 0.22, "Transformer", fontsize=9)
        ax.text(0.48, 0.22, "28.4", fontsize=9)
        ax.text(0.70, 0.22, "65M", fontsize=9)
        ax.text(0.20, 0.195, "Baseline", fontsize=9)
        ax.text(0.48, 0.195, "25.1", fontsize=9)
        ax.text(0.70, 0.195, "80M", fontsize=9)
        ax.plot([0.15, 0.85], [0.18, 0.18], color="black", linewidth=1.2)
        pdf.savefig(fig)
    return buf.getvalue()


def test_local_parser_detects_columns_formula_and_3line_table():
    pdf_bytes = _make_academic_pdf()
    parsed = parse_pdf_layout(pdf_bytes)
    assert parsed["mapping"] == "mineru-native-3.4.4-content1000-v2"
    assert parsed["pages"][0]["two_column"] is True

    items = parsed["content_list"]
    types = {item["type"] for item in items}
    assert "text" in types
    assert "equation" in types
    assert "table" in types

    eq = next(i for i in items if i["type"] == "equation")
    assert eq["text"].startswith("$$") and "Attention(Q, K, V)" in eq["text"]

    tbl = next(i for i in items if i["type"] == "table")
    assert "| Model | BLEU | Params |" in tbl["table_markdown"]
    assert "Transformer" in tbl["table_markdown"]

    # Reading order: left column must appear before right column
    texts = [i.get("text", "") for i in items if i["type"] == "text"]
    left_pos = next(idx for idx, t in enumerate(texts) if "Left column" in t)
    right_pos = next(idx for idx, t in enumerate(texts) if "Right column" in t)
    assert left_pos < right_pos

    blocks = to_document_blocks(pdf_bytes, items)
    assert any(b["kind"] == "formula" for b in blocks)
    assert any(b["kind"] == "table" for b in blocks)
    assert all(len(b["pdf_bbox"]) == 4 for b in blocks)


def test_parser_fastapi_endpoints():
    client = TestClient(app)
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["builtin_layout_available"] is True

    pdf_b64 = base64.b64encode(_make_academic_pdf()).decode()
    resp = client.post("/parse", json={"pdf_base64": pdf_b64, "backend": "builtin_layout"})
    assert resp.status_code == 200
    assert len(resp.json()["content_list"]) >= 4
