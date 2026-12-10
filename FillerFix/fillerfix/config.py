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


@dataclass
class Settings:
    # ASR
    asr_model: str = "large-v3"
    asr_device: str = "auto"          # auto / cuda / cpu
    asr_compute_type: str = "auto"    # auto → cuda:int8_float16, cpu:int8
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
