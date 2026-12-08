"""Tests for CV closed-box pre-gate, post-VLM Rule Guard, dedicated VLM wire, and visual QA."""

from io import BytesIO
import json

import httpx
from PIL import Image, ImageDraw

from scholarship.adapters.providers import Evidence
from scholarship.domains.retrieval.chunking_v2 import contextualize_chunk
from scholarship.domains.studio.figure_som import (
    annotate_figure_som,
    detect_closed_boxes,
    inspect_figure_cv_gate,
    prepare_figure_visual,
)
from scholarship.models.adapters import ProviderClient
from scholarship.models.configuration import load_selection
from scholarship.models.figure_contract import (
    apply_figure_rule_guard,
    image_data,
    is_high_confidence_figure,
    validate_description,
)


def _png_bytes(img: Image.Image) -> bytes:
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_annotate_figure_som_upscales_and_outputs_png():
    img = Image.new("RGB", (320, 240), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 30, 280, 95], outline="black", width=3)
    draw.rectangle([40, 130, 280, 195], outline="black", width=3)
    b64, mime, anchors = annotate_figure_som(_png_bytes(img), "image/png")
    assert mime == "image/png"
    assert len(b64) > 100
    assert isinstance(anchors, str)


def test_cv_gate_routes_diagrams_plots_grids_and_unreadable():
    # 1. Diagram with 3 closed component boxes -> routed_type == "diagram"
    diag = Image.new("RGB", (600, 480), "white")
    d = ImageDraw.Draw(diag)
    d.rectangle([120, 40, 460, 110], outline="black", width=3)
    d.rectangle([120, 180, 460, 250], outline="black", width=3)
    d.rectangle([120, 320, 460, 390], outline="black", width=3)
    gate_diag = inspect_figure_cv_gate(_png_bytes(diag), "image/png")
    assert gate_diag["has_box_structure"] is True
    assert gate_diag["closed_box_count"] >= 3
    assert gate_diag["routed_type"] == "diagram"

    # 2. Heatmap / line chart without closed boxes -> routed_type == "plot"
    plot = Image.new("RGB", (600, 480), "white")
    dp = ImageDraw.Draw(plot)
    dp.line([(60, 420), (540, 420)], fill="black", width=3)
    dp.line([(60, 60), (60, 420)], fill="black", width=3)
    dp.line([(80, 380), (220, 260), (380, 190), (520, 100)], fill=(37, 99, 235), width=4)
    prep_plot = prepare_figure_visual(_png_bytes(plot), "image/png")
    assert prep_plot["cv_gate"]["has_box_structure"] is False
    assert prep_plot["cv_gate"]["routed_type"] == "plot"
    assert prep_plot["anchor_summary"] == ""

    # 3. Uniform 4x4 matrix/heatmap cell grid -> filtered out as plot (0 structural component boxes)
    grid = Image.new("RGB", (500, 500), "white")
    dg = ImageDraw.Draw(grid)
    for r in range(4):
        for c in range(4):
            x0, y0 = 60 + c * 80, 60 + r * 80
            dg.rectangle([x0, y0, x0 + 72, y0 + 72], outline="black", width=2)
    assert detect_closed_boxes(grid) == []

    # 4. Blank / low-contrast image -> routed_type == "unreadable"
    blank = Image.new("RGB", (400, 300), (252, 252, 252))
    gate_blank = inspect_figure_cv_gate(_png_bytes(blank), "image/png")
    assert gate_blank["routed_type"] == "unreadable"
    assert gate_blank["has_box_structure"] is False


def test_rule_guard_intercepts_27_word_fragments_and_all_uncertain_edges():
    words = [
        "The", "Law", "will", "never", "be", "perfect", ",", "but", "its",
        "application", "should", "be", "just", "-", "this", "is", "what",
        "we", "are", "missing", ",", "in", "my", "opinion", ".", "<EOS>", "<pad>",
    ]
    garbage = {
        "figure_type": "architecture",
        "visible_text": ["Attention visualizations"],
        "nodes": [
            {"id": f"n{i}", "text": w, "bbox": [0.05, round(0.02 * i, 3), 0.25, round(0.02 * i + 0.03, 3)]}
            for i, w in enumerate(words)
        ],
        "edges": [
            {"source": "n8", "target": "n1", "label": "", "direction": "directed"},
            {"source": "n8", "target": "n9", "label": "", "direction": "uncertain"},
        ],
        "summary": "Attention heads attending to 'The Law' from 'its'.",
        "uncertainties": [],
    }
    guarded = validate_description(json.dumps(garbage))
    assert guarded["figure_type"] == "plot"
    assert guarded["nodes"] == []
    assert guarded["edges"] == []
    assert "Law" in guarded["visible_text"] and "application" in guarded["visible_text"]
    assert any("word_fragment_ratio_exceeded" in u for u in guarded["uncertainties"])

    # All-uncertain edges also downgrade cleanly
    uncertain_only = {
        "figure_type": "flowchart",
        "visible_text": ["Encoder", "Decoder"],
        "nodes": [
            {"id": "e", "text": "Encoder Stack", "bbox": [0.1, 0.2, 0.4, 0.6]},
            {"id": "d", "text": "Decoder Stack", "bbox": [0.5, 0.2, 0.8, 0.6]},
        ],
        "edges": [{"source": "e", "target": "d", "label": "", "direction": "uncertain"}],
        "summary": "Encoder and Decoder stacks with unclear connection.",
        "uncertainties": [],
    }
    guarded_unc, report_unc = apply_figure_rule_guard(uncertain_only)
    assert report_unc["triggered"] is True
    assert guarded_unc["nodes"] == [] and guarded_unc["edges"] == []
    assert any("all_edges_uncertain" in r for r in report_unc["reasons"])

    # Legitimate Transformer architecture diagram passes untouched
    clean_arch = {
        "figure_type": "architecture",
        "visible_text": ["Multi-Head Attention", "Add & Norm", "Feed Forward", "Linear", "Softmax"],
        "nodes": [
            {"id": "m1", "text": "Multi-Head Attention", "bbox": [0.15, 0.55, 0.42, 0.64]},
            {"id": "m2", "text": "Add & Norm", "bbox": [0.15, 0.45, 0.42, 0.52]},
            {"id": "m3", "text": "Feed Forward", "bbox": [0.15, 0.32, 0.42, 0.40]},
            {"id": "m4", "text": "Linear", "bbox": [0.58, 0.14, 0.84, 0.20]},
            {"id": "m5", "text": "Softmax", "bbox": [0.58, 0.06, 0.84, 0.12]},
        ],
        "edges": [
            {"source": "m1", "target": "m2", "label": "", "direction": "directed"},
            {"source": "m2", "target": "m3", "label": "", "direction": "directed"},
            {"source": "m4", "target": "m5", "label": "", "direction": "directed"},
        ],
        "summary": "Transformer encoder-decoder architecture with attention, residual Add & Norm, and Linear+Softmax.",
        "uncertainties": [],
    }
    guarded_arch, report_arch = apply_figure_rule_guard(clean_arch)
    assert report_arch["triggered"] is False
    assert len(guarded_arch["nodes"]) == 5 and len(guarded_arch["edges"]) == 3
    assert is_high_confidence_figure(guarded_arch) is True
    assert is_high_confidence_figure(guarded_arch, review_assessment="rejected") is False

    # chunking_v2 embeds summary, type, and component labels
    ctx = contextualize_chunk(
        ["3 Model Architecture"],
        "figure",
        "Figure 1: The Transformer - model architecture.",
        structured_json={"figure_description": guarded_arch},
    )
    assert "[Figure:architecture]" in ctx
    assert "Components: Multi-Head Attention, Add & Norm, Feed Forward, Linear, Softmax" in ctx


def test_qwen3vl_prefill_and_visual_grounded_qa():
    img = Image.new("RGB", (120, 80), "white")
    ImageDraw.Draw(img).rectangle([10, 10, 110, 70], outline="black", width=2)
    raw = _png_bytes(img)
    url = image_data(raw, "image/png")

    # Verify qwen3-vl:8b protocol prefill suppresses thinking loop
    captured = []

    def handler(request):
        body = json.loads(request.content)
        captured.append(body)
        reply = {
            "answer": "Figure 1 shows the Transformer encoder-decoder stack with Add & Norm.",
            "insufficient_evidence": False,
            "claims": [
                {
                    "text": "Figure 1 shows the Transformer model architecture.",
                    "citations": [{"evidence_id": "e0", "quote_id": "q0"}],
                }
            ],
        }
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "done": True,
                "done_reason": "stop",
                "message": {"content": json.dumps(reply)},
                "prompt_eval_count": 40,
                "eval_count": 25,
            },
        )

    spec = load_selection("local", overrides={"chat": "ollama_vision"}).roles["chat"]
    client = ProviderClient(spec, "chat", transport=httpx.MockTransport(handler))
    try:
        res = client.answer(
            "What is shown in Figure 1?",
            [Evidence("parent:fig1:0", "Figure 1: The Transformer - model architecture.", 3)],
            citation_mode="quote_id_v2",
            visual_evidence=[
                {
                    "evidence_id": "parent:fig1:0",
                    "block_id": "fig1",
                    "page": 3,
                    "image_data_url": url,
                    "vlm_summary": "Encoder-decoder stack with Multi-Head Attention and Add & Norm.",
                    "visible_labels": ["Multi-Head Attention", "Add & Norm"],
                }
            ],
        )
        assert res.value["insufficient_evidence"] is False
        assert res.value["claims"][0]["citations"][0]["evidence_id"] == "parent:fig1:0"
        sent = captured[0]
        # User message has images attached in Ollama wire format, followed by qwen3-vl empty think prefill
        user_msg = next(m for m in sent["messages"] if m["role"] == "user")
        assert len(user_msg["images"]) == 1
        assert sent["messages"][-1] == {"role": "assistant", "content": "<think>\n</think>\n"}
    finally:
        client.close()
