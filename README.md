# rpi 会话审计报告

交互式 HTML 仪表盘，展示 rpi agent 使用数据的审计结果。

## 数据来源

全盘扫描所有 `.rpi/sessions` 目录下的 `.jsonl` 会话文件，覆盖全局目录和所有项目级目录。

## 内容

- `audit_dashboard.html` — 交互式审计仪表盘（主页面）
- `rpi_session_audit.py` — 离线审计脚本
- `generate_html.py` — HTML 生成脚本
- `audit_report_full.txt` — 纯文本审计报告

## 重新生成

```bash
python3 rpi_session_audit.py --output audit_report_full.txt
python3 generate_html.py
```

## 统计概览

- 708 个会话
- 694,750 条记录
- 31,669 次工具调用
- 915.5 MB 磁盘占用
- 时间跨度：2026-10-27 → 2026-12-01
