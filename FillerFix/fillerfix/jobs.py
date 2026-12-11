"""工作管理：建立工作資料夾、背景執行分析／輸出、回報進度。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path

from . import config
from .config import DEFAULT_USECASE, JOBS_DIR, USE_CASES, Settings
from .profile import ProfileStore

_gpu_lock = threading.Lock()   # 同時只跑一個 Whisper，避免 8 GB 顯示卡記憶體不足
_status_lock = threading.RLock()

JOB_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$")
PROCESSING_STATES = ("queued", "analyzing", "rendering")
# 會影響輸出結果的設定：轉場可由使用者選，其餘取自伺服器設定（改了也要提示重新輸出）
RENDER_KEYS = ("transition", "crossfade_ms", "gap_frames", "long_pause_keep", "snap_window", "lip_snap_frames", "watermark")
RENDER_OUTPUTS = ("corrected.mp4", "corrected.m4a", "corrected.wav", "report.pdf", "render.json", "render_record.json")
RECORD = "render_record.json"
BACKUP_DIR = ".last_ok"
# 修正版評估：evaluations/<輸出版本>.json；版本＝render_record.json 的 render_id。
# 重新輸出會產生新版本，舊版本的評估不會被當成新版結果顯示。
EVAL_DIR = "evaluations"
EVAL_WORK = "_eval_work"

# 刪除確認視窗用的檔案說明
FILE_LABELS = {
    "status.json": "任務狀態（歷史紀錄）", "analysis.json": "分析結果", "decisions.json": "修正決定",
    "analysis.wav": "分析用音軌（暫存）", "render.wav": "輸出用音軌（暫存）", "preview.mp4": "播放用預覽",
    "preview.wav": "播放用預覽", "corrected.mp4": "修正版影片", "corrected.m4a": "修正版音檔",
    "corrected.wav": "修正版音軌（暫存）", "corrected_baseline.mp4": "對照版影片", "corrected_baseline.m4a": "對照版音檔",
    "corrected_baseline.wav": "對照版音軌（暫存）", "render.json": "輸出摘要", "render_baseline.json": "對照版輸出摘要",
    RECORD: "輸出比對紀錄", "report.pdf": "PDF 報告", "lips.npz": "嘴型分析資料", "events.jsonl": "操作紀錄",
    "feedback_recorded": "個人化回饋標記", "error.log": "錯誤紀錄",
}


class JobBusy(Exception):
    """任務正在背景處理或刪除中。"""


class DeleteConflict(Exception):
    """確認視窗開啟後，任務狀態或待刪檔案已改變。（保留類別供舊程式匯入；新版刪除不再因此中止）"""


class Cancelled(Exception):
    """使用者刪除了處理中的任務：背景工作在下一次回報進度時停止。"""


class NoOutput(Exception):
    """還沒有修正版可以評估。"""


class VersionMismatch(Exception):
    """畫面上的修正版已不是目前的版本。"""


def file_fingerprint(p: Path) -> str:
    st = p.stat()
    return f"{st.st_size}-{st.st_mtime_ns}"


def output_version(d: Path, output: str | None, record: dict | None) -> str | None:
    """輸出版本：render_record.json 的 render_id；舊紀錄沒有 render_id 時以輸出檔的大小與修改時間代替。"""
    if not output:
        return None
    rid = (record or {}).get("render_id")
    if rid and re.fullmatch(r"[0-9a-f]{6,32}", rid):
        return rid
    return "legacy-" + file_fingerprint(d / output)


def render_settings(settings: Settings) -> dict:
    return {k: getattr(settings, k) for k in RENDER_KEYS}


def _why(e: OSError) -> str:
    """把 Windows 的檔案錯誤轉成看得懂的原因。"""
    win = getattr(e, "winerror", None)
    if win == 32 or isinstance(e, PermissionError) and win in (None, 5, 32):
        return "檔案正被其他程式使用（例如播放中的影片、檔案總管預覽或防毒掃描），或沒有權限"
    if win == 145 or e.errno in (39, 41):
        return "資料夾內仍有檔案"
    if win == 2 or isinstance(e, FileNotFoundError):
        return "找不到檔案"
    return e.strerror or str(e)


def _label(rel: str) -> str:
    name = rel.split("/")[-1]
    if rel.startswith(BACKUP_DIR + "/"):
        return "上次成功輸出的備份"
    if rel.startswith(EVAL_DIR + "/"):
        return "修正版評估結果"
    if rel.startswith(EVAL_WORK + "/"):
        return "修正版評估暫存檔"
    if name.startswith("input."):
        return "上傳副本"
    return FILE_LABELS.get(name, "任務暫存檔")


def _unlink_retry(p: Path, tries: int = 15, wait: float = 0.2) -> str | None:
    """刪除單一檔案；被暫時鎖住（播放器剛停止、防毒軟體掃描）時重試約 3 秒。成功回傳 None，否則回傳原因。"""
    last = None
    for _ in range(tries):
        try:
            p.unlink()
        except FileNotFoundError:
            return None
        except OSError as e:
            last = e
            time.sleep(wait)
            continue
        if not p.exists():
            return None
        last = None   # Windows：其他程式仍開著檔案時會變成「刪除擱置」，檔案還在
        time.sleep(wait)
    if last is not None:
        return _why(last)
    return "檔案正被其他程式使用，尚未真正移除"


class JobManager:
    def __init__(self, root: Path = JOBS_DIR, settings: Settings | None = None, store: ProfileStore | None = None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.settings = settings or Settings()
        self.store = store or ProfileStore()
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._busy: dict[str, str] = {}   # job_id → 目前的背景工作（upload／analyze／render／delete）
        # 分析佇列：單一工作執行緒依加入順序（先進先出）跑 Whisper；一部失敗不影響後面的
        self._pending: list[str] = []
        self._wake = threading.Condition(self._guard)
        self._worker: threading.Thread | None = None
        # 刪除處理中的任務：job_id → "waiting"（刪除請求正在等背景工作停止）｜"detached"（等太久，改由背景工作停止後自行刪除）
        self._cancel: dict[str, str] = {}
        self.cancel_wait = 15.0   # 刪除請求最多等背景工作停止幾秒

    # ---- 背景工作追蹤：同一筆任務不能同時處理與刪除 ----
    def _job_lock(self, job_id: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(job_id, threading.Lock())

    def busy(self, job_id: str) -> str | None:
        with self._guard:
            return self._busy.get(job_id)

    def _mark(self, job_id: str, what: str | None) -> None:
        with self._guard:
            if what:
                self._busy[job_id] = what
            else:
                self._busy.pop(job_id, None)

    def describe(self, st: dict) -> dict:
        """在狀態上加上 busy／deletable，供前端決定能否刪除。"""
        busy = self.busy(st.get("id", ""))
        state = st.get("state")
        interrupted = state in PROCESSING_STATES and not busy   # 伺服器重啟前未完成的工作
        out = {**st, "busy": busy, "interrupted": interrupted,
               # 任何時候都能刪除：處理中的任務會先停止再刪除；只有「已在刪除中」不能重複送出
               "deletable": busy != "delete" and st.get("id") not in self._cancel}
        ev = st.get("eval")
        if ev and ev.get("state") in ("queued", "running") and busy != "evaluate":
            out["eval"] = {**ev, "state": "error", "error": "評估已中斷（系統曾重新啟動），請重新評估。"}
        if state == "queued" and busy:
            with self._guard:
                if st.get("id") in self._pending:
                    out["queue_ahead"] = self._pending.index(st["id"]) + (1 if self._running else 0)
        return out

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
        if job_id in self._cancel:
            return   # 已要求刪除：不再寫入（也讓背景工作盡快停下）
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
        if not JOB_ID_RE.match(job_id or ""):
            raise KeyError(job_id)
        d = self.root / job_id
        if not d.is_dir():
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
                    out.append(self.describe(s))
        return out

    def _progress(self, job_id: str, write):
        """背景工作回報進度時順便檢查：任務已被要求刪除就丟出 Cancelled，讓工作停止。"""
        def cb(stage, f):
            if job_id in self._cancel:
                raise Cancelled()
            write(stage, f)
        return cb

    def _finish(self, job_id: str) -> None:
        """背景工作結束（成功、失敗或被取消）：解除標記；刪除請求已不再等待時，由這裡完成刪除。"""
        with self._guard:
            self._busy.pop(job_id, None)
            purge = self._cancel.get(job_id) == "detached"
        if purge:
            lock = self._job_lock(job_id)
            got = lock.acquire(timeout=30)   # 與使用者再次按下的刪除請求錯開
            try:
                with self._guard:
                    self._cancel.pop(job_id, None)
                self._purge(job_id)
            except Exception:
                traceback.print_exc()
            finally:
                if got:
                    lock.release()

    # ---- 建立與執行 ----
    def create(self, filename: str, src_stream, user: str, usecase: str = DEFAULT_USECASE) -> str:
        if usecase not in USE_CASES:
            raise ValueError(f"未知的使用場景：{usecase!r}")
        job_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        d = self.root / job_id
        self._mark(job_id, "upload")   # 上傳期間就視為處理中，直到分析執行緒結束
        d.mkdir(parents=True)
        suffix = Path(filename).suffix.lower() or ".mp4"
        try:
            with open(d / f"input{suffix}", "wb") as f:
                shutil.copyfileobj(src_stream, f)
        except Exception:
            shutil.rmtree(d, ignore_errors=True)   # 上傳失敗：不留下沒有狀態檔、歷史清單看不到的資料夾
            self._mark(job_id, None)
            raise
        self._set(job_id, id=job_id, user=user, usecase=usecase, filename=filename, state="queued", stage="排隊中", progress=0.0,
                  created=datetime.now().isoformat(timespec="seconds"))
        return job_id

    def start_analysis(self, job_id: str) -> None:
        self._mark(job_id, "analyze")
        with self._guard:
            self._pending.append(job_id)
            if self._worker is None or not self._worker.is_alive():
                self._running = None
                self._worker = threading.Thread(target=self._analysis_worker, daemon=True)
                self._worker.start()
            self._wake.notify()

    _running: str | None = None

    def _analysis_worker(self) -> None:
        while True:
            with self._guard:
                while not self._pending:
                    self._wake.wait()
                job_id = self._pending.pop(0)
                self._running = job_id
            try:
                self._run_analysis(job_id)   # 內部已捕捉錯誤並寫入 error 狀態
            except Exception:
                traceback.print_exc()
                self._mark(job_id, None)
            finally:
                with self._guard:
                    self._running = None

    def _run_analysis(self, job_id: str) -> None:
        from .pipeline import analyze

        d = self.dir(job_id)
        st = self.status(job_id)
        try:
            with _gpu_lock:
                self._set(job_id, state="analyzing")
                if job_id in self._cancel:
                    raise Cancelled()
                self._set(job_id, state="analyzing")
                analyze(d, next(d.glob("input.*")), st["user"], self.settings, usecase=st.get("usecase"),
                        progress=self._progress(job_id, lambda stage, f: self._set(job_id, stage=stage, progress=round(f, 3))),
                        store=self.store, display_name=st.get("filename"))
            self._set(job_id, state="ready", stage="分析完成", progress=1.0)
        except Cancelled:
            pass
        except Exception as e:
            if job_id not in self._cancel:
                (d / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
                self._set(job_id, state="error", stage=f"分析失敗：{e}")
        finally:
            self._finish(job_id)

    def start_render(self, job_id: str, decisions: dict[str, bool], variant: str = "repaired",
                     transition: str | None = None) -> None:
        with self._job_lock(job_id):
            if self.busy(job_id):
                raise JobBusy("這筆任務正在處理中，請等目前的工作完成")
            self.status(job_id)   # 確認任務存在
            self._mark(job_id, "render")
            self._set(job_id, state="rendering", stage="輸出修正影片", progress=0.0)
        threading.Thread(target=self._run_render, args=(job_id, decisions, variant, transition), daemon=True).start()

    def _run_render(self, job_id: str, decisions, variant, transition) -> None:
        from dataclasses import replace

        from .pipeline import render

        d = self.dir(job_id)
        settings = replace(self.settings, transition=transition) if transition else self.settings
        repaired = variant != "baseline"
        backup = d / BACKUP_DIR
        try:
            # 先備份上次成功的輸出；這次失敗就還原，重新整理後仍能取得上次的檔案
            if repaired:
                shutil.rmtree(backup, ignore_errors=True)
                kept = [n for n in RENDER_OUTPUTS if (d / n).exists()]
                if kept:
                    backup.mkdir()
                    for n in kept:
                        shutil.copy2(d / n, backup / n)
            summary = render(d, decisions, settings, variant=variant, store=self.store,
                             progress=self._progress(job_id, lambda stage, f: self._set(job_id, stage=stage, progress=round(f, 3))))
            if repaired:
                edits = json.loads((d / "analysis.json").read_text(encoding="utf-8"))["edits"]
                record = {
                    "version": 1, "render_id": uuid.uuid4().hex[:12],
                    "finished": datetime.now().isoformat(timespec="seconds"), "variant": variant,
                    "decisions": {e["id"]: bool((decisions or {}).get(e["id"])) for e in edits} if decisions is not None
                    else {e["id"]: e["tier"] == "auto" for e in edits},
                    "settings": render_settings(settings), "summary": summary,
                }
                (d / RECORD).write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
                shutil.rmtree(backup, ignore_errors=True)
                self._drop_stale_evaluations(d, record["render_id"])
            key = "render_baseline" if variant == "baseline" else "render"
            extra = {"eval": None} if repaired else {}   # 新版本：清掉上一版的評估進度／錯誤
            self._set(job_id, state="done", stage="輸出完成", progress=1.0, **{key: summary}, **extra)
        except Exception as e:
            if isinstance(e, Cancelled) or job_id in self._cancel:
                return   # 任務已被刪除：不還原、不寫錯誤紀錄（finally 仍會執行）
            (d / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
            if repaired and backup.is_dir():
                for n in RENDER_OUTPUTS:
                    if (backup / n).exists():
                        shutil.copy2(backup / n, d / n)
                    elif n in ("corrected.mp4", "corrected.m4a", RECORD):
                        (d / n).unlink(missing_ok=True)
                shutil.rmtree(backup, ignore_errors=True)
            self._set(job_id, state="error", stage=f"輸出失敗：{e}")
        finally:
            self._finish(job_id)

    # ---- 操作紀錄：與刪除共用任務鎖，避免刪除途中又寫入新檔案 ----
    def append_events(self, job_id: str, events: list) -> int:
        lock = self._job_lock(job_id)
        if not lock.acquire(timeout=5):
            raise JobBusy("這筆任務正在刪除中")
        try:
            if self.busy(job_id) == "delete":
                raise JobBusy("這筆任務正在刪除中")
            d = self.dir(job_id)
            st = self.status(job_id)   # 狀態檔不在（已刪除）→ KeyError
            if st.get("delete_incomplete"):
                raise JobBusy("這筆任務的刪除尚未完成")
            with open(d / "events.jsonl", "a", encoding="utf-8") as f:
                for ev in events:
                    f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            return len(events)
        finally:
            lock.release()

    # ---- 輸出狀態：供前端比對「有尚未套用的變更」 ----
    def render_state(self, job_id: str) -> dict:
        d = self.dir(job_id)
        st = self.status(job_id)
        record = None
        if (d / RECORD).exists():
            try:
                record = json.loads((d / RECORD).read_text(encoding="utf-8"))
            except Exception:
                record = None
        summary = (record or {}).get("summary") or st.get("render")
        if summary is None and (d / "render.json").exists():
            summary = json.loads((d / "render.json").read_text(encoding="utf-8"))
        output = next((n for n in ("corrected.mp4", "corrected.m4a") if (d / n).exists()), None)
        if output is None:
            record, summary = None, None
        version = output_version(d, output, record)
        evaluation = self._load_evaluation(d, version, output)
        ev = self.describe(st).get("eval")
        if not ev or ev.get("version") != version:
            ev = None   # 進度／錯誤屬於其他版本，不顯示在目前版本上
        return {"output": output, "summary": summary, "record": record,
                "legacy": output is not None and record is None,   # 舊任務：有輸出但沒有當時的設定紀錄
                "current_settings": render_settings(self.settings),
                "version": version, "evaluation": evaluation, "eval": ev}

    # ---- 修正版評估 ----
    @staticmethod
    def _eval_path(d: Path, version: str) -> Path:
        return d / EVAL_DIR / f"{version}.json"

    def _load_evaluation(self, d: Path, version: str | None, output: str | None) -> dict | None:
        """只回傳屬於目前輸出版本、且確實是對目前這個檔案計算的評估。"""
        if not version or not output:
            return None
        p = self._eval_path(d, version)
        if not p.exists():
            return None
        try:
            ev = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
        if ev.get("version") != version or ev.get("output") != output or ev.get("fingerprint") != file_fingerprint(d / output):
            return None
        return ev

    def _rebuild_report(self, job_id: str, version: str, evaluation: dict) -> None:
        """把修正版評估加進 PDF，讓報告與網頁讀同一份 evaluations/<版本>.json。
        失敗不影響評估結果（網頁仍可顯示），只記錄錯誤。"""
        d = self.dir(job_id)
        try:
            rs = self.render_state(job_id)
            if rs["version"] != version or not rs["summary"]:
                return
            from .report import build_report

            analysis = json.loads((d / "analysis.json").read_text(encoding="utf-8"))
            tmp = d / "_report_tmp.pdf"
            build_report(analysis, tmp, rs["summary"], evaluation)
            tmp.replace(d / "report.pdf")
        except Exception:
            (d / "error.log").write_text("報告更新失敗（評估結果仍已保存）" + chr(10) + traceback.format_exc(), encoding="utf-8")
            (d / "_report_tmp.pdf").unlink(missing_ok=True)

    def ensure_report_current(self, job_id: str) -> None:
        """下載 PDF 前：目前版本已有評估、但報告比評估舊（例如功能更新前評估的任務）就重建一次。"""
        lock = self._job_lock(job_id)
        if not lock.acquire(timeout=5):
            return
        try:
            if self.busy(job_id):
                return
            d = self.dir(job_id)
            rs = self.render_state(job_id)
            ev = rs["evaluation"]
            rp = d / "report.pdf"
            if not ev or not rp.exists():
                return
            if rp.stat().st_mtime_ns >= self._eval_path(d, rs["version"]).stat().st_mtime_ns:
                return
            self._rebuild_report(job_id, rs["version"], ev)
        finally:
            lock.release()

    @staticmethod
    def _drop_stale_evaluations(d: Path, keep: str) -> None:
        shutil.rmtree(d / EVAL_WORK, ignore_errors=True)
        ed = d / EVAL_DIR
        if ed.is_dir():
            for p in ed.glob("*.json"):
                if p.stem != keep:
                    p.unlink(missing_ok=True)

    def start_evaluation(self, job_id: str, version: str | None = None, words_override: list[dict] | None = None) -> str:
        """在背景以原始的評分規則重新分析目前的修正版；回傳被評估的版本。"""
        with self._job_lock(job_id):
            if self.busy(job_id):
                raise JobBusy("這筆任務正在處理中，請等目前的工作完成")
            rs = self.render_state(job_id)
            if not rs["output"]:
                raise NoOutput("尚未輸出修正版")
            if version and version != rs["version"]:
                raise VersionMismatch("修正版已更新，請重新整理後再評估")
            self._mark(job_id, "evaluate")
            self._set(job_id, eval={"version": rs["version"], "state": "queued", "stage": "等待其他分析完成",
                                    "progress": 0.0, "error": None})
        threading.Thread(target=self._run_evaluation, args=(job_id, rs["version"], rs["output"], words_override),
                         daemon=True).start()
        return rs["version"]

    def _run_evaluation(self, job_id: str, version: str, output: str, words_override=None) -> None:
        from .pipeline import rescore_output

        d = self.dir(job_id)
        work = d / EVAL_WORK
        ev = {"version": version, "state": "running", "stage": "", "progress": 0.0, "error": None}
        try:
            fingerprint = file_fingerprint(d / output)
            with _gpu_lock:
                prog = self._progress(job_id, lambda stage, f: self._set(job_id, eval={**ev, "stage": stage, "progress": round(f, 3)}))

                prog("開始評估", 0.0)
                shutil.rmtree(work, ignore_errors=True)
                cmp = rescore_output(d, output, work, progress=prog, store=self.store, words_override=words_override)
            if file_fingerprint(d / output) != fingerprint:
                raise RuntimeError("評估期間修正版檔案被更換，請重新評估")
            result = {"version": version, "output": output, "fingerprint": fingerprint,
                      "evaluated": datetime.now().isoformat(timespec="seconds"), **cmp}
            p = self._eval_path(d, version)
            p.parent.mkdir(exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(p)
            self._rebuild_report(job_id, version, result)
            self._set(job_id, eval=None)
        except Exception as e:
            if not (isinstance(e, Cancelled) or job_id in self._cancel):
                (d / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
                self._set(job_id, eval={**ev, "state": "error", "error": f"評估失敗：{e}"})
        finally:
            shutil.rmtree(work, ignore_errors=True)
            self._finish(job_id)

    # ---- 逐筆刪除 ----
    def _rel(self, p: Path) -> str:
        try:
            return p.resolve().relative_to(config.ROOT.resolve()).as_posix()
        except ValueError:
            return p.resolve().relative_to(self.root.resolve().parent).as_posix()

    def delete_plan(self, job_id: str) -> dict:
        """刪除確認視窗：列出這筆任務在 data/jobs/<id> 底下的所有檔案（僅供顯示）。"""
        d = self.dir(job_id)
        st = self.describe(self.status(job_id))
        files = []
        for p in sorted(x for x in d.rglob("*") if x.is_file()):
            rel_in_job = p.relative_to(d).as_posix()
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            files.append({"name": rel_in_job, "path": self._rel(p), "label": _label(rel_in_job), "size": size})
        records = []
        if self.store.has_job(job_id):
            records.append({"label": "個人檔案中的歷次分數紀錄", "path": self._rel(self.store.path) + f"（jobs 表 id={job_id}）"})
        busy = st["busy"]
        token = hashlib.sha1(json.dumps([job_id, st.get("created")]).encode()).hexdigest()   # 舊版前端相容用，不再比對檔案清單
        return {"id": job_id, "filename": st.get("filename"), "created": st.get("created"), "state": st.get("state"),
                "dir": self._rel(d), "incomplete": bool(st.get("delete_incomplete")),
                "deletable": st["deletable"], "busy": busy,
                "reason": None if st["deletable"] else "正在刪除中",
                "files": files, "records": records, "token": token,
                "total_size": sum(f["size"] for f in files)}

    def delete(self, job_id: str, token: str | None = None) -> dict:
        """從歷史紀錄直接刪除整個任務資料夾 data/jobs/<id>（含分析、修正版、報告、暫存檔）與歷次分數紀錄。

        任務仍在處理（排隊、分析、輸出、評估）時：先要求背景工作停止，最多等 cancel_wait 秒；
        等不到就回傳 pending，背景工作停止後會自行完成刪除，不會留下半套資料。
        """
        lock = self._job_lock(job_id)
        if not lock.acquire(timeout=5):
            raise JobBusy("這筆任務正在刪除中，請稍候")
        try:
            self.dir(job_id)   # 不存在 → KeyError（已刪除）
            with self._guard:
                busy = self._busy.get(job_id)
                if busy == "delete":
                    raise JobBusy("這筆任務正在刪除中，請稍候")
                if busy:
                    self._cancel[job_id] = "waiting"
                    if job_id in self._pending:   # 還在排隊：直接移出佇列，不必等
                        self._pending.remove(job_id)
                        self._busy.pop(job_id, None)
            if busy:
                deadline = time.monotonic() + self.cancel_wait
                while self.busy(job_id) and time.monotonic() < deadline:
                    time.sleep(0.2)
                with self._guard:
                    if self._busy.get(job_id):
                        self._cancel[job_id] = "detached"   # 背景工作停止後由 _finish 完成刪除
                        return {"ok": False, "pending": True, "removed": [], "failed": [], "remaining": None,
                                "message": "正在停止處理中的工作，停止後會自動刪除。"}
            with self._guard:
                self._cancel.pop(job_id, None)   # 背景工作已停止
            return self._purge(job_id)
        finally:
            lock.release()

    def _purge(self, job_id: str) -> dict:
        """實際刪除。順序：任務檔案 → 子資料夾 → 歷次分數 → 狀態檔與任務資料夾。

        狀態檔代表「歷史清單裡的這筆紀錄」，因此最後處理：只要還有檔案或資料夾沒清掉，
        狀態檔就保留（並標記刪除未完成），紀錄留在歷史清單，可以再按一次刪除重試。
        被鎖住的檔案（例如瀏覽器剛停止播放、防毒軟體掃描中）會短暫重試。
        """
        try:
            d = self.dir(job_id)
        except KeyError:
            return {"ok": True, "removed": [], "failed": [], "remaining": None, "job_dir": str(self.root / job_id)}
        self._mark(job_id, "delete")
        try:
            status_file = d / "status.json"
            status_text = status_file.read_text(encoding="utf-8") if status_file.exists() else None
            removed, failed = [], []

            # 1. 資料夾內所有檔案（狀態檔除外），包含確認後才出現的檔案
            for p in sorted((x for x in d.rglob("*") if x.is_file()), key=lambda x: x.as_posix()):
                rel = p.relative_to(d).as_posix()
                if rel == "status.json":
                    continue
                err = _unlink_retry(p)
                if err:
                    failed.append({"path": self._rel(p), "label": _label(rel), "error": err})
                else:
                    removed.append(self._rel(p))

            # 2. 子資料夾（深的先）
            for sub in sorted((x for x in d.rglob("*") if x.is_dir()), key=lambda x: len(x.parts), reverse=True):
                try:
                    sub.rmdir()
                except OSError:
                    if not failed:
                        failed.append({"path": self._rel(sub), "label": "子資料夾", "error": "資料夾內仍有檔案"})

            # 3. 歷次分數紀錄
            if not failed:
                try:
                    self.store.delete_job(job_id)
                except Exception as e:
                    failed.append({"path": self._rel(self.store.path), "label": "歷次分數紀錄", "error": str(e)})

            # 4. 狀態檔＋任務資料夾：資料夾移不掉就把狀態檔寫回，紀錄不會從歷史清單消失
            if not failed:
                err = _unlink_retry(status_file) if status_file.exists() else None
                if err:
                    failed.append({"path": self._rel(status_file), "label": _label("status.json"), "error": err})
                else:
                    for attempt in range(15):
                        try:
                            d.rmdir()
                            break
                        except FileNotFoundError:
                            break
                        except OSError as e:
                            if attempt == 14:
                                if status_text is not None:
                                    status_file.write_text(status_text, encoding="utf-8")
                                failed.append({"path": self._rel(d), "label": "任務資料夾",
                                               "error": _why(e) + "（資料夾本身被其他程式開啟，例如檔案總管或命令列視窗的目前位置）"})
                            else:
                                time.sleep(0.2)
                    if not failed:
                        removed.append(self._rel(status_file))
        finally:
            self._mark(job_id, None)   # 先解除標記，重試用的計畫才會是可刪除狀態
        remaining = None
        if status_file.exists():
            if failed:
                st = json.loads(status_file.read_text(encoding="utf-8"))
                st["delete_incomplete"] = True
                status_file.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            remaining = self.delete_plan(job_id)
        return {"ok": not failed and not d.exists(), "removed": removed, "failed": failed, "remaining": remaining,
                "job_dir": str(d.resolve()) if d.exists() else str(d)}
