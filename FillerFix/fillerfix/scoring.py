"""評分：專業形象指數 P、聽眾認知負荷 L、信心度 C 與三級分流、語速曲線。"""
from __future__ import annotations

from typing import Sequence

import numpy as np

from .asr import Char
from .config import Settings
from .fillers import Candidate


def confidence(c: Candidate, s: Settings) -> float:
    return float(np.clip(
        s.omega_semantic * c.s_semantic + s.omega_asr * c.asr_conf + s.omega_sync * c.s_sync, 0.0, 1.0))


def tier_of(conf: float, s: Settings) -> str:
    if conf >= s.tier_auto:
        return "auto"
    if conf >= s.tier_review:
        return "review"
    return "report"


def professional_index(n_fillers: int, n_words: int, pauses: Sequence[dict], s: Settings) -> float:
    """P = 100 − (w_f × 贅詞密度% + w_p × Σ max(0, 停頓 − 0.3 秒))"""
    density = 100.0 * n_fillers / max(n_words, 1)
    excess = sum(max(0.0, p["duration"] - s.pause_min) for p in pauses)
    return float(np.clip(100.0 - (s.w_filler * density + s.w_pause * excess), 0.0, 100.0))


def cognitive_load(fillers: Sequence[Candidate], pauses: Sequence[dict], total: float, s: Settings) -> float:
    """L = Σ 預測延遲 / 總長 × 100%。填充音採文獻 [1] 的 0.2 秒（呃）／0.7 秒（嗯）。"""
    delay = 0.0
    for c in fillers:
        delay += c.delay if c.delay is not None else (c.end - c.start)
    delay += sum(max(0.0, p["duration"] - s.pause_min) for p in pauses)
    return float(np.clip(100.0 * delay / max(total, 1e-6), 0.0, 100.0))


def speech_rate(chars: Sequence[Char], total: float, window: float = 10.0) -> dict:
    """整體每分鐘字數＋每 10 秒一格的語速曲線。"""
    n = len(chars)
    spoken = [c for c in chars]
    curve = []
    t = 0.0
    while t < total:
        cnt = sum(1 for c in spoken if t <= (c.start + c.end) / 2 < t + window)
        span = min(window, total - t)
        curve.append({"t": round(t, 2), "cpm": round(60.0 * cnt / max(span, 1e-6), 1)})
        t += window
    overall = 60.0 * n / max(total, 1e-6)
    return {"overall_cpm": round(overall, 1), "curve": curve}


def advice(metrics: dict) -> list[str]:
    """依指標給出改進建議（依據文獻 [1]～[3] 的觀點）。"""
    tips = []
    if metrics["filler_density"] > 5:
        tips.append(f"贅詞密度 {metrics['filler_density']:.1f}%，偏高。聽眾在贅詞處需要額外處理，關鍵資訊的記憶會下降 [3]；"
                    "建議先寫好每段的開頭句，減少用「然後、就是」接話。")
    elif metrics["filler_density"] > 2:
        tips.append(f"贅詞密度 {metrics['filler_density']:.1f}%，屬中等。可針對最常出現的「{metrics.get('top_term', '')}」刻意練習以停頓取代。")
    else:
        tips.append("贅詞密度低，表達流暢。")
    if metrics["hesitation_count"] >= 3:
        tips.append("「嗯／呃」代表正在規劃下一句 [1]；可以把這些時刻改成短暫安靜的停頓，聽起來更有自信 [2]。")
    if metrics["long_pause_count"] > 0:
        tips.append(f"有 {metrics['long_pause_count']} 次超過 1.5 秒的長停頓，建議在投影片或講稿上標記轉場句。")
    cpm = metrics["speech_rate_cpm"]
    if cpm > 300:
        tips.append(f"語速約每分鐘 {cpm:.0f} 字，偏快，可在重點後停頓半拍。")
    elif 0 < cpm < 160:
        tips.append(f"語速約每分鐘 {cpm:.0f} 字，偏慢，可減少句中停頓。")
    return tips
