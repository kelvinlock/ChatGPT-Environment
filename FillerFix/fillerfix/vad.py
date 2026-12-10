"""能量式語音活動偵測（VAD）與停頓分析。"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass
class EnergyTrack:
    hop: float              # 每個音框的秒數
    db: np.ndarray          # 每個音框的能量（dB）
    voiced: np.ndarray      # 每個音框是否有語音（bool）
    floor_db: float
    threshold_db: float

    def frame_at(self, t: float) -> int:
        return int(np.clip(round(t / self.hop), 0, len(self.db) - 1))

    def time_of(self, i: int) -> float:
        return i * self.hop


def frame_rms_db(audio: np.ndarray, sr: int, hop_s: float) -> np.ndarray:
    hop = max(1, int(round(sr * hop_s)))
    n = len(audio) // hop
    if n == 0:
        return np.full(1, -120.0)
    frames = audio[: n * hop].reshape(n, hop).astype(np.float64)
    rms = np.sqrt(np.mean(frames ** 2, axis=1) + 1e-12)
    return 20 * np.log10(rms + 1e-9)


def energy_track(audio: np.ndarray, sr: int, hop_s: float = 0.02) -> EnergyTrack:
    db = frame_rms_db(audio, sr, hop_s)
    floor = float(np.percentile(db, 10))
    loud = float(np.percentile(db, 95))
    # 門檻：底噪往上 max(6 dB, 動態範圍的 30%)
    thr = floor + max(6.0, 0.30 * (loud - floor))
    raw = db > thr
    # 平滑：補洞 ≤ 60 ms，去掉 ≤ 40 ms 的雜點
    voiced = _close_gaps(raw, max_gap=3)
    voiced = _remove_short(voiced, min_len=2)
    return EnergyTrack(hop_s, db, voiced, floor, thr)


def _runs(mask: np.ndarray, value: bool):
    """產生 (起, 迄) 音框區間，mask[i]==value 的連續段。"""
    n = len(mask)
    i = 0
    while i < n:
        if mask[i] == value:
            j = i
            while j < n and mask[j] == value:
                j += 1
            yield i, j
            i = j
        else:
            i += 1


def _close_gaps(mask: np.ndarray, max_gap: int) -> np.ndarray:
    out = mask.copy()
    for s, e in _runs(mask, False):
        if s > 0 and e < len(mask) and e - s <= max_gap:
            out[s:e] = True
    return out


def _remove_short(mask: np.ndarray, min_len: int) -> np.ndarray:
    out = mask.copy()
    for s, e in _runs(mask, True):
        if e - s <= min_len:
            out[s:e] = False
    return out


def voiced_segments(track: EnergyTrack) -> list[tuple[float, float]]:
    return [(track.time_of(s), track.time_of(e)) for s, e in _runs(track.voiced, True)]


def find_pauses(track: EnergyTrack, pause_min: float, long_min: float) -> list[dict]:
    """找出句中停頓（不含開頭與結尾的靜音）。"""
    v = np.flatnonzero(track.voiced)
    if v.size == 0:
        return []
    first, last = v[0], v[-1]
    pauses = []
    for s, e in _runs(track.voiced, False):
        if s <= first or e > last:
            continue
        dur = (e - s) * track.hop
        if dur >= pause_min:
            pauses.append({
                "start": round(track.time_of(s), 3),
                "end": round(track.time_of(e), 3),
                "duration": round(dur, 3),
                "long": dur >= long_min,
            })
    return pauses


def snap_to_quiet(track: EnergyTrack, t: float, window: float) -> float:
    """在 ±window 內找能量最低的音框，讓剪接點落在安靜處，避免切到字。"""
    i = track.frame_at(t)
    w = max(1, int(round(window / track.hop)))
    lo, hi = max(0, i - w), min(len(track.db), i + w + 1)
    j = lo + int(np.argmin(track.db[lo:hi]))
    return track.time_of(j)
