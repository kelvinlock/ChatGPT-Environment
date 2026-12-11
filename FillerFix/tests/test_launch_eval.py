"""修正版評估（版本連結、重新輸出後顯示尚未評估）與啟動程式（就緒後才開瀏覽器）。"""
import http.server
import json
import socket
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

from fillerfix.profile import ProfileStore
from test_e2e import WORDS, make_video

# 修正版（刪掉「呃」、長停頓縮短）的逐字稿：跳過 Whisper
WORDS_CORRECTED = [
    {"text": "大家好，", "start": 0.3, "end": 1.5, "prob": 0.95},
    {"text": "今天我們，", "start": 1.8, "end": 3.0, "prob": 0.95},
    {"text": "謝謝。", "start": 3.6, "end": 4.6, "prob": 0.95},
]


def _wait(mgr, job_id, timeout=120):
    t0 = time.time()
    while mgr.busy(job_id):
        assert time.time() - t0 < timeout, "背景工作逾時"
        time.sleep(0.1)


@pytest.fixture
def done_job(tmp_path):
    from fillerfix.jobs import JobManager
    from fillerfix.pipeline import analyze

    store = ProfileStore(tmp_path / "p.db")
    mgr = JobManager(root=tmp_path / "jobs", store=store)
    src = tmp_path / "src.mp4"
    make_video(src, tmp_path)
    with open(src, "rb") as f:
        job_id = mgr.create("示範.mp4", f, "測試者")
    d = mgr.dir(job_id)
    analyze(d, d / "input.mp4", "測試者", mgr.settings, store=store, words_override=WORDS, display_name="示範.mp4")
    mgr._set(job_id, state="ready")
    mgr._mark(job_id, None)
    return mgr, job_id


def test_evaluation_linked_to_output_version(done_job, monkeypatch):
    mgr, job_id = done_job
    d = mgr.dir(job_id)
    client = TestClient(__import__("fillerfix.server", fromlist=["create_app"]).create_app(mgr))

    # 尚未輸出：不能評估
    r = client.post(f"/api/jobs/{job_id}/evaluate", json={})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "no_output"

    analysis = json.loads((d / "analysis.json").read_text(encoding="utf-8"))
    assert "profile_snapshot" in analysis   # 評估時沿用分析當時的個人詞庫

    mgr.start_render(job_id, None)
    _wait(mgr, job_id)
    rs1 = client.get(f"/api/jobs/{job_id}/render-state").json()
    assert rs1["output"] == "corrected.mp4" and rs1["version"] and rs1["evaluation"] is None

    history_before = mgr.store.history("測試者")
    stats_before = mgr.store.stats("測試者")

    # 評估：以相同規則重新分析實際輸出檔
    v = mgr.start_evaluation(job_id, rs1["version"], words_override=WORDS_CORRECTED)
    assert v == rs1["version"]
    assert client.post(f"/api/jobs/{job_id}/render", json={}).status_code in (200, 409)   # 評估中不能重新輸出（或已完成）
    _wait(mgr, job_id)
    rs1b = client.get(f"/api/jobs/{job_id}/render-state").json()
    ev = rs1b["evaluation"]
    assert ev is not None, client.get(f"/api/jobs/{job_id}").json()
    assert ev["version"] == rs1["version"] and ev["output"] == "corrected.mp4"
    assert ev["original"]["P"] == analysis["metrics"]["P"]
    assert ev["original"]["filler_count"] == 1 and ev["corrected"]["filler_count"] == 0
    assert ev["corrected"]["long_pause_count"] == 0
    assert ev["corrected"]["P"] > ev["original"]["P"]
    assert ev["delta"]["P"] == pytest.approx(ev["corrected"]["P"] - ev["original"]["P"], abs=0.01)
    assert ev["corrected"]["duration"] < ev["original"]["duration"]
    assert (d / "evaluations" / f"{rs1['version']}.json").exists()
    assert not (d / "_eval_work").exists()   # 暫存檔已清掉
    # 評估不影響個人慣用語統計與歷次分數
    assert mgr.store.history("測試者") == history_before
    assert mgr.store.stats("測試者") == stats_before

    # 重新整理（新的 JobManager 讀同一份資料）仍看得到
    from fillerfix.jobs import JobManager

    mgr2 = JobManager(root=mgr.root, store=mgr.store)
    assert mgr2.render_state(job_id)["evaluation"]["corrected"]["P"] == ev["corrected"]["P"]

    # 再次輸出：新版本顯示尚未評估，舊版分數不會沿用
    mgr.start_render(job_id, {e: False for e in rs1["record"]["decisions"]})
    _wait(mgr, job_id)
    rs2 = client.get(f"/api/jobs/{job_id}/render-state").json()
    assert rs2["version"] != rs1["version"]
    assert rs2["evaluation"] is None and rs2["eval"] is None
    assert not (d / "evaluations" / f"{rs1['version']}.json").exists()

    # 前端拿舊版本要求評估：拒絕
    r = client.post(f"/api/jobs/{job_id}/evaluate", json={"version": rs1["version"]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "stale"

    mgr.start_evaluation(job_id, rs2["version"], words_override=WORDS)   # 這版沒有刪任何東西
    _wait(mgr, job_id)
    ev2 = mgr.render_state(job_id)["evaluation"]
    assert ev2["version"] == rs2["version"] and ev2["corrected"]["filler_count"] == 1


def test_failed_rerender_keeps_old_version_and_evaluation(done_job, monkeypatch):
    from fillerfix import pipeline

    mgr, job_id = done_job
    mgr.start_render(job_id, None)
    _wait(mgr, job_id)
    v1 = mgr.render_state(job_id)["version"]
    mgr.start_evaluation(job_id, v1, words_override=WORDS_CORRECTED)
    _wait(mgr, job_id)
    assert mgr.render_state(job_id)["evaluation"]["version"] == v1

    def boom(*a, **k):
        (mgr.dir(job_id) / "corrected.mp4").write_bytes(b"partial")
        raise RuntimeError("模擬輸出失敗")

    monkeypatch.setattr(pipeline, "render", boom)
    mgr.start_render(job_id, None)
    _wait(mgr, job_id)
    rs = mgr.render_state(job_id)
    assert rs["version"] == v1 and rs["evaluation"]["version"] == v1   # 還原後仍是同一個檔案與評估


def test_evaluation_rejected_if_file_replaced(done_job):
    mgr, job_id = done_job
    mgr.start_render(job_id, None)
    _wait(mgr, job_id)
    v1 = mgr.render_state(job_id)["version"]
    mgr.start_evaluation(job_id, v1, words_override=WORDS_CORRECTED)
    _wait(mgr, job_id)
    out = mgr.dir(job_id) / "corrected.mp4"
    out.write_bytes(out.read_bytes() + b"\0")   # 檔案被換掉：評估不再對應
    assert mgr.render_state(job_id)["evaluation"] is None


def test_evaluation_failure_and_interrupt_reported(done_job, monkeypatch):
    from fillerfix import pipeline

    mgr, job_id = done_job
    mgr.start_render(job_id, None)
    _wait(mgr, job_id)
    monkeypatch.setattr(pipeline, "rescore_output", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("壞掉")))
    mgr.start_evaluation(job_id)
    _wait(mgr, job_id)
    rs = mgr.render_state(job_id)
    assert rs["evaluation"] is None and rs["eval"]["state"] == "error" and "壞掉" in rs["eval"]["error"]
    # 伺服器在評估途中重新啟動：顯示中斷，而不是一直評估中
    mgr._set(job_id, eval={"version": rs["version"], "state": "running", "stage": "x", "progress": 0.3, "error": None})
    rs = mgr.render_state(job_id)
    assert rs["eval"]["state"] == "error" and "中斷" in rs["eval"]["error"]


# ---------------- 啟動程式 ----------------
def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_health_endpoint(tmp_path):
    from fillerfix.jobs import JobManager
    from fillerfix.server import create_app

    c = TestClient(create_app(JobManager(root=tmp_path / "jobs", store=ProfileStore(tmp_path / "p.db"))))
    assert c.get("/api/health").json()["app"] == "FillerFix"


def test_probe_states():
    from fillerfix.launcher import probe

    port = _free_port()
    assert probe(f"http://127.0.0.1:{port}")[0] == "down"

    class Other(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<html>some other app</html>")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Other)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert probe(f"http://127.0.0.1:{srv.server_port}")[0] == "other"
    finally:
        srv.shutdown()


def test_launch_refuses_foreign_port(monkeypatch, capsys):
    from fillerfix import launcher

    opened = []
    monkeypatch.setattr(launcher.webbrowser, "open", lambda u: opened.append(u) or True)
    monkeypatch.setattr(launcher, "probe", lambda base, **k: ("other", "連接埠上執行的是其他程式"))
    assert launcher.launch(port=1) == 2
    assert opened == [] and "已被其他程式使用" in capsys.readouterr().out


def test_launch_reports_early_exit(monkeypatch, capsys):
    from fillerfix import launcher

    opened = []
    monkeypatch.setattr(launcher.webbrowser, "open", lambda u: opened.append(u) or True)
    monkeypatch.setattr(launcher, "probe", lambda base, **k: ("down", "沒有程式在聽這個連接埠"))
    monkeypatch.setattr(launcher.sys, "executable", sys.executable)
    real = launcher.subprocess.Popen
    monkeypatch.setattr(launcher.subprocess, "Popen",
                        lambda cmd, cwd=None: real([sys.executable, "-c", "import sys; sys.exit(3)"]))
    assert launcher.launch(port=1, timeout=10) == 1
    out = capsys.readouterr().out
    assert opened == [] and "啟動失敗（結束代碼 3）" in out and "正在啟動 FillerFix" in out


def test_launch_timeout(monkeypatch, capsys):
    from fillerfix import launcher

    opened = []
    monkeypatch.setattr(launcher.webbrowser, "open", lambda u: opened.append(u) or True)
    monkeypatch.setattr(launcher, "probe", lambda base, **k: ("down", "沒有程式在聽這個連接埠"))
    real = launcher.subprocess.Popen
    procs = []
    monkeypatch.setattr(launcher.subprocess, "Popen",
                        lambda cmd, cwd=None: procs.append(real([sys.executable, "-c", "import time; time.sleep(60)"])) or procs[-1])
    assert launcher.launch(port=1, timeout=1.5) == 1
    assert opened == [] and "仍未正常回應" in capsys.readouterr().out
    assert procs[0].poll() is not None   # 逾時後停止這次啟動的伺服器


def test_probe_non_http_listener():
    """連接埠上是非 HTTP 的程式：判定為其他程式，而不是讓啟動程式當掉。"""
    from fillerfix.launcher import probe

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]

    def serve():
        for _ in range(5):
            try:
                c, _ = srv.accept()
            except OSError:
                return
            c.sendall(b"SSH-2.0-OpenSSH_9.0\r\n")
            c.close()

    threading.Thread(target=serve, daemon=True).start()
    try:
        assert probe(f"http://127.0.0.1:{port}")[0] == "other"
    finally:
        srv.close()
