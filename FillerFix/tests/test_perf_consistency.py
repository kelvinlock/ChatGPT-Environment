"""效能調整與數據一致性：P 組成、實際縮短秒數、刪除數與重新偵測數分開、PDF 與網頁同一份評估、
浮水印只混合覆蓋範圍（輸出像素不變）、CPU 執行緒數。"""
import json
import time

import numpy as np
import pytest

from fillerfix.config import Settings
from fillerfix.profile import ProfileStore
from test_e2e import WORDS, make_video
from test_launch_eval import WORDS_CORRECTED, _wait


def test_p_parts_formula_unchanged_and_floor():
    from fillerfix.scoring import professional_index, professional_index_parts

    s = Settings()
    pauses = [{"duration": 1.3}, {"duration": 0.2}]
    pp = professional_index_parts(5, 100, pauses, s)
    # 公式與權重不變：100 − (1.2 × 5% + 2.0 × 1.0 秒)
    assert pp["raw"] == pytest.approx(100 - (1.2 * 5 + 2.0 * 1.0))
    assert pp["P"] == professional_index(5, 100, pauses, s) == pytest.approx(92.0)
    assert not pp["floored"]
    # 長影片：停頓扣分超過 100 → P 截在 0，但組成仍保留程度
    long = [{"duration": 1.0}] * 90
    pp = professional_index_parts(39, 1085, long, s)
    assert pp["P"] == 0.0 and pp["floored"] and pp["raw"] < 0
    assert pp["pause_excess_seconds"] == pytest.approx(63.0)
    assert pp["pause_penalty"] == pytest.approx(126.0)


def test_old_analysis_p_parts_recomputed_same_formula():
    from fillerfix.pipeline import p_parts_of

    a = {"metrics": {"P": 0.0, "filler_count": 39, "char_count": 1085},
         "pauses": [{"duration": 0.96}] * 93, "settings": {}}
    pp = p_parts_of(a)
    assert pp["floored"] and pp["pause_excess_seconds"] == pytest.approx(93 * 0.66, abs=0.01)


def test_cpu_threads_auto_and_explicit(monkeypatch):
    from fillerfix import asr

    monkeypatch.setattr(asr.os, "cpu_count", lambda: 16)
    assert asr.cpu_threads(Settings()) == 8          # 實體核心數（16 邏輯核心 / 2）
    monkeypatch.setattr(asr.os, "cpu_count", lambda: 4)
    assert asr.cpu_threads(Settings()) == 4
    assert asr.cpu_threads(Settings(asr_cpu_threads=6)) == 6


def test_watermark_roi_identical_to_full_frame_blend():
    from fillerfix.repair_video import _apply_wm, _wm_roi, make_watermark

    wm = make_watermark(640, 360)
    if wm is None:
        pytest.skip("沒有 Pillow")
    bgr, alpha = wm
    rng = np.random.default_rng(0)
    frame = rng.integers(0, 256, (360, 640, 3), dtype=np.uint8)
    full = (frame.astype(np.float32) * (1 - alpha) + bgr * alpha).astype(np.uint8)   # 修改前的算法
    out = _apply_wm(frame, _wm_roi(wm))
    assert np.array_equal(out, full)
    assert not np.shares_memory(out, frame)    # 不改到原影格（溶接過渡還會用到）


@pytest.fixture
def rendered(tmp_path):
    from fillerfix.jobs import JobManager
    from fillerfix.pipeline import analyze

    store = ProfileStore(tmp_path / "p.db")
    mgr = JobManager(root=tmp_path / "jobs", store=store)
    src = tmp_path / "src.mp4"
    make_video(src, tmp_path)
    with open(src, "rb") as f:
        job_id = mgr.create("示範.mp4", f, "測試者")
    d = mgr.dir(job_id)
    a = analyze(d, d / "input.mp4", "測試者", mgr.settings, store=store, words_override=WORDS, display_name="示範.mp4")
    assert (d / "preview.mp4").exists() and (d / "render.wav").exists()   # 並行的前處理確實完成
    assert a["timings"]["stages"] and a["timings"]["total"] > 0
    assert json.loads((d / "analysis.json").read_text(encoding="utf-8"))["timings"] == a["timings"]
    mgr._set(job_id, state="ready")
    mgr._mark(job_id, None)
    mgr.start_render(job_id, None)
    _wait(mgr, job_id)
    return mgr, job_id


def test_render_summary_explains_shortening(rendered):
    mgr, job_id = rendered
    s = mgr.render_state(job_id)["summary"]
    a = json.loads((mgr.dir(job_id) / "analysis.json").read_text(encoding="utf-8"))
    fps = a["fps"]
    # 實際縮短＝原長 − 新長；等於「對齊影格後剪掉」−「過渡補回」（差距不超過一格）
    assert s["shortened_seconds"] == pytest.approx(s["original_duration"] - s["output_duration"], abs=0.011)
    assert s["shortened_seconds"] == pytest.approx(s["cut_seconds"] - s["transition_seconds"], abs=1 / fps + 0.02)
    assert s["transition_seconds"] == pytest.approx(len(s["cut_points"]) * Settings().gap_frames / fps, abs=0.011)
    # 使用者刪除的項目分開記錄
    assert s["removed_fillers"] + s["trimmed_pauses"] == s["removed_count"]
    assert s["removed_fillers_counted"] <= s["removed_fillers"]
    assert s["timings"]["stages"]

    from fillerfix.report import result_line

    line = result_line(s)
    assert f"實際縮短 {s['shortened_seconds']:.2f} 秒" in line and f"標記移除 {s['removed_seconds']:.2f} 秒" in line


def test_evaluation_rebuilds_pdf_from_same_data(rendered, monkeypatch):
    mgr, job_id = rendered
    d = mgr.dir(job_id)
    calls = []
    import fillerfix.report as report

    real = report.build_report

    def spy(analysis, dst, summary=None, evaluation=None):
        calls.append((summary, evaluation))
        return real(analysis, dst, summary, evaluation)

    monkeypatch.setattr(report, "build_report", spy)
    before = (d / "report.pdf").stat().st_mtime_ns
    rs = mgr.render_state(job_id)
    mgr.start_evaluation(job_id, rs["version"], words_override=WORDS_CORRECTED)
    _wait(mgr, job_id)
    rs2 = mgr.render_state(job_id)
    ev = rs2["evaluation"]
    assert ev is not None and ev["timings"]["stages"]
    # PDF 用的正是網頁顯示的那份評估與輸出摘要
    assert calls and calls[-1][1] == ev and calls[-1][0] == rs2["summary"]
    assert (d / "report.pdf").stat().st_mtime_ns > before
    assert "P_parts" in ev["original"] and "P_parts" in ev["corrected"]

    # 下載時：報告已是最新，不必重建
    n = len(calls)
    mgr.ensure_report_current(job_id)
    assert len(calls) == n
    # 報告比評估舊（例如功能更新前就評估過）→ 下載時重建一次
    old = time.time() - 3600
    import os

    os.utime(d / "report.pdf", (old, old))
    mgr.ensure_report_current(job_id)
    assert len(calls) == n + 1 and calls[-1][1] == ev


def test_new_render_pdf_has_no_old_evaluation(rendered):
    mgr, job_id = rendered
    rs = mgr.render_state(job_id)
    mgr.start_evaluation(job_id, rs["version"], words_override=WORDS_CORRECTED)
    _wait(mgr, job_id)
    assert mgr.render_state(job_id)["evaluation"] is not None
    mgr.start_render(job_id, None)
    _wait(mgr, job_id)
    rs2 = mgr.render_state(job_id)
    assert rs2["version"] != rs["version"] and rs2["evaluation"] is None
    mgr.ensure_report_current(job_id)   # 沒有新版評估：不會把舊評估放回報告
