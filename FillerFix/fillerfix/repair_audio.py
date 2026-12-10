"""音訊修復：噪音指紋 → 舒適噪音 → 動態交叉淡入淡出。

剪接後的時間軸 = 片段0 + 過渡 + 片段1 + 過渡 + …
過渡區填入「舒適噪音」（依影片本身的底噪頻譜合成），片段邊緣與噪音以
10～30 ms 的升餘弦曲線交叉淡化，避免數位爆音與「真空感」。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

N_FFT = 1024


@dataclass
class NoiseProfile:
    magnitude: np.ndarray   # 每個頻率格的平均振幅（rfft，N_FFT 點）
    rms: float              # 底噪的 RMS
    sr: int


def _mono(x: np.ndarray) -> np.ndarray:
    return x if x.ndim == 1 else x.mean(axis=1)


def noise_fingerprint(audio: np.ndarray, sr: int, quiet_fraction: float = 0.15) -> NoiseProfile:
    """取能量最低的 15% 音框，平均其頻譜，作為背景噪音指紋。"""
    x = _mono(audio).astype(np.float64)
    hop = N_FFT // 2
    win = np.hanning(N_FFT)
    n = max(0, (len(x) - N_FFT) // hop + 1)
    if n == 0:
        return NoiseProfile(np.zeros(N_FFT // 2 + 1), 0.0, sr)
    frames = np.stack([x[i * hop:i * hop + N_FFT] for i in range(n)])
    rms = np.sqrt(np.mean(frames ** 2, axis=1))
    k = max(1, int(n * quiet_fraction))
    idx = np.argsort(rms)[:k]
    spec = np.abs(np.fft.rfft(frames[idx] * win, axis=1)).mean(axis=0)
    return NoiseProfile(spec, float(np.median(rms[idx])), sr)


def comfort_noise(profile: NoiseProfile, n_samples: int, channels: int, rng: np.random.Generator) -> np.ndarray:
    """以噪音指紋合成任意長度的舒適噪音（隨機相位＋重疊相加）。"""
    if n_samples <= 0:
        return np.zeros((0, channels), dtype=np.float32)
    hop = N_FFT // 2
    win = np.hanning(N_FFT)
    total = n_samples + N_FFT
    out = np.zeros(total)
    norm = np.zeros(total)
    for start in range(0, total - N_FFT + 1, hop):
        phase = rng.uniform(0, 2 * np.pi, profile.magnitude.shape)
        frame = np.fft.irfft(profile.magnitude * np.exp(1j * phase), n=N_FFT) * win
        out[start:start + N_FFT] += frame
        norm[start:start + N_FFT] += win ** 2
    out = out / np.maximum(norm, 1e-6)
    out = out[:n_samples]
    cur = np.sqrt(np.mean(out ** 2)) if out.size else 0.0
    if cur > 1e-12:
        out *= profile.rms / cur
    return np.repeat(out[:, None], channels, axis=1).astype(np.float32)


def _ramp(n: int) -> np.ndarray:
    """升餘弦淡入曲線（0 → 1）。"""
    if n <= 0:
        return np.zeros(0)
    return 0.5 - 0.5 * np.cos(np.linspace(0, np.pi, n))


def splice(audio: np.ndarray, sr: int, keeps: list[tuple[int, int]], gap_samples: int,
           crossfade_ms: float, profile: NoiseProfile | None, seed: int = 0) -> np.ndarray:
    """依保留區段（樣本索引）重組音訊；區段之間插入 gap_samples 長的舒適噪音過渡。

    輸出長度 = Σ(區段長度) + gap_samples × (區段數 − 1)，與影像時間軸一致。
    """
    x = audio if audio.ndim == 2 else audio[:, None]
    ch = x.shape[1]
    rng = np.random.default_rng(seed)
    seg_lens = [max(0, e - s) for s, e in keeps]
    n_out = sum(seg_lens) + gap_samples * max(0, len(keeps) - 1)
    out = np.zeros((n_out, ch), dtype=np.float32)
    cf = max(1, int(sr * crossfade_ms / 1000.0))

    pos = 0
    for k, (s, e) in enumerate(keeps):
        seg = x[s:e].astype(np.float32).copy()
        L = len(seg)
        f = min(cf, L // 2)
        if k > 0 and f > 0:
            seg[:f] *= _ramp(f)[:, None]
        if k < len(keeps) - 1 and f > 0:
            seg[L - f:] *= _ramp(f)[::-1, None]
        out[pos:pos + L] += seg
        pos += L
        if k < len(keeps) - 1:
            # 噪音床：覆蓋整個過渡區，並延伸 cf 進入前後片段，與片段邊緣交叉淡化
            a = max(0, pos - cf)
            b = min(n_out, pos + gap_samples + cf)
            if profile is not None and profile.rms > 0 and b > a:
                bed = comfort_noise(profile, b - a, ch, rng)
                env = np.ones(b - a)
                fi = min(cf, (b - a) // 2)
                env[:fi] = _ramp(fi)
                env[len(env) - fi:] = _ramp(fi)[::-1]
                out[a:b] += bed * env[:, None]
            pos += gap_samples
    out = np.clip(out, -1.0, 1.0)
    return out if audio.ndim == 2 else out[:, 0]


def click_score(audio: np.ndarray, sr: int, at_samples: list[int], radius_ms: float = 5.0) -> float:
    """剪接點附近一階差分的最大值 ÷ 全段中位數；愈大代表愈可能有爆音（供測試與評估）。"""
    x = _mono(audio)
    d = np.abs(np.diff(x))
    base = np.median(d) + 1e-9
    r = int(sr * radius_ms / 1000)
    peaks = [d[max(0, p - r):p + r].max() for p in at_samples if 0 < p < len(d)]
    return float(max(peaks) / base) if peaks else 0.0
