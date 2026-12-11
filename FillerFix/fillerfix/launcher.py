"""啟動程式（啟動系統.bat 呼叫 python -m fillerfix launch）。

順序：
  1. 先確認 127.0.0.1:8000 是否已有 FillerFix 在執行 → 有就直接開啟現有頁面。
  2. 連接埠被其他程式占用 → 在終端顯示原因，不開瀏覽器。
  3. 否則啟動伺服器（子程序），每 0.5 秒確認健康檢查與首頁都已正常回應，才開啟瀏覽器；
     伺服器提早結束或逾時都在終端顯示原因。

只用標準函式庫，避免在伺服器就緒前就載入大型套件。
"""
from __future__ import annotations

import http.client
import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from urllib.parse import urlsplit

from .config import ROOT

POLL = 0.5
# 不經過系統 Proxy：有些電腦的 Proxy 不會略過 127.0.0.1，健康檢查會被送到 Proxy
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get(url: str, timeout: float) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read(200_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""


def _listening(base: str, timeout: float = 5.0) -> bool | None:
    """True：有程式接受連線；False：被拒（沒有程式在聽）；None：沒有回應。

    Windows 連到沒有程式在聽的本機連接埠時，約 2 秒後才回報拒絕連線，所以這裡的逾時要比 2 秒長，
    否則會把「沒有執行」誤判成「被其他程式占用」。
    """
    u = urlsplit(base)
    try:
        socket.create_connection((u.hostname, u.port or 80), timeout=timeout).close()
        return True
    except socket.timeout:
        return None
    except OSError:   # ConnectionRefusedError 等
        return False


def probe(base: str, timeout: float = 3.0, connect_timeout: float = 5.0) -> tuple[str, str]:
    """回傳 ("ready" | "down" | "other", 說明)。

    ready：健康檢查（舊版沒有則略過）、首頁與前端程式都正常回應，而且確實是 FillerFix。
    down：連不上（沒有程式在聽這個連接埠）。
    other：有程式回應，但不是可用的 FillerFix。
    """
    listening = _listening(base, connect_timeout)
    if listening is False:
        return "down", "沒有程式在聽這個連接埠"
    if listening is None:
        return "other", "連接埠沒有回應"
    try:
        code, body = _get(base + "/api/health", timeout)
    except http.client.HTTPException as e:   # 回應的不是 HTTP（例如其他協定的程式）
        return "other", f"連接埠有程式在聽，但回應的不是 HTTP（{type(e).__name__}）"
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, ConnectionRefusedError):
            return "down", "連線被拒"
        return "other", f"連接埠有程式在聽，但沒有正常的 HTTP 回覆（{reason}）"
    if code == 200:
        try:
            if json.loads(body).get("app") != "FillerFix":
                return "other", "連接埠上執行的是其他程式"
        except ValueError:
            return "other", "連接埠上執行的是其他程式"
    elif code != 404:   # 404：沒有健康檢查的舊版 FillerFix，改看首頁
        return "other", f"健康檢查回應 HTTP {code}"
    try:
        code, body = _get(base + "/", timeout)
        if code != 200 or "FillerFix" not in body:
            return "other", f"首頁回應 HTTP {code}，不是 FillerFix 頁面"
        code, _ = _get(base + "/static/app.js", timeout)
        if code != 200:
            return "other", f"前端程式回應 HTTP {code}"
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        return "other", f"首頁沒有正常回應（{getattr(e, 'reason', e)}）"
    return "ready", "FillerFix"


def open_browser(url: str) -> None:
    try:
        ok = webbrowser.open(url)
    except Exception:
        ok = False
    if not ok:
        print(f"無法自動開啟瀏覽器，請手動開啟 {url}", flush=True)


def _stop(proc: subprocess.Popen, wait: float = 10.0) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(wait)
        except subprocess.TimeoutExpired:
            proc.kill()


def launch(host: str = "127.0.0.1", port: int = 8000, timeout: float = 60.0, serve_args: list[str] | None = None) -> int:
    base = f"http://{host}:{port}"
    print("正在啟動 FillerFix…（確認是否已在執行）", flush=True)
    state, why = probe(base)
    if state == "ready":
        print(f"FillerFix 已在執行，直接開啟現有頁面：{base}", flush=True)
        open_browser(base)
        return 0
    if state == "other":
        print(f"無法啟動 FillerFix：{host}:{port} 已被其他程式使用（{why}）。", flush=True)
        print("請關閉占用這個連接埠的程式後再試一次。", flush=True)
        return 2

    cmd = [sys.executable, "-m", "fillerfix", "serve", "--host", host, "--port", str(port), *(serve_args or [])]
    try:
        proc = subprocess.Popen(cmd, cwd=str(ROOT))
    except OSError as e:
        print(f"無法啟動 FillerFix 伺服器：{e}", flush=True)
        return 1

    t0 = time.monotonic()
    print("正在啟動 FillerFix…", flush=True)
    shown = 0
    try:
        while True:
            code = proc.poll()
            if code is not None:
                # 也可能是另一個同時啟動的 FillerFix 先占用了連接埠：那就直接用它
                if probe(base)[0] == "ready":
                    print(f"FillerFix 已在執行，直接開啟現有頁面：{base}", flush=True)
                    open_browser(base)
                    return 0
                print(f"\nFillerFix 伺服器啟動失敗（結束代碼 {code}）。詳細原因見上方訊息。", flush=True)
                print(f"常見原因：連接埠 {port} 被占用、缺少套件（請執行 .venv\\Scripts\\python.exe -m pip install -r requirements.txt）。",
                      flush=True)
                return 1
            state, why = probe(base, connect_timeout=0.5)
            if state == "ready":
                break
            waited = time.monotonic() - t0
            if waited > timeout:
                print(f"\n等待 {timeout:.0f} 秒後，{base} 仍未正常回應 FillerFix 頁面（最後狀態：{why}）。", flush=True)
                print("已停止這次啟動。請檢查上方的錯誤訊息，或關閉其他占用資源的程式後再試一次。", flush=True)
                _stop(proc)
                return 1
            if int(waited) // 5 > shown:
                shown = int(waited) // 5
                print(f"正在啟動 FillerFix…（已等待 {int(waited)} 秒）", flush=True)
            time.sleep(POLL)

        print(f"FillerFix 已就緒（{time.monotonic() - t0:.1f} 秒），正在開啟瀏覽器：{base}", flush=True)
        open_browser(base)
        print("要停止 FillerFix，請關閉這個視窗或按 Ctrl+C。", flush=True)
        code = proc.wait()
        if code not in (0, None):
            print(f"\nFillerFix 伺服器已停止（結束代碼 {code}）。詳細原因見上方訊息。", flush=True)
        return code or 0
    except KeyboardInterrupt:
        _stop(proc)
        return 0
