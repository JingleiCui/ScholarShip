"""Render validated architecture IR; never evaluate model code or raw SVG."""

from html import escape
from io import BytesIO
from pathlib import Path
from .contracts import ResearchOutput

FONT_PATHS = ["/System/Library/Fonts/PingFang.ttc", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]


def diagram(body, fmt="svg", phase="both"):
    output = ResearchOutput.model_validate(body)
    edges = [e for e in output.edges if phase == "both" or e.phase in {phase, "both"}]
    selected = {e.source for e in edges} | {e.target for e in edges}
    nodes = [n for n in output.nodes if not selected or n.id in selected]
    if not nodes:
        raise ValueError("artifact_has_no_architecture")
    if fmt == "mmd":

        def label(t):
            return escape(t.replace("\n", " ").replace('"', "'"), quote=True)

        lines = ["flowchart TD"] + [f'  {n.id}["{label(n.label)}"]' for n in nodes]
        lines += [f'  {e.source} -->|"{label(e.label)}"| {e.target}' for e in edges]
        return "\n".join(lines).encode(), "text/plain"
    width = 1000
    height = max(220, 150 * len(nodes) + 60)
    positions = {n.id: (500, 70 + i * 150) for i, n in enumerate(nodes)}
    colors = {"source": "#eaf2ff", "adaptation": "#e9f7f3", "hypothesis": "#fff4df"}
    if fmt == "svg":
        parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}"><rect width="100%" height="100%" fill="white"/><defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8" fill="#718096"/></marker></defs>'
        ]
        for e in edges:
            x, y = positions[e.source]
            xx, yy = positions[e.target]
            parts.append(
                f'<path d="M{x},{y + 35} C{x + 270},{y + 70} {xx + 270},{yy - 70} {xx},{yy - 35}" stroke="#718096" stroke-width="2" fill="none" marker-end="url(#arrow)"/>'
            )
            parts.append(
                f'<text x="{x + 225}" y="{(y + yy) // 2}" font-size="12" fill="#344054">{escape(e.label[:30])}</text>'
            )
        for n in nodes:
            x, y = positions[n.id]
            parts.append(
                f'<rect x="{x - 220}" y="{y - 34}" width="440" height="68" rx="10" fill="{colors[n.origin]}" stroke="#5476a1"/><text x="{x}" y="{y - 3}" text-anchor="middle" font-family="sans-serif" font-size="16">{escape(n.label[:42])}</text><text x="{x}" y="{y + 20}" text-anchor="middle" font-family="sans-serif" font-size="12" fill="#52647a">{n.origin} · {escape(n.id)}</text>'
            )
        return ("".join(parts) + "</svg>").encode(), "image/svg+xml"
    if fmt == "png":
        from PIL import Image, ImageDraw, ImageFont

        img = Image.new("RGB", (width, height), "white")
        draw = ImageDraw.Draw(img)
        font = next((ImageFont.truetype(p, 20) for p in FONT_PATHS if Path(p).exists()), ImageFont.load_default())
        for e in edges:
            x, y = positions[e.source]
            xx, yy = positions[e.target]
            draw.line([(x, y + 35), (xx, yy - 35)], fill="#718096", width=3)
        for n in nodes:
            x, y = positions[n.id]
            draw.rounded_rectangle(
                (x - 220, y - 34, x + 220, y + 34), 10, fill=colors[n.origin], outline="#5476a1", width=2
            )
            draw.text((x, y), n.label[:36], font=font, fill="#26364d", anchor="mm")
        out = BytesIO()
        img.save(out, format="PNG")
        return out.getvalue(), "image/png"
    raise ValueError("unsupported_diagram_format")


def markdown(artifact):
    b = artifact["body"]
    lines = ["# " + b["title"], "", b["summary"]]
    for section in b.get("sections", []):
        lines += [
            "",
            "## " + section["title"],
            "",
            section["content"],
            " ".join("[" + e + "]" for e in section["evidence_ids"]),
        ]
    for claim in b["claims"]:
        lines += [
            "",
            f"- **{claim['label']}**（{claim['status']}）：{claim['text']} "
            + " ".join("[" + e + "]" for e in claim["evidence_ids"]),
        ]
    if b["risks"]:
        lines += ["", "## 风险", *["- " + x for x in b["risks"]]]
    if b["unresolved"]:
        lines += ["", "## 待确认", *["- " + x for x in b["unresolved"]]]
    lines += ["", "## 来源（原文片段）"]
    for e in artifact["sources"]:
        lines += ["", f"[{e['id']}] · 第 {e['page']} 页 · version={e['version_id']}", "", e["text"]]
    lines += ["", f"审阅状态：{artifact['review']}。研究建议与假设需进一步验证。"]
    return "\n".join(lines).encode()
