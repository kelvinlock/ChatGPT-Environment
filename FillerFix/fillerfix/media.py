"""影音前處理：以 FFmpeg 分離音軌、轉檔與最後封裝。"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf


def ffmpeg_exe() -> str:
    """回傳 FFmpeg 執行檔路徑（imageio-ffmpeg 內建，不需另外安裝）。"""
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def run_ffmpeg(args: list[str]) -> None:
    cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg 執行失敗：{proc.stderr.strip()}")


@dataclass
class MediaInfo:
    path: Path
    has_video: bool
    fps: float
    frame_count: int
    width: int
    height: int
    duration: float


def probe(path: Path) -> MediaInfo:
    """讀取影片資訊；純音檔時 has_video=False。"""
    import cv2

    path = Path(path)
    has_video, fps, frames, w, h = False, 0.0, 0, 0, 0
    if path.suffix.lower() not in {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".aac"}:
        cap = cv2.VideoCapture(str(path))
        if cap.isOpened():
            fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
            frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
            h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
            ok, _ = cap.read()
            has_video = bool(ok and fps > 0 and w > 0)
        cap.release()
    duration = frames / fps if has_video else 0.0
    return MediaInfo(path, has_video, fps, frames, w, h, duration)


def extract_audio(src: Path, dst: Path, sample_rate: int, mono: bool = True) -> tuple[np.ndarray, int]:
    """抽出音軌並重新取樣；回傳 float32 波形（mono 為 1 維，否則為 (n, ch)）。"""
    dst = Path(dst)
    args = ["-i", str(src), "-vn", "-ar", str(sample_rate)]
    if mono:
        args += ["-ac", "1"]
    args += ["-c:a", "pcm_s16le", str(dst)]
    run_ffmpeg(args)
    audio, sr = sf.read(str(dst), dtype="float32", always_2d=False)
    return audio, sr


def normalize_loudness(audio: np.ndarray, target_peak: float = 0.9) -> np.ndarray:
    """簡單峰值歸一化，只用於分析用的 16 kHz 音訊。"""
    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    if peak < 1e-6:
        return audio
    return (audio * (target_peak / peak)).astype(np.float32)


def mux(video_path: Path, audio_path: Path, dst: Path) -> None:
    """把處理後的影像與音訊封裝成 MP4（H.264 + AAC）。"""
    run_ffmpeg([
        "-i", str(video_path), "-i", str(audio_path),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", str(dst),
    ])


def encode_audio(wav_path: Path, dst: Path) -> None:
    """純音檔輸入時，輸出為 M4A。"""
    run_ffmpeg(["-i", str(wav_path), "-c:a", "aac", "-b:a", "192k", str(dst)])


def to_browser_mp4(src: Path, dst: Path) -> None:
    """轉成瀏覽器可播放的 MP4，供審核介面比對原始影片。"""
    run_ffmpeg([
        "-i", str(src), "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(dst),
    ])
