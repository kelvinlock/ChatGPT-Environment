"""工作管理：建立工作資料夾、背景執行分析／輸出、回報進度。"""
from __future__ import annotations

import json
import shutil
import threading
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path

from .config import JOBS_DIR, Settings
from .profile import ProfileStore

_gpu_lock = threading.Lock()   # 同時只跑一個 Whisper，避免 8 GB 顯示卡記憶體不足
_status_lock = threading.RLock()


class JobManager:
    def __init__(self, root: Path = JOBS_DIR, settings: Settings | None = None, store: ProfileStore | None = None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.settings = settings or Settings()
        self.store = store or ProfileStore()

    # ---- 狀態檔 ----
    def _status_path(self, job_id: str) -> Path:
        return self.root / job_id / "status.json"

    def status(self, job_id: str) -> dict:
        p = self._status_path(job_id)
        with _status_lock:
            if not p.exists():
                raise KeyError(job_id)
            return json.loads(p.read_text(encoding="utf-8"))

    def _set(self, job_id: str, **kw) -> None:
        # Windows 上檔案被讀取時無法取代，因此讀寫都加鎖，並在被防毒軟體短暫鎖住時重試
        p = self._status_path(job_id)
        with _status_lock:
            cur = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
            cur.update(kw)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
            for attempt in range(20):
                try:
                    tmp.replace(p)
                    return
                except PermissionError:
                    time.sleep(0.05)
            p.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")

    def dir(self, job_id: str) -> Path:
        d = self.root / job_id
        if not d.is_dir() or ".." in job_id:
            raise KeyError(job_id)
        return d

    def list(self, user: str | None = None) -> list[dict]:
        out = []
        for d in sorted(self.root.iterdir(), reverse=True):
            sp = d / "status.json"
            if sp.exists():
                with _status_lock:
                    s = json.loads(sp.read_text(encoding="utf-8"))
                if user is None or s.get("user") == user:
                    out.append(s)
        return out

    # ---- 建立與執行 ----
    def create(self, filename: str, src_stream, user: str) -> str:
        job_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        d = self.root / job_id
        d.mkdir(parents=True)
        suffix = Path(filename).suffix.lower() or ".mp4"
        with open(d / f"input{suffix}", "wb") as f:
            shutil.copyfileobj(src_stream, f)
        self._set(job_id, id=job_id, user=user, filename=filename, state="queued", stage="排隊中", progress=0.0,
                  created=datetime.now().isoformat(timespec="seconds"))
        return job_id

    def start_analysis(self, job_id: str) -> None:
        threading.Thread(target=self._run_analysis, args=(job_id,), daemon=True).start()

    def _run_analysis(self, job_id: str) -> None:
        from .pipeline import analyze

        d = self.dir(job_id)
        st = self.status(job_id)
        try:
            with _gpu_lock:
                self._set(job_id, state="analyzing")
                analyze(d, next(d.glob("input.*")), st["user"], self.settings,
                        progress=lambda stage, f: self._set(job_id, stage=stage, progress=round(f, 3)),
                        store=self.store, display_name=st.get("filename"))
            self._set(job_id, state="ready", stage="分析完成", progress=1.0)
        except Exception as e:
            (d / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
            self._set(job_id, state="error", stage=f"分析失敗：{e}")

    def start_render(self, job_id: str, decisions: dict[str, bool], variant: str = "repaired",
                     transition: str | None = None) -> None:
        threading.Thread(target=self._run_render, args=(job_id, decisions, variant, transition), daemon=True).start()

    def _run_render(self, job_id: str, decisions, variant, transition) -> None:
        from dataclasses import replace

        from .pipeline import render

        d = self.dir(job_id)
        settings = replace(self.settings, transition=transition) if transition else self.settings
        try:
            self._set(job_id, state="rendering", stage="輸出修正影片", progress=0.0)
            summary = render(d, decisions, settings, variant=variant, store=self.store,
                             progress=lambda stage, f: self._set(job_id, stage=stage, progress=round(f, 3)))
            key = "render_baseline" if variant == "baseline" else "render"
            self._set(job_id, state="done", stage="輸出完成", progress=1.0, **{key: summary})
        except Exception as e:
            (d / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
            self._set(job_id, state="error", stage=f"輸出失敗：{e}")
