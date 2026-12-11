"""量化診斷報告（PDF）：修正結果、指標摘要、改進建議、停頓與贅詞分布、分析明細（語速曲線、偵測明細）。"""
from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path

FONT_CANDIDATES = [r"C:\Windows\Fonts\msjh.ttc", r"C:\Windows\Fonts\mingliu.ttc",
                   "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"]


def _register_font() -> str:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    for p in FONT_CANDIDATES:
        if Path(p).exists():
            try:
                pdfmetrics.registerFont(TTFont("CJK", p, subfontIndex=0))
                return "CJK"
            except Exception:
                continue
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont

    pdfmetrics.registerFont(UnicodeCIDFont("MSung-Light"))
    return "MSung-Light"


def _mpl_font():
    import matplotlib

    matplotlib.use("Agg")
    from matplotlib import font_manager

    for p in FONT_CANDIDATES:
        if Path(p).exists():
            font_manager.fontManager.addfont(p)
            name = font_manager.FontProperties(fname=p).get_name()
            matplotlib.rcParams["font.family"] = name
            break
    matplotlib.rcParams["axes.unicode_minus"] = False


def _fmt_t(t: float) -> str:
    return f"{int(t // 60)}:{t % 60:04.1f}"


def _fig_png(fig) -> bytes:
    import matplotlib.pyplot as plt

    for a in fig.axes:
        a.tick_params(labelsize=7)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return buf.getvalue()


def _chart_distributions(analysis: dict) -> bytes:
    """前段：停頓長度分布＋贅詞次數。"""
    _mpl_font()
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(1, 2, figsize=(10.5, 2.8), dpi=150)
    ax = axes[0]
    durs = [p["duration"] for p in analysis["pauses"]]
    ax.hist(durs or [0], bins=[0.3, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0], color="#7a9cc6", edgecolor="white")
    ax.axvline(1.5, color="#c0504d", ls="--", lw=1)
    ax.set_title("停頓長度分布", fontsize=10)
    ax.set_xlabel("秒（虛線 = 長停頓 1.5 秒）", fontsize=8)
    ax.set_ylabel("次數", fontsize=8)

    ax = axes[1]
    tc = analysis["metrics"]["term_counts"]
    items = list(tc.items())[:8][::-1]
    ax.barh([k for k, _ in items] or ["（無）"], [v for _, v in items] or [0], color="#2f6db5")
    ax.set_title("贅詞次數", fontsize=10)
    ax.set_xlabel("次數", fontsize=8)
    return _fig_png(fig)


def _chart_rate(analysis: dict) -> bytes:
    """分析明細：語速變化曲線（每 10 秒）。"""
    _mpl_font()
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(1, 1, figsize=(10.5, 2.6), dpi=150)
    curve = analysis["speech_rate"]["curve"]
    ax.plot([c["t"] for c in curve], [c["cpm"] for c in curve], color="#2f6db5", marker="o", ms=3)
    ax.set_title("語速變化（每 10 秒）", fontsize=10)
    ax.set_xlabel("時間（秒）", fontsize=8)
    ax.set_ylabel("字／分鐘", fontsize=8)
    ax.grid(alpha=0.3)
    return _fig_png(fig)


def p_parts(analysis: dict) -> dict | None:
    """與網頁相同的 P 組成（pipeline.p_parts_of）；舊任務沒有存就依同一公式重算。"""
    try:
        from .pipeline import p_parts_of

        return p_parts_of(analysis)
    except Exception:
        return None


def floor_note(pp: dict | None) -> str:
    if not pp or not pp.get("floored"):
        return ""
    return (f"P 已達下限 0（未截斷值 {pp['raw']:.1f}：贅詞扣 {pp['filler_penalty']:.1f} 分、"
            f"停頓扣 {pp['pause_penalty']:.1f} 分，超出 0.3 秒的停頓合計 {pp['pause_excess_seconds']:.1f} 秒）。"
            "停頓扣分依總秒數計算，影片愈長愈容易觸底，0 分之間無法再比較高低。")


def result_line(rs: dict) -> str:
    """修正結果的文字：網頁（app.js summaryHTML）與 PDF 用同一份 render 摘要與同樣的說法。"""
    parts = []
    if rs.get("removed_fillers") is not None:
        if rs["removed_fillers"]:
            parts.append(f"刪除 {rs['removed_fillers']} 個贅詞")
        if rs.get("trimmed_pauses"):
            parts.append(f"縮短 {rs['trimmed_pauses']} 處長停頓")
        head = "、".join(parts) or "沒有修正任何項目"
    else:
        head = f"共修正 {rs['removed_count']} 處"
    shortened = rs.get("shortened_seconds", round(rs["original_duration"] - rs["output_duration"], 2))
    dur = f"影片長度 {_fmt_t(rs['original_duration'])} → {_fmt_t(rs['output_duration'])}，實際縮短 {shortened:.2f} 秒"
    if rs.get("transition_seconds") is not None:
        dur += (f"（標記移除 {rs['removed_seconds']:.2f} 秒；對齊影格後剪掉 {rs['cut_seconds']:.2f} 秒，"
                f"{max(0, len(rs.get('cut_points') or []))} 個剪接處的過渡補回 {rs['transition_seconds']:.2f} 秒）")
    else:
        dur += f"（標記移除 {rs['removed_seconds']:.2f} 秒，差額為剪接過渡）"
    return f"{head}；{dur}。"


EVAL_ROWS = [
    ("專業形象指數 P", "P", lambda v: f"{v:.1f}"),
    ("聽眾認知負荷 L", "L", lambda v: f"{v:.1f}%"),
    ("贅詞次數（重新偵測）", "filler_count", lambda v: f"{v}"),
    ("贅詞密度", "filler_density", lambda v: f"{v:.2f}%"),
    ("停頓次數（≥0.3 秒）", "pause_count", lambda v: f"{v}"),
    ("長停頓（≥1.5 秒）", "long_pause_count", lambda v: f"{v}"),
    ("平均停頓", "mean_pause", lambda v: f"{v:.2f} 秒"),
    ("影片長度", "duration", lambda v: f"{v:.2f} 秒"),
]


def _f1(v) -> str:
    return f"{v:.1f}"


def _sd(v) -> str:
    """差值：未四捨五入的數值取到小數點後一位；四捨五入後為 0 時顯示 ±0.0。"""
    r = round(v, 1)
    return "±0.0" if r == 0 else (f"+{r:.1f}" if r > 0 else f"−{-r:.1f}")


def v1_eval_rows(evaluation: dict) -> list[list[str]]:
    """修正前後的 V1 分數表：綜合 Q、三項子分數與原始指標（百分比與 0–100 分數分開標示，避免混淆）。"""
    o, c = evaluation["original"].get("scoring"), evaluation["corrected"].get("scoring")
    d = evaluation["delta"].get("scoring")
    rows: list[list[str]] = []
    if not (o and c):
        return rows

    def line(label, get, show=_f1, key=None, unit=""):
        if not (o["valid"] and c["valid"]):
            return [label, "無法評分" if not o["valid"] else show(get(o)) + unit,
                    "無法評分" if not c["valid"] else show(get(c)) + unit, "—"]
        return [label, show(get(o)) + unit, show(get(c)) + unit, (_sd(d[key]) + unit) if d and key else "—"]

    rows.append(line("口語表達品質指數 Q（分）", lambda x: x["Q"], key="Q"))
    rows.append(line("聽感負荷子分數 SL（分）", lambda x: x["sub"]["SL"], key="SL"))
    rows.append(line("冗贅詞密度子分數 SD（分）", lambda x: x["sub"]["SD"], key="SD"))
    rows.append(line("專業性子分數 SP（分）", lambda x: x["sub"]["SP"], key="SP"))
    rows.append(line("　超額停頓子分數 SS（分）", lambda x: x["sub"]["SS"], key="SS"))
    rows.append(line("原始：聽感負荷 L（%）", lambda x: x["raw"]["L"], key="L", unit="%"))
    rows.append(line("原始：冗贅詞密度 D（%）", lambda x: x["raw"]["D"], key="D", unit="%"))
    rows.append(line("原始：超額停頓比例 S（%）", lambda x: x["raw"]["S"], key="S", unit="%"))
    return rows


V1_FORMULA_NOTES = [
    "評分模型 V1（情境式綜合口語評分）：D = 贅詞數 ÷ 語言單位數 × 100；L =（贅詞預測延遲 + 累計超額停頓）÷ 總長 × 100；"
    "S = Σ max(0, 單次停頓 − 0.3 秒) ÷ 總長 × 100。以上為原始百分比。",
    "子分數 Score(x, r) = 100 ÷（1 + 0.25 × (x ÷ r)²），r 為場景參考值（x = 0 → 100 分、x = r → 80 分、x = 2r → 50 分）；"
    "SD、SL、SS 各自套用此式，SP = 0.5 × SD + 0.5 × SS；Q = wL × SL + wD × SD + wP × SP（各場景權重總和為 1）。",
    "曲線、各場景參考值與權重是本系統的初始實驗設定，不是文獻提供的標準；文獻（如 Clark & Fox Tree, 2002）僅作為理論參考。"
    "目前無法分辨停頓的用途（思考、強調、示範操作等），所有超過 0.3 秒的停頓都計為超額停頓；SP 為過渡性估算，"
    "與 SD 共用贅詞密度而有重複計分。",
]


def build_report(analysis: dict, dst: Path, render_summary: dict | None = None,
                 evaluation: dict | None = None) -> None:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    font = _register_font()
    h1 = ParagraphStyle("h1", fontName=font, fontSize=17, leading=22, spaceAfter=4)
    h2 = ParagraphStyle("h2", fontName=font, fontSize=12.5, leading=17, spaceBefore=8, spaceAfter=4)
    body = ParagraphStyle("b", fontName=font, fontSize=9.5, leading=14)
    small = ParagraphStyle("s", fontName=font, fontSize=8, leading=11, textColor=colors.HexColor("#555555"))
    cell = ParagraphStyle("c", fontName=font, fontSize=8, leading=10.5)

    m = analysis["metrics"]
    story = [
        Paragraph("口語慣性診斷報告", h1),
        Paragraph(f"素材提供者：{analysis.get('user') or '未記錄'}　檔案：{analysis['filename']}　長度：{_fmt_t(analysis['duration'])}　"
                  + (f"使用場景：{m['scoring']['usecase_label']}　評分模型：{m['scoring']['version']}　" if m.get("scoring")
                     else "評分模型：舊版 V0（未指定場景）　")
                  + f"產生時間：{datetime.now():%Y-%m-%d %H:%M}", small),
        Spacer(1, 6),
    ]

    # 一、修正結果（放最前面：老師先看到本次修正處數與時長）
    story.append(Paragraph("修正結果", h2))
    if render_summary:
        story.append(Paragraph(result_line(render_summary) + "輸出影片右下角標註「AI 修補技術輔助生成」。", body))
    else:
        story.append(Paragraph("尚未套用修正。確認建議並按「套用並輸出」後，這裡會列出修正處數與時長。", body))

    # 修正版評估：與網頁讀同一份 evaluations/<版本>.json
    if render_summary and evaluation:
        o, c, dlt = evaluation["original"], evaluation["corrected"], evaluation["delta"]
        rows = [["指標", "原始", "修正版", "差值"]]
        v1 = v1_eval_rows(evaluation)
        rows += v1
        for name, k, show in EVAL_ROWS:
            if v1 and k in ("P", "L", "filler_density"):
                continue   # V1 已用綜合分數與原始指標取代舊版的 P、L、贅詞密度列
            if o.get(k) is None or c.get(k) is None:
                continue
            dv = dlt.get(k)
            dv = c[k] - o[k] if dv is None else dv
            sign = "+" if dv > 0 else ("−" if dv < 0 else "±")
            rows.append([name, show(o[k]), show(c[k]), sign + show(abs(dv))])
        et = Table(rows, colWidths=[62 * mm, 28 * mm, 28 * mm, 28 * mm])
        et.setStyle(TableStyle([
            ("FONTNAME", (0, 0), (-1, -1), font), ("FONTSIZE", (0, 0), (-1, -1), 8.5),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f2f5f9")), ("ALIGN", (1, 0), (-1, -1), "CENTER"),
            ("LINEBELOW", (0, 0), (-1, -1), 0.3, colors.HexColor("#dddddd")),
        ]))
        story += [Spacer(1, 3), Paragraph(f"修正版評估（{evaluation.get('evaluated', '')}，重新分析實際輸出的 "
                                          f"{evaluation.get('output', '')}）", body), Spacer(1, 2), et]
        notes = []
        if render_summary.get("removed_fillers") is not None:
            notes.append(f"使用者刪除 {render_summary['removed_fillers']} 個贅詞（其中 {render_summary['removed_fillers_counted']} 個"
                         f"屬原始統計）；表中「贅詞次數」是修正版重新辨識、重新偵測的結果，兩者不是同一個數字。")
        if not v1:
            for label, pp in (("原始", o.get("P_parts")), ("修正版", c.get("P_parts"))):
                n = floor_note(pp)
                if n:
                    notes.append(label + "：" + n)
        else:
            sc_o, sc_c = o["scoring"], c["scoring"]
            for label, sc in (("原始", sc_o), ("修正版", sc_c)):
                if not sc["valid"]:
                    notes.append(f"{label}：無法有效評分（{sc['invalid_reason']}）。")
            notes.append(f"修正前後使用相同的場景（{sc_o['usecase_label']}）、評分模型（{sc_o['version']}）與參數；"
                         "Q 與子分數為 0–100 分，L、D、S 為原始百分比，兩者不同。")
        notes.append("評分規則與原始分析相同（同一套設定與個人詞庫快照）；剪接處的短暫過渡可能仍被量到短停頓。")
        for n in notes:
            story.append(Paragraph(n, small))
    elif render_summary:
        story.append(Paragraph("修正版尚未評估。在網頁按「評估修正版」後，本報告會加入修正前後的分數。", small))

    # 二、診斷摘要
    story.append(Paragraph("診斷摘要", h2))
    sc = m.get("scoring")
    tstyle = [
        ("FONTNAME", (0, 0), (-1, -1), font), ("FONTSIZE", (0, 0), (-1, 0), 8), ("FONTSIZE", (0, 1), (-1, 1), 13),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#555555")), ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#bbbbbb")),
        ("INNERGRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#dddddd")),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f2f5f9")),
        ("TOPPADDING", (0, 1), (-1, 1), 6), ("BOTTOMPADDING", (0, 1), (-1, 1), 8),
    ]
    if sc is not None:
        raw = sc["raw"]
        q_txt = f"{sc['Q']:.1f} / 100" if sc["valid"] else "無法評分"
        kpi = [
            ["口語表達品質指數 Q", "聽感負荷 L", "冗贅詞密度 D", "超額停頓比例 S", "平均語速", "長停頓"],
            [q_txt, f"{raw['L']:.1f}%", f"{raw['D']:.1f}%", f"{raw['S']:.1f}%",
             f"{m['speech_rate_cpm']:.0f} 字/分", f"{m['long_pause_count']} 次"],
        ]
        t = Table(kpi, colWidths=[36 * mm, 27 * mm, 28 * mm, 31 * mm, 26 * mm, 18 * mm])
        t.setStyle(TableStyle(tstyle))
        story += [t, Spacer(1, 2),
                  Paragraph("L、D、S 為原始百分比；Q 與下表的子分數為 0–100 分，兩者不同。", small), Spacer(1, 3)]
        if sc["valid"]:
            sub, w, ref = sc["sub"], sc["weights"], sc["references"]
            brk = [["指標", "原始值", "場景參考值（80 分）", "子分數（0–100）", "場景權重"],
                   ["聽感負荷 SL", f"L = {raw['L']:.1f}%", f"{ref['L']:g}%", _f1(sub["SL"]), f"{w['L']:.0%}"],
                   ["冗贅詞密度 SD", f"D = {raw['D']:.1f}%", f"{ref['D']:g}%", _f1(sub["SD"]), f"{w['D']:.0%}"],
                   ["專業性 SP = 0.5 SD + 0.5 SS", f"S = {raw['S']:.1f}%（SS = {_f1(sub['SS'])}）", f"S：{ref['S']:g}%",
                    _f1(sub["SP"]), f"{w['P']:.0%}"],
                   [f"綜合 Q（{sc['usecase_label']}）", "", "", _f1(sc["Q"]), "100%"]]
            bt = Table(brk, colWidths=[50 * mm, 46 * mm, 36 * mm, 28 * mm, 22 * mm])
            bt.setStyle(TableStyle([
                ("FONTNAME", (0, 0), (-1, -1), font), ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f2f5f9")), ("ALIGN", (1, 0), (-1, -1), "CENTER"),
                ("LINEBELOW", (0, 0), (-1, -1), 0.3, colors.HexColor("#dddddd")),
            ]))
            story += [bt, Spacer(1, 4)]
        else:
            story.append(Paragraph(f"無法有效評分：{sc['invalid_reason']}。系統不會在資料不足時給出分數。", body))
        story.append(Paragraph(f"本次重疊校正：贅詞預測延遲 {raw['filler_delay_seconds']:.2f} 秒、超額停頓 "
                               f"{raw['excess_pause_seconds']:.2f} 秒"
                               + (f"（已扣除與贅詞時間重疊的 {raw['overlap_adjustment_seconds']:.2f} 秒）"
                                  if raw["overlap_adjustment_seconds"] > 1e-9 else "") + "。", small))
        for note in V1_FORMULA_NOTES:
            story.append(Paragraph(note, small))
    else:
        kpi = [
            ["專業形象指數 P（舊版）", "聽眾認知負荷 L", "贅詞密度", "每分鐘贅詞", "平均語速", "長停頓"],
            [f"{m['P']:.0f} / 100", f"{m['L']:.1f}%", f"{m['filler_density']:.1f}%", f"{m['fillers_per_minute']:.1f} 次",
             f"{m['speech_rate_cpm']:.0f} 字/分", f"{m['long_pause_count']} 次"],
        ]
        t = Table(kpi, colWidths=[29 * mm] * 6)
        t.setStyle(TableStyle(tstyle))
        story += [t, Spacer(1, 4),
                  Paragraph("舊版評分 V0（這筆任務建立時沒有指定使用場景）：P = 100 -（贅詞密度 × 權重 + 超出 0.3 秒的停頓 × 權重）；"
                            "L = 贅詞與停頓造成的預測延遲 ÷ 總長。延遲參考 Clark & Fox Tree (2002)：「呃」約 0.2 秒、「嗯」約 0.7 秒。", small)]
        fn = floor_note(p_parts(analysis))
        if fn:
            story.append(Paragraph(fn, small))

    n_cand = sum(1 for e in analysis["edits"] if e.get("type") != "pause" and e.get("tier") == "report")
    count_line = f"計入統計的贅詞 {m['filler_count']} 個（信心度達「需人工確認」以上）"
    if n_cand:
        count_line += f"；另有 {n_cand} 個低信心候選詞僅列於明細，未計入密度與評分。"
    story.append(Paragraph(count_line, body))

    story.append(Paragraph("改進建議", h2))
    for tip in m["advice"]:
        story.append(Paragraph("• " + tip, body))

    story.append(Paragraph("停頓與贅詞分布", h2))
    story.append(Image(io.BytesIO(_chart_distributions(analysis)), width=180 * mm, height=48 * mm))

    # 三、分析明細：語速變化（平均語速僅作描述性數據）、逐項偵測
    story.append(Paragraph("分析明細", h2))
    story.append(Paragraph(f"語速變化（平均語速 {m['speech_rate_cpm']:.0f} 字/分，僅供描述參考）", body))
    story.append(Image(io.BytesIO(_chart_rate(analysis)), width=180 * mm, height=44 * mm))

    story.append(Paragraph("偵測明細", h2))
    tier_name = {"auto": "建議修正", "review": "需人工確認", "report": "候選（未計入）"}
    rows = [["時間", "內容", "上下文", "信心度", "分級"]]
    for e in analysis["edits"]:
        rows.append([_fmt_t(e["start"]), Paragraph(e["term"], cell), Paragraph(e.get("context", ""), cell),
                     f"{e['confidence']:.2f}", tier_name.get(e["tier"], e["tier"])])
    if len(rows) == 1:
        rows.append(["—", "未偵測到贅詞", "", "", ""])
    dt = Table(rows, colWidths=[16 * mm, 30 * mm, 90 * mm, 16 * mm, 22 * mm], repeatRows=1)
    dt.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), font), ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f2f5f9")),
        ("LINEBELOW", (0, 0), (-1, -1), 0.3, colors.HexColor("#dddddd")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(dt)
    story.append(Spacer(1, 8))
    story.append(Paragraph("本報告由「以人工智慧為基礎之個人化口語慣性用語偵測與影片修復系統」自動產生，"
                           "偵測結果可能有誤，最終修正由使用者確認。", small))

    doc = SimpleDocTemplate(str(dst), pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm,
                            topMargin=14 * mm, bottomMargin=14 * mm, title="口語慣性診斷報告")
    doc.build(story)
