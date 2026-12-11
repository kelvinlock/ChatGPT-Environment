"""各階段實際耗時：寫入 analysis.json／render.json／評估結果的 "timings"，並印在伺服器終端機。"""
from __future__ import annotations

import sys
import threading
import time
from contextlib import contextmanager


class StageTimer:
    def __init__(self, label: str, echo: bool = True):
        self.label = label
        self.echo = echo
        self.items: list[dict] = []
        self._t0 = time.perf_counter()
        self._lock = threading.Lock()

    @contextmanager
    def stage(self, name: str):
        t = time.perf_counter()
        try:
            yield
        finally:
            self.add(name, time.perf_counter() - t)

    def add(self, name: str, seconds: float) -> None:
        with self._lock:
            self.items.append({"stage": name, "seconds": round(seconds, 2)})
        if self.echo:
            line = f"[FillerFix 耗時] {self.label}｜{name}：{seconds:.1f} 秒"
            try:
                print(line, flush=True)
            except Exception:   # 終端機編碼不支援中文時不影響主流程
                try:
                    sys.stdout.buffer.write((line + "\n").encode("utf-8", "replace"))
                    sys.stdout.flush()
                except Exception:
                    pass

    def result(self) -> dict:
        total = time.perf_counter() - self._t0
        if self.echo:
            self.add("合計", total)
            with self._lock:
                self.items.pop()
        return {"stages": list(self.items), "total": round(total, 2)}
