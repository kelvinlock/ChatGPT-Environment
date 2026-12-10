import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def voiced_tone(sr: int, dur: float, f0: float = 140.0, amp: float = 0.3) -> np.ndarray:
    """類似人聲的有聲音（基頻＋諧波），讓 VAD 與有聲判斷都能偵測到。"""
    t = np.arange(int(sr * dur)) / sr
    x = sum((amp / k) * np.sin(2 * np.pi * f0 * k * t) for k in range(1, 6))
    env = np.minimum(1, np.minimum(t, dur - t) / 0.02)
    return (x * env).astype(np.float32)


def build_track(sr: int, layout: list[tuple[str, float]], noise: float = 0.003, seed: int = 0) -> np.ndarray:
    """layout：[("v", 秒) 有聲 | ("s", 秒) 靜音]，整段加一點底噪。"""
    rng = np.random.default_rng(seed)
    parts = [voiced_tone(sr, d) if kind == "v" else np.zeros(int(sr * d), np.float32) for kind, d in layout]
    x = np.concatenate(parts)
    return (x + rng.normal(0, noise, x.shape)).astype(np.float32)


@pytest.fixture
def tmp_data(tmp_path, monkeypatch):
    from fillerfix import config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "p.sqlite3")
    return tmp_path
