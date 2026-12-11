"""端對端測試：合成一支 6.8 秒的影片（含一個「呃」與一段 2 秒長停頓），
跳過 Whisper（以 words_override 提供逐字稿），驗證分析 → 輸出的整條流程。"""
import json
import sys

import pytest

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


def test_providers_and_job_ownership(tmp_path):
    """素材提供者：新增後可選、上傳記下提供者、歷史依提供者篩選；舊任務缺資料時欄位為空。"""
    import json

    from fillerfix.jobs import JobManager
    from fillerfix.server import create_app

    mgr = JobManager(root=tmp_path / "jobs", store=ProfileStore(tmp_path / "p.db"))
    mgr.start_analysis = lambda job_id: None   # 只測歸屬，不跑 Whisper
    client = TestClient(create_app(mgr))

    r = client.post("/api/users", json={"name": "  測試甲  "})
    assert r.status_code == 200 and r.json() == {"name": "測試甲", "existed": False}
    assert client.post("/api/users", json={"name": "測試甲"}).json()["existed"] is True
    assert client.post("/api/users", json={"name": "代稱B"}).status_code == 200
    assert client.post("/api/users", json={"name": ""}).status_code == 400
    assert client.post("/api/users", json={"name": "a/b"}).status_code == 400
    assert client.post("/api/users", json={"name": "x" * 31}).status_code == 400
    assert set(client.get("/api/users").json()) >= {"測試甲", "代稱B"}

    a = client.post("/api/jobs", files={"file": ("a.wav", b"RIFF")}, data={"user": "測試甲"}).json()["id"]
    b = client.post("/api/jobs", files={"file": ("b.wav", b"RIFF")}, data={"user": "代稱B"}).json()["id"]
    assert client.post("/api/jobs", files={"file": ("c.wav", b"RIFF")}, data={"user": " "}).status_code == 400
    assert client.get(f"/api/jobs/{a}").json()["user"] == "測試甲"
    assert client.get(f"/api/jobs/{b}").json()["user"] == "代稱B"
    assert [j["id"] for j in client.get("/api/jobs", params={"user": "測試甲"}).json()] == [a]
    assert [j["id"] for j in client.get("/api/jobs", params={"user": "代稱B"}).json()] == [b]

    # 舊任務：status.json 沒有 user → 前端顯示「未記錄」，只出現在「全部提供者」
    sp = tmp_path / "jobs" / a / "status.json"
    st = json.loads(sp.read_text(encoding="utf-8")); st.pop("user"); sp.write_text(json.dumps(st), encoding="utf-8")
    assert client.get(f"/api/jobs/{a}").json().get("user") is None
    assert a in [j["id"] for j in client.get("/api/jobs").json()]
    assert a not in [j["id"] for j in client.get("/api/jobs", params={"user": "測試甲"}).json()]


# ---- 逐筆刪除：狀態檔（歷史紀錄）一定最後移除；失敗時保留紀錄並可重試 ----
def _done_job(mgr, name="同名.mp4"):
    import io

    jid = mgr.create(name, io.BytesIO(b"x" * 64), "測試")
    mgr._set(jid, state="done")
    mgr._mark(jid, None)
    for n in ("analysis.json", "preview.mp4", "corrected.mp4"):
        (mgr.root / jid / n).write_bytes(b"1")
    (mgr.root / jid / ".last_ok").mkdir()
    (mgr.root / jid / ".last_ok" / "corrected.mp4").write_bytes(b"1")
    return jid


def _mgr(tmp_path):
    from fillerfix.jobs import JobManager

    return JobManager(root=tmp_path / "jobs", store=ProfileStore(tmp_path / "p.db"))


def test_delete_same_name_only_target(tmp_path):
    mgr = _mgr(tmp_path)
    a, b = _done_job(mgr), _done_job(mgr)
    plan = mgr.delete_plan(a)
    assert {f["name"] for f in plan["files"]} >= {"status.json", "input.mp4", ".last_ok/corrected.mp4"}
    r = mgr.delete(a, plan["token"])
    assert r["ok"] and not (mgr.root / a).exists()
    assert (mgr.root / b / "input.mp4").exists() and [j["id"] for j in mgr.list()] == [b]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 檔案鎖定行為")
def test_delete_folder_in_use_keeps_record_and_retries(tmp_path):
    import subprocess
    import time as _t

    mgr = _mgr(tmp_path)
    a = _done_job(mgr)
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)"], cwd=mgr.root / a)
    _t.sleep(0.5)
    r = mgr.delete(a, mgr.delete_plan(a)["token"])
    assert not r["ok"] and r["failed"][0]["label"] == "任務資料夾"
    assert a in [j["id"] for j in mgr.list()]          # 紀錄沒有消失
    assert r["remaining"]["incomplete"] and [f["name"] for f in r["remaining"]["files"]] == ["status.json"]
    p.wait()
    r2 = mgr.delete(a, r["remaining"]["token"])
    assert r2["ok"] and not (mgr.root / a).exists() and a not in [j["id"] for j in mgr.list()]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 檔案鎖定行為")
def test_delete_locked_file_partial_then_retry(tmp_path):
    mgr = _mgr(tmp_path)
    a = _done_job(mgr)
    fh = open(mgr.root / a / "corrected.mp4", "rb")   # 模擬播放器仍開著修正版
    try:
        r = mgr.delete(a, mgr.delete_plan(a)["token"])
    finally:
        fh.close()
    assert not r["ok"] and a in [j["id"] for j in mgr.list()]
    left = sorted(f["name"] for f in r["remaining"]["files"])
    assert left == ["corrected.mp4", "status.json"]
    assert "其他程式使用" in r["failed"][0]["error"]
    assert mgr.describe(mgr.status(a))["delete_incomplete"]
    r2 = mgr.delete(a, r["remaining"]["token"])
    assert r2["ok"] and not (mgr.root / a).exists()


def test_delete_any_time_removes_whole_folder(tmp_path):
    """從歷史紀錄直接刪除：確認後才出現的檔案（例如操作紀錄）也一併刪除，不再因清單變動而中止。"""
    mgr = _mgr(tmp_path)
    a = _done_job(mgr)
    plan = mgr.delete_plan(a)
    assert plan["deletable"] and plan["total_size"] > 0
    (mgr.root / a / "events.jsonl").write_text("{}\n", encoding="utf-8")   # 確認後才寫入
    (mgr.root / a / "evaluations").mkdir()
    (mgr.root / a / "evaluations" / "v1.json").write_text("{}", encoding="utf-8")
    r = mgr.delete(a, plan["token"])
    assert r["ok"] and not (mgr.root / a).exists() and mgr.list() == []
    # 不帶 token 也能刪
    b = _done_job(mgr)
    assert mgr.delete(b)["ok"] and not (mgr.root / b).exists()


def test_delete_cancels_running_work(tmp_path):
    """處理中的任務：刪除會要求背景工作停止（下一次回報進度時），停止後刪除整個資料夾。"""
    import threading
    import time as _t

    from fillerfix.jobs import Cancelled

    mgr = _mgr(tmp_path)
    a = _done_job(mgr)
    mgr._mark(a, "render"); mgr._set(a, state="rendering")
    stopped = []

    def worker():   # 模擬輸出中的背景工作：持續回報進度
        cb = mgr._progress(a, lambda stage, f: mgr._set(a, stage=stage, progress=f))
        try:
            while True:
                cb("重組影格與過渡", 0.5)
                _t.sleep(0.05)
        except Cancelled:
            stopped.append(True)
        finally:
            mgr._finish(a)

    threading.Thread(target=worker, daemon=True).start()
    _t.sleep(0.2)
    assert mgr.describe(mgr.status(a))["deletable"]
    r = mgr.delete(a)
    assert stopped and r["ok"] and not (mgr.root / a).exists()


def test_delete_pending_then_worker_finishes(tmp_path):
    """背景工作一時停不下來：先回報 pending，工作結束後由背景自動完成刪除；期間不能寫入新檔案。"""
    from fillerfix.jobs import JobBusy

    mgr = _mgr(tmp_path)
    mgr.cancel_wait = 0.2
    a = _done_job(mgr)
    mgr._mark(a, "evaluate")
    r = mgr.delete(a)
    assert r["pending"] and not r["ok"] and (mgr.root / a).exists()
    d = mgr.describe(mgr.status(a))
    assert d["busy"] == "evaluate" and not d["interrupted"] and not d["deletable"]   # 顯示為刪除中，不能重複送出
    mgr._set(a, stage="不應寫入")   # 已要求刪除：狀態檔不再更新
    assert mgr.status(a).get("stage") != "不應寫入"
    mgr._finish(a)                  # 背景工作結束
    assert not (mgr.root / a).exists() and mgr.list() == []
    # 刪除中不接受操作紀錄寫入
    b = _done_job(mgr)
    mgr._mark(b, "delete")
    with pytest.raises(JobBusy):
        mgr.append_events(b, [{"t": 1}])
    with pytest.raises(JobBusy):
        mgr.delete(b)
    mgr._mark(b, None)


def test_delete_queued_job_leaves_queue(tmp_path):
    """排隊中的任務刪除後直接移出佇列，不必等前面的分析。"""
    import io

    mgr = _mgr(tmp_path)
    jid = mgr.create("q.mp4", io.BytesIO(b"x"), "測試")
    mgr._mark(jid, "analyze")
    with mgr._guard:
        mgr._pending.append(jid)
    r = mgr.delete(jid)
    assert r["ok"] and jid not in mgr._pending and not (mgr.root / jid).exists()


def test_media_served_without_holding_file(tmp_path):
    """播放用檔案逐塊開關：支援 Range，且傳送途中檔案可以被刪除（Windows 不再被播放中的影片鎖住）。"""
    from fastapi.testclient import TestClient

    from fillerfix.server import create_app

    mgr = _mgr(tmp_path)
    a = _done_job(mgr)
    data = bytes(range(256)) * 4096   # 1 MB
    (mgr.root / a / "preview.mp4").write_bytes(data)
    c = TestClient(create_app(mgr))
    r = c.get(f"/api/jobs/{a}/files/preview.mp4", headers={"Range": "bytes=100-199"})
    assert r.status_code == 206 and r.content == data[100:200] and r.headers["content-range"] == f"bytes 100-199/{len(data)}"
    r = c.get(f"/api/jobs/{a}/files/preview.mp4")
    assert r.status_code == 200 and r.content == data and r.headers["accept-ranges"] == "bytes"
    assert c.get(f"/api/jobs/{a}/files/preview.mp4", headers={"Range": "bytes=-10"}).content == data[-10:]
    assert c.get(f"/api/jobs/{a}/files/preview.mp4", headers={"Range": f"bytes={len(data)}-"}).status_code == 416
    r = c.post(f"/api/jobs/{a}/delete", json={})
    assert r.json()["ok"] and not (mgr.root / a).exists()


def test_analysis_queue_fifo_and_failure_isolated(tmp_path, monkeypatch):
    """多檔：依加入順序逐一分析；中間一部失敗，後面的仍繼續；各自保留加入當時的提供者。"""
    import io
    import threading
    import time as _t

    from fillerfix import pipeline

    order, running, overlap = [], [0], []
    gate = threading.Event()

    def fake_analyze(d, inp, user, settings, progress=None, store=None, display_name=None, **kw):
        running[0] += 1
        overlap.append(running[0])
        order.append((display_name, user))
        gate.wait(5)
        _t.sleep(0.05)
        running[0] -= 1
        if display_name == "b.mp4":
            raise RuntimeError("Invalid data found when processing input")

    monkeypatch.setattr(pipeline, "analyze", fake_analyze)
    mgr = _mgr(tmp_path)
    ids = []
    for name, user in (("a.mp4", "甲"), ("b.mp4", "甲"), ("c.mp4", "乙"), ("d.mp4", "乙")):
        jid = mgr.create(name, io.BytesIO(b"x"), user)
        mgr.start_analysis(jid)
        ids.append(jid)
    _t.sleep(0.2)
    st = [mgr.describe(mgr.status(j)) for j in ids]
    assert st[3]["state"] == "queued" and st[3]["queue_ahead"] == 3 and st[3]["deletable"]   # 排隊中也能直接刪除
    gate.set()
    end = _t.time() + 10
    while _t.time() < end and any(mgr.busy(j) for j in ids):
        _t.sleep(0.05)
    assert order == [("a.mp4", "甲"), ("b.mp4", "甲"), ("c.mp4", "乙"), ("d.mp4", "乙")]
    assert max(overlap) == 1   # 同時只分析一部
    states = [mgr.status(j)["state"] for j in ids]
    assert states == ["ready", "error", "ready", "ready"]
    assert [mgr.status(j)["user"] for j in ids] == ["甲", "甲", "乙", "乙"]
