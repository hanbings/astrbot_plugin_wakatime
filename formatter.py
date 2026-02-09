def format_stats(data: dict) -> str:
    """将 WakaTime stats API 响应格式化为可读文本"""
    total = data.get("human_readable_total", "N/A")
    daily_avg = data.get("human_readable_daily_average", "N/A")
    range_text = data.get("human_readable_range", "最近 7 天")

    lines: list[str] = [
        f"📊 WakaTime 统计 ({range_text})",
        "",
        f"⏱ 总编码时间: {total}",
        f"📅 日均编码时间: {daily_avg}",
    ]

    # 语言 TOP 5
    languages = data.get("languages", [])
    if languages:
        lines.append("")
        lines.append("💻 语言:")
        for lang in languages[:5]:
            name = lang.get("name", "Unknown")
            pct = lang.get("percent", 0)
            text = lang.get("text", "")
            lines.append(f"  {name} - {pct:.1f}% ({text})")

    # 项目 TOP 5
    projects = data.get("projects", [])
    if projects:
        lines.append("")
        lines.append("📝 项目:")
        for proj in projects[:5]:
            name = proj.get("name", "Unknown")
            pct = proj.get("percent", 0)
            text = proj.get("text", "")
            lines.append(f"  {name} - {pct:.1f}% ({text})")

    # 编辑器 TOP 3
    editors = data.get("editors", [])
    if editors:
        lines.append("")
        lines.append("🔧 编辑器:")
        for ed in editors[:3]:
            name = ed.get("name", "Unknown")
            pct = ed.get("percent", 0)
            text = ed.get("text", "")
            lines.append(f"  {name} - {pct:.1f}% ({text})")

    return "\n".join(lines)
