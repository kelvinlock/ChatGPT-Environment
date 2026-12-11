"""語音辨識：faster-whisper（Whisper large-v3）＋字詞級時間戳。

中文的 Whisper「詞」通常是 1～數個字，因此這裡把結果攤平成「逐字時間軸」，
後續的贅詞比對都在逐字序列上進行。
"""
from __future__ import annotations

import os
import re
import sys
import threading
from dataclasses import dataclass, asdict
from pathlib import Path

import numpy as np

from .config import ASR_INITIAL_PROMPT, Settings

PUNCT = set("，。！？、；：,.!?;:…—「」『』（）()\"' ")
_model_cache: dict[tuple, object] = {}
_lock = threading.Lock()


@dataclass
class Word:
    text: str
    start: float
    end: float
    prob: float


@dataclass
class Char:
    ch: str
    start: float
    end: float
    prob: float
    word_index: int
    boundary_after: bool  # 這個字後面是標點或分段（子句邊界）


def _register_cuda_dlls() -> None:
    """Windows：把 pip 安裝的 cuBLAS / cuDNN DLL 目錄加入搜尋路徑。"""
    if sys.platform != "win32":
        return
    site = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
    for sub in ("cublas", "cudnn", "cuda_nvrtc"):
        d = site / sub / "bin"
        if d.is_dir():
            os.add_dll_directory(str(d))
            os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")


def _cuda_usable() -> bool:
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() <= 0:
            return False
    except Exception:
        return False
    if sys.platform == "win32":
        site = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
        has_cublas = any((site / "cublas" / "bin").glob("cublas64_*.dll"))
        has_cudnn = any((site / "cudnn" / "bin").glob("cudnn*64_9.dll"))
        return has_cublas and has_cudnn
    return True


def cuda_status() -> str:
    """說明為什麼用不到 GPU（供終端機與錯誤訊息顯示）。"""
    try:
        import ctranslate2
    except Exception as e:   # pragma: no cover
        return f"無法載入 CTranslate2：{e}"
    try:
        n = ctranslate2.get_cuda_device_count()
    except Exception as e:
        return f"CTranslate2 無法初始化 CUDA：{e}"
    if n <= 0:
        try:
            ctranslate2.get_supported_compute_types("cuda")
        except Exception as e:
            return f"找不到可用的 NVIDIA CUDA 顯示卡（{e}）"
        return "找不到可用的 NVIDIA CUDA 顯示卡"
    if sys.platform == "win32" and not _cuda_usable():
        return "有 NVIDIA 顯示卡，但缺少 cuBLAS／cuDNN 9（pip install nvidia-cublas-cu12 nvidia-cudnn-cu12）"
    return "可使用 CUDA"


def cpu_threads(settings: Settings) -> int:
    """CPU 推論執行緒數。faster-whisper 預設只用 4 條；改用實體核心數（同時多執行緒 SMT 的邏輯核心不計）。"""
    n = int(getattr(settings, "asr_cpu_threads", 0) or 0)
    if n > 0:
        return n
    logical = os.cpu_count() or 4
    return max(4, logical // 2 if logical >= 8 else logical)


def resolve_device(settings: Settings) -> tuple[str, str]:
    _register_cuda_dlls()
    device = settings.asr_device
    if device == "auto":
        device = "cuda" if _cuda_usable() else "cpu"
    compute = settings.asr_compute_type
    if compute == "auto":
        compute = "int8_float16" if device == "cuda" else "int8"
    return device, compute


def load_model(settings: Settings):
    from faster_whisper import WhisperModel

    device, compute = resolve_device(settings)
    threads = cpu_threads(settings) if device == "cpu" else 0
    key = (settings.asr_model, device, compute, threads)
    with _lock:
        if key not in _model_cache:
            # 同一個伺服器行程內只載入一次；換設定才另外載入
            _model_cache[key] = WhisperModel(settings.asr_model, device=device, compute_type=compute,
                                             cpu_threads=threads)
    return _model_cache[key]


def is_loaded(settings: Settings) -> bool:
    device, compute = resolve_device(settings)
    threads = cpu_threads(settings) if device == "cpu" else 0
    return (settings.asr_model, device, compute, threads) in _model_cache


def _to_traditional():
    try:
        from opencc import OpenCC

        cc = OpenCC("s2tw")
        return cc.convert
    except Exception:
        return lambda s: s


def transcribe(audio_16k: np.ndarray, settings: Settings, progress=None) -> tuple[list[Word], list[dict]]:
    """回傳 (字詞列表, 句段列表)。句段供逐字稿顯示。"""
    model = load_model(settings)
    convert = _to_traditional()
    segments, info = model.transcribe(
        audio_16k,
        language=settings.language,
        word_timestamps=True,
        initial_prompt=ASR_INITIAL_PROMPT,
        condition_on_previous_text=False,
        vad_filter=False,          # 不讓 VAD 把短促的「嗯」切掉
        beam_size=5,
        temperature=0.0,
    )
    words: list[Word] = []
    segs: list[dict] = []
    total = max(info.duration, 1e-6)
    for seg in segments:
        seg_words = []
        for w in seg.words or []:
            text = convert(w.word.strip())
            if not text:
                continue
            word = Word(text, float(w.start), float(w.end), float(w.probability))
            words.append(word)
            seg_words.append(word)
        if seg_words:
            # 句段結尾視為子句邊界：在最後一個字詞後補標點
            if seg_words[-1].text[-1] not in PUNCT:
                seg_words[-1].text += "，"
            segs.append({"start": float(seg.start), "end": float(seg.end), "text": convert(seg.text.strip())})
        if progress:
            progress(min(0.99, float(seg.end) / total))
    return words, segs


def to_chars(words: list[Word]) -> list[Char]:
    """把字詞攤平成逐字時間軸（字詞時間平均分給每個字）。"""
    chars: list[Char] = []
    for wi, w in enumerate(words):
        core = [c for c in w.text if c not in PUNCT]
        trailing_punct = bool(w.text) and w.text[-1] in PUNCT
        n = len(core)
        if n == 0:
            if chars:
                chars[-1].boundary_after = True
            continue
        dur = max(w.end - w.start, 1e-3)
        for i, c in enumerate(core):
            s = w.start + dur * i / n
            e = w.start + dur * (i + 1) / n
            chars.append(Char(c, s, e, w.prob, wi, False))
        if trailing_punct or re.search(r"[，。！？、；：,.!?;:]", w.text):
            chars[-1].boundary_after = True
    return chars


def words_to_dict(words: list[Word]) -> list[dict]:
    return [asdict(w) for w in words]


def words_from_dict(items: list[dict]) -> list[Word]:
    return [Word(**d) for d in items]
