"""評分。

- 信心度 C 與三級分流、語速曲線。
- 【V1 現行】情境式綜合口語評分：冗贅詞密度 D、聽感負荷 L、超額停頓比例 S → 子分數 SD／SL／SS／SP → 綜合 Q
  （score_v1）。參數集中在 config.SCORING_V1。
- 【V0 舊版，保留供實驗比較】專業形象指數 P（professional_index*）與舊版 L（cognitive_load）。
"""
from __future__ import annotations

import math
from copy import deepcopy
from typing import Sequence

import numpy as np

from .asr import Char
from .config import SCORING_V1, USE_CASES, Settings, validate_scoring_params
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


# ---- V0 舊版評分（保留供實驗比較；V1 不使用）---------------------------------------

def professional_index_parts(n_fillers: int, n_words: int, pauses: Sequence[dict], s: Settings) -> dict:
    """P 的組成（公式、權重不變）：贅詞扣分、停頓扣分與截斷前的原始值。

    P 會截在 0～100；原始值 < 0 代表已達下限（地板效應），此時 P = 0 無法再區分程度，
    所以另外保留各項扣分供報告說明。"""
    density = 100.0 * n_fillers / max(n_words, 1)
    excess = sum(max(0.0, p["duration"] - s.pause_min) for p in pauses)
    filler_pen, pause_pen = s.w_filler * density, s.w_pause * excess
    raw = 100.0 - (filler_pen + pause_pen)
    return {"P": float(np.clip(raw, 0.0, 100.0)), "raw": float(raw), "filler_penalty": float(filler_pen),
            "pause_penalty": float(pause_pen), "pause_excess_seconds": float(excess), "floored": raw < 0.0}


def professional_index(n_fillers: int, n_words: int, pauses: Sequence[dict], s: Settings) -> float:
    """P = 100 − (w_f × 贅詞密度% + w_p × Σ max(0, 停頓 − 0.3 秒))"""
    return professional_index_parts(n_fillers, n_words, pauses, s)["P"]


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


# ---- V1 情境式綜合口語評分 ------------------------------------------------------------

def score_curve(x: float, r: float, k: float = 0.25, power: float = 2.0) -> float:
    """Score(x, r) = 100 / (1 + k × (x / r)^power)。x = 0 → 100；k = 0.25、power = 2 時 x = r → 80、x = 2r → 50。
    不設最低分，也不截斷；愈接近 0 的指標愈接近 100 分。"""
    if not (math.isfinite(x) and x >= 0):
        raise ValueError(f"指標值必須是不小於 0 的有限數字：{x!r}")
    if not (math.isfinite(r) and r > 0):
        raise ValueError(f"參考值必須大於 0：{r!r}")
    return 100.0 / (1.0 + k * (x / r) ** power)


def _merge_fillers(fillers: Sequence[Candidate], dedupe: bool) -> tuple[float, list[tuple[float, float]]]:
    """贅詞預測延遲總和與其時間區間。dedupe=True 時，時間重疊的贅詞視為同一處，只取其中最大的延遲。"""
    items = sorted((c.start, c.end, c.delay if c.delay is not None else max(0.0, c.end - c.start)) for c in fillers)
    if not dedupe:
        return float(sum(d for _, _, d in items)), [(s, e) for s, e, _ in items]
    groups: list[list[float]] = []
    for s, e, d in items:
        if groups and s < groups[-1][1]:
            groups[-1][1] = max(groups[-1][1], e)
            groups[-1][2] = max(groups[-1][2], d)
        else:
            groups.append([s, e, d])
    return float(sum(g[2] for g in groups)), [(g[0], g[1]) for g in groups]


def _overlap(a0: float, a1: float, spans: Sequence[tuple[float, float]]) -> float:
    return sum(max(0.0, min(a1, e) - max(a0, s)) for s, e in spans)


def raw_metrics_v1(fillers: Sequence[Candidate], pauses: Sequence[dict], total: float, n_units: int,
                   pause_min: float, dedupe: bool = True) -> dict:
    """V1 的原始指標（未取整）。

    D = 贅詞數 ÷ 語言單位數 × 100（語言單位＝ASR 轉出的字數）
    L = （贅詞預測延遲 + 累計超額停頓）÷ 總長 × 100
    S = 累計超額停頓 ÷ 總長 × 100，其中超額停頓 = Σ max(0, 單次停頓 − pause_min)
    重複統計處理（dedupe=True）：時間重疊的贅詞只計一次；停頓與贅詞時間重疊的部分（詞彙型贅詞的字詞時間
    可能延伸進靜音區）從該次停頓的超額秒數扣除，所以 L = 贅詞延遲占比 + S。"""
    delay, spans = _merge_fillers(fillers, dedupe)
    excess_raw = excess = 0.0
    for p in pauses:
        ex = max(0.0, p["duration"] - pause_min)
        excess_raw += ex
        excess += max(0.0, ex - _overlap(p["start"], p["end"], spans)) if dedupe else ex
    T = max(float(total), 1e-9)
    return {
        "D": 100.0 * len(fillers) / max(n_units, 1),
        "L": 100.0 * (delay + excess) / T,
        "S": 100.0 * excess / T,
        "filler_count": len(fillers), "unit_count": int(n_units), "duration": float(total),
        "filler_delay_seconds": delay, "excess_pause_seconds": excess,
        "excess_pause_seconds_unadjusted": excess_raw, "overlap_adjustment_seconds": excess_raw - excess,
        "pause_threshold_seconds": float(pause_min),
    }


def _invalid_reason(raw: dict, params: dict) -> str | None:
    if not math.isfinite(raw["duration"]) or raw["duration"] <= 0:
        return "沒有有效的語音長度"
    if raw["duration"] < params["min_duration_seconds"]:
        return f"影音長度不足 {params['min_duration_seconds']:g} 秒，樣本太少無法有效評分"
    if raw["unit_count"] <= 0:
        return "沒有偵測到有效語音（語音辨識沒有轉出文字）"
    if raw["unit_count"] < params["min_language_units"]:
        return f"語言單位不足 {params['min_language_units']} 個，資料太少無法有效評分"
    return None


def score_v1(fillers: Sequence[Candidate], pauses: Sequence[dict], total: float, n_units: int, usecase: str,
             pause_min: float, params: dict | None = None) -> dict:
    """情境式綜合口語評分 V1。回傳含原始指標、子分數、權重、Q 與參數快照的 dict（數值皆未取整）。

    params：沿用既有任務的參數快照（修正前後必須相同）；省略時用 config.SCORING_V1 目前的值。
    資料不足或沒有有效語音時 valid=False、Q 與子分數為 None，不會給 100 分。"""
    params = deepcopy(params if params is not None else SCORING_V1)
    validate_scoring_params(params)
    if usecase not in params["references"]:
        raise ValueError(f"未知的使用場景：{usecase!r}")
    raw = raw_metrics_v1(fillers, pauses, total, n_units, pause_min, bool(params.get("dedupe_overlaps", True)))
    ref, w = params["references"][usecase], params["weights"][usecase]
    out = {
        "version": params["version"], "model": params.get("name", ""), "usecase": usecase,
        "usecase_label": USE_CASES.get(usecase, usecase), "references": dict(ref), "weights": dict(w),
        "raw": raw, "params": params, "valid": False, "invalid_reason": _invalid_reason(raw, params),
        "sub": {"SD": None, "SL": None, "SS": None, "SP": None}, "Q": None,
        "limitations": [
            "目前無法分辨停頓的用途（思考、強調、示範操作等），所有超過門檻的停頓都計為超額停頓；尚未做語境辨識。",
            "SP 是過渡性的專業形象估算，與 SD 共用贅詞密度，存在重複計分；之後會加入語境適切性、用詞準確性與表達組織。",
            "曲線、各場景參考值與權重是本系統的初始實驗設定，不是文獻提供的標準。",
        ],
    }
    if out["invalid_reason"] is None:
        k, pw = params["curve"]["k"], params["curve"]["power"]
        sd, sl, ss = (score_curve(raw[m], ref[m], k, pw) for m in ("D", "L", "S"))
        sp = params["sp_weights"]["D"] * sd + params["sp_weights"]["S"] * ss
        out["sub"] = {"SD": sd, "SL": sl, "SS": ss, "SP": sp}
        out["Q"] = w["L"] * sl + w["D"] * sd + w["P"] * sp
        out["valid"] = True
    return out


def scoring_delta(before: dict | None, after: dict | None) -> dict | None:
    """修正前後的差值。兩邊都必須有效，且場景、公式版本、參數完全相同，否則回傳 None（不做不公平的比較）。"""
    if not before or not after or not before.get("valid") or not after.get("valid"):
        return None
    if (before["usecase"], before["version"], before["params"]) != (after["usecase"], after["version"], after["params"]):
        return None
    d = {"Q": after["Q"] - before["Q"]}
    d.update({k: after["sub"][k] - before["sub"][k] for k in ("SL", "SD", "SS", "SP")})
    d.update({k: after["raw"][k] - before["raw"][k] for k in ("D", "L", "S")})
    return d


def summarize_scores(values: Sequence[float]) -> dict:
    """同類型影片分數的描述統計。只用傳入的實際資料；沒有資料時各統計量為 None，不會生成假數字。"""
    v = np.asarray([x for x in values if x is not None and math.isfinite(x)], dtype=float)
    if v.size == 0:
        return {"n": 0, "mean": None, "median": None, "std": None, "min": None, "max": None}
    return {"n": int(v.size), "mean": float(v.mean()), "median": float(np.median(v)),
            "std": float(v.std(ddof=1)) if v.size > 1 else None, "min": float(v.min()), "max": float(v.max())}


def advice(metrics: dict) -> list[str]:
    """依指標給出參考性的描述與提醒。

    系統目前只能量測贅詞與停頓，無法判斷內容是否正確或停頓是否有意義；以下文字是描述性的建議，
    不是文獻證實的處方。有 V1 評分時以該場景的初始參考值作對照，沒有時只描述數值。"""
    sc = metrics.get("scoring")
    if sc is not None and not sc.get("valid"):
        return [f"無法有效評分：{sc.get('invalid_reason') or '資料不足'}。"]
    tips = []
    d = metrics["filler_density"]
    top = metrics.get("top_term", "")
    if sc is not None:
        r, label = sc["references"]["D"], sc["usecase_label"]
        if d <= r:
            tips.append(f"贅詞密度 {d:.1f}%，未超過「{label}」場景的初始參考值 {r:g}%（系統的實驗設定，非文獻標準）。")
        elif d <= 2 * r:
            tips.append(f"贅詞密度 {d:.1f}%，略高於「{label}」場景的初始參考值 {r:g}%（系統的實驗設定）。"
                        + (f"可先檢視最常出現的「{top}」，再依自己的表達習慣決定是否保留。" if top else ""))
        else:
            tips.append(f"贅詞密度 {d:.1f}%，明顯高於「{label}」場景的初始參考值 {r:g}%（系統的實驗設定）。"
                        "可先試聽「建議修正」項目；詞彙型贅詞可能也是正常用語，請自行判斷。")
    else:
        tips.append(f"贅詞密度 {d:.1f}%（舊版評分，未指定使用場景）。" + (f"最常出現的是「{top}」。" if top else ""))
    if metrics["hesitation_count"] >= 3:
        tips.append("「嗯／呃」常見於說話者規劃下一句的時刻（相關研究見 Clark & Fox Tree, 2002）；"
                    "可試著以短暫安靜的停頓取代，但是否更自然仍因情境與聽眾而異。")
    if metrics["long_pause_count"] > 0:
        tips.append(f"有 {metrics['long_pause_count']} 次超過 1.5 秒的長停頓。系統目前無法分辨停頓是思考、強調或示範操作，"
                    "請試聽確認後再決定是否修剪。")
    cpm = metrics["speech_rate_cpm"]
    if cpm > 0:
        tips.append(f"平均語速約每分鐘 {cpm:.0f} 字（僅供描述參考；語速是否合適取決於內容與聽眾，不計入評分）。")
    return tips
