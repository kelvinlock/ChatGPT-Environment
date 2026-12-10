import numpy as np

from conftest import build_track
from fillerfix.asr import Word, to_chars
from fillerfix.config import FILLER_LEXICON, Settings
from fillerfix.evaluate import cohen_kappa, prf
from fillerfix.fillers import match_lexicon, text_candidates
from fillerfix.profile import ProfileStore, acceptance
from fillerfix.repair_audio import click_score, noise_fingerprint, splice
from fillerfix.scoring import professional_index, tier_of
from fillerfix.semantic import RuleScorer
from fillerfix.vad import energy_track, find_pauses

SR = 16_000


def chars_of(text_times):
    return to_chars([Word(t, s, e, 0.9) for t, s, e in text_times])


# ---------- 音訊修復 ----------
def test_splice_length_is_conserved():
    x = build_track(SR, [("v", 1.0), ("s", 0.5), ("v", 1.0)])
    keeps = [(0, 8000), (12000, 20000), (24000, len(x))]
    gap = 800
    out = splice(x, SR, keeps, gap, 20, noise_fingerprint(x, SR))
    assert len(out) == 8000 + 8000 + (len(x) - 24000) + 2 * gap


def test_crossfade_removes_click():
    sr = 48_000
    t = np.arange(sr) / sr
    x = (0.5 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    keeps = [(0, 10_007), (30_011, sr)]   # 在波形中段硬切，必然不連續
    hard = splice(x, sr, keeps, 0, 0.001, None)
    smooth = splice(x, sr, keeps, 480, 20, noise_fingerprint(x + 0.001, sr))
    assert click_score(smooth, sr, [10_007, 10_007 + 480]) < click_score(hard, sr, [10_007])


def test_comfort_noise_matches_floor():
    rng = np.random.default_rng(1)
    x = rng.normal(0, 0.01, SR * 2).astype(np.float32)
    prof = noise_fingerprint(x, SR)
    from fillerfix.repair_audio import comfort_noise

    n = comfort_noise(prof, SR, 1, rng)
    assert abs(np.sqrt(np.mean(n ** 2)) - prof.rms) / prof.rms < 0.05


# ---------- VAD 與停頓 ----------
def test_pause_detection():
    x = build_track(SR, [("s", 0.3), ("v", 1.0), ("s", 0.6), ("v", 1.0), ("s", 2.0), ("v", 0.8), ("s", 0.3)])
    tr = energy_track(x, SR)
    pauses = find_pauses(tr, 0.3, 1.5)
    assert len(pauses) == 2
    assert abs(pauses[0]["duration"] - 0.6) < 0.08 and not pauses[0]["long"]
    assert abs(pauses[1]["duration"] - 2.0) < 0.08 and pauses[1]["long"]


# ---------- 贅詞比對與語意消歧 ----------
def test_lexicon_longest_match():
    chars = chars_of([("就是說", 0, 0.6), ("我們", 0.6, 1.0)])
    hits = match_lexicon(chars, FILLER_LEXICON)
    assert [h[2] for h in hits] == ["就是說"]


def test_repeated_filler_scores_higher_than_connective():
    rule = RuleScorer()
    rep = chars_of([("然後，", 0, 0.4), ("然後", 0.9, 1.3), ("我們", 1.3, 1.7)])
    mid = chars_of([("吃完飯", 0, 0.6), ("然後", 0.6, 0.9), ("去散步", 0.9, 1.5)])
    s_rep, _ = rule.score(rep, 0, 2, "然後", 0.55, "lexical", {(0, 2), (2, 4)})
    s_mid, _ = rule.score(mid, 3, 5, "然後", 0.55, "lexical", {(3, 5)})
    assert s_rep > s_mid + 0.2


def test_conditional_dehua_is_not_filler():
    rule = RuleScorer()
    chars = chars_of([("如果", 0, 0.3), ("下雨", 0.3, 0.6), ("的話", 0.6, 0.9), ("就不去", 0.9, 1.4)])
    s, reasons = rule.score(chars, 4, 6, "的話", 0.30, "lexical", {(4, 6)})
    assert s < 0.2 and any("條件句" in r for r in reasons)


def test_text_candidates_times():
    chars = chars_of([("大家好，", 0, 0.8), ("呃", 1.0, 1.3), ("今天", 1.5, 2.0)])
    c = text_candidates(chars, FILLER_LEXICON, set())
    assert len(c) == 1 and c[0].term == "呃" and abs(c[0].start - 1.0) < 1e-6 and abs(c[0].end - 1.3) < 1e-6


# ---------- 評分 ----------
def test_professional_index_and_tiers():
    s = Settings()
    assert professional_index(0, 100, [], s) == 100
    p = professional_index(5, 100, [{"duration": 1.3}], s)
    assert abs(p - (100 - (1.2 * 5 + 2.0 * 1.0))) < 1e-6
    assert tier_of(0.9, s) == "auto" and tier_of(0.7, s) == "review" and tier_of(0.3, s) == "report"


# ---------- 個人化 ----------
def test_profile_personalization(tmp_path):
    store = ProfileStore(tmp_path / "p.db")
    store.add_custom_term("王老師", "對不對")
    store.record_decisions("王老師", [("然後", True)] * 4 + [("其實", False)] * 4)
    lex, rates, personal = store.lexicon_for("王老師", 3)
    assert "對不對" in lex and "對不對" in personal
    assert rates["然後"] == acceptance(4, 0) and rates["其實"] == acceptance(0, 4)
    assert "然後" in personal and "其實" not in personal


# ---------- 評估 ----------
def test_prf_and_kappa():
    ref = [{"start": 1.0, "end": 1.3}, {"start": 3.0, "end": 3.4}]
    pred = [{"start": 1.05, "end": 1.3}, {"start": 5.0, "end": 5.2}]
    r = prf(pred, ref)
    assert (r["tp"], r["fp"], r["fn"]) == (1, 1, 1) and r["f1"] == 0.5
    assert cohen_kappa(ref, ref, 6.0) == 1.0
