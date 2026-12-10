"""評估工具（計畫書第七章）：
- 贅詞偵測：與人工標註比對，時間重疊 ≥ 50% 才算對到，計算精確率、召回率、F1。
- 停頓分析：停頓長度的平均絕對誤差與相關係數。
- 標註一致性：兩位標註者以 10 ms 為單位計算 Cohen's κ。

人工標註檔格式（JSON），兩種皆可：
1. 本系統格式：{"fillers": [{"start": 1.2, "end": 1.5, "text": "呃"}], "pauses": [{"start":..,"end":..}]}
2. Label Studio 匯出（JSON）：標籤名稱含「贅詞／filler」視為贅詞，含「停頓／pause」視為停頓。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np


def load_reference(path: Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and "fillers" in data:
        return {"fillers": data.get("fillers", []), "pauses": data.get("pauses", [])}
    tasks = data if isinstance(data, list) else [data]
    fillers, pauses = [], []
    for task in tasks:
        for ann in task.get("annotations", [])[:1]:
            for r in ann.get("result", []):
                v = r.get("value", {})
                labels = " ".join(v.get("labels", [])).lower()
                item = {"start": float(v.get("start", 0)), "end": float(v.get("end", 0)), "text": v.get("text", "")}
                if "贅" in labels or "filler" in labels:
                    fillers.append(item)
                elif "停頓" in labels or "pause" in labels:
                    pauses.append(item)
    return {"fillers": fillers, "pauses": pauses}


def predictions(analysis: dict, tiers=("auto", "review")) -> list[dict]:
    return [e for e in analysis["edits"] if e.get("type") == "filler" and e["tier"] in tiers]


def _overlap(a: dict, b: dict) -> float:
    inter = max(0.0, min(a["end"], b["end"]) - max(a["start"], b["start"]))
    shorter = max(1e-6, min(a["end"] - a["start"], b["end"] - b["start"]))
    return inter / shorter


def match(pred: list[dict], ref: list[dict], min_overlap: float = 0.5) -> list[tuple[int, int]]:
    """貪婪一對一配對（重疊率高者優先）。"""
    pairs = []
    for i, p in enumerate(pred):
        for j, r in enumerate(ref):
            o = _overlap(p, r)
            if o >= min_overlap:
                pairs.append((o, i, j))
    pairs.sort(reverse=True)
    used_p, used_r, out = set(), set(), []
    for _, i, j in pairs:
        if i not in used_p and j not in used_r:
            used_p.add(i)
            used_r.add(j)
            out.append((i, j))
    return out


def prf(pred: list[dict], ref: list[dict], min_overlap: float = 0.5) -> dict:
    tp = len(match(pred, ref, min_overlap))
    p = tp / len(pred) if pred else (1.0 if not ref else 0.0)
    r = tp / len(ref) if ref else 1.0
    f1 = 2 * p * r / (p + r) if p + r else 0.0
    return {"tp": tp, "fp": len(pred) - tp, "fn": len(ref) - tp,
            "precision": round(p, 4), "recall": round(r, 4), "f1": round(f1, 4)}


def pause_agreement(pred: list[dict], ref: list[dict]) -> dict:
    pairs = match(pred, ref, 0.5)
    if not pairs:
        return {"matched": 0, "mae": None, "r": None}
    dp = np.array([pred[i]["end"] - pred[i]["start"] for i, _ in pairs])
    dr = np.array([ref[j]["end"] - ref[j]["start"] for _, j in pairs])
    r = float(np.corrcoef(dp, dr)[0, 1]) if len(pairs) > 2 and dp.std() > 0 and dr.std() > 0 else None
    return {"matched": len(pairs), "mae": round(float(np.mean(np.abs(dp - dr))), 3),
            "r": round(r, 3) if r is not None else None}


def cohen_kappa(a: list[dict], b: list[dict], duration: float, step: float = 0.01) -> float:
    n = int(np.ceil(duration / step))
    ma, mb = np.zeros(n, bool), np.zeros(n, bool)
    for items, m in ((a, ma), (b, mb)):
        for it in items:
            m[int(it["start"] / step):int(np.ceil(it["end"] / step))] = True
    po = float(np.mean(ma == mb))
    pa, pb = ma.mean(), mb.mean()
    pe = pa * pb + (1 - pa) * (1 - pb)
    return round((po - pe) / (1 - pe), 4) if pe < 1 else 1.0


def evaluate_pair(analysis_path: Path, ref_path: Path, tiers=("auto", "review")) -> dict:
    analysis = json.loads(Path(analysis_path).read_text(encoding="utf-8"))
    ref = load_reference(ref_path)
    out = {"file": analysis["filename"], "filler": prf(predictions(analysis, tiers), ref["fillers"])}
    if ref["pauses"]:
        out["pause"] = pause_agreement(analysis["pauses"], ref["pauses"])
    return out


def evaluate_dir(jobs: list[tuple[Path, Path]], tiers=("auto", "review")) -> dict:
    """彙總多支影片（微平均）。"""
    rows = [evaluate_pair(a, r, tiers) for a, r in jobs]
    tp = sum(r["filler"]["tp"] for r in rows)
    fp = sum(r["filler"]["fp"] for r in rows)
    fn = sum(r["filler"]["fn"] for r in rows)
    p = tp / (tp + fp) if tp + fp else 0.0
    rc = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * p * rc / (p + rc) if p + rc else 0.0
    return {"files": rows, "micro": {"precision": round(p, 4), "recall": round(rc, 4), "f1": round(f1, 4),
                                     "tp": tp, "fp": fp, "fn": fn}}
