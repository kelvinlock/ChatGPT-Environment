"""端對端測試：合成一支 6.8 秒的影片（含一個「呃」與一段 2 秒長停頓），
跳過 Whisper（以 words_override 提供逐字稿），驗證分析 → 輸出的整條流程。"""
import json

import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient

from conftest import build_track
from fillerfix import media
from fillerfix.config import Settings
from fillerfix.pipeline import analyze, render
from fillerfix.profile import ProfileStore

FPS = 25
LAYOUT = [("s", 0.3), ("v", 1.2), ("s", 0.2), ("v", 0.4), ("s", 0.2), ("v", 1.2), ("s", 2.0), ("v", 1.0), ("s", 0.3)]
WORDS = [
    {"text": "大家好，", "start": 0.3, "end": 1.5, "prob": 0.95},
    {"text": "呃", "start": 1.7, "end": 2.1, "prob": 0.9},
    {"text": "今天我們，", "start": 2.3, "end": 3.5, "prob": 0.95},
    {"text": "謝謝。", "start": 5.5, "end": 6.5, "prob": 0.95},
]


def make_video(path, tmp):
    import cv2

    sr = 48_000
    audio = build_track(sr, LAYOUT)
    dur = len(audio) / sr
    wav = tmp / "a.wav"
    sf.write(str(wav), audio, sr)
    silent = tmp / "v.mp4"
    w = cv2.VideoWriter(str(silent), cv2.VideoWriter_fourcc(*"mp4v"), FPS, (320, 240))
    for i in range(int(round(dur * FPS))):
        f = np.full((240, 320, 3), 40, np.uint8)
        cv2.circle(f, (40 + i * 2 % 240, 120), 30, (0, 180, 255), -1)
        w.write(f)
    w.release()
    media.run_ffmpeg(["-i", str(silent), "-i", str(wav), "-c:v", "libx264", "-pix_fmt", "yuv420p",
                      "-c:a", "aac", "-shortest", str(path)])
    return dur


def test_analyze_and_render(tmp_path):
    job = tmp_path / "job1"
    job.mkdir()
    dur = make_video(job / "input.mp4", tmp_path)
    store = ProfileStore(tmp_path / "p.db")
    s = Settings()

    result = analyze(job, job / "input.mp4", "測試者", s, store=store, words_override=WORDS)
    edits = {e["term"]: e for e in result["edits"]}
    assert "呃" in edits and edits["呃"]["tier"] == "auto"
    pauses = [e for e in result["edits"] if e["type"] == "pause"]
    assert len(pauses) == 1 and abs(pauses[0]["end"] - pauses[0]["start"] - 2.0) < 0.1
    assert result["metrics"]["filler_count"] == 1
    assert (job / "report.pdf").stat().st_size > 10_000

    summary = render(job, None, s, store=store)
    out = job / "corrected.mp4"
    assert out.exists()
    info = media.probe(out)
    expected = dur - 0.4 - 1.5 + 2 * s.gap_frames / FPS
    assert abs(summary["output_duration"] - expected) < 0.25
    assert abs(info.frame_count / info.fps - summary["output_duration"]) < 0.1
    a, sr = sf.read(str(job / "corrected.wav"))
    assert abs(len(a) / sr - summary["output_duration"]) < 0.02

    # 回饋到個人檔案（同一工作重複輸出不重複計數）
    render(job, None, s, store=store)
    st = {r["term"]: r for r in store.stats("測試者")}
    assert st["呃"]["accepted"] == 1

    # 對照組：直接剪
    b = render(job, None, s, variant="baseline", store=store)
    assert (job / b["output"]).exists()


def test_server_endpoints(tmp_path):
    from fillerfix.jobs import JobManager
    from fillerfix.server import create_app

    mgr = JobManager(root=tmp_path / "jobs", store=ProfileStore(tmp_path / "p.db"))
    client = TestClient(create_app(mgr))
    assert client.get("/").status_code == 200
    r = client.post("/api/users/小明/terms", json={"term": "對不對"})
    assert r.status_code == 200
    prof = client.get("/api/users/小明/profile").json()
    assert prof["terms"][0]["term"] == "對不對"
    assert client.post("/api/jobs", files={"file": ("x.exe", b"1")}, data={"user": "小明"}).status_code == 400
    assert client.get("/api/jobs/nope").status_code == 404
    assert client.get("/api/jobs/x/files/../../secret").status_code == 404
