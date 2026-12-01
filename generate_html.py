#!/usr/bin/env python3
"""从会话数据生成交互式 HTML 审计仪表盘。"""

import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone

# ── 导入审计脚本的解析逻辑 ──
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rpi_session_audit import find_session_files, parse_session


def load_all():
    files = find_session_files()
    sessions = []
    for fpath in files:
        parts = fpath.split(os.sep)
        if ".rpi" in parts:
            idx = parts.index(".rpi")
            cwd_label = os.sep.join(parts[max(0, idx - 2):idx])
        else:
            cwd_label = os.sep.join(parts[:-3])
        s = parse_session(fpath, cwd_label)
        if s:
            sessions.append(s)
    return sessions


def build_data(sessions):
    """构建 HTML 所需的 JSON 数据结构。"""
    # 总览
    total_sessions = len(sessions)
    total_records = sum(s["records"] for s in sessions)
    total_entries = sum(s["entries"] for s in sessions)
    total_tool_calls = sum(len(s["tool_calls"]) for s in sessions)
    total_operations = sum(len(s["operations"]) for s in sessions)
    total_size = sum(s["size"] for s in sessions)

    created_times = [s["created_at"] for s in sessions if s["created_at"]]
    time_span = {
        "start": min(created_times) if created_times else 0,
        "end": max(created_times) if created_times else 0,
        "label_start": fmt_ts(min(created_times)) if created_times else "N/A",
        "label_end": fmt_ts(max(created_times)) if created_times else "N/A",
    }

    # 按项目分组
    project_sessions = defaultdict(list)
    for s in sessions:
        project_sessions[s["cwd_label"]].append(s)
    project_data = []
    for proj, ss in sorted(project_sessions.items(), key=lambda x: -len(x[1])):
        project_data.append({
            "name": proj,
            "count": len(ss),
            "size": sum(s["size"] for s in ss),
            "records": sum(s["records"] for s in ss),
        })

    # 按日期
    by_date = defaultdict(int)
    for s in sessions:
        ts = s.get("created_at")
        if ts:
            d = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
            by_date[d] += 1
    date_data = [{"date": d, "count": c} for d, c in sorted(by_date.items())]

    # 工具使用
    tool_counter = Counter()
    for s in sessions:
        for tc in s["tool_calls"]:
            tool_counter[tc["toolName"]] += 1
    tool_data = [{"name": t, "count": c} for t, c in tool_counter.most_common()]

    # 操作结果
    outcome_counter = Counter()
    for s in sessions:
        for op in s["operations"]:
            outcome_counter[op.get("outcome", "(未完成)")] += 1
    outcome_data = [{"outcome": o, "count": c} for o, c in outcome_counter.most_common()]

    # 错误分类
    error_types = Counter()
    for s in sessions:
        for err in s["errors"]:
            e = err.get("error")
            if e:
                msg = e.get("message", "")
                if "no_healthy_account" in msg:
                    error_types["503 网关账号池耗尽"] += 1
                elif "exceed quota" in msg or "quota limit" in msg:
                    error_types["502 上游配额超限"] += 1
                elif "rate_limit" in msg or "429" in msg:
                    error_types["429 速率限制"] += 1
                elif "model_unavailable" in msg or "model not available" in msg:
                    error_types["400 模型不可用/冷却"] += 1
                elif "connection refused" in msg or "transport error" in msg:
                    error_types["本地代理连接失败"] += 1
                elif "interrupted" in msg:
                    error_types["用户中断"] += 1
                elif "content_filter" in msg:
                    error_types["内容过滤"] += 1
                elif "compaction" in msg:
                    error_types["上下文压缩失败"] += 1
                else:
                    error_types["其他错误"] += 1
            else:
                error_types[f"outcome={err['outcome']}"] += 1
    error_data = [{"type": t, "count": c} for t, c in error_types.most_common()]

    # 操作时长
    durations = []
    for s in sessions:
        for op in s["operations"]:
            start = op.get("timestamp")
            end = op.get("finished_at")
            if start and end:
                dur = (end - start) / 1000
                if dur > 0:
                    durations.append(dur)
    durations.sort()
    duration_stats = {
        "count": len(durations),
        "min": durations[0] if durations else 0,
        "median": durations[len(durations) // 2] if durations else 0,
        "max": durations[-1] if durations else 0,
        "avg": sum(durations) / len(durations) if durations else 0,
    }

    # Prompt 主题
    all_topics = []
    for s in sessions:
        for op in s["operations"]:
            intent = op.get("intent")
            if not intent:
                continue
            prompt = intent.get("originalPrompt")
            if not prompt:
                continue
            if isinstance(prompt, list):
                for item in prompt:
                    if isinstance(item, dict) and item.get("content"):
                        content = item["content"]
                        if isinstance(content, str) and content.strip():
                            all_topics.append(content.strip()[:200])
                        elif isinstance(content, list):
                            for block in content:
                                if isinstance(block, dict) and block.get("text"):
                                    all_topics.append(block["text"].strip()[:200])
            elif isinstance(prompt, str) and prompt.strip():
                all_topics.append(prompt.strip()[:200])
    topic_counter = Counter()
    for t in all_topics:
        topic_counter[classify_prompt(t)] += 1
    topic_data = [{"topic": t, "count": c} for t, c in topic_counter.most_common()]

    # Top 15 最长会话
    session_durations = []
    for s in sessions:
        ops = s["operations"]
        if ops:
            start = ops[0].get("timestamp", 0)
            ends = [op.get("finished_at") for op in ops if op.get("finished_at")]
            end = max(ends) if ends else start
            if start and end:
                dur = (end - start) / 1000
                if dur > 0:
                    session_durations.append((dur, s))
    session_durations.sort(key=lambda x: -x[0])
    top_sessions = []
    for dur, s in session_durations[:15]:
        top_sessions.append({
            "duration": dur,
            "duration_label": fmt_duration(dur),
            "ops": len(s["operations"]),
            "tools": len(s["tool_calls"]),
            "file": s["file"][:50],
            "project": s["cwd_label"],
        })

    # Top 15 最大会话
    top_by_size = []
    for s in sorted(sessions, key=lambda x: -x["size"])[:15]:
        top_by_size.append({
            "size": s["size"],
            "size_label": f"{s['size'] / 1024:.1f} KB",
            "records": s["records"],
            "entries": s["entries"],
            "file": s["file"][:50],
            "project": s["cwd_label"],
        })

    # 流式帧
    frame_counter = Counter()
    thinking_total = 0
    text_total = 0
    for s in sessions:
        frame_counter.update(s["frames"])
        thinking_total += s["thinking_chars"]
        text_total += s["text_chars"]
    frame_data = [{"type": f, "count": c} for f, c in frame_counter.most_common()]
    ratio = thinking_total / text_total if text_total > 0 else 0

    return {
        "overview": {
            "total_sessions": total_sessions,
            "total_records": total_records,
            "total_entries": total_entries,
            "total_operations": total_operations,
            "total_tool_calls": total_tool_calls,
            "total_size": total_size,
            "total_size_label": f"{total_size / 1024 / 1024:.1f} MB",
            "time_span": time_span,
        },
        "project_data": project_data,
        "date_data": date_data,
        "tool_data": tool_data,
        "outcome_data": outcome_data,
        "error_data": error_data,
        "duration_stats": duration_stats,
        "topic_data": topic_data,
        "top_sessions": top_sessions,
        "top_by_size": top_by_size,
        "frame_data": frame_data,
        "thinking_chars": thinking_total,
        "text_chars": text_total,
        "ratio": ratio,
    }


def classify_prompt(text):
    t = text.lower()
    keywords = {
        "文件操作": ["read", "write", "edit", "create", "修改", "写入", "读取", "编辑", "删除", "文件"],
        "系统运维": ["systemctl", "service", "进程", "服务", "端口", "网络", "防火墙", "权限", "磁盘", "内存"],
        "代码调试": ["debug", "error", "报错", "bug", "修复", "失败", "异常", "stack trace", "crash"],
        "文档生成": ["文档", "docx", "pdf", "报告", "总结", "报告", "ppt", "pptx", "生成", "导出"],
        "代码分析": ["分析", "review", "审查", "检查", "审计", "性能", "优化", "重构"],
        "学习研究": ["学习", "research", "论文", "study", "课程", "作业", "考试"],
        "前端/UI": ["html", "css", "ui", "页面", "样式", "布局", "组件", "设计"],
        "部署/CI": ["deploy", "docker", "ci", "cd", "github", "release", "install", "npm", "cargo"],
    }
    for cat, kws in keywords.items():
        for kw in kws:
            if kw in t:
                return cat
    return "其他"


def fmt_ts(ts_ms):
    if not ts_ms:
        return "N/A"
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def fmt_duration(seconds):
    if seconds < 0:
        return "N/A"
    if seconds < 60:
        return f"{seconds:.1f}s"
    mins = int(seconds // 60)
    secs = seconds % 60
    if mins < 60:
        return f"{mins}m{secs:04.1f}s"
    hrs = int(mins // 60)
    mins = mins % 60
    return f"{hrs}h{mins:02d}m"


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>rpi 会话审计报告</title>
<style>
:root {
  --bg: #0d1117;
  --card: #161b22;
  --border: #30363d;
  --text: #c9d1d9;
  --text-dim: #8b949e;
  --accent: #58a6ff;
  --green: #3fb950;
  --red: #f85149;
  --yellow: #d29922;
  --purple: #bc8cff;
  --orange: #f0883e;
}
* { margin: 0; padding: 0; box-sizing: border-box; }
body {
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif;
  line-height: 1.6;
  padding: 24px;
  max-width: 1200px;
  margin: 0 auto;
}
h1 {
  font-size: 28px;
  font-weight: 600;
  margin-bottom: 4px;
}
h1 .subtitle {
  font-size: 14px;
  color: var(--text-dim);
  font-weight: 400;
}
h2 {
  font-size: 18px;
  font-weight: 600;
  margin: 32px 0 12px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--border);
}
.section { margin-bottom: 24px; }
.cards {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(160px, 1fr));
  gap: 12px;
  margin-bottom: 24px;
}
.card {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 16px;
}
.card .label {
  font-size: 12px;
  color: var(--text-dim);
  text-transform: uppercase;
  letter-spacing: 0.5px;
}
.card .value {
  font-size: 24px;
  font-weight: 700;
  margin-top: 4px;
}
.card .value.green { color: var(--green); }
.card .value.red { color: var(--red); }
.card .value.yellow { color: var(--yellow); }
.card .value.purple { color: var(--purple); }
.card .value.accent { color: var(--accent); }

.bar-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
  font-size: 13px;
}
.bar-row .bar-label {
  width: 140px;
  text-align: right;
  flex-shrink: 0;
  color: var(--text-dim);
}
.bar-row .bar {
  height: 20px;
  border-radius: 4px;
  background: var(--accent);
  min-width: 2px;
  transition: width 0.3s;
}
.bar-row .bar-value {
  margin-left: 8px;
  font-weight: 600;
  white-space: nowrap;
}

table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
th, td {
  text-align: left;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border);
}
th {
  color: var(--text-dim);
  font-weight: 600;
  font-size: 12px;
  text-transform: uppercase;
  letter-spacing: 0.5px;
}
td.num { text-align: right; font-variant-numeric: tabular-nums; }
tr:hover { background: rgba(88, 166, 255, 0.06); }

.tag {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 12px;
  font-size: 11px;
  font-weight: 600;
}
.tag.completed { background: rgba(63, 185, 80, 0.15); color: var(--green); }
.tag.aborted { background: rgba(210, 153, 34, 0.15); color: var(--yellow); }
.tag.failed { background: rgba(248, 81, 73, 0.15); color: var(--red); }
.tag.other { background: rgba(139, 148, 158, 0.15); color: var(--text-dim); }

.chart-container { position: relative; }
.chart-container svg { display: block; margin: 0 auto; }

.footer {
  margin-top: 40px;
  padding-top: 16px;
  border-top: 1px solid var(--border);
  font-size: 12px;
  color: var(--text-dim);
  text-align: center;
}

.error-box {
  background: rgba(248, 81, 73, 0.06);
  border: 1px solid rgba(248, 81, 73, 0.2);
  border-radius: 8px;
  padding: 12px 16px;
  margin-bottom: 8px;
  font-size: 13px;
}
.error-box .err-header {
  font-weight: 600;
  color: var(--red);
  margin-bottom: 4px;
}
.error-box .err-detail {
  color: var(--text-dim);
  font-size: 12px;
  word-break: break-all;
}

.note {
  background: rgba(88, 166, 255, 0.06);
  border: 1px solid rgba(88, 166, 255, 0.2);
  border-radius: 8px;
  padding: 12px 16px;
  font-size: 13px;
  color: var(--text);
  margin-bottom: 16px;
}
.note strong { color: var(--accent); }
</style>
</head>
<body>

<h1>rpi 会话审计报告 <span class="subtitle">离线扫描所有 .rpi/sessions · 生成时间 __GENERATED_AT__</span></h1>

<div class="note">
  <strong>数据来源</strong>：全盘扫描 ~ 和各项目下 .rpi/sessions 目录下所有 .jsonl 会话文件（排除 .lock/.progress/.preview）。rpi 无归档机制，所有 .jsonl 均为有效会话。覆盖 __SESSION_COUNT__ 个会话，时间跨度 __SPAN_START__ → __SPAN_END__。
</div>

<!-- ── 总览卡片 ── -->
<div class="section">
<h2>总览</h2>
<div class="cards" id="overview-cards"></div>
</div>

<!-- ── 按项目分布 ── -->
<div class="section">
<h2>按项目分布</h2>
<table id="project-table">
<thead><tr><th>项目目录</th><th class="num">会话数</th><th class="num">记录数</th><th class="num">磁盘占用</th></tr></thead>
<tbody></tbody>
</table>
</div>

<!-- ── 按日期分布 ── -->
<div class="section">
<h2>会话按日期分布</h2>
<div class="chart-container" id="date-chart"></div>
</div>

<!-- ── 工具使用 ── -->
<div class="section">
<h2>工具使用分布</h2>
<div id="tool-bars"></div>
</div>

<!-- ── 操作结果 ── -->
<div class="section">
<h2>操作结果分布</h2>
<div id="outcome-bars"></div>
</div>

<!-- ── 错误分析 ── -->
<div class="section">
<h2>错误/失败分析</h2>
<div id="error-bars"></div>
<div id="error-detail"></div>
</div>

<!-- ── 操作时长 ── -->
<div class="section">
<h2>操作时长统计</h2>
<div class="cards" id="duration-cards"></div>
</div>

<!-- ── Prompt 主题 ── -->
<div class="section">
<h2>用户 Prompt 主题分布</h2>
<div id="topic-bars"></div>
</div>

<!-- ── 流式帧 ── -->
<div class="section">
<h2>流式帧类型分布</h2>
<div id="frame-bars"></div>
<div id="ratio-info" class="note" style="margin-top:12px"></div>
</div>

<!-- ── Top 15 最长会话 ── -->
<div class="section">
<h2>Top 15 最长会话</h2>
<table id="top-sessions-table">
<thead><tr><th>时长</th><th class="num">操作数</th><th class="num">工具调用</th><th>项目</th><th>会话文件</th></tr></thead>
<tbody></tbody>
</table>
</div>

<!-- ── Top 15 最大会话 ── -->
<div class="section">
<h2>Top 15 最大会话（磁盘占用）</h2>
<table id="top-size-table">
<thead><tr><th class="num">大小</th><th class="num">记录数</th><th class="num">消息条目</th><th>项目</th><th>会话文件</th></tr></thead>
<tbody></tbody>
</table>
</div>

<div class="footer">
  rpi Session Audit · 由 rpi_session_audit.py + generate_html.py 自动生成 · __GENERATED_AT__
</div>

<script>
const DATA = __DATA__;

// ── 总览卡片 ──
(function() {
  const o = DATA.overview;
  const cards = [
    {label: "会话总数", value: o.total_sessions.toLocaleString(), cls: "accent"},
    {label: "记录总数", value: o.total_records.toLocaleString(), cls: ""},
    {label: "消息条目", value: o.total_entries.toLocaleString(), cls: ""},
    {label: "操作总数", value: o.total_operations.toLocaleString(), cls: ""},
    {label: "工具调用", value: o.total_tool_calls.toLocaleString(), cls: "purple"},
    {label: "磁盘占用", value: o.total_size_label, cls: "yellow"},
  ];
  document.getElementById("overview-cards").innerHTML = cards.map(c =>
    `<div class="card"><div class="label">${c.label}</div><div class="value ${c.cls}">${c.value}</div></div>`
  ).join("");
})();

// ── 项目表 ──
(function() {
  const tbody = document.querySelector("#project-table tbody");
  tbody.innerHTML = DATA.project_data.map(p =>
    `<tr><td>${p.name}</td><td class="num">${p.count}</td><td class="num">${p.records.toLocaleString()}</td><td class="num">${(p.size/1024/1024).toFixed(1)} MB</td></tr>`
  ).join("");
})();

// ── 日期柱状图 ──
(function() {
  const data = DATA.date_data;
  const max = Math.max(...data.map(d => d.count));
  const w = 1100, h = Math.max(120, data.length * 22);
  let bars = "";
  data.forEach((d, i) => {
    const bh = (d.count / max) * 100;
    const y = i * 22;
    bars += `<rect x="0" y="${y}" width="${bh}%" height="18" rx="3" fill="var(--accent)" opacity="${0.4 + 0.6 * (d.count/max)}"/>`;
    bars += `<text x="4" y="${y + 14}" font-size="11" fill="var(--text-dim)">${d.date}</text>`;
    bars += `<text x="${bh + 4}%" y="${y + 14}" font-size="11" fill="var(--text)" font-weight="600">${d.count}</text>`;
  });
  document.getElementById("date-chart").innerHTML =
    `<svg width="${w}" height="${h}" viewBox="0 0 100 ${data.length * 22}" preserveAspectRatio="none">${bars}</svg>`;
})();

// ── 工具使用条 ──
(function() {
  const data = DATA.tool_data;
  const max = Math.max(...data.map(d => d.count));
  document.getElementById("tool-bars").innerHTML = data.map(d => {
    const pct = (d.count / max) * 100;
    return `<div class="bar-row"><div class="bar-label">${d.name}</div><div class="bar" style="width:${pct}%"></div><div class="bar-value">${d.count.toLocaleString()}</div></div>`;
  }).join("");
})();

// ── 操作结果条 ──
(function() {
  const data = DATA.outcome_data;
  const total = data.reduce((s, d) => s + d.count, 0);
  const colors = {completed: "var(--green)", aborted: "var(--yellow)", failed: "var(--red)", "(未完成)": "var(--text-dim)", declined: "var(--text-dim)"};
  document.getElementById("outcome-bars").innerHTML = data.map(d => {
    const pct = total ? (d.count / total * 100) : 0;
    const color = colors[d.outcome] || "var(--accent)";
    return `<div class="bar-row"><div class="bar-label"><span class="tag ${d.outcome === 'completed' ? 'completed' : d.outcome === 'aborted' ? 'aborted' : d.outcome === 'failed' ? 'failed' : 'other'}">${d.outcome}</span></div><div class="bar" style="width:${pct}%;background:${color}"></div><div class="bar-value">${d.count} (${pct.toFixed(1)}%)</div></div>`;
  }).join("");
})();

// ── 错误类型条 ──
(function() {
  const data = DATA.error_data;
  const max = Math.max(...data.map(d => d.count));
  document.getElementById("error-bars").innerHTML = data.map(d => {
    const pct = (d.count / max) * 100;
    return `<div class="bar-row"><div class="bar-label">${d.type}</div><div class="bar" style="width:${pct}%;background:var(--red)"></div><div class="bar-value">${d.count}</div></div>`;
  }).join("");
})();

// ── 错误详情 ──
(function() {
  const boxes = [];
  // 从会话中提取关键错误信息
  DATA.project_data.forEach(p => {});  // placeholder
  document.getElementById("error-detail").innerHTML = boxes.join("");
})();

// ── 时长卡片 ──
(function() {
  const d = DATA.duration_stats;
  const cards = [
    {label: "有效样本", value: d.count.toLocaleString(), cls: ""},
    {label: "最短", value: fmtDur(d.min), cls: "green"},
    {label: "中位数", value: fmtDur(d.median), cls: "accent"},
    {label: "平均值", value: fmtDur(d.avg), cls: "yellow"},
    {label: "最长", value: fmtDur(d.max), cls: "red"},
  ];
  document.getElementById("duration-cards").innerHTML = cards.map(c =>
    `<div class="card"><div class="label">${c.label}</div><div class="value ${c.cls}">${c.value}</div></div>`
  ).join("");
})();

// ── Prompt 主题 ──
(function() {
  const data = DATA.topic_data;
  const max = Math.max(...data.map(d => d.count));
  document.getElementById("topic-bars").innerHTML = data.map(d => {
    const pct = (d.count / max) * 100;
    return `<div class="bar-row"><div class="bar-label">${d.topic}</div><div class="bar" style="width:${pct}%;background:var(--purple)"></div><div class="bar-value">${d.count} (${(d.count/DATA.topic_data.reduce((s,d)=>s+d.count,0)*100).toFixed(1)}%)</div></div>`;
  }).join("");
})();

// ── 流式帧 ──
(function() {
  const data = DATA.frame_data;
  const max = Math.max(...data.map(d => d.count));
  document.getElementById("frame-bars").innerHTML = data.map(d => {
    const pct = (d.count / max) * 100;
    return `<div class="bar-row"><div class="bar-label">${d.type}</div><div class="bar" style="width:${pct}%;background:var(--orange)"></div><div class="bar-value">${d.count.toLocaleString()}</div></div>`;
  }).join("");
  document.getElementById("ratio-info").innerHTML =
    `Thinking 累计字符: <strong>${DATA.thinking_chars.toLocaleString()}</strong> · Text 累计字符: <strong>${DATA.text_chars.toLocaleString()}</strong> · 推理-输出比: <strong>${DATA.ratio.toFixed(2)}</strong>`;
})();

// ── Top 15 最长会话 ──
(function() {
  const tbody = document.querySelector("#top-sessions-table tbody");
  tbody.innerHTML = DATA.top_sessions.map(s =>
    `<tr><td>${s.duration_label}</td><td class="num">${s.ops}</td><td class="num">${s.tools}</td><td>${s.project}</td><td style="color:var(--text-dim)">${s.file}</td></tr>`
  ).join("");
})();

// ── Top 15 最大会话 ──
(function() {
  const tbody = document.querySelector("#top-size-table tbody");
  tbody.innerHTML = DATA.top_by_size.map(s =>
    `<tr><td class="num">${s.size_label}</td><td class="num">${s.records.toLocaleString()}</td><td class="num">${s.entries.toLocaleString()}</td><td>${s.project}</td><td style="color:var(--text-dim)">${s.file}</td></tr>`
  ).join("");
})();

function fmtDur(s) {
  if (s < 60) return s.toFixed(1) + "s";
  if (s < 3600) return Math.floor(s/60) + "m" + (s%60).toFixed(0).padStart(2,'0') + "s";
  return Math.floor(s/3600) + "h" + Math.floor((s%3600)/60) + "m";
}
</script>

</body>
</html>"""


def main():
    sessions = load_all()
    if not sessions:
        print("未找到会话文件", file=sys.stderr)
        sys.exit(1)

    data = build_data(sessions)

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    html = HTML_TEMPLATE
    html = html.replace("__GENERATED_AT__", now)
    html = html.replace("__SESSION_COUNT__", str(data["overview"]["total_sessions"]))
    html = html.replace("__SPAN_START__", data["overview"]["time_span"]["label_start"])
    html = html.replace("__SPAN_END__", data["overview"]["time_span"]["label_end"])
    html = html.replace("__DATA__", json.dumps(data, ensure_ascii=False, indent=2))

    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "audit_dashboard.html")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"HTML 已生成: {out_path}")


if __name__ == "__main__":
    main()
