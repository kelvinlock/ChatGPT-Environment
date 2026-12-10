"""後端 API（FastAPI）＋人機協作網頁介面。"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles

from .config import Settings
from .jobs import JobManager

STATIC = Path(__file__).parent / "static"
ALLOWED_FILES = {"preview.mp4", "preview.wav", "corrected.mp4", "corrected.m4a", "corrected_baseline.mp4",
                 "corrected_baseline.m4a", "report.pdf", "analysis.json", "corrected.wav"}
ALLOWED_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".wav", ".mp3", ".m4a", ".flac"}


def create_app(manager: JobManager | None = None, settings: Settings | None = None) -> FastAPI:
    app = FastAPI(title="FillerFix 口語慣性偵測與影片修復系統")
    mgr = manager or JobManager(settings=settings)
    app.state.manager = mgr
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index():
        return (STATIC / "index.html").read_text(encoding="utf-8")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return Response(status_code=204)

    # ---- 使用者與個人慣用語檔案 ----
    @app.get("/api/users")
    def users():
        return mgr.store.users()

    @app.get("/api/users/{user}/profile")
    def profile(user: str):
        return {"user": user, "terms": mgr.store.stats(user), "history": mgr.store.history(user)}

    @app.post("/api/users/{user}/terms")
    def add_term(user: str, payload: dict = Body(...)):
        term = str(payload.get("term", "")).strip()
        if not term or len(term) > 12:
            raise HTTPException(400, "請輸入 1～12 個字的詞")
        mgr.store.add_custom_term(user, term, payload.get("kind", "lexical"))
        return {"ok": True}

    @app.delete("/api/users/{user}/terms/{term}")
    def remove_term(user: str, term: str):
        mgr.store.remove_custom_term(user, term)
        return {"ok": True}

    # ---- 工作 ----
    @app.post("/api/jobs")
    def create_job(file: UploadFile = File(...), user: str = Form(...)):
        user = user.strip()
        if not user:
            raise HTTPException(400, "請輸入使用者名稱")
        if Path(file.filename or "").suffix.lower() not in ALLOWED_EXT:
            raise HTTPException(400, "不支援的檔案格式")
        mgr.store.ensure_user(user)
        job_id = mgr.create(file.filename or "input.mp4", file.file, user)
        mgr.start_analysis(job_id)
        return {"id": job_id}

    @app.get("/api/jobs")
    def list_jobs(user: str | None = None):
        return mgr.list(user)

    def _dir(job_id: str) -> Path:
        try:
            return mgr.dir(job_id)
        except KeyError:
            raise HTTPException(404, "找不到這個工作")

    @app.get("/api/jobs/{job_id}")
    def job_status(job_id: str):
        _dir(job_id)
        return mgr.status(job_id)

    @app.get("/api/jobs/{job_id}/analysis")
    def job_analysis(job_id: str):
        p = _dir(job_id) / "analysis.json"
        if not p.exists():
            raise HTTPException(409, "分析尚未完成")
        data = json.loads(p.read_text(encoding="utf-8"))
        dp = p.parent / "decisions.json"
        data["decisions"] = json.loads(dp.read_text(encoding="utf-8")) if dp.exists() else None
        return data

    @app.post("/api/jobs/{job_id}/render")
    def job_render(job_id: str, payload: dict = Body(...)):
        d = _dir(job_id)
        if not (d / "analysis.json").exists():
            raise HTTPException(409, "分析尚未完成")
        st = mgr.status(job_id)
        if st.get("state") in ("analyzing", "rendering", "queued"):
            raise HTTPException(409, "工作仍在處理中")
        decisions = {str(k): bool(v) for k, v in (payload.get("decisions") or {}).items()}
        variant = payload.get("variant", "repaired")
        transition = payload.get("transition")
        if variant not in ("repaired", "baseline") or transition not in (None, "dissolve", "flow", "cut"):
            raise HTTPException(400, "參數錯誤")
        mgr.start_render(job_id, decisions, variant, transition)
        return {"ok": True}

    @app.post("/api/jobs/{job_id}/events")
    def job_events(job_id: str, payload: dict = Body(...)):
        """先導使用者測試（計畫書 4.5）：記錄操作事件，供計算任務時間、採納率、切換次數。"""
        d = _dir(job_id)
        events = payload.get("events", [])[:500]
        with open(d / "events.jsonl", "a", encoding="utf-8") as f:
            for ev in events:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        return {"ok": True, "count": len(events)}

    @app.get("/api/jobs/{job_id}/usability")
    def job_usability(job_id: str):
        from .usability import summarize

        return summarize(_dir(job_id))

    @app.get("/api/jobs/{job_id}/files/{name}")
    def job_file(job_id: str, name: str):
        if name not in ALLOWED_FILES:
            raise HTTPException(404)
        p = _dir(job_id) / name
        if not p.exists():
            raise HTTPException(404, "檔案尚未產生")
        return FileResponse(p)

    return app
