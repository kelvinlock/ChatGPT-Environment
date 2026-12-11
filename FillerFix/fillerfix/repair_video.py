"""影像修復：依保留區段重組影格，剪接處以過渡影格平滑銜接。

過渡方式：
- dissolve：交叉溶接（MVP，最穩定）
- flow：光流補幀（Farneback 雙向光流，往中間時刻變形後混合，降低嘴型跳變）
- cut：直接剪接（對照組，用於主觀評估「直接剪」版本）
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

WATERMARK_TEXT = "AI 修補技術輔助生成"


def _font_path() -> str | None:
    for p in (r"C:\Windows\Fonts\msjh.ttc", r"C:\Windows\Fonts\msjhl.ttc", r"C:\Windows\Fonts\mingliu.ttc",
              "/System/Library/Fonts/PingFang.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
        if Path(p).exists():
            return p
    return None


def make_watermark(width: int, height: int) -> tuple[np.ndarray, np.ndarray] | None:
    """產生右下角半透明標註（BGR 影像與 alpha），供每一格疊加。"""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return None
    size = max(14, height // 36)
    fp = _font_path()
    font = ImageFont.truetype(fp, size) if fp else ImageFont.load_default()
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    bbox = d.textbbox((0, 0), WATERMARK_TEXT, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad = size // 2
    x, y = width - tw - pad * 3, height - th - pad * 3
    d.rounded_rectangle((x - pad, y - pad, x + tw + pad, y + th + pad * 1.4), radius=pad, fill=(0, 0, 0, 110))
    d.text((x, y - bbox[1]), WATERMARK_TEXT, font=font, fill=(255, 255, 255, 220))
    arr = np.array(img)
    bgr = arr[:, :, 2::-1].astype(np.float32)
    alpha = (arr[:, :, 3:4].astype(np.float32)) / 255.0
    return bgr, alpha


def _wm_roi(wm) -> tuple[slice, slice, np.ndarray, np.ndarray] | None:
    """只保留標註實際有覆蓋（alpha > 0）的矩形；其他像素 alpha = 0，混合後與原影格完全相同。"""
    if wm is None:
        return None
    bgr, alpha = wm
    ys, xs = np.nonzero(alpha[:, :, 0] > 0)
    if ys.size == 0:
        return None
    sy, sx = slice(int(ys.min()), int(ys.max()) + 1), slice(int(xs.min()), int(xs.max()) + 1)
    return sy, sx, bgr[sy, sx], alpha[sy, sx]


def _apply_wm(frame: np.ndarray, roi) -> np.ndarray:
    """roi 為 _wm_roi() 的結果。只在標註範圍內做浮點混合（逐格全畫面混合是輸出最慢的一步）。"""
    if roi is None:
        return frame
    sy, sx, bgr, alpha = roi
    out = frame.copy()
    out[sy, sx] = (frame[sy, sx].astype(np.float32) * (1 - alpha) + bgr * alpha).astype(np.uint8)
    return out


def dissolve(a: np.ndarray, b: np.ndarray, k: int) -> list[np.ndarray]:
    out = []
    for m in range(k):
        t = (m + 1) / (k + 1)
        out.append((a.astype(np.float32) * (1 - t) + b.astype(np.float32) * t).astype(np.uint8))
    return out


def flow_interpolate(a: np.ndarray, b: np.ndarray, k: int) -> list[np.ndarray]:
    """雙向光流補幀：A 往前推 t、B 往回推 (1−t)，再依 t 混合。"""
    import cv2

    h, w = a.shape[:2]
    scale = min(1.0, 480 / max(h, w))
    sa = cv2.resize(cv2.cvtColor(a, cv2.COLOR_BGR2GRAY), None, fx=scale, fy=scale)
    sb = cv2.resize(cv2.cvtColor(b, cv2.COLOR_BGR2GRAY), None, fx=scale, fy=scale)
    params = dict(pyr_scale=0.5, levels=4, winsize=21, iterations=3, poly_n=5, poly_sigma=1.1, flags=0)
    f_ab = cv2.calcOpticalFlowFarneback(sa, sb, None, **params)
    f_ba = cv2.calcOpticalFlowFarneback(sb, sa, None, **params)
    f_ab = cv2.resize(f_ab, (w, h)) / scale
    f_ba = cv2.resize(f_ba, (w, h)) / scale
    gx, gy = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    out = []
    for m in range(k):
        t = (m + 1) / (k + 1)
        # 反向映射近似：中間影格的像素從 A 取 (x − t·F_ab)、從 B 取 (x − (1−t)·F_ba)
        wa = cv2.remap(a, gx - t * f_ab[..., 0], gy - t * f_ab[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
        wb = cv2.remap(b, gx - (1 - t) * f_ba[..., 0], gy - (1 - t) * f_ba[..., 1], cv2.INTER_LINEAR,
                       borderMode=cv2.BORDER_REFLECT)
        out.append((wa.astype(np.float32) * (1 - t) + wb.astype(np.float32) * t).astype(np.uint8))
    return out


def render_video(src: Path, dst: Path, keeps: list[tuple[int, int]], gap_frames: int, transition: str,
                 fps: float, watermark: bool = True, progress=None) -> int:
    """keeps：保留的影格區間 [起, 迄)。回傳輸出影格數。輸出為無音軌影片，之後再與音訊封裝。"""
    import cv2

    cap = cv2.VideoCapture(str(src))
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    writer = cv2.VideoWriter(str(dst), cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
    wm = _wm_roi(make_watermark(w, h)) if watermark else None

    keep_idx = 0
    last_frame = None          # 上一段的最後一格（等待下一段第一格以產生過渡）
    pending_transition = False
    written = 0
    i = 0
    while keep_idx < len(keeps):
        ok, frame = cap.read()
        if not ok:
            break
        s, e = keeps[keep_idx]
        if i >= s:
            if pending_transition and last_frame is not None:
                if transition == "flow":
                    mids = flow_interpolate(last_frame, frame, gap_frames)
                elif transition == "cut":
                    mids = [last_frame] * gap_frames   # 對照組：停在上一格（等同直接剪 + 補時長）
                else:
                    mids = dissolve(last_frame, frame, gap_frames)
                for m in mids:
                    writer.write(_apply_wm(m, wm))
                    written += 1
                pending_transition = False
            writer.write(_apply_wm(frame, wm))
            written += 1
            if i == e - 1:
                last_frame = frame
                keep_idx += 1
                pending_transition = keep_idx < len(keeps)
        i += 1
        if progress and total and i % 30 == 0:
            progress(min(1.0, i / total))
    cap.release()
    writer.release()
    return written
