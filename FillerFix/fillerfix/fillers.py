"""贅詞候選偵測：
1. 文字路線：在逐字時間軸上比對（通用詞庫＋個人慣用語檔案）。
2. 聲學路線：找出「有發聲、但 ASR 沒有對應文字」的短片段，補抓 Whisper 漏掉的嗯／呃。
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Sequence

import numpy as np

from .asr import Char
from .vad import EnergyTrack, voiced_segments


@dataclass
class Candidate:
    id: str
    term: str
    kind: str              # hesitation / lexical
    start: float
    end: float
    source: str            # asr / acoustic
    asr_conf: float
    char_span: tuple[int, int] | None = None
    base: float = 0.5
    delay: float | None = None
    s_semantic: float = 0.0
    s_sync: float = 0.8
    confidence: float = 0.0
    tier: str = "report"   # auto / review / report
    reasons: list[str] = field(default_factory=list)
    personal: bool = False
    context: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["char_span"] = list(self.char_span) if self.char_span else None
        return d


def match_lexicon(chars: Sequence[Char], lexicon: dict[str, dict]) -> list[tuple[int, int, str]]:
    """最長優先、不重疊的詞庫比對；回傳 (起字, 迄字, 詞)。"""
    text = "".join(c.ch for c in chars)
    terms = sorted(lexicon, key=len, reverse=True)
    out: list[tuple[int, int, str]] = []
    i = 0
    while i < len(text):
        hit = None
        for t in terms:
            if text.startswith(t, i):
                hit = t
                break
        if hit:
            out.append((i, i + len(hit), hit))
            i += len(hit)
        else:
            i += 1
    return out


def context_of(chars: Sequence[Char], i: int, j: int, width: int = 8) -> str:
    left = "".join(c.ch for c in chars[max(0, i - width):i])
    mid = "".join(c.ch for c in chars[i:j])
    right = "".join(c.ch for c in chars[j:j + width])
    return f"{left}【{mid}】{right}"


def text_candidates(chars: Sequence[Char], lexicon: dict[str, dict], personal_terms: set[str]) -> list[Candidate]:
    cands = []
    for k, (i, j, term) in enumerate(match_lexicon(chars, lexicon)):
        meta = lexicon[term]
        probs = [chars[x].prob for x in range(i, j)]
        cands.append(Candidate(
            id=f"t{k}", term=term, kind=meta["kind"],
            start=chars[i].start, end=chars[j - 1].end, source="asr",
            asr_conf=float(np.mean(probs)) if probs else 0.5,
            char_span=(i, j), base=meta["base"], delay=meta.get("delay"),
            personal=term in personal_terms, context=context_of(chars, i, j),
        ))
    return cands


def voicing_ratio(audio: np.ndarray, sr: int, start: float, end: float) -> float:
    """有聲（具週期性）音框比例：填充音「嗯／呃」是持續的有聲音，呼吸聲與雜音則否。"""
    seg = audio[int(start * sr):int(end * sr)]
    win = int(0.03 * sr)
    if len(seg) < win:
        return 0.0
    lo, hi = int(sr / 400), int(sr / 70)   # 70～400 Hz 基頻
    voiced = total = 0
    for s in range(0, len(seg) - win, win // 2):
        x = seg[s:s + win].astype(np.float64)
        x = x - x.mean()
        e = np.dot(x, x)
        if e < 1e-8:
            continue
        ac = np.correlate(x, x, mode="full")[win - 1:]
        peak = ac[lo:min(hi, len(ac))].max() / e if hi < len(ac) else 0.0
        total += 1
        voiced += peak > 0.45
    return voiced / total if total else 0.0


def acoustic_candidates(audio_16k: np.ndarray, sr: int, track: EnergyTrack, chars: Sequence[Char],
                        start_id: int = 0) -> list[Candidate]:
    covered = np.zeros(len(track.db), dtype=bool)
    for c in chars:
        covered[track.frame_at(c.start):track.frame_at(c.end) + 1] = True
    out = []
    k = start_id
    for s, e in voiced_segments(track):
        dur = e - s
        if not (0.12 <= dur <= 1.5):
            continue
        a, b = track.frame_at(s), track.frame_at(e)
        if b <= a or covered[a:b].mean() > 0.2:
            continue
        vr = voicing_ratio(audio_16k, sr, s, e)
        if vr < 0.5:
            continue
        out.append(Candidate(
            id=f"a{k}", term="（未辨識發聲）", kind="hesitation", start=s, end=e,
            source="acoustic", asr_conf=0.5, base=0.55 + 0.3 * (vr - 0.5),
            delay=0.7 if dur > 0.45 else 0.2, reasons=["ASR 未轉出文字的持續發聲"],
            context="（可能是「嗯」或「呃」）",
        ))
        k += 1
    return out


def refine_hesitation_bounds(c: Candidate, track: EnergyTrack) -> None:
    """填充音的 ASR 時間不精確：對齊到重疊的有聲區段。"""
    if c.kind != "hesitation" or c.source != "asr":
        return
    a, b = track.frame_at(c.start), track.frame_at(c.end)
    seg = track.voiced[a:b + 1]
    if seg.any():
        idx = np.flatnonzero(seg)
        c.start = track.time_of(a + idx[0])
        c.end = track.time_of(a + idx[-1] + 1)
