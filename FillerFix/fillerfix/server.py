"""後端 API（FastAPI）＋人機協作網頁介面。"""
from __future__ import annotations

import json
import re
from pathlib import Path

from urllib.parse import quote

from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .config import DEFAULT_USECASE, USE_CASES, Settings
from . import __version__
from .jobs import JobBusy, JobManager, NoOutput, VersionMismatch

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

    @app.get("/api/health")
    def health():
        """啟動程式（python -m fillerfix launch）用來確認伺服器已就緒、而且確實是 FillerFix。"""
        return {"app": "FillerFix", "ok": True, "version": __version__}

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return Response(status_code=204)

    @app.get("/api/formats")
    def formats():
        """上傳頁顯示的格式以後端實際接受的副檔名為準。"""
        return sorted(e.lstrip(".") for e in ALLOWED_EXT)

    # ---- 素材提供者（＝使用者：決定任務歸屬、歷史篩選與個人慣用語檔案） ----
    @app.get("/api/users")
    def users():
        return mgr.store.users()

    @app.post("/api/users")
    def add_user(payload: dict = Body(...)):
        name = provider_name(payload.get("name"))
        existed = name in mgr.store.users()
        mgr.store.ensure_user(name)
        return {"name": name, "existed": existed}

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
    def create_job(file: UploadFile = File(...), user: str = Form(...), usecase: str = Form(DEFAULT_USECASE)):
        user = provider_name(user)
        if usecase not in USE_CASES:
            raise HTTPException(400, "不支援的使用場景（可選：" + "、".join(USE_CASES) + "）")
        if Path(file.filename or "").suffix.lower() not in ALLOWED_EXT:
            raise HTTPException(400, "不支援這個檔案格式（支援：" + "、".join(sorted(e.lstrip(".").upper() for e in ALLOWED_EXT)) + "）")
        mgr.store.ensure_user(user)
        job_id = mgr.create(file.filename or "input.mp4", file.file, user, usecase)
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
        return mgr.describe(mgr.status(job_id))

    @app.get("/api/jobs/{job_id}/render-state")
    def job_render_state(job_id: str):
        _dir(job_id)
        return mgr.render_state(job_id)

    @app.get("/api/jobs/{job_id}/delete-plan")
    def job_delete_plan(job_id: str):
        _dir(job_id)
        return mgr.delete_plan(job_id)

    @app.post("/api/jobs/{job_id}/delete")
    def job_delete(job_id: str, payload: dict = Body(default={})):
        """從歷史紀錄直接刪除 data/jobs/<id> 整個資料夾；處理中的任務會先停止再刪除。"""
        _dir(job_id)
        try:
            return mgr.delete(job_id, payload.get("token"))
        except KeyError:
            return {"ok": True, "removed": [], "failed": [], "remaining": None}   # 已經被刪除
        except JobBusy as e:
            raise HTTPException(409, {"code": "busy", "message": str(e)})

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
        decisions = {str(k): bool(v) for k, v in (payload.get("decisions") or {}).items()}
        variant = payload.get("variant", "repaired")
        transition = payload.get("transition")
        if variant not in ("repaired", "baseline") or transition not in (None, "dissolve", "flow", "cut"):
            raise HTTPException(400, "參數錯誤")
        try:
            mgr.start_render(job_id, decisions, variant, transition)
        except JobBusy as e:
            raise HTTPException(409, str(e))
        return {"ok": True}

    @app.post("/api/jobs/{job_id}/evaluate")
    def job_evaluate(job_id: str, payload: dict = Body(default={})):
        """評估修正版：以原始影音相同的評分規則重新分析目前的輸出檔（背景執行）。"""
        _dir(job_id)
        try:
            version = mgr.start_evaluation(job_id, payload.get("version") or None)
        except NoOutput as e:
            raise HTTPException(409, {"code": "no_output", "message": str(e)})
        except VersionMismatch as e:
            raise HTTPException(409, {"code": "stale", "message": str(e)})
        except JobBusy as e:
            raise HTTPException(409, {"code": "busy", "message": str(e)})
        return {"ok": True, "version": version}

    @app.post("/api/jobs/{job_id}/events")
    def job_events(job_id: str, payload: dict = Body(...)):
        """先導使用者測試（計畫書 4.5）：記錄操作事件，供計算任務時間、採納率、切換次數。"""
        _dir(job_id)
        try:
            n = mgr.append_events(job_id, payload.get("events", [])[:500])
        except KeyError:
            raise HTTPException(404, "找不到這個工作")
        except JobBusy as e:
            raise HTTPException(409, str(e))   # 刪除中：不再寫入新檔案
        return {"ok": True, "count": n}

    @app.get("/api/jobs/{job_id}/usability")
    def job_usability(job_id: str):
        from .usability import summarize

        return summarize(_dir(job_id))

    @app.get("/api/jobs/{job_id}/files/{name}")
    def job_file(job_id: str, name: str, request: Request):
        if name not in ALLOWED_FILES:
            raise HTTPException(404)
        p = _dir(job_id) / name
        if not p.exists():
            raise HTTPException(404, "檔案尚未產生")
        if name == "report.pdf":
            mgr.ensure_report_current(job_id)   # 報告與網頁顯示同一份修正版評估
            # 內部路徑不變，只改瀏覽器下載時的檔名
            return ranged_file(request, p, report_download_name(mgr.status(job_id).get("filename")))
        return ranged_file(request, p)

    return app


PROVIDER_MAX = 30


def provider_name(raw) -> str:
    """素材提供者只需姓名或代稱；名稱會出現在網址路徑中，因此不接受斜線與控制字元。"""
    name = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not name:
        raise HTTPException(400, "請選擇或新增素材提供者")
    if len(name) > PROVIDER_MAX:
        raise HTTPException(400, f"名稱請在 {PROVIDER_MAX} 個字以內")
    if re.search(r"[\x00-\x1f/\\]", name):
        raise HTTPException(400, "名稱不能包含斜線或控制字元")
    return name


def report_download_name(original: str | None) -> str:
    """「課堂示範.mp4」→「課堂示範_口語慣性診斷報告.pdf」：去掉最後一個副檔名。"""
    base = re.split(r"[\\/]", original or "")[-1].strip()   # 部分瀏覽器會送出完整路徑
    if "." in base[1:]:
        base = base[: base.rindex(".")]
    base = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", base).strip(" .")
    return f"{base or 'report'}_口語慣性診斷報告.pdf"



MEDIA_TYPES = {".mp4": "video/mp4", ".m4a": "audio/mp4", ".wav": "audio/wav", ".pdf": "application/pdf", ".json": "application/json"}
CHUNK = 512 * 1024


def ranged_file(request: Request, path: Path, download_name: str | None = None) -> Response:
    """支援 Range 的檔案回應；每讀一塊就重新開關檔案，不會在播放期間一直佔用檔案。

    瀏覽器播放影片時常常暫停讀取、讓連線掛著；一般的檔案回應會在這段期間一直開著檔案，
    Windows 上就無法刪除這筆任務。改成逐塊開關後，刪除不受播放中的影片影響。
    """
    size = path.stat().st_size
    start, end, status = 0, size - 1, 200
    rng = request.headers.get("range")
    if rng and size:
        m = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", rng.split(",")[0])
        if not m or (m.group(1) == "" and m.group(2) == ""):
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        if m.group(1) == "":   # bytes=-N：最後 N 個位元組
            start = max(0, size - int(m.group(2)))
        else:
            start = int(m.group(1))
            if m.group(2):
                end = min(int(m.group(2)), size - 1)
        if start >= size or start > end:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        status = 206

    def chunks():
        pos = start
        while pos <= end:
            try:
                with open(path, "rb") as f:
                    f.seek(pos)
                    data = f.read(min(CHUNK, end - pos + 1))
            except OSError:
                return   # 檔案已被刪除或更換：結束這次傳送
            if not data:
                return
            pos += len(data)
            yield data

    headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1), "Cache-Control": "no-cache"}
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    if download_name:
        headers["Content-Disposition"] = f"attachment; filename*=utf-8''{quote(download_name)}"
    return StreamingResponse(chunks(), status_code=status, headers=headers,
                             media_type=MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream"))
