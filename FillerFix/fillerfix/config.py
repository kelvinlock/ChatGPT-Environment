"""系統參數：門檻、權重與通用贅詞詞庫。

數值依計畫書第三章設定，均可在開發集上重新調整。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
JOBS_DIR = DATA_DIR / "jobs"
DB_PATH = DATA_DIR / "profiles.sqlite3"

SAMPLE_RATE = 16_000

# ---- 贅詞詞庫 -------------------------------------------------------------
# kind:
#   "hesitation" 填充音（呃、嗯），對應文獻 [1] 的 uh / um
#   "lexical"    詞彙型贅詞（然後、就是、那個），可能同時是正常用詞 → 需要語意消歧
# base: 該詞「確實是贅詞」的先驗分數（語意消歧前）
# delay: 估計造成聽眾的規劃延遲（秒），用於認知負荷 L；None 表示以實際長度計
FILLER_LEXICON: dict[str, dict] = {
    "呃": {"kind": "hesitation", "base": 0.97, "delay": 0.2},
    "額": {"kind": "hesitation", "base": 0.80, "delay": 0.2},
    "欸": {"kind": "hesitation", "base": 0.85, "delay": 0.2},
    "誒": {"kind": "hesitation", "base": 0.85, "delay": 0.2},
    "嗯": {"kind": "hesitation", "base": 0.95, "delay": 0.7},
    "恩": {"kind": "hesitation", "base": 0.90, "delay": 0.7},
    "唔": {"kind": "hesitation", "base": 0.90, "delay": 0.7},
    "啊": {"kind": "hesitation", "base": 0.55, "delay": 0.2},
    "那個": {"kind": "lexical", "base": 0.60, "delay": None},
    "這個": {"kind": "lexical", "base": 0.45, "delay": None},
    "然後": {"kind": "lexical", "base": 0.55, "delay": None},
    "就是": {"kind": "lexical", "base": 0.55, "delay": None},
    "就是說": {"kind": "lexical", "base": 0.70, "delay": None},
    "你知道": {"kind": "lexical", "base": 0.60, "delay": None},
    "你知道嗎": {"kind": "lexical", "base": 0.65, "delay": None},
    "對不對": {"kind": "lexical", "base": 0.45, "delay": None},
    "基本上": {"kind": "lexical", "base": 0.50, "delay": None},
    "其實": {"kind": "lexical", "base": 0.35, "delay": None},
    "所以說": {"kind": "lexical", "base": 0.45, "delay": None},
    "的話": {"kind": "lexical", "base": 0.30, "delay": None},
}

# 引導 Whisper 保留贅詞的提示文字（Whisper 預設會把「呃、嗯」濾掉）
ASR_INITIAL_PROMPT = (
    "嗯，呃，那個，我們今天要講的是，然後就是，呃，這個部分，嗯，你知道嗎，"
    "以下是繁體中文的逐字稿，保留所有的語助詞與停頓。"
)


# ---- 評分模型 V1：情境式綜合口語評分（Context-aware Composite Speech Scoring Model）----------
# 以下全部是本系統「自訂的初始實驗設定」：曲線形狀、各場景參考值（對應 80 分）與權重都不是文獻提供的
# 正式標準，之後應依實際實驗資料調整。調整時只改這裡；每筆分析會把當時的整份參數寫進 analysis.json
# （metrics.scoring.params），修正前後評分、歷史任務都沿用任務自己的快照，不受之後修改影響。
# 舊版評分（V0：P = 100 − (w_filler × 密度% + w_pause × 超額停頓秒數)）仍保留在 scoring.py 與
# Settings.w_filler / w_pause，供實驗比較。
USE_CASES: dict[str, str] = {"teach": "授課影片", "interview": "求職面試", "speech": "演講簡報"}
DEFAULT_USECASE = "speech"
LEGACY_SCORING_VERSION = "V0"

SCORING_V1: dict = {
    "version": "V1",
    "name": "Context-aware Composite Speech Scoring Model V1",
    # Score(x, r) = 100 / (1 + k × (x / r) ** power)；k = 0.25、power = 2 時：x = 0 → 100、x = r → 80、x = 2r → 50
    "curve": {"k": 0.25, "power": 2.0},
    # 各場景的初始參考值 r（x = r 時得 80 分）：D、L、S 皆為百分比
    #   D 冗贅詞密度（贅詞數 ÷ 語言單位數 × 100）
    #   L 聽感負荷（（贅詞預測延遲 + 累計超額停頓）÷ 總長 × 100）
    #   S 超額停頓比例（Σ max(0, 單次停頓 − 0.3 秒) ÷ 總長 × 100）
    "references": {
        "teach": {"D": 3.0, "L": 12.0, "S": 8.0},
        "interview": {"D": 2.0, "L": 8.0, "S": 5.0},
        "speech": {"D": 2.5, "L": 10.0, "S": 6.0},
    },
    # Q = wL × SL + wD × SD + wP × SP（每個場景權重總和必須為 1）
    "weights": {
        "teach": {"L": 0.50, "D": 0.30, "P": 0.20},
        "interview": {"L": 0.20, "D": 0.30, "P": 0.50},
        "speech": {"L": 0.35, "D": 0.35, "P": 0.30},
    },
    # SP（過渡性專業形象估算）= sp_weights["D"] × SD + sp_weights["S"] × SS
    "sp_weights": {"D": 0.5, "S": 0.5},
    # 資料不足時不評分（不給 100 分）。這兩個門檻是工程上的暫定值，不是文獻標準。
    "min_duration_seconds": 5.0,
    "min_language_units": 10,
    # 聽感負荷是否排除時間重複統計（重疊的贅詞只計一次、已被贅詞涵蓋的停頓時間不再計入超額停頓）
    "dedupe_overlaps": True,
}


def validate_scoring_params(p: dict) -> None:
    """檢查評分參數是否有效；無效時丟出 ValueError（說明哪一項有問題）。"""
    import math

    def num(v, name, positive=False):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ValueError(f"評分參數 {name} 必須是有限數字")
        if positive and v <= 0:
            raise ValueError(f"評分參數 {name} 必須大於 0")
        if not positive and v < 0:
            raise ValueError(f"評分參數 {name} 不可為負數")
        return float(v)

    for key in ("version", "curve", "references", "weights", "sp_weights"):
        if key not in p:
            raise ValueError(f"評分參數缺少 {key}")
    num(p["curve"].get("k"), "curve.k", True)
    num(p["curve"].get("power"), "curve.power", True)
    cases = set(p["references"])
    if not cases or cases != set(p["weights"]):
        raise ValueError("references 與 weights 的場景必須相同且不可為空")
    for uc in cases:
        ref, w = p["references"][uc], p["weights"][uc]
        if set(ref) != {"D", "L", "S"}:
            raise ValueError(f"場景 {uc} 的參考值必須包含 D、L、S")
        if set(w) != {"L", "D", "P"}:
            raise ValueError(f"場景 {uc} 的權重必須包含 L、D、P")
        for k, v in ref.items():
            num(v, f"references.{uc}.{k}", True)
        total = sum(num(v, f"weights.{uc}.{k}") for k, v in w.items())
        if abs(total - 1.0) > 1e-9:
            raise ValueError(f"場景 {uc} 的權重總和必須為 1（目前 {total}）")
    spw = p["sp_weights"]
    if set(spw) != {"D", "S"} or abs(sum(num(v, "sp_weights") for v in spw.values()) - 1.0) > 1e-9:
        raise ValueError("sp_weights 必須包含 D、S，且總和為 1")
    num(p.get("min_duration_seconds", 0), "min_duration_seconds")
    num(p.get("min_language_units", 0), "min_language_units")


validate_scoring_params(SCORING_V1)   # 設定檔寫錯時，匯入就會失敗，不會悄悄算出錯誤分數


@dataclass
class Settings:
    # ASR
    asr_model: str = "large-v3"
    asr_device: str = "auto"          # auto / cuda / cpu
    asr_compute_type: str = "auto"    # auto → cuda:int8_float16, cpu:int8
    asr_cpu_threads: int = 0          # CPU 推論執行緒數；0 = 自動（實體核心數）。只影響速度，不影響辨識結果
    language: str = "zh"

    # 停頓（計畫書 4.3：≥0.3 秒停頓，≥1.5 秒長停頓）
    pause_min: float = 0.30
    long_pause_min: float = 1.50
    long_pause_keep: float = 0.50     # 長停頓修剪後保留的長度
    vad_frame: float = 0.02           # 能量分析的音框長度（秒）

    # 評分權重
    w_filler: float = 1.2             # P：每 1% 贅詞密度扣分
    w_pause: float = 2.0              # P：超出 0.3 秒的停頓每秒扣分
    omega_semantic: float = 0.5       # C 的三個權重
    omega_asr: float = 0.3
    omega_sync: float = 0.2
    tier_auto: float = 0.85
    tier_review: float = 0.60

    # 修復
    crossfade_ms: float = 20.0        # 10～30 ms 動態交叉淡入淡出
    gap_frames: int = 3               # 剪接處的過渡長度（影格數）
    snap_window: float = 0.06         # 剪接點往低能量處吸附的搜尋範圍（秒）
    lip_snap_frames: int = 2          # 以唇型相似度挑剪接幀的搜尋範圍
    transition: str = "dissolve"      # dissolve / flow / cut
    watermark: bool = True            # 「AI 修補技術輔助生成」標註

    # 個人化
    profile_min_count: int = 3
    profile_learn_rate: float = 0.5   # 個人接受率影響語意分數的比重

    extra: dict = field(default_factory=dict)


DEFAULT_SETTINGS = Settings()
