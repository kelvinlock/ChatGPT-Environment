"""主流程：analyze()（診斷）與 render()（修正與輸出）。

工作資料夾（data/jobs/<id>/）內容：
  input.*          使用者上傳的原始檔
  preview.mp4      瀏覽器可播放的原始影片（純音檔時為 preview.wav）
  analysis.wav     16 kHz 單聲道分析用音訊
  render.wav       48 kHz 原聲道，用於輸出
  analysis.json    診斷結果（候選修正點、指標、逐字稿、波形）
  decisions.json   使用者的接受／拒絕決定
  corrected.mp4    修正後影片（純音檔時為 corrected.m4a）
  report.pdf       診斷報告
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Callable

import numpy as np
import soundfile as sf

from . import asr as asr_mod
from . import media
from .config import DEFAULT_USECASE, LEGACY_SCORING_VERSION, SAMPLE_RATE, Settings
from .fillers import acoustic_candidates, refine_hesitation_bounds, text_candidates, voicing_ratio
from .lips import LipTrack, analyze_lips, best_cut_frames, sync_score
from .profile import ProfileStore
from .repair_audio import noise_fingerprint, splice
from .repair_video import render_video
from .scoring import (advice, cognitive_load, confidence, professional_index_parts, score_v1, scoring_delta,
                      speech_rate, tier_of)
from .semantic import RuleScorer, load_embedding_scorer
from .timing import StageTimer
from .vad import energy_track, find_pauses, snap_to_quiet

RENDER_SR = 48_000
Progress = Callable[[str, float], None]


def _noop(stage: str, frac: float) -> None:
    pass


def waveform_peaks(audio: np.ndarray, n: int = 1600) -> list[float]:
    if audio.size == 0:
        return []
    step = max(1, len(audio) // n)
    m = len(audio) // step
    peaks = np.abs(audio[: m * step]).reshape(m, step).max(axis=1)
    top = peaks.max() or 1.0
    return [round(float(p / top), 3) for p in peaks]


def analyze(job_dir: Path, input_path: Path, user: str, settings: Settings, progress: Progress = _noop,
            store: ProfileStore | None = None, words_override: list[dict] | None = None,
            display_name: str | None = None, rescore: bool = False, profile_snapshot: dict | None = None,
            usecase: str | None = DEFAULT_USECASE, scoring_params: dict | None = None) -> dict:
    """rescore=True：重新評分修正版用。評分規則完全相同，但不產生預覽、輸出用音軌與報告，
    也不寫入個人慣用語統計與歷次分數（避免同一段話被計兩次）。
    profile_snapshot：沿用原始分析當時的個人詞庫與接受率（見 analysis.json 的 profile_snapshot）。
    usecase：使用場景（teach／interview／speech），決定 V1 評分的參考值與權重；None＝不做 V1 評分，
    只保留舊版 V0 的 P、L（舊任務重新評分修正版時用，確保修正前後同一套規則）。
    scoring_params：沿用原始分析當時的 V1 參數快照（metrics.scoring.params）；省略時用 config.SCORING_V1。"""
    job_dir = Path(job_dir)
    store = store or ProfileStore()
    timer = StageTimer("評估修正版" if rescore else "分析")
    if not rescore:
        store.ensure_user(user)

    # 1. 前處理 -----------------------------------------------------------
    progress("前處理：分離音軌", 0.02)
    with timer.stage("前處理：分離分析用音軌"):
        info = media.probe(input_path)
        audio, sr = media.extract_audio(input_path, job_dir / "analysis.wav", SAMPLE_RATE, mono=True)
        audio = media.normalize_loudness(audio)
    total = len(audio) / sr

    with timer.stage("停頓偵測（VAD）"):
        track = energy_track(audio, sr, settings.vad_frame)
        pauses = find_pauses(track, settings.pause_min, settings.long_pause_min)

    # 與語音辨識同時進行（互不相依、結果與依序執行相同）：
    #   輸出用音軌＋瀏覽器預覽轉檔（FFmpeg）、唇部關鍵點偵測（MediaPipe）
    def _timed(name, fn):
        def run():
            t0 = time.perf_counter()
            try:
                return fn()
            finally:
                timer.add(name + "（與語音辨識並行）", time.perf_counter() - t0)
        return run

    def _prepare_outputs():
        media.extract_audio(input_path, job_dir / "render.wav", RENDER_SR, mono=False)
        if info.has_video:
            media.to_browser_mp4(input_path, job_dir / "preview.mp4")
        else:
            media.extract_audio(input_path, job_dir / "preview.wav", 44_100, mono=False)

    lip_frac = [0.0]

    def _lips():
        def prog(f):
            lip_frac[0] = f
        return analyze_lips(input_path, info.fps, progress=prog)

    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="fillerfix-analyze")
    try:
        f_prep = pool.submit(_timed("前處理：輸出用音軌與預覽轉檔", _prepare_outputs)) if not rescore else None
        f_lips = pool.submit(_timed("唇部關鍵點偵測", _lips)) if info.has_video else None

        # 2. 語音辨識 -----------------------------------------------------
        progress("語音辨識（Whisper）", 0.08)
        if words_override is not None:
            words, segs = asr_mod.words_from_dict(words_override), []
        else:
            with timer.stage("載入 Whisper 模型"):
                asr_mod.load_model(settings)
            with timer.stage("語音辨識（Whisper）"):
                words, segs = asr_mod.transcribe(audio, settings,
                                                 lambda f: progress("語音辨識（Whisper）", 0.08 + 0.72 * f))
        chars = asr_mod.to_chars(words)

        # 3. 唇部特徵（等並行的工作完成）----------------------------------
        lips: LipTrack | None = None
        if f_lips is not None:
            while True:
                try:
                    lips = f_lips.result(timeout=1.0)
                    break
                except FutureTimeout:
                    progress("唇部關鍵點偵測", 0.80 + 0.05 * lip_frac[0])
        if f_prep is not None:
            if not f_prep.done():
                progress("前處理：轉成瀏覽器可播放格式", 0.85)
            f_prep.result()
    finally:
        pool.shutdown(wait=True)   # 出錯時也等背景工作結束，避免之後還在寫檔
    if info.has_video:
        if lips is not None and lips.coverage < 0.2:
            lips = None   # 畫面中幾乎沒有人臉（例如投影片錄影），改當純音訊處理
        if lips is not None:
            np.savez_compressed(job_dir / "lips.npz", features=lips.features, openness=lips.openness, fps=lips.fps)

    # 4. 贅詞候選 ---------------------------------------------------------
    progress("贅詞偵測與語意消歧", 0.86)
    t_detect = time.perf_counter()
    if profile_snapshot is not None:
        lexicon = {k: dict(v) for k, v in profile_snapshot["lexicon"].items()}
        rates = {k: float(v) for k, v in profile_snapshot["rates"].items()}
        personal = set(profile_snapshot["personal"])
    else:
        lexicon, rates, personal = store.lexicon_for(user, settings.profile_min_count)
    snapshot = {"lexicon": lexicon, "rates": rates, "personal": sorted(personal)}
    cands = text_candidates(chars, lexicon, personal)
    cands += acoustic_candidates(audio, sr, track, chars)
    for c in cands:
        refine_hesitation_bounds(c, track)
        # Whisper 對「呃、嗯」的字詞機率通常很低；以聲學證據（有聲比例）補強
        if c.kind == "hesitation" and c.source == "asr":
            vr = voicing_ratio(audio, sr, c.start, c.end)
            if vr > 0:
                c.asr_conf = max(c.asr_conf, 0.5 + 0.45 * vr)
                c.reasons.append(f"聲學確認（有聲比例 {vr:.0%}）")

    rule = RuleScorer()
    emb = load_embedding_scorer(bool(settings.extra.get("semantic_model")))
    spans = {c.char_span for c in cands if c.char_span}
    for c in cands:
        if c.char_span:
            s, reasons = rule.score(chars, c.char_span[0], c.char_span[1], c.term, c.base, c.kind, spans)
            if emb is not None and c.kind == "lexical":
                s = 0.5 * s + 0.5 * emb.score(chars, *c.char_span)
                reasons.append("句向量相似度")
            c.reasons = reasons + [r for r in c.reasons if r not in reasons]
        else:
            s = c.base
        if c.term in rates:
            lam = settings.profile_learn_rate
            s = (1 - lam) * s + lam * rates[c.term]
            c.reasons.append(f"個人接受率 {rates[c.term]:.0%}")
        c.s_semantic = float(np.clip(s, 0, 1))
        c.s_sync = sync_score(lips, c.start, c.end)
        c.confidence = confidence(c, settings)
        c.tier = tier_of(c.confidence, settings)

    # 長停頓也列為修正項目（修剪成 long_pause_keep 秒）
    edits = [c.to_dict() | {"type": "filler"} for c in sorted(cands, key=lambda c: c.start)]
    for k, p in enumerate(p for p in pauses if p["long"]):
        edits.append({
            "id": f"p{k}", "type": "pause", "term": f"長停頓 {p['duration']:.1f} 秒", "kind": "pause",
            "start": p["start"], "end": p["end"], "confidence": 0.9, "tier": "auto", "source": "vad",
            "reasons": [f"超過 {settings.long_pause_min} 秒，修剪為 {settings.long_pause_keep} 秒"],
            "context": "", "personal": False,
        })
    edits.sort(key=lambda e: e["start"])

    # 5. 指標 -------------------------------------------------------------
    detected = [c for c in cands if c.tier in ("auto", "review")]
    n_words = len(chars)
    term_counts = Counter(c.term for c in detected)
    p_parts = professional_index_parts(len(detected), n_words, pauses, settings)
    metrics = {
        "duration": round(total, 2),
        "char_count": n_words,
        "filler_count": len(detected),
        "filler_density": round(100.0 * len(detected) / max(n_words, 1), 2),
        "fillers_per_minute": round(60.0 * len(detected) / max(total, 1e-6), 2),
        "hesitation_count": sum(1 for c in detected if c.kind == "hesitation"),
        "pause_count": len(pauses),
        "long_pause_count": sum(1 for p in pauses if p["long"]),
        "mean_pause": round(float(np.mean([p["duration"] for p in pauses])) if pauses else 0.0, 2),
        "P": round(p_parts["P"], 1),
        # P 的組成（不改公式）：P 截在 0 時，靠這些值說明扣分來源與程度
        "P_parts": {"raw": round(p_parts["raw"], 1), "filler_penalty": round(p_parts["filler_penalty"], 1),
                    "pause_penalty": round(p_parts["pause_penalty"], 1),
                    "pause_excess_seconds": round(p_parts["pause_excess_seconds"], 2), "floored": p_parts["floored"]},
        "L": round(cognitive_load(detected, pauses, total, settings), 1),
        "term_counts": dict(term_counts.most_common()),
        "top_term": term_counts.most_common(1)[0][0] if term_counts else "",
    }
    # 舊版（V0）的 P、L 仍保留在上面（P_parts 同樣不變）；現行評分是 metrics["scoring"]（V1，未四捨五入）
    metrics["legacy_version"] = LEGACY_SCORING_VERSION
    if usecase is not None:
        metrics["scoring"] = score_v1(detected, pauses, total, n_words, usecase, settings.pause_min, scoring_params)
    rate = speech_rate(chars, total)
    metrics["speech_rate_cpm"] = rate["overall_cpm"]
    metrics["advice"] = advice(metrics)
    timer.add("贅詞偵測與評分", time.perf_counter() - t_detect)

    filename = display_name or Path(input_path).name
    result = {
        "user": user,
        "usecase": usecase,
        "filename": filename,
        "has_video": info.has_video,
        "fps": info.fps,
        "width": info.width,
        "height": info.height,
        "duration": total,
        "asr_device": "/".join(asr_mod.resolve_device(settings)) if words_override is None else "override",
        "lip_coverage": round(lips.coverage, 3) if lips is not None else None,
        "transcript": segs,
        "words": asr_mod.words_to_dict(words),
        "edits": edits,
        "pauses": pauses,
        "metrics": metrics,
        "speech_rate": rate,
        "waveform": waveform_peaks(audio),
        "settings": asdict(settings),
        # 分析當時的個人詞庫與接受率：之後評估修正版時沿用，評分規則才與原始一致
        # （輸出後會回饋接受／拒絕，個人檔案會改變）
        "profile_snapshot": snapshot,
    }
    if rescore:
        result["timings"] = timer.result()
    (job_dir / "analysis.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    if rescore:
        progress("完成", 1.0)
        return result
    store.record_seen(user, [c.term for c in detected])
    sc = metrics.get("scoring")
    store.record_job(job_dir.name, user, filename, metrics["P"], metrics["L"], len(detected), total,
                     q=sc["Q"] if sc else None, usecase=usecase, scoring_version=sc["version"] if sc else None)

    progress("產生診斷報告", 0.95)
    from .report import build_report

    with timer.stage("產生 PDF 報告"):
        build_report(result, job_dir / "report.pdf")
    result["timings"] = timer.result()
    (job_dir / "analysis.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    progress("完成", 1.0)
    return result


def default_decisions(edits: list[dict]) -> dict[str, bool]:
    """預設：高信心度自動勾選；中信心度需人工確認（預設不勾）；低信心度只列報告。"""
    return {e["id"]: e["tier"] == "auto" for e in edits}


def removal_intervals(edits: list[dict], decisions: dict[str, bool], settings: Settings,
                      track=None) -> list[tuple[float, float]]:
    out = []
    for e in edits:
        if not decisions.get(e["id"]):
            continue
        s, t = float(e["start"]), float(e["end"])
        if e.get("type") == "pause":
            half = settings.long_pause_keep / 2
            s, t = s + half, t - half
        elif track is not None:
            s = snap_to_quiet(track, s, settings.snap_window)
            t = snap_to_quiet(track, t, settings.snap_window)
        if t - s > 0.04:
            out.append((s, t))
    out.sort()
    merged: list[list[float]] = []
    for s, t in out:
        if merged and s <= merged[-1][1] + 0.1:
            merged[-1][1] = max(merged[-1][1], t)
        else:
            merged.append([s, t])
    return [(a, b) for a, b in merged]


def _frame_keeps(removals, n_frames: int, fps: float, lips, settings: Settings, track) -> list[tuple[int, int]]:
    keeps = []
    cur = 0
    for s, t in removals:
        end_keep = int(np.floor(s * fps))           # 保留到這一格之前
        next_start = int(np.ceil(t * fps))
        if lips is not None:
            a, b = best_cut_frames(lips, end_keep - 1, next_start, settings.lip_snap_frames)
            # 只在靜音處挪動，避免剪到說話內容
            if track is None or (not track.voiced[track.frame_at(a / fps)] and not track.voiced[track.frame_at(b / fps)]):
                end_keep, next_start = a + 1, b
        if end_keep > cur:
            keeps.append((cur, end_keep))
        cur = max(cur, next_start)
    if cur < n_frames:
        keeps.append((cur, n_frames))
    return [(a, b) for a, b in keeps if b > a]


def render(job_dir: Path, decisions: dict[str, bool] | None, settings: Settings, progress: Progress = _noop,
           variant: str = "repaired", store: ProfileStore | None = None) -> dict:
    """variant：repaired（本系統）或 baseline（直接剪，無舒適噪音／淡化，供主觀評估對照）。"""
    job_dir = Path(job_dir)
    timer = StageTimer("輸出")
    analysis = json.loads((job_dir / "analysis.json").read_text(encoding="utf-8"))
    edits = analysis["edits"]
    if decisions is None:
        decisions = default_decisions(edits)
    (job_dir / "decisions.json").write_text(json.dumps(decisions, ensure_ascii=False, indent=1), encoding="utf-8")

    audio16, sr16 = sf.read(str(job_dir / "analysis.wav"), dtype="float32")
    track = energy_track(audio16, sr16, settings.vad_frame)
    removals = removal_intervals(edits, decisions, settings, track)

    render_audio, sr = sf.read(str(job_dir / "render.wav"), dtype="float32", always_2d=True)
    baseline = variant == "baseline"
    with timer.stage("噪音指紋"):
        profile = None if baseline else noise_fingerprint(render_audio, sr)
    crossfade = 1.0 if baseline else settings.crossfade_ms
    suffix = "_baseline" if baseline else ""

    if analysis["has_video"]:
        fps = analysis["fps"]
        lips = None
        lp = job_dir / "lips.npz"
        if lp.exists() and not baseline:
            z = np.load(lp)
            lips = LipTrack(float(z["fps"]), z["features"], z["openness"])
        n_frames = int(round(analysis["duration"] * fps))
        from .media import probe

        n_frames = probe(next(job_dir.glob("input.*"))).frame_count or n_frames
        keeps_f = _frame_keeps(removals, n_frames, fps, lips, settings, track)
        k = 0 if baseline else settings.gap_frames
        progress("修復音訊", 0.1)
        with timer.stage("修復音訊"):
            keeps_s = [(int(round(a * sr / fps)), min(len(render_audio), int(round(b * sr / fps)))) for a, b in keeps_f]
            out_audio = splice(render_audio, sr, keeps_s, int(round(k * sr / fps)), crossfade, profile)
            sf.write(str(job_dir / f"corrected{suffix}.wav"), out_audio, sr)
        progress("重組影格與過渡", 0.2)
        silent = job_dir / f"_video{suffix}.mp4"
        with timer.stage("重組影格與過渡"):
            render_video(next(job_dir.glob("input.*")), silent, keeps_f, k, "cut" if baseline else settings.transition,
                         fps, watermark=settings.watermark, progress=lambda f: progress("重組影格與過渡", 0.2 + 0.65 * f))
        progress("封裝輸出", 0.9)
        out_path = job_dir / f"corrected{suffix}.mp4"
        with timer.stage("封裝輸出（H.264 編碼）"):
            media.mux(silent, job_dir / f"corrected{suffix}.wav", out_path)
        silent.unlink(missing_ok=True)
        cut_points = []
        t = 0.0
        for i, (a, b) in enumerate(keeps_f):
            t += (b - a) / fps
            if i < len(keeps_f) - 1:
                cut_points.append(round(t, 3))
                t += k / fps
        out_duration = t
        cut_seconds = (n_frames - sum(b - a for a, b in keeps_f)) / fps          # 對齊影格後實際剪掉的長度
        transition_seconds = max(0, len(keeps_f) - 1) * k / fps                 # 剪接過渡補回的長度
    else:
        keeps_t, cur = [], 0.0
        for s, t in removals:
            if s > cur:
                keeps_t.append((cur, s))
            cur = max(cur, t)
        keeps_t.append((cur, len(render_audio) / sr))
        keeps_s = [(int(a * sr), int(b * sr)) for a, b in keeps_t if b > a]
        gap = 0 if baseline else int(0.08 * sr)
        out_audio = splice(render_audio, sr, keeps_s, gap, crossfade, profile)
        sf.write(str(job_dir / f"corrected{suffix}.wav"), out_audio, sr)
        out_path = job_dir / f"corrected{suffix}.m4a"
        media.encode_audio(job_dir / f"corrected{suffix}.wav", out_path)
        cut_points, t = [], 0.0
        for i, (a, b) in enumerate(keeps_s):
            t += (b - a) / sr
            if i < len(keeps_s) - 1:
                cut_points.append(round(t, 3))
                t += gap / sr
        out_duration = t
        cut_seconds = (len(render_audio) - sum(b - a for a, b in keeps_s)) / sr
        transition_seconds = max(0, len(keeps_s) - 1) * gap / sr

    accepted = [e for e in edits if decisions.get(e["id"])]
    acc_fill = [e for e in accepted if e.get("type") != "pause"]
    summary = {
        "variant": variant,
        "output": out_path.name,
        "removed_count": len(accepted),
        # 使用者決定刪除的項目（與「修正版重新偵測」的贅詞數是不同的數字）
        "removed_fillers": len(acc_fill),
        "removed_fillers_counted": sum(1 for e in acc_fill if e.get("tier") in ("auto", "review")),
        "trimmed_pauses": len(accepted) - len(acc_fill),
        # removed_seconds：標記要移除的長度（原始時間軸）。實際縮短 = 對齊影格後剪掉的長度 − 剪接過渡補回的長度
        "removed_seconds": round(sum(b - a for a, b in removals), 2),
        "cut_seconds": round(cut_seconds, 2),
        "transition_seconds": round(transition_seconds, 2),
        "shortened_seconds": round(analysis["duration"] - out_duration, 2),
        "original_duration": round(analysis["duration"], 2),
        "output_duration": round(out_duration, 2),
        "cut_points": cut_points,
        "removals": [[round(a, 3), round(b, 3)] for a, b in removals],
    }
    (job_dir / f"render{suffix}.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")

    if not baseline:
        # 回饋到個人慣用語檔案：被審核過（auto 或 review）的贅詞，記錄接受／拒絕
        # 同一支影片只回饋一次，重複輸出不會重複計數
        flag = job_dir / "feedback_recorded"
        if not flag.exists():
            store = store or ProfileStore()
            fb = [(e["term"], bool(decisions.get(e["id"]))) for e in edits
                  if e.get("type") == "filler" and e["tier"] in ("auto", "review") and e["source"] == "asr"]
            store.record_decisions(analysis["user"], fb)
            flag.write_text("1", encoding="utf-8")
        from .report import build_report

        with timer.stage("產生 PDF 報告"):
            build_report(analysis, job_dir / "report.pdf", summary)
    summary["timings"] = timer.result()
    (job_dir / f"render{suffix}.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    progress("完成", 1.0)
    return summary


# ---- 修正版評估：以原始影音相同的評分規則，重新分析實際輸出的檔案 ------------------
COMPARE_KEYS = ("P", "L", "filler_count", "filler_density", "fillers_per_minute", "hesitation_count",
                "pause_count", "long_pause_count", "mean_pause", "speech_rate_cpm", "duration")


def p_parts_of(analysis: dict) -> dict:
    """analysis.json 的 P 組成；舊任務沒有存，就用同一公式由 pauses 與贅詞數重算（不改公式）。"""
    m = analysis["metrics"]
    if m.get("P_parts"):
        return m["P_parts"]
    from dataclasses import fields

    names = {f.name for f in fields(Settings)}
    st = Settings(**{k: v for k, v in (analysis.get("settings") or {}).items() if k in names})
    pp = professional_index_parts(m["filler_count"], m["char_count"], analysis.get("pauses") or [], st)
    return {"raw": round(pp["raw"], 1), "filler_penalty": round(pp["filler_penalty"], 1),
            "pause_penalty": round(pp["pause_penalty"], 1),
            "pause_excess_seconds": round(pp["pause_excess_seconds"], 2), "floored": pp["floored"]}


def _compare_view(m: dict) -> dict:
    return {k: m.get(k) for k in COMPARE_KEYS} | {"term_counts": m.get("term_counts", {}), "P_parts": m.get("P_parts"),
                                                  "scoring": m.get("scoring")}


def rescore_output(job_dir: Path, output_name: str, work_dir: Path, progress: Progress = _noop,
                   store: ProfileStore | None = None, words_override: list[dict] | None = None) -> dict:
    """重新分析 job_dir/output_name（修正版影片或音檔），回傳原始／修正版分數與差值。

    規則與原始分析相同：同一套 analyze()、原始分析當時的設定（analysis.json 的 settings）
    與個人詞庫快照（profile_snapshot；舊任務沒有快照時改用目前的個人檔案，並在結果中註明）。
    """
    from dataclasses import fields

    job_dir, work_dir = Path(job_dir), Path(work_dir)
    analysis = json.loads((job_dir / "analysis.json").read_text(encoding="utf-8"))
    names = {f.name for f in fields(Settings)}
    settings = Settings(**{k: v for k, v in (analysis.get("settings") or {}).items() if k in names})
    snapshot = analysis.get("profile_snapshot")
    work_dir.mkdir(parents=True, exist_ok=True)
    # 修正前後必須用同一個場景、同一版公式與同一份參數：沿用原始分析的 V1 快照（舊任務沒有 V1 就維持 V0）
    orig_sc = analysis["metrics"].get("scoring")
    result = analyze(work_dir, job_dir / output_name, analysis["user"], settings, progress=progress,
                     store=store, words_override=words_override, display_name=output_name,
                     rescore=True, profile_snapshot=snapshot,
                     usecase=orig_sc["usecase"] if orig_sc else None,
                     scoring_params=orig_sc["params"] if orig_sc else None)
    before, after = _compare_view(analysis["metrics"]), _compare_view(result["metrics"])
    before["P_parts"] = p_parts_of(analysis)
    delta = {k: (round(after[k] - before[k], 2) if isinstance(after[k], (int, float)) and isinstance(before[k], (int, float))
                 else None) for k in COMPARE_KEYS}
    delta["scoring"] = scoring_delta(before["scoring"], after["scoring"])   # 未四捨五入；介面與報告才取到小數點後一位
    return {
        "original": before, "corrected": after, "delta": delta,
        "rules": {
            "settings": "原始分析的設定（analysis.json）",
            "profile": "原始分析當時的個人詞庫快照" if snapshot is not None else "目前的個人詞庫（舊任務沒有快照）",
            "scoring": (f"評分模型 {orig_sc['version']}・{orig_sc['usecase_label']}場景・原始分析的參數快照"
                        if orig_sc else f"舊版評分 {LEGACY_SCORING_VERSION}（這筆任務沒有指定場景）"),
            "asr_model": settings.asr_model,
            "asr_device": result["asr_device"],
        },
        "timings": result.get("timings"),
    }
