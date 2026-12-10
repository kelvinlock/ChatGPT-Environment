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
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Callable

import numpy as np
import soundfile as sf

from . import asr as asr_mod
from . import media
from .config import SAMPLE_RATE, Settings
from .fillers import acoustic_candidates, refine_hesitation_bounds, text_candidates, voicing_ratio
from .lips import LipTrack, analyze_lips, best_cut_frames, sync_score
from .profile import ProfileStore
from .repair_audio import noise_fingerprint, splice
from .repair_video import render_video
from .scoring import advice, cognitive_load, confidence, professional_index, speech_rate, tier_of
from .semantic import RuleScorer, load_embedding_scorer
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
            display_name: str | None = None) -> dict:
    job_dir = Path(job_dir)
    store = store or ProfileStore()
    store.ensure_user(user)

    # 1. 前處理 -----------------------------------------------------------
    progress("前處理：分離音軌", 0.02)
    info = media.probe(input_path)
    audio, sr = media.extract_audio(input_path, job_dir / "analysis.wav", SAMPLE_RATE, mono=True)
    audio = media.normalize_loudness(audio)
    media.extract_audio(input_path, job_dir / "render.wav", RENDER_SR, mono=False)
    total = len(audio) / sr
    if info.has_video:
        progress("前處理：轉成瀏覽器可播放格式", 0.05)
        media.to_browser_mp4(input_path, job_dir / "preview.mp4")
    else:
        media.extract_audio(input_path, job_dir / "preview.wav", 44_100, mono=False)

    track = energy_track(audio, sr, settings.vad_frame)
    pauses = find_pauses(track, settings.pause_min, settings.long_pause_min)

    # 2. 語音辨識 ---------------------------------------------------------
    progress("語音辨識（Whisper）", 0.08)
    if words_override is not None:
        words, segs = asr_mod.words_from_dict(words_override), []
    else:
        words, segs = asr_mod.transcribe(audio, settings, lambda f: progress("語音辨識（Whisper）", 0.08 + 0.55 * f))
    chars = asr_mod.to_chars(words)

    # 3. 唇部特徵 ---------------------------------------------------------
    lips: LipTrack | None = None
    if info.has_video:
        progress("唇部關鍵點偵測", 0.65)
        lips = analyze_lips(input_path, info.fps, progress=lambda f: progress("唇部關鍵點偵測", 0.65 + 0.2 * f))
        if lips is not None and lips.coverage < 0.2:
            lips = None   # 畫面中幾乎沒有人臉（例如投影片錄影），改當純音訊處理
        if lips is not None:
            np.savez_compressed(job_dir / "lips.npz", features=lips.features, openness=lips.openness, fps=lips.fps)

    # 4. 贅詞候選 ---------------------------------------------------------
    progress("贅詞偵測與語意消歧", 0.86)
    lexicon, rates, personal = store.lexicon_for(user, settings.profile_min_count)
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
        "P": round(professional_index(len(detected), n_words, pauses, settings), 1),
        "L": round(cognitive_load(detected, pauses, total, settings), 1),
        "term_counts": dict(term_counts.most_common()),
        "top_term": term_counts.most_common(1)[0][0] if term_counts else "",
    }
    rate = speech_rate(chars, total)
    metrics["speech_rate_cpm"] = rate["overall_cpm"]
    metrics["advice"] = advice(metrics)

    filename = display_name or Path(input_path).name
    result = {
        "user": user,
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
    }
    (job_dir / "analysis.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    store.record_seen(user, [c.term for c in detected])
    store.record_job(job_dir.name, user, filename, metrics["P"], metrics["L"], len(detected), total)

    progress("產生診斷報告", 0.95)
    from .report import build_report

    build_report(result, job_dir / "report.pdf")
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
        keeps_s = [(int(round(a * sr / fps)), min(len(render_audio), int(round(b * sr / fps)))) for a, b in keeps_f]
        out_audio = splice(render_audio, sr, keeps_s, int(round(k * sr / fps)), crossfade, profile)
        sf.write(str(job_dir / f"corrected{suffix}.wav"), out_audio, sr)
        progress("重組影格與過渡", 0.2)
        silent = job_dir / f"_video{suffix}.mp4"
        render_video(next(job_dir.glob("input.*")), silent, keeps_f, k, "cut" if baseline else settings.transition,
                     fps, watermark=settings.watermark, progress=lambda f: progress("重組影格與過渡", 0.2 + 0.65 * f))
        progress("封裝輸出", 0.9)
        out_path = job_dir / f"corrected{suffix}.mp4"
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

    accepted = [e for e in edits if decisions.get(e["id"])]
    summary = {
        "variant": variant,
        "output": out_path.name,
        "removed_count": len(accepted),
        "removed_seconds": round(sum(b - a for a, b in removals), 2),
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

        build_report(analysis, job_dir / "report.pdf", summary)
    progress("完成", 1.0)
    return summary
