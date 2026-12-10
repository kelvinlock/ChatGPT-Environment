"""語意消歧：判斷「然後、就是、那個」是贅詞，還是有語意功能的正常用詞。

兩種評分器：
- RuleScorer：依上下文規則（子句位置、停頓、重複、搭配詞）評分，不需額外模型。
- EmbeddingScorer（選用）：以中文 RoBERTa 計算「刪除前後句向量的餘弦相似度」，
  相似度愈高代表刪掉也不影響語意 → 愈可能是贅詞（計畫書 3.2，門檻約 0.95）。
  需要另外安裝 torch 與 transformers；未安裝時自動只用規則評分。
"""
from __future__ import annotations

from typing import Sequence

import numpy as np

from .asr import Char

CONDITIONAL_MARKERS = ("如果", "要是", "假如", "假設", "若是", "只要")


def _gap_before(chars: Sequence[Char], i: int) -> float:
    return chars[i].start - chars[i - 1].end if i > 0 else 1.0


def _gap_after(chars: Sequence[Char], j: int) -> float:
    return chars[j].start - chars[j - 1].end if j < len(chars) else 1.0


def _clause_text(chars: Sequence[Char], i: int, j: int) -> tuple[str, int, int]:
    """回傳候選詞所在子句的文字，以及候選詞在子句內的位置。"""
    s = i
    while s > 0 and not chars[s - 1].boundary_after:
        s -= 1
    e = j
    while e < len(chars) and not chars[e - 1].boundary_after:
        e += 1
    text = "".join(c.ch for c in chars[s:e])
    return text, i - s, j - s


class RuleScorer:
    name = "rule"

    def score(self, chars: Sequence[Char], i: int, j: int, term: str, base: float,
              kind: str, filler_spans: set[tuple[int, int]]) -> tuple[float, list[str]]:
        reasons: list[str] = []
        s = base
        if kind == "hesitation":
            # 「啊」在句尾通常是語氣詞，不是填充音
            if term == "啊" and i > 0 and chars[i - 1].boundary_after is False and chars[j - 1].boundary_after:
                s -= 0.35
                reasons.append("句尾語氣詞")
            return float(np.clip(s, 0.05, 0.99)), reasons or ["填充音"]

        clause_start = i == 0 or chars[i - 1].boundary_after
        clause_end = chars[j - 1].boundary_after
        gb, ga = _gap_before(chars, i), _gap_after(chars, j)

        if clause_start and term in ("然後", "就是", "那個", "這個", "就是說", "基本上", "所以說"):
            s += 0.10
            reasons.append("位於子句開頭")
        if clause_end and term in ("那個", "這個", "就是", "然後"):
            s += 0.15
            reasons.append("後面直接停頓或斷句")
        if gb > 0.25:
            s += 0.08
            reasons.append("前方有停頓")
        if ga > 0.25:
            s += 0.10
            reasons.append("後方有停頓")
        # 重複：「然後然後」「就是就是」
        n = j - i
        nxt = "".join(c.ch for c in chars[j:j + n])
        prv = "".join(c.ch for c in chars[max(0, i - n):i])
        if nxt == term or prv == term:
            s += 0.20
            reasons.append("重複出現")
        # 鄰近其他贅詞
        if any(abs(a - j) <= 1 or abs(b - i) <= 1 for a, b in filler_spans if (a, b) != (i, j)):
            s += 0.08
            reasons.append("與其他贅詞相鄰")

        clause, ci, cj = _clause_text(chars, i, j)
        if term == "的話" and any(m in clause[:ci] for m in CONDITIONAL_MARKERS):
            s -= 0.40
            reasons.append("條件句「如果…的話」")
        if term == "就是" and ci > 0 and clause[ci - 1] in "也不正就":
            s -= 0.35
            reasons.append("「不就是／也就是」為正常用法")
        if term in ("那個", "這個") and not clause_end and ga < 0.12 and cj < len(clause):
            s -= 0.15
            reasons.append("後面緊接名詞，可能是指示詞")
        if term == "然後" and not clause_start and gb < 0.1 and ga < 0.1:
            s -= 0.10
            reasons.append("句中連貫使用，可能是連接詞")
        return float(np.clip(s, 0.05, 0.99)), reasons


class EmbeddingScorer:
    """選用：以句向量相似度判斷刪除後語意是否改變。"""

    name = "embedding"

    def __init__(self, model_name: str = "hfl/chinese-roberta-wwm-ext"):
        import torch  # noqa: F401  (確認已安裝)
        from transformers import AutoModel, AutoTokenizer

        self.tok = AutoTokenizer.from_pretrained(model_name)
        self.model = AutoModel.from_pretrained(model_name).eval()

    def _embed(self, text: str) -> np.ndarray:
        import torch

        with torch.no_grad():
            enc = self.tok(text, return_tensors="pt", truncation=True, max_length=128)
            out = self.model(**enc).last_hidden_state[0]
            mask = enc["attention_mask"][0].unsqueeze(-1)
            vec = (out * mask).sum(0) / mask.sum()
        v = vec.numpy()
        return v / (np.linalg.norm(v) + 1e-9)

    def similarity(self, chars: Sequence[Char], i: int, j: int) -> float:
        clause, ci, cj = _clause_text(chars, i, j)
        removed = clause[:ci] + clause[cj:]
        if not removed.strip():
            return 1.0
        return float(np.dot(self._embed(clause), self._embed(removed)))

    def score(self, chars, i, j) -> float:
        sim = self.similarity(chars, i, j)
        # 0.85 以下視為語意明顯改變，0.98 以上視為完全冗餘
        return float(np.clip((sim - 0.85) / 0.13, 0.0, 1.0))


def load_embedding_scorer(enabled: bool):
    if not enabled:
        return None
    try:
        return EmbeddingScorer()
    except Exception:
        return None
