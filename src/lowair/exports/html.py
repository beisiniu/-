"""导出包的简洁 HTML 摘要（全部外部文本转义）。"""

from __future__ import annotations

import html
from typing import Any, Iterable

DISCLAIMERS = (
    "候选屋顶是几何候选，不是获准设施；permission_status 始终为 unknown。",
    "人口暴露是代理指标，不是事故概率、死亡率或监管合格分。",
    "Delft 订单任务是明确合成的模型输入，不是真实订单或需求预测。",
    "路径结论只表示建筑模型内可行，不证明现实净空、树木、电线或空域许可。",
    "数据许可按来源分别保留；Amazon 样本为 CC BY-NC 4.0，不得改标为 MIT 或 CC BY。",
)


def _cell(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:.4g}"
    return html.escape(str(value), quote=True)


def render_summary(context: dict[str, Any]) -> str:
    export_id = html.escape(str(context.get("export_id", "")), quote=True)
    created_at = html.escape(str(context.get("created_at", "")), quote=True)
    package_type = str(context.get("package_type") or "report_package")
    recompute_capable = bool(context.get("recompute_capable", False))
    if package_type != "recomputation_package":
        recompute_capable = False
    missing_for_recompute = [str(item) for item in (context.get("missing_for_recompute") or [])]
    runs: Iterable[dict[str, Any]] = context.get("runs", [])
    licenses: Iterable[dict[str, Any]] = context.get("licenses", [])
    metrics_rows: Iterable[tuple[str, str, Any]] = context.get("metric_rows", [])
    failures: Iterable[dict[str, Any]] = context.get("failures", [])

    package_label = (
        "自包含复算包（recomputation_package）"
        if package_type == "recomputation_package"
        else "结果报告包（report_package）"
    )
    recompute_label = (
        "可离线复算：是（recompute_capable=true）"
        if recompute_capable
        else "可离线复算：否（recompute_capable=false，仅作结果报告包）"
    )

    parts: list[str] = [
        "<!doctype html>",
        '<html lang="zh-CN"><head><meta charset="utf-8">',
        f"<title>低空物流网络规划实验室 · 导出摘要 {export_id}</title>",
        "<style>body{font-family:system-ui,Segoe UI,Microsoft YaHei,sans-serif;margin:24px;"
        "color:#1c1c1c}table{border-collapse:collapse;margin:12px 0;width:100%}"
        "th,td{border:1px solid #ccc;padding:6px 8px;text-align:left;font-size:13px}"
        "th{background:#f3f4f6}code{background:#f3f4f6;padding:1px 4px}"
        ".warn{background:#fff7ed;border:1px solid #fdba74;padding:8px 12px}</style>",
        "</head><body>",
        f"<h1>导出摘要</h1><p>export_id: <code>{export_id}</code><br>created_at: {created_at}<br>"
        f"package_type: <code>{_cell(package_type)}</code>（{html.escape(package_label, quote=True)}）<br>"
        f"{html.escape(recompute_label, quote=True)}</p>",
    ]
    if missing_for_recompute:
        parts.append(
            '<div class="warn"><strong>复算缺失项（本包不能作为自包含复算包）</strong><ul>'
        )
        for item in missing_for_recompute[:100]:
            parts.append(f"<li>{_cell(item)}</li>")
        parts.append("</ul></div>")
    parts.append("<h2>运行</h2><table><tr><th>run_id</th><th>kind</th><th>status</th>"
                 "<th>created_at</th><th>finished_at</th><th>input_hash</th></tr>")
    for run in runs:
        parts.append(
            "<tr>"
            f"<td><code>{_cell(run.get('run_id'))}</code></td>"
            f"<td>{_cell(run.get('kind'))}</td>"
            f"<td>{_cell(run.get('status'))}</td>"
            f"<td>{_cell(run.get('created_at'))}</td>"
            f"<td>{_cell(run.get('finished_at'))}</td>"
            f"<td><code>{_cell(str(run.get('input_hash', ''))[:16])}</code></td>"
            "</tr>"
        )
    parts.append("</table>")

    parts.append(
        "<h2>关键指标</h2><p>证明状态（optimality / proven_optimal）统一来自 solution_proof；"
        "not_released 为停止时刻尚未释放的任务数（released + not_released = 任务总数）。</p>"
        "<table><tr><th>run_id</th><th>指标</th><th>值</th></tr>"
    )
    for run_id, name, value in metrics_rows:
        parts.append(f"<tr><td><code>{_cell(run_id)}</code></td><td>{_cell(name)}</td><td>{_cell(value)}</td></tr>")
    parts.append("</table>")

    parts.append("<h2>失败与原因</h2>")
    failure_list = list(failures)
    if not failure_list:
        parts.append("<p>无记录。</p>")
    else:
        parts.append("<table><tr><th>来源</th><th>对象</th><th>原因</th><th>说明</th></tr>")
        for item in failure_list[:500]:
            parts.append(
                "<tr>"
                f"<td>{_cell(item.get('source'))}</td>"
                f"<td>{_cell(item.get('object_id'))}</td>"
                f"<td>{_cell(item.get('reason_code'))}</td>"
                f"<td>{_cell(item.get('detail'))}</td>"
                "</tr>"
            )
        parts.append("</table>")
        if len(failure_list) > 500:
            parts.append(f"<p>仅显示前 500 条，共 {len(failure_list)} 条；完整内容见 failures/ 目录。</p>")

    parts.append("<h2>数据许可</h2><table><tr><th>source_id</th><th>license_id</th><th>attribution</th><th>url</th></tr>")
    for item in licenses:
        parts.append(
            "<tr>"
            f"<td>{_cell(item.get('source_id'))}</td>"
            f"<td>{_cell(item.get('license_id'))}</td>"
            f"<td>{_cell(item.get('attribution'))}</td>"
            f"<td>{_cell(item.get('url'))}</td>"
            "</tr>"
        )
    parts.append("</table>")

    parts.append('<h2>边界声明</h2><div class="warn"><ul>')
    for line in DISCLAIMERS:
        parts.append(f"<li>{html.escape(line, quote=True)}</li>")
    parts.append("</ul></div>")
    parts.append("</body></html>")
    return "\n".join(parts)


__all__ = ["DISCLAIMERS", "render_summary"]
