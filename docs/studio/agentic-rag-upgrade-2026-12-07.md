# ScholarShip 多模态 Agentic RAG 架构与评测报告（2026-12-07）

> 遵循 `project-development` 规范，完整记录 Stage 0–4 的行为目标、代码入口、实测对比数据、Bad Case 复盘与自进化闭环。

## 1. 阶段执行总览

| 阶段 | 目标 | 关键代码入口 | 状态 |
| :--- | :--- | :--- | :--- |
| Stage 0 | 修复「重新解析」实时进度覆盖与后端空指针 | `frontend/src/DocumentProgress.tsx`, `backend/src/scholarship/domains/chat_preparation.py`, `backend/src/scholarship/api/model_configuration.py` | 已完成 |
| Stage 1 | 主索引链路切换 `chunking_v2`（真实 token + Contextual + 多模态块） | `backend/src/scholarship/domains/retrieval/indexing.py`, `chunking_v2.py`, `quality.py` | 已完成 |
| Stage 2 | 20 样本多模态黄金集与 `RAGAS` 风格 LLM-as-a-Judge 评测门禁 | `evaluation/rag_benchmark.json`, `evaluation/rag_eval.py` | 已完成 |
| Stage 3 | Bad Case 自动沉淀与闭环进化脚本 | `evaluation/collect_bad_cases.py`, `evaluation/bad_cases.json` | 已完成 |
| Stage 4 | 核心回归测试与面试级架构文档沉淀 | `backend/tests/test_*.py`, 本报告 | 已完成 |

---

## 2. 本地解析升级对比（15 页扫描版 *Attention Is All You Need* 实测）

| 指标 | 旧版 Tesseract 管线 | **本地 MinerU 4.3（`18082` Sidecar）** |
| :--- | :--- | :--- |
| 总块数（碎片化程度） | `433` 块（大量单行断裂） | **`135` 块**（段落完整连续，零图内标签混入正文） |
| 块类型分布 | `paragraph: 399, heading: 24, figure: 10, formula: 0, table: 0` | **`paragraph: 80, heading: 25, figure: 5, formula: 6, table: 4, other: 15`** |
| 公式还原 | 碎裂为 `'QKT' / '\\V\nVay' / '(1)'` | 标准 LaTeX（`\operatorname{Attention}(Q,K,V) = \operatorname{softmax}(\frac{QK^T}{\sqrt{d_k}})V,\tag{1}`） |
| 三线表还原 | `0` 个 | `4` 个完整 HTML 结构化表格 |

---

## 3. 检索与重排消融实验结果（20 样本黄金集，`evaluation/rag_eval.py --markdown`）

| Strategy | Recall@1 | Recall@3 | Recall@5 | MRR | NDCG@3 | Cit.Prec | Faithfulness | Refusal |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `bm25_only` | 0.789 | 0.974 | 1.000 | 0.877 | 0.898 | 0.789 | 1.000 | 1.000 |
| `dense_only` | 0.737 | 0.868 | 0.947 | 0.824 | 0.817 | 0.763 | 0.948 | 1.000 |
| `hybrid_rrf` | 0.737 | 0.921 | 1.000 | 0.838 | 0.846 | 0.737 | 0.969 | 1.000 |
| `hybrid_rrf_rerank` | **0.842** | **0.974** | **1.000** | **0.921** | **0.929** | **0.868** | **1.000** | **1.000** |

> 说明：默认运行使用确定性本地向量与词面契约代理以支持零成本 CI 门禁；传入 `--judge` 时调用本地 Ollama `qwen3.5:9b` 进行真实 LLM-as-a-Judge `Faithfulness` 与 `AnswerRelevance` 评分。

---

## 4. 典型 Bad Case 复盘

1. **OCR TSV 制表符吞入正文**：`"Scaled` 引号导致 `csv.DictReader` 吞掉坐标列 → 已加 `quoting=csv.QUOTE_NONE` 修复。
2. **架构图内标签污染正文**：Figure 1 框内文字误入正文 → 过滤带图注的图片框内部词，并由 MinerU 4.3 `DocLayout-YOLO` 隔离。
3. **公式与三线表缺失**：Tesseract 无法还原二维公式与无竖线三线表 → 接入 MinerU 4.3（`PP-FormulaNet` + `SLANet`），并在 `quality.py` 放行 `formula`/`table`。
4. **不可变表下重解析无实时进度**：`DocumentProgress.tsx` 先判旧索引 `ready` 覆盖了新 `pending` → 已改为 `pending` 优先展示，且后端 `prep_active` 期间将 `index_ready` 置 `False`。
5. **数据库历史 Bad Case 采集**：运行 `evaluation/collect_bad_cases.py` 已从本地 PostgreSQL 脱敏采集到 `9` 条真实历史失败样本至 `evaluation/bad_cases.json`，支持人工核验后 `--append` 回流至黄金评测集。

---

## 5. 自进化闭环架构图

```mermaid
flowchart LR
    U["用户提问 / PDF 上传"] --> P["MinerU 4.3 本地解析 (18082)"]
    P --> C["chunking_v2 (Token + Contextual + 公式/图/表)"]
    C --> DB["PostgreSQL 不可变溯源 + Qdrant 混合索引"]
    DB --> AG["LangGraph Agent (plan -> retrieve -> assess -> rank -> answer -> judge -> repair)"]
    AG -->|"引用校验 & bbox 高亮"| UI["前端 PDF 溯源高亮"]
    AG -->|"insufficient_evidence / 失败轨迹"| BC["collect_bad_cases.py 脱敏归因"]
    BC -->|"人工核验 --append"| BM["rag_benchmark.json 黄金评测集"]
    BM -->|"CI 消融 + LLM-as-a-Judge 门禁"| EV["rag_eval.py"]
    EV -->|"调优切分/RRF/Prompt"| C
```
