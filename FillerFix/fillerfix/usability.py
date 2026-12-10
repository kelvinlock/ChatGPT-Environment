"""先導使用者測試指標（計畫書 4.5）：
1. 任務完成時間：從看到診斷結果到按下「輸出修正影片」的秒數。
2. 修正採納率：使用者最終接受的修正數 ÷ 系統建議（建議修正＋需人工確認）的數量。
3. 點擊流：原始／修正版本切換次數、試聽次數、手動改變決定的次數。
"""
from __future__ import annotations

import json
from pathlib import Path


def summarize(job_dir: Path) -> dict:
    job_dir = Path(job_dir)
    events = []
    ep = job_dir / "events.jsonl"
    if ep.exists():
        for line in ep.read_text(encoding="utf-8").splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    loaded = next((e["t"] for e in events if e.get("type") == "analysis_loaded"), None)
    render = next((e["t"] for e in events if e.get("type") == "render_click"), None)
    task_time = round((render - loaded) / 1000, 1) if loaded is not None and render is not None else None

    adoption = None
    ap, dp = job_dir / "analysis.json", job_dir / "decisions.json"
    if ap.exists() and dp.exists():
        edits = json.loads(ap.read_text(encoding="utf-8"))["edits"]
        decisions = json.loads(dp.read_text(encoding="utf-8"))
        suggested = [e for e in edits if e["tier"] in ("auto", "review")]
        if suggested:
            adoption = round(sum(1 for e in suggested if decisions.get(e["id"])) / len(suggested), 3)

    return {
        "task_time_seconds": task_time,
        "adoption_rate": adoption,
        "ab_switches": sum(1 for e in events if e.get("type") == "ab_switch"),
        "previews": sum(1 for e in events if e.get("type") == "preview"),
        "decision_changes": sum(1 for e in events if e.get("type") == "decision"),
        "event_count": len(events),
    }
