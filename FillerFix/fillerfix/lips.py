"""唇部特徵：MediaPipe Face Mesh（468 點）只取唇部關鍵點。

用途：
1. S_sync：剪掉一段後，前後兩格的唇型差距愈小，剪接愈自然 → 信心度愈高。
2. 挑剪接幀：在 ±N 格內找唇型最接近的一對影格，降低「嘴型跳變」。
"""
from __future__ import annotations

import urllib.request
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .config import DATA_DIR

# 外唇＋內唇關鍵點索引（MediaPipe Face Mesh）
LIP_IDX = [61, 146, 91, 181, 84, 17, 314, 405, 321, 375, 291, 185, 40, 39, 37, 0, 267, 269, 270, 409,
           78, 95, 88, 178, 87, 14, 317, 402, 318, 324, 308, 191, 80, 81, 82, 13, 312, 311, 310, 415]
EYE_L, EYE_R = 33, 263
UPPER_INNER, LOWER_INNER = 13, 14
TASK_URL = ("https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/"
            "face_landmarker.task")


@dataclass
class LipTrack:
    fps: float
    features: np.ndarray    # (frames, len(LIP_IDX)*2)，以雙眼距離正規化；無臉為 NaN
    openness: np.ndarray    # (frames,) 內唇張開程度

    @property
    def coverage(self) -> float:
        return float(np.mean(~np.isnan(self.openness))) if len(self.openness) else 0.0

    def distance(self, i: int, j: int) -> float:
        n = len(self.features)
        if not (0 <= i < n and 0 <= j < n):
            return float("nan")
        a, b = self.features[i], self.features[j]
        if np.isnan(a).any() or np.isnan(b).any():
            return float("nan")
        return float(np.linalg.norm(a - b) / np.sqrt(len(a)))


def _normalize(pts: np.ndarray) -> tuple[np.ndarray, float]:
    """pts: (468+, 2)。回傳唇部向量與張口度。"""
    scale = np.linalg.norm(pts[EYE_L] - pts[EYE_R]) + 1e-6
    center = pts[LIP_IDX].mean(axis=0)
    lip = (pts[LIP_IDX] - center) / scale
    openness = np.linalg.norm(pts[UPPER_INNER] - pts[LOWER_INNER]) / scale
    return lip.ravel(), float(openness)


def _make_detector():
    """優先使用舊版 solutions API；新版 mediapipe 只有 Tasks API 時，自動下載模型。"""
    import mediapipe as mp

    if hasattr(mp, "solutions") and hasattr(mp.solutions, "face_mesh"):
        fm = mp.solutions.face_mesh.FaceMesh(static_image_mode=False, max_num_faces=1, refine_landmarks=False,
                                             min_detection_confidence=0.5, min_tracking_confidence=0.5)

        def detect(rgb, ts_ms):
            res = fm.process(rgb)
            if not res.multi_face_landmarks:
                return None
            lm = res.multi_face_landmarks[0].landmark
            return np.array([[p.x, p.y] for p in lm])

        return detect, fm.close

    from mediapipe.tasks import python as mpt
    from mediapipe.tasks.python import vision

    model = DATA_DIR / "models" / "face_landmarker.task"
    if not model.exists():
        model.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(TASK_URL, model)
    # MediaPipe 的 C 函式庫無法開啟含中文的路徑，改以記憶體緩衝區載入模型
    opts = vision.FaceLandmarkerOptions(base_options=mpt.BaseOptions(model_asset_buffer=model.read_bytes()),
                                        running_mode=vision.RunningMode.VIDEO, num_faces=1)
    lm = vision.FaceLandmarker.create_from_options(opts)

    def detect(rgb, ts_ms):
        img = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
        res = lm.detect_for_video(img, ts_ms)
        if not res.face_landmarks:
            return None
        return np.array([[p.x, p.y] for p in res.face_landmarks[0]])

    return detect, lm.close


def analyze_lips(video_path: Path, fps: float, max_width: int = 640, progress=None) -> LipTrack | None:
    """逐格擷取唇部特徵；mediapipe 無法使用時回傳 None（系統改用預設 S_sync）。"""
    import cv2

    try:
        detect, close = _make_detector()
    except Exception:
        return None
    cap = cv2.VideoCapture(str(video_path))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    feats, opens = [], []
    i = 0
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            h, w = frame.shape[:2]
            if w > max_width:
                frame = cv2.resize(frame, (max_width, int(h * max_width / w)))
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            pts = detect(rgb, int(i * 1000 / fps))
            if pts is None:
                feats.append(np.full(len(LIP_IDX) * 2, np.nan))
                opens.append(np.nan)
            else:
                v, o = _normalize(pts * np.array([rgb.shape[1], rgb.shape[0]]))
                feats.append(v)
                opens.append(o)
            i += 1
            if progress and total and i % 30 == 0:
                progress(i / total)
    finally:
        cap.release()
        close()
    if not feats:
        return None
    return LipTrack(fps, np.array(feats), np.array(opens))


def sync_score(track: LipTrack | None, start: float, end: float) -> float:
    """剪掉 [start, end) 後，前後影格唇型越相近分數越高（0～1）。"""
    if track is None:
        return 0.8
    a = int(np.floor(start * track.fps)) - 1
    b = int(np.ceil(end * track.fps))
    d = track.distance(a, b)
    if np.isnan(d):
        return 0.6
    return float(np.exp(-d / 0.05))


def best_cut_frames(track: LipTrack | None, a: int, b: int, radius: int) -> tuple[int, int]:
    """在 a（保留段最後一格）與 b（下一段第一格）附近 ±radius 內，找唇型最接近的一對影格。"""
    if track is None or radius <= 0:
        return a, b
    best, best_d = (a, b), track.distance(a, b)
    for da in range(-radius, radius + 1):
        for db in range(-radius, radius + 1):
            i, j = a + da, b + db
            if j <= i + 1:
                continue
            d = track.distance(i, j)
            if not np.isnan(d) and (np.isnan(best_d) or d < best_d - 1e-4):
                best, best_d = (i, j), d
    return best
