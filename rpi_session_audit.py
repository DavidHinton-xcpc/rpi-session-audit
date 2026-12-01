#!/usr/bin/env python3
"""rpi 会话审计脚本 — 离线扫描 JSONL 会话文件，生成结构化审计报告。

用法:
  python3 rpi_session_audit.py [--sessions-dir DIR] [--output FILE]

默认扫描 ~/.rpi/sessions/，输出到 stdout。
"""

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone


def parse_args():
    p = argparse.ArgumentParser(description="rpi 会话离线审计")
    p.add_argument("--sessions-dir", default=None,
                   help="仅扫描指定会话目录（不指定则全盘扫描所有 .rpi/sessions）")
    p.add_argument("--output", default=None, help="输出文件 (默认 stdout)")
    return p.parse_args()


def find_session_files():
    """递归查找所有 .rpi/sessions 目录下的 .jsonl 会话文件。

    会话存储在两处：
    1. 全局: ~/.rpi/sessions/<encoded-cwd>/
    2. 项目级: <project>/.rpi/sessions/<encoded-cwd>/
    不存在归档/删除机制，所有 .jsonl 均为有效会话。
    """
    home = os.path.expanduser("~")
    found = set()

    # 全局目录
    glob_sessions = os.path.join(home, ".rpi", "sessions")
    if os.path.isdir(glob_sessions):
        for root, dirs, files in os.walk(glob_sessions):
            for fname in files:
                if fname.endswith(".jsonl") and ".lock" not in fname and ".progress" not in fname and ".preview" not in fname:
                    found.add(os.path.join(root, fname))

    # 项目级 .rpi/sessions 目录（限制深度，避免遍历整个 home）
    for root, dirs, files in os.walk(home):
        depth = root[len(home):].count(os.sep)
        if depth > 7:
            dirs[:] = []
            continue
        skip = {".cache", "node_modules", ".git", "target", ".npm", "Library",
                ".config", ".local", ".dbus", ".ssh", ".gnupg"}
        dirs[:] = [d for d in dirs if d not in skip]
        if os.path.basename(root) == "sessions" and ".rpi" in root:
            # 会话文件在编码 cwd 子目录中，需要递归
            for sub_root, sub_dirs, sub_files in os.walk(root):
                for fname in sub_files:
                    if fname.endswith(".jsonl") and ".lock" not in fname and ".progress" not in fname and ".preview" not in fname:
                        found.add(os.path.join(sub_root, fname))

    return sorted(found)


def load_sessions(sessions_dir=None):
    """加载所有会话文件，返回 session dict 列表。

    sessions_dir 为 None 时全盘扫描所有 .rpi/sessions 目录；
    指定时仅扫描该目录（兼容旧用法）。
    """
    if sessions_dir:
        files = []
        for cwd_entry in sorted(os.listdir(sessions_dir)):
            cwd_path = os.path.join(sessions_dir, cwd_entry)
            if not os.path.isdir(cwd_path):
                continue
            for fname in sorted(os.listdir(cwd_path)):
                if fname.endswith(".jsonl") and ".lock" not in fname and ".progress" not in fname and ".preview" not in fname:
                    files.append(os.path.join(cwd_path, fname))
    else:
        files = find_session_files()

    sessions = []
    for fpath in files:
        parts = fpath.split(os.sep)
        if ".rpi" in parts:
            idx = parts.index(".rpi")
            cwd_label = os.sep.join(parts[max(0, idx-2):idx])
        else:
            cwd_label = os.sep.join(parts[:-3])
        session = parse_session(fpath, cwd_label)
        if session:
            sessions.append(session)
    return sessions


def parse_session(fpath, cwd_label):
    """解析单个会话文件，返回结构化 dict。"""
    session = {
        "file": os.path.basename(fpath),
        "cwd_label": cwd_label,
        "path": fpath,
        "size": os.path.getsize(fpath),
        "created_at": None,
        "cwd": None,
        "version": None,
        "records": 0,
        "entries": 0,
        "operations": [],       # operation_started/finished pairs
        "tool_calls": [],       # tool_started records
        "frames": Counter(),    # assistant_frame type counts
        "thinking_chars": 0,   # cumulative thinking delta chars
        "text_chars": 0,        # cumulative text delta chars
        "errors": [],           # operation_finished with non-completed outcome
    }

    with open(fpath, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue

            kind = obj.get("kind")
            if kind == "header":
                session["created_at"] = obj.get("createdAt")
                session["cwd"] = obj.get("cwd")
                session["version"] = obj.get("version")
            elif kind == "record":
                session["records"] += 1
                rtype = obj.get("type")
                if rtype == "operation_started":
                    op = {
                        "id": obj.get("id"),
                        "timestamp": obj.get("timestamp"),
                        "intent": obj.get("intent"),
                    }
                    session["operations"].append(op)
                elif rtype == "operation_finished":
                    outcome = obj.get("outcome", "?")
                    if outcome != "completed":
                        session["errors"].append({
                            "outcome": outcome,
                            "error": obj.get("error"),
                            "timestamp": obj.get("timestamp"),
                        })
                    # 匹配最近的 operation_started
                    if session["operations"]:
                        last_op = session["operations"][-1]
                        last_op["finished_at"] = obj.get("timestamp")
                        last_op["outcome"] = outcome
                        last_op["error"] = obj.get("error")
                elif rtype == "tool_started":
                    session["tool_calls"].append({
                        "toolName": obj.get("toolName", "?"),
                        "args": obj.get("effectiveArgs", {}),
                        "timestamp": obj.get("timestamp"),
                        "runId": obj.get("runId"),
                    })
                elif rtype == "assistant_frame":
                    frame = obj.get("frame", {})
                    ftype = frame.get("type", "?")
                    session["frames"][ftype] += 1
                    if ftype == "thinking_delta":
                        session["thinking_chars"] += len(frame.get("delta", ""))
                    elif ftype == "text_delta":
                        session["text_chars"] += len(frame.get("delta", ""))
            elif kind == "entry":
                session["entries"] += 1

    return session


def fmt_duration(seconds):
    """格式化秒数为可读时长。"""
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


def extract_prompt_topics(session):
    """从 operation_started 的 intent.originalPrompt 提取用户 prompt 文本。"""
    topics = []
    for op in session["operations"]:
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
                        topics.append(content.strip()[:200])
                    elif isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("text"):
                                topics.append(block["text"].strip()[:200])
        elif isinstance(prompt, str) and prompt.strip():
            topics.append(prompt.strip()[:200])
    return topics


def classify_prompt(text):
    """简单关键词分类用户 prompt 主题。"""
    t = text.lower()
    categories = []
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
                categories.append(cat)
                break
    return categories[0] if categories else "其他"


def generate_report(sessions):
    """生成审计报告文本。"""
    lines = []
    a = lines.append

    # ── 总览 ──
    a("=" * 70)
    a("  rpi 会话审计报告")
    a("=" * 70)
    a("")

    total_sessions = len(sessions)
    total_records = sum(s["records"] for s in sessions)
    total_entries = sum(s["entries"] for s in sessions)
    total_size = sum(s["size"] for s in sessions)
    total_tool_calls = sum(len(s["tool_calls"]) for s in sessions)
    total_operations = sum(len(s["operations"]) for s in sessions)

    a(f"  会话总数:     {total_sessions}")
    a(f"  记录总数:     {total_records:,}")
    a(f"  消息条目:     {total_entries:,}")
    a(f"  操作总数:     {total_operations}")
    a(f"  工具调用:     {total_tool_calls}")
    a(f"  磁盘占用:     {total_size / 1024 / 1024:.1f} MB")
    a("")

    # ── 时间分布 ──
    created_times = [s["created_at"] for s in sessions if s["created_at"]]
    if created_times:
        min_ts = min(created_times)
        max_ts = max(created_times)
        a(f"  时间跨度:     {fmt_ts(min_ts)} → {fmt_ts(max_ts)}")
        a(f"  跨度时长:     {fmt_duration((max_ts - min_ts) / 1000)}")
    a("")

    # ── 日期分布 ──
    by_date = defaultdict(int)
    for s in sessions:
        ts = s.get("created_at")
        if ts:
            d = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
            by_date[d] += 1
    if by_date:
        a("─" * 70)
        a("  会话按日期分布")
        a("─" * 70)
        for d in sorted(by_date.keys()):
            bar = "█" * min(by_date[d], 40)
            a(f"  {d}  {by_date[d]:>3}  {bar}")
        a("")

    # ── 工具使用 ──
    tool_counter = Counter()
    for s in sessions:
        for tc in s["tool_calls"]:
            tool_counter[tc["toolName"]] += 1
    if tool_counter:
        a("─" * 70)
        a("  工具使用分布")
        a("─" * 70)
        max_count = max(tool_counter.values())
        for tool, count in tool_counter.most_common():
            bar = "█" * int(40 * count / max_count)
            a(f"  {tool:<12} {count:>5}  {bar}")
        a("")

    # ── 操作结果 ──
    outcome_counter = Counter()
    for s in sessions:
        for op in s["operations"]:
            outcome_counter[op.get("outcome", "(未完成)")] += 1
    if outcome_counter:
        a("─" * 70)
        a("  操作结果分布")
        a("─" * 70)
        for outcome, count in outcome_counter.most_common():
            pct = 100 * count / total_operations if total_operations else 0
            a(f"  {outcome:<12} {count:>5}  ({pct:.1f}%)")
        a("")

    # ── 错误/失败/中断详情 ──
    error_sessions = [s for s in sessions if s["errors"]]
    if error_sessions:
        a("─" * 70)
        a("  异常会话详情")
        a("─" * 70)
        for s in error_sessions:
            a(f"  文件: {s['file'][:60]}")
            for err in s["errors"]:
                err_line = f"    outcome={err['outcome']}"
                if err.get("error"):
                    err_line += f"  error={err['error']}"
                a(err_line)
            a("")

    # ── 会话时长分析 ──
    durations = []
    for s in sessions:
        for op in s["operations"]:
            start = op.get("timestamp")
            end = op.get("finished_at")
            if start and end:
                dur = (end - start) / 1000
                if dur > 0:
                    durations.append(dur)
    if durations:
        durations.sort()
        a("─" * 70)
        a("  操作时长分布")
        a("─" * 70)
        a(f"  有效样本:  {len(durations)}")
        a(f"  最短:      {fmt_duration(durations[0])}")
        a(f"  中位数:    {fmt_duration(durations[len(durations)//2])}")
        a(f"  最长:      {fmt_duration(durations[-1])}")
        if len(durations) > 1:
            mean = sum(durations) / len(durations)
            a(f"  平均值:    {fmt_duration(mean)}")
        a("")

    # ── Prompt 主题分类 ──
    all_topics = []
    for s in sessions:
        all_topics.extend(extract_prompt_topics(s))
    if all_topics:
        a("─" * 70)
        a("  用户 Prompt 主题分布")
        a("─" * 70)
        topic_counter = Counter()
        for t in all_topics:
            topic_counter[classify_prompt(t)] += 1
        for topic, count in topic_counter.most_common():
            pct = 100 * count / len(all_topics) if all_topics else 0
            a(f"  {topic:<12} {count:>5}  ({pct:.1f}%)")
        a("")

    # ── Top 15 最长会话 ──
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
    if session_durations:
        a("─" * 70)
        a("  Top 15 最长会话")
        a("─" * 70)
        for dur, s in session_durations[:15]:
            op_count = len(s["operations"])
            tool_count = len(s["tool_calls"])
            a(f"  {fmt_duration(dur):>10}  ops={op_count:>3}  tools={tool_count:>4}  {s['file'][:40]}")
        a("")

    # ── Top 15 最大会话（按文件大小） ──
    a("─" * 70)
    a("  Top 15 最大会话（磁盘占用）")
    a("─" * 70)
    for s in sorted(sessions, key=lambda x: -x["size"])[:15]:
        a(f"  {s['size']/1024:>10.1f} KB  records={s['records']:>6}  entries={s['entries']:>4}  {s['file'][:40]}")
    a("")

    # ── 流式帧统计 ──
    frame_counter = Counter()
    thinking_total = 0
    text_total = 0
    for s in sessions:
        frame_counter.update(s["frames"])
        thinking_total += s["thinking_chars"]
        text_total += s["text_chars"]
    if frame_counter:
        a("─" * 70)
        a("  流式帧类型分布")
        a("─" * 70)
        for ftype, count in frame_counter.most_common():
            a(f"  {ftype:<20} {count:>7,}")
        a("")
        a(f"  Thinking 累计字符: {thinking_total:,}")
        a(f"  Text     累计字符: {text_total:,}")
        if text_total > 0:
            ratio = thinking_total / text_total
            a(f"  推理-输出比:  {ratio:.2f}")
        a("")

    # ── 工具调用参数摘要 ──
    tool_args_summary = defaultdict(list)
    for s in sessions:
        for tc in s["tool_calls"]:
            name = tc["toolName"]
            args = tc.get("args", {})
            # 提取关键参数摘要
            if name == "bash":
                cmd = args.get("command", "")
                tool_args_summary[name].append(cmd[:120])
            elif name in ("read", "write", "edit"):
                path = args.get("path", "")
                tool_args_summary[name].append(path[:80])
            else:
                tool_args_summary[name].append(json.dumps(args, ensure_ascii=False)[:100])
    a("─" * 70)
    a("  工具调用参数摘要")
    a("─" * 70)
    for tool in sorted(tool_args_summary.keys()):
        samples = tool_args_summary[tool][:5]
        a(f"  [{tool}] ({len(tool_args_summary[tool])} 次调用)")
        for sample in samples:
            a(f"    · {sample}")
        if len(tool_args_summary[tool]) > 5:
            a(f"    ... 还有 {len(tool_args_summary[tool]) - 5} 次")
        a("")

    a("=" * 70)
    a("  报告结束")
    a("=" * 70)
    return "\n".join(lines)


def fmt_ts(ts_ms):
    """毫秒时间戳 → 可读时间。"""
    if not ts_ms:
        return "N/A"
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def main():
    args = parse_args()
    sessions = load_sessions(args.sessions_dir)
    if not sessions:
        print("未找到会话文件", file=sys.stderr)
        sys.exit(1)

    report = generate_report(sessions)

    if args.output:
        os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(report)
        print(f"审计报告已写入: {args.output}")
    else:
        print(report)


if __name__ == "__main__":
    main()
