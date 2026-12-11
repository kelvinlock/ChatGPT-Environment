"""評分模型 V1（情境式綜合口語評分）：公式、參數驗證、長度不變性、場景切換、極端值、無語音、
聽感負荷重疊、修正前後一致性、同類統計、資料庫升級，以及分析 → 輸出 → 評估的端對端流程。"""
import copy
import io
import json
import sqlite3
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from fillerfix.config import SCORING_V1, USE_CASES, validate_scoring_params
from fillerfix.profile import ProfileStore
from fillerfix.scoring import (advice, raw_metrics_v1, score_curve, score_v1, scoring_delta,
                               summarize_scores)

PM = 0.3   # 停頓門檻（秒），與 Settings.pause_min 預設相同


def F(start, end, delay=None):
    """測試用贅詞：只需要 start、end、delay。"""
    return NS(start=start, end=end, delay=delay)


def P(start, dur):
    return {"start": start, "end": start + dur, "duration": dur, "long": dur >= 1.5}


# ---- 曲線 ------------------------------------------------------------------

def test_curve_anchor_points():
    for r in (2.0, 8.0, 12.5):
        assert score_curve(0, r) == 100.0
        assert score_curve(r, r) == pytest.approx(80.0)
        assert score_curve(2 * r, r) == pytest.approx(50.0)
    xs = [0, 1, 2, 5, 10, 50, 1000]
    ys = [score_curve(x, 5.0) for x in xs]
    assert ys == sorted(ys, reverse=True)           # 單調遞減
    assert score_curve(1e6, 5.0) > 0                # 沒有地板、不會被截成 0（只是趨近 0）
    for bad in (-1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            score_curve(bad, 5.0)
    with pytest.raises(ValueError):
        score_curve(1.0, 0)


# ---- 參數驗證 --------------------------------------------------------------

def test_default_params_valid_and_documented_values():
    validate_scoring_params(SCORING_V1)
    assert SCORING_V1["version"] == "V1" and set(USE_CASES) == {"teach", "interview", "speech"}
    assert SCORING_V1["references"]["teach"] == {"D": 3.0, "L": 12.0, "S": 8.0}
    assert SCORING_V1["references"]["interview"] == {"D": 2.0, "L": 8.0, "S": 5.0}
    assert SCORING_V1["references"]["speech"] == {"D": 2.5, "L": 10.0, "S": 6.0}
    assert SCORING_V1["weights"]["teach"] == {"L": 0.5, "D": 0.3, "P": 0.2}
    assert SCORING_V1["weights"]["interview"] == {"L": 0.2, "D": 0.3, "P": 0.5}
    assert SCORING_V1["weights"]["speech"] == {"L": 0.35, "D": 0.35, "P": 0.30}
    for w in SCORING_V1["weights"].values():
        assert sum(w.values()) == pytest.approx(1.0)


def _mut(fn):
    p = copy.deepcopy(SCORING_V1)
    fn(p)
    return p


@pytest.mark.parametrize("mutate", [
    lambda p: p["weights"]["teach"].update(L=0.6),                 # 權重總和不是 1
    lambda p: p["weights"]["speech"].update(D=-0.35, L=1.05),       # 負權重
    lambda p: p["references"]["teach"].update(D=0),                 # 參考值必須 > 0
    lambda p: p["references"]["interview"].update(L=float("nan")),
    lambda p: p["references"]["speech"].pop("S"),                   # 缺指標
    lambda p: p["weights"].pop("interview"),                        # references 與 weights 場景不一致
    lambda p: p["curve"].update(k=0),
    lambda p: p["sp_weights"].update(D=0.7),                        # SP 權重總和不是 1
    lambda p: p.pop("curve"),
])
def test_invalid_params_rejected(mutate):
    bad = _mut(mutate)
    with pytest.raises(ValueError):
        validate_scoring_params(bad)
    with pytest.raises(ValueError):                                  # 計分時也會擋下（含任務快照被改壞）
        score_v1([], [], 60, 300, "speech", PM, params=bad)


def test_unknown_usecase_rejected():
    with pytest.raises(ValueError):
        score_v1([], [], 60, 300, "nope", PM)


# ---- 長度不變性與場景 ------------------------------------------------------

def _scaled(n):
    """同樣的指標比例，影片長度放大 n 倍（贅詞、停頓、語言單位數都同比例增加）。"""
    fillers, pauses = [], []
    for k in range(n):
        base = 60.0 * k
        fillers += [F(base + 5, base + 5.3, 0.2), F(base + 20, base + 20.9, 0.7), F(base + 40, base + 40.5)]
        pauses += [P(base + 10, 1.0), P(base + 30, 1.3)]
    return fillers, pauses, 60.0 * n, 300 * n


@pytest.mark.parametrize("usecase", list(USE_CASES))
def test_same_ratios_same_score_regardless_of_length(usecase):
    results = [score_v1(*_scaled(n)[:4], usecase, PM) for n in (1, 2, 5)]
    assert all(r["valid"] for r in results)
    for r in results[1:]:
        assert r["Q"] == pytest.approx(results[0]["Q"], rel=1e-12)
        for k in ("SL", "SD", "SS", "SP"):
            assert r["sub"][k] == pytest.approx(results[0]["sub"][k], rel=1e-12)
        for k in ("D", "L", "S"):
            assert r["raw"][k] == pytest.approx(results[0]["raw"][k], rel=1e-12)


def test_scenarios_use_own_references_and_weights():
    f, p, total, units = _scaled(1)
    qs = {}
    for uc in USE_CASES:
        r = score_v1(f, p, total, units, uc, PM)
        ref, w = SCORING_V1["references"][uc], SCORING_V1["weights"][uc]
        sd, sl, ss = (100 / (1 + 0.25 * (r["raw"][m] / ref[m]) ** 2) for m in "DLS")
        sp = 0.5 * sd + 0.5 * ss
        assert r["Q"] == pytest.approx(w["L"] * sl + w["D"] * sd + w["P"] * sp)
        assert r["sub"]["SP"] == pytest.approx(sp)
        assert r["usecase"] == uc and r["weights"] == w and r["references"] == ref
        qs[uc] = r["Q"]
    # 同一支影片：參考值愈嚴格（面試）分數愈低，授課容忍度最高
    assert qs["teach"] > qs["speech"] > qs["interview"]
    # 完全達到參考值時三項子分數都是 80 → Q = 80
    ref = SCORING_V1["references"]["speech"]
    raw_hit = score_v1([], [], 100.0, 1000, "speech", PM)
    assert raw_hit["Q"] == 100.0
    # 直接檢查「x = r」：以 D 剛好等於參考值、其他為 0 的情況
    d_only = score_v1([F(1, 1.1, 0.0)] * 0 + [F(i, i + 0.01, 0.0) for i in range(25)], [], 1000.0, 1000, "speech", PM)
    assert d_only["raw"]["D"] == pytest.approx(ref["D"]) and d_only["sub"]["SD"] == pytest.approx(80.0)


def test_scores_are_not_rounded():
    r = score_v1(*_scaled(1)[:4], "teach", PM)
    assert r["Q"] != round(r["Q"], 1) and r["raw"]["L"] != round(r["raw"]["L"], 1)
    assert isinstance(r["Q"], float)
    json.dumps(r)    # 可直接寫進 analysis.json


# ---- 極端值與無效資料 ------------------------------------------------------

def test_extreme_values_do_not_floor_to_zero():
    many = [F(i * 0.5, i * 0.5 + 0.3, 0.7) for i in range(200)]
    long_pauses = [P(i * 3.0, 2.5) for i in range(40)]
    r = score_v1(many, long_pauses, 120.0, 400, "interview", PM)
    assert r["valid"] and 0 < r["Q"] < 20            # 很低，但不是被截成 0
    worse = score_v1(many + many, long_pauses, 120.0, 400, "interview", PM)
    assert 0 < worse["Q"] < r["Q"]                   # 仍能區分「更糟」
    clean = score_v1([], [], 120.0, 400, "interview", PM)
    assert clean["valid"] and clean["Q"] == 100.0    # 有效語音且沒有問題才是 100


@pytest.mark.parametrize("total,units", [(0.0, 0), (60.0, 0), (60.0, 3), (2.0, 50), (4.99, 100), (float("nan"), 50)])
def test_no_speech_or_too_little_data_is_not_scored(total, units):
    r = score_v1([], [], total, units, "speech", PM)
    assert r["valid"] is False and r["Q"] is None and r["invalid_reason"]
    assert all(v is None for v in r["sub"].values())
    assert r["Q"] != 100.0
    assert any("無法有效評分" in t for t in advice({"scoring": r, "filler_density": 0, "hesitation_count": 0,
                                                    "long_pause_count": 0, "speech_rate_cpm": 0}))


# ---- 聽感負荷的重複統計 ----------------------------------------------------

def test_overlapping_fillers_counted_once():
    a, b = F(1.0, 1.5, 0.2), F(1.2, 1.8, 0.7)
    on = raw_metrics_v1([a, b], [], 100.0, 500, PM, dedupe=True)
    off = raw_metrics_v1([a, b], [], 100.0, 500, PM, dedupe=False)
    assert on["filler_delay_seconds"] == pytest.approx(0.7)     # 同一處只取最大延遲
    assert off["filler_delay_seconds"] == pytest.approx(0.9)    # 不校正會重複統計
    far = raw_metrics_v1([a, F(5.0, 5.5, 0.7)], [], 100.0, 500, PM)
    assert far["filler_delay_seconds"] == pytest.approx(0.9)    # 不重疊的照常相加


def test_pause_time_covered_by_filler_not_double_counted():
    filler = F(10.0, 10.5)                    # 詞彙型贅詞：延遲＝實際長度 0.5 秒
    pause = P(9.8, 1.2)                       # 靜音 9.8～11.0，其中 10.0～10.5 其實是贅詞
    on = raw_metrics_v1([filler], [pause], 100.0, 500, PM, dedupe=True)
    off = raw_metrics_v1([filler], [pause], 100.0, 500, PM, dedupe=False)
    assert off["excess_pause_seconds"] == pytest.approx(0.9)
    assert on["excess_pause_seconds"] == pytest.approx(0.4)
    assert on["overlap_adjustment_seconds"] == pytest.approx(0.5)
    assert on["excess_pause_seconds_unadjusted"] == pytest.approx(0.9)
    assert on["L"] == pytest.approx(on["filler_delay_seconds"] + on["excess_pause_seconds"])   # T = 100 → 百分比相同
    assert on["L"] == pytest.approx(100 * 0.5 / 100 + on["S"])                                 # L = 贅詞延遲占比 + S
    assert off["L"] > on["L"]
    # 沒有時間重疊時，校正不改變任何數字
    clean = raw_metrics_v1([F(1, 1.2, 0.2)], [P(5, 1.0)], 100.0, 500, PM)
    clean_off = raw_metrics_v1([F(1, 1.2, 0.2)], [P(5, 1.0)], 100.0, 500, PM, dedupe=False)
    assert clean == {**clean_off}


# ---- 修正前後一致性 --------------------------------------------------------

def test_delta_only_between_identical_rules():
    f, p, total, units = _scaled(1)
    before = score_v1(f, p, total, units, "speech", PM)
    after = score_v1(f[:2], p[:1], total - 5, units - 10, "speech", PM, params=before["params"])
    d = scoring_delta(before, after)
    assert d["Q"] == pytest.approx(after["Q"] - before["Q"]) and d["Q"] > 0
    assert d["D"] == pytest.approx(after["raw"]["D"] - before["raw"]["D"])
    # 場景、版本或參數不同 → 不比較
    other_uc = score_v1(f[:2], p[:1], total, units, "teach", PM)
    assert scoring_delta(before, other_uc) is None
    tweaked = copy.deepcopy(before["params"]); tweaked["curve"]["k"] = 0.3
    assert scoring_delta(before, score_v1(f[:2], p[:1], total, units, "speech", PM, params=tweaked)) is None
    # 任一邊無法評分 → 不比較
    assert scoring_delta(before, score_v1([], [], 1.0, 0, "speech", PM)) is None
    assert scoring_delta(None, after) is None


def test_params_snapshot_is_independent_copy():
    r = score_v1([], [], 60.0, 300, "speech", PM)
    r["params"]["weights"]["speech"]["L"] = 0.99          # 改快照不會動到全域設定
    assert SCORING_V1["weights"]["speech"]["L"] == 0.35


# ---- 同類型統計與資料庫 ----------------------------------------------------

def test_summarize_scores_uses_only_given_data():
    e = summarize_scores([])
    assert e["n"] == 0 and e["mean"] is None and e["median"] is None and e["std"] is None
    one = summarize_scores([70.0])
    assert one["n"] == 1 and one["mean"] == 70.0 and one["std"] is None      # 單筆不假裝有標準差
    s = summarize_scores([70.0, 80.0, 90.0, None])
    assert (s["n"], s["mean"], s["median"]) == (3, 80.0, 80.0) and s["std"] == pytest.approx(10.0)


def test_score_stats_from_real_rows_only(tmp_path):
    store = ProfileStore(tmp_path / "p.db")
    assert store.score_stats("teach")["n"] == 0 and store.score_stats("teach")["mean"] is None
    store.record_job("a", "甲", "a.mp4", 50, 5, 3, 60, q=70.0, usecase="teach", scoring_version="V1")
    store.record_job("b", "甲", "b.mp4", 50, 5, 3, 60, q=90.0, usecase="teach", scoring_version="V1")
    store.record_job("c", "乙", "c.mp4", 50, 5, 3, 60, q=40.0, usecase="speech", scoring_version="V1")
    store.record_job("d", "乙", "d.mp4", 50, 5, 3, 60)                       # 舊版紀錄：沒有 Q，不納入
    store.record_job("e", "乙", "e.mp4", 50, 5, 3, 60, q=None, usecase="teach", scoring_version="V1")   # 無法評分
    t = store.score_stats("teach")
    assert (t["n"], t["mean"], t["median"]) == (2, 80.0, 80.0) and t["std"] == pytest.approx(14.142135, abs=1e-5)
    assert store.score_stats("speech")["n"] == 1 and store.score_stats("interview")["n"] == 0
    assert store.score_stats("teach", user="乙")["n"] == 0
    h = {r["id"]: r for r in store.history("甲")}
    assert h["a"]["q_score"] == 70.0 and h["a"]["usecase"] == "teach" and h["a"]["scoring_version"] == "V1"


def test_old_database_is_upgraded_without_losing_rows(tmp_path):
    path = tmp_path / "old.sqlite3"
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE users (name TEXT PRIMARY KEY, created TEXT);
        CREATE TABLE jobs (id TEXT PRIMARY KEY, user TEXT, filename TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP,
                           p_index REAL, l_index REAL, filler_count INTEGER, duration REAL);
        INSERT INTO jobs(id, user, filename, p_index, l_index, filler_count, duration) VALUES ('x', '甲', 'x.mp4', 61, 4.5, 7, 80);
    """)
    c.commit(); c.close()
    store = ProfileStore(path)
    ProfileStore(path)                                  # 再開一次：欄位已存在也不會出錯
    row = store.history("甲")[0]
    assert row["p_index"] == 61 and row["q_score"] is None and row["usecase"] is None and row["scoring_version"] is None


# ---- 建議文字 --------------------------------------------------------------

def test_advice_is_hedged_and_scenario_relative():
    f, p, total, units = _scaled(1)
    sc = score_v1(f * 3, p, total, units, "teach", PM)
    m = {"scoring": sc, "filler_density": sc["raw"]["D"], "hesitation_count": 5, "long_pause_count": 2,
         "speech_rate_cpm": 280.0, "top_term": "然後"}
    text = "\n".join(advice(m))
    assert "授課影片" in text and "不是文獻標準" in text or "實驗設定" in text
    for absolute in ("記憶會下降", "[3]", "聽起來更有自信", "一定", "必須"):
        assert absolute not in text
    assert "無法分辨停頓" in text and "不計入評分" in text


# ---- 伺服器：場景隨上傳記入任務 -------------------------------------------

def test_upload_records_usecase(tmp_path):
    from fillerfix.jobs import JobManager
    from fillerfix.server import create_app

    mgr = JobManager(root=tmp_path / "jobs", store=ProfileStore(tmp_path / "p.db"))
    mgr.start_analysis = lambda job_id: None
    client = TestClient(create_app(mgr))
    a = client.post("/api/jobs", files={"file": ("a.wav", b"RIFF")}, data={"user": "甲", "usecase": "teach"})
    assert a.status_code == 200 and client.get(f"/api/jobs/{a.json()['id']}").json()["usecase"] == "teach"
    b = client.post("/api/jobs", files={"file": ("b.wav", b"RIFF")}, data={"user": "甲"})        # 沒傳 → 預設演講簡報
    assert client.get(f"/api/jobs/{b.json()['id']}").json()["usecase"] == "speech"
    bad = client.post("/api/jobs", files={"file": ("c.wav", b"RIFF")}, data={"user": "甲", "usecase": "x"})
    assert bad.status_code == 400
    assert len(list((tmp_path / "jobs").iterdir())) == 2   # 被拒絕的上傳不留下任務資料夾
    with pytest.raises(ValueError):
        mgr.create("d.wav", io.BytesIO(b"x"), "甲", "nope")


# ---- 端對端：分析 → 輸出 → 評估 --------------------------------------------

def test_pipeline_scoring_and_before_after_consistency(tmp_path):
    from fillerfix.config import Settings
    from fillerfix.pipeline import analyze, render, rescore_output
    from test_e2e import WORDS, make_video
    from test_launch_eval import WORDS_CORRECTED

    job = tmp_path / "job"
    job.mkdir()
    make_video(job / "input.mp4", tmp_path)
    store = ProfileStore(tmp_path / "p.db")
    s = Settings()
    # 修改「全域預設」不應影響已建立任務：任務使用自己的參數快照
    custom = copy.deepcopy(SCORING_V1)
    custom["references"]["teach"]["D"] = 4.0
    custom["min_duration_seconds"], custom["min_language_units"] = 3.0, 5   # 測試影片很短，修正後更短，所以放寬資料量門檻
    a = analyze(job, job / "input.mp4", "測試者", s, store=store, words_override=WORDS, usecase="teach",
                scoring_params=custom)
    sc = a["metrics"]["scoring"]
    assert a["usecase"] == "teach" and sc["usecase"] == "teach" and sc["version"] == "V1" and sc["valid"]
    assert sc["params"] == custom and sc["references"]["D"] == 4.0
    assert a["metrics"]["P"] is not None and a["metrics"]["legacy_version"] == "V0"     # 舊版 P、L 仍保留
    # 原始指標與網頁既有的贅詞密度一致
    assert sc["raw"]["D"] == pytest.approx(100 * a["metrics"]["filler_count"] / a["metrics"]["char_count"])
    assert sc["raw"]["unit_count"] == a["metrics"]["char_count"] and sc["raw"]["duration"] == a["duration"]
    again = score_v1([], [], 1, 1, "teach", PM)   # 只確認函式可直接呼叫；真正的重算見下
    assert again["valid"] is False
    row = store.history("測試者")[0]
    assert row["q_score"] == pytest.approx(sc["Q"]) and row["usecase"] == "teach" and row["scoring_version"] == "V1"
    assert (job / "report.pdf").stat().st_size > 10_000                                  # V1 版 PDF 可產生
    saved = json.loads((job / "analysis.json").read_text(encoding="utf-8"))
    assert saved["metrics"]["scoring"]["Q"] == sc["Q"]                                   # 完整精度寫入

    render(job, None, s, store=store)
    ev = rescore_output(job, "corrected.mp4", tmp_path / "work", store=store, words_override=WORDS_CORRECTED)
    o, c = ev["original"]["scoring"], ev["corrected"]["scoring"]
    assert o["Q"] == sc["Q"]
    assert (o["usecase"], o["version"], o["params"], o["weights"], o["references"]) == \
           (c["usecase"], c["version"], c["params"], c["weights"], c["references"])
    assert c["params"] == custom                                                          # 沿用原始快照，不是目前的全域設定
    assert o["valid"] and c["valid"], (o["invalid_reason"], c["invalid_reason"], c["raw"])
    assert ev["delta"]["scoring"]["Q"] == pytest.approx(c["Q"] - o["Q"]) and c["Q"] > o["Q"]
    assert "V1" in ev["rules"]["scoring"] and "授課影片" in ev["rules"]["scoring"]
    assert store.history("測試者")[0]["q_score"] == pytest.approx(sc["Q"])               # 評估不新增歷次分數
    assert len(store.history("測試者")) == 1

    # PDF 帶入修正前後 V1 分數
    from fillerfix.report import build_report, v1_eval_rows

    rows = v1_eval_rows(ev)
    assert rows[0][0].startswith("口語表達品質指數 Q") and rows[0][3].startswith("+")
    build_report(a, tmp_path / "r.pdf", {"removed_count": 2, "removed_seconds": 1.0, "original_duration": 6.8,
                                         "output_duration": 5.1}, dict(ev, evaluated="t", output="corrected.mp4"))
    assert (tmp_path / "r.pdf").stat().st_size > 10_000


def test_legacy_job_keeps_v0_and_report_still_builds(tmp_path):
    """usecase=None：舊任務（沒有場景）維持舊版 P、L；修正前後比較也不會混入 V1。"""
    from fillerfix.config import Settings
    from fillerfix.pipeline import analyze, render, rescore_output
    from test_e2e import WORDS, make_video
    from test_launch_eval import WORDS_CORRECTED

    job = tmp_path / "job"
    job.mkdir()
    make_video(job / "input.mp4", tmp_path)
    store = ProfileStore(tmp_path / "p.db")
    a = analyze(job, job / "input.mp4", "測試者", Settings(), store=store, words_override=WORDS, usecase=None)
    assert "scoring" not in a["metrics"] and a["usecase"] is None and (job / "report.pdf").exists()
    assert store.history("測試者")[0]["q_score"] is None
    render(job, None, Settings(), store=store)
    ev = rescore_output(job, "corrected.mp4", tmp_path / "work", store=store, words_override=WORDS_CORRECTED)
    assert ev["original"]["scoring"] is None and ev["corrected"]["scoring"] is None and ev["delta"]["scoring"] is None
    assert ev["corrected"]["P"] > ev["original"]["P"] and "V0" in ev["rules"]["scoring"]


def test_short_clip_reports_cannot_score_in_pdf(tmp_path):
    from fillerfix.config import Settings
    from fillerfix.pipeline import analyze
    from test_e2e import WORDS, make_video

    job = tmp_path / "job"
    job.mkdir()
    make_video(job / "input.mp4", tmp_path)
    strict = copy.deepcopy(SCORING_V1)
    strict["min_duration_seconds"] = 60.0          # 6.8 秒的測試影片因此「資料不足」
    a = analyze(job, job / "input.mp4", "測試者", Settings(), store=ProfileStore(tmp_path / "p.db"),
                words_override=WORDS, usecase="speech", scoring_params=strict)
    sc = a["metrics"]["scoring"]
    assert sc["valid"] is False and sc["Q"] is None and "不足" in sc["invalid_reason"]
    assert ProfileStore(tmp_path / "p.db").history("測試者")[0]["q_score"] is None      # 不記錄假分數
    assert (job / "report.pdf").stat().st_size > 10_000                                 # 報告顯示「無法評分」仍可產生
