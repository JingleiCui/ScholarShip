"""Tests for Step 2: token-based sentence chunking, contextual retrieval, and multimodal blocks."""

from scholarship.domains.retrieval.chunking_v2 import (
    chunk_text_tokens,
    contextualize_chunk,
    index_multimodal_block,
)


def test_sentence_boundary_chunker_preserves_exact_slices():
    prose = (
        "Self-attention connects all positions with constant path length. "
        "Multi-head attention projects queries, keys, and values into h subspaces. "
        "Residual connections and layer normalization stabilize deep encoder training. "
    ) * 18
    chunks = chunk_text_tokens(prose, target_tokens=120, max_tokens=180, overlap_tokens=30)
    assert len(chunks) >= 3
    for start, end, text, toks in chunks:
        assert prose[start:end] == text
        assert toks <= 180
        assert text.strip().endswith(".")


def test_multimodal_blocks_index_formulas_tables_and_figures():
    formula_block = {
        "kind": "formula",
        "canonical_text": "$$ Attention(Q,K,V) = softmax(QK^T / sqrt(d_k))V $$",
        "structured_json": {"section_path": ["3.2 Attention"]},
    }
    f_chunks = index_multimodal_block(formula_block, neighbor_context="d_k is the key dimension.")
    assert len(f_chunks) == 1
    assert "[Section: 3.2 Attention]" in f_chunks[0]["embedding_text"]
    assert "d_k is the key dimension" in f_chunks[0]["embedding_text"]

    fig_block = {
        "kind": "figure",
        "canonical_text": "Figure 1: The Transformer model architecture.",
        "structured_json": {
            "section_path": ["3 Model Architecture"],
            "figure_description": {
                "summary": "Encoder-decoder stack with multi-head attention and feed-forward layers.",
                "visible_text": ["Multi-Head Attention", "Add & Norm", "Feed Forward"],
            },
        },
    }
    fig_chunks = index_multimodal_block(fig_block)
    assert len(fig_chunks) == 1
    assert "Encoder-decoder stack" in fig_chunks[0]["embedding_text"]
    assert "Add & Norm" in fig_chunks[0]["embedding_text"]

    tbl_ctx = contextualize_chunk(["4 Results"], "table", "| Model | BLEU |\n| --- | --- |\n| Base | 27.3 |")
    assert "[Table]" in tbl_ctx and "| Base | 27.3 |" in tbl_ctx
