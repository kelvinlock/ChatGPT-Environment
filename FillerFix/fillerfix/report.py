"""量化診斷報告（PDF）：指標摘要、改進建議、語速曲線、停頓分布、贅詞明細。"""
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


def _charts(analysis: dict) -> bytes:
    _mpl_font()
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(1, 3, figsize=(10.5, 2.8), dpi=150)
    curve = analysis["speech_rate"]["curve"]
    ax = axes[0]
    ax.plot([c["t"] for c in curve], [c["cpm"] for c in curve], color="#2f6db5", marker="o", ms=3)
    ax.set_title("語速變化（每 10 秒）", fontsize=10)
    ax.set_xlabel("時間（秒）", fontsize=8)
    ax.set_ylabel("字／分鐘", fontsize=8)
    ax.grid(alpha=0.3)

    ax = axes[1]
    durs = [p["duration"] for p in analysis["pauses"]]
    ax.hist(durs or [0], bins=[0.3, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0], color="#7a9cc6", edgecolor="white")
    ax.axvline(1.5, color="#c0504d", ls="--", lw=1)
    ax.set_title("停頓長度分布", fontsize=10)
    ax.set_xlabel("秒（虛線 = 長停頓 1.5 秒）", fontsize=8)
    ax.set_ylabel("次數", fontsize=8)

    ax = axes[2]
    tc = analysis["metrics"]["term_counts"]
    items = list(tc.items())[:8][::-1]
    ax.barh([k for k, _ in items] or ["（無）"], [v for _, v in items] or [0], color="#2f6db5")
    ax.set_title("贅詞次數", fontsize=10)
    ax.set_xlabel("次數", fontsize=8)
    for a in axes:
        a.tick_params(labelsize=7)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return buf.getvalue()


def build_report(analysis: dict, dst: Path, render_summary: dict | None = None) -> None:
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
        Paragraph(f"使用者：{analysis['user']}　檔案：{analysis['filename']}　長度：{_fmt_t(analysis['duration'])}　"
                  f"產生時間：{datetime.now():%Y-%m-%d %H:%M}", small),
        Spacer(1, 6),
    ]
    kpi = [
        ["專業形象指數 P", "聽眾認知負荷 L", "贅詞密度", "每分鐘贅詞", "語速", "長停頓"],
        [f"{m['P']:.0f} / 100", f"{m['L']:.1f}%", f"{m['filler_density']:.1f}%", f"{m['fillers_per_minute']:.1f} 次",
         f"{m['speech_rate_cpm']:.0f} 字/分", f"{m['long_pause_count']} 次"],
    ]
    t = Table(kpi, colWidths=[29 * mm] * 6)
    t.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), font), ("FONTSIZE", (0, 0), (-1, 0), 8), ("FONTSIZE", (0, 1), (-1, 1), 13),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#555555")), ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#bbbbbb")),
        ("INNERGRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#dddddd")),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f2f5f9")),
        ("TOPPADDING", (0, 1), (-1, 1), 6), ("BOTTOMPADDING", (0, 1), (-1, 1), 8),
    ]))
    story += [t, Spacer(1, 4),
              Paragraph("P = 100 -（贅詞密度 × 權重 + 超出 0.3 秒的停頓 × 權重）；L = 贅詞與停頓造成的預測延遲 ÷ 總長。"
                        "延遲依 Clark & Fox Tree (2002)：「呃」約 0.2 秒、「嗯」約 0.7 秒。", small)]

    story.append(Paragraph("改進建議", h2))
    for tip in m["advice"]:
        story.append(Paragraph("• " + tip, body))

    story.append(Paragraph("語速、停頓與贅詞分布", h2))
    story.append(Image(io.BytesIO(_charts(analysis)), width=180 * mm, height=48 * mm))

    if render_summary:
        story.append(Paragraph("修正結果", h2))
        story.append(Paragraph(
            f"共修正 {render_summary['removed_count']} 處、移除 {render_summary['removed_seconds']:.1f} 秒；"
            f"影片長度 {_fmt_t(render_summary['original_duration'])} → {_fmt_t(render_summary['output_duration'])}。"
            "輸出影片右下角標註「AI 修補技術輔助生成」。", body))

    story.append(Paragraph("偵測明細", h2))
    tier_name = {"auto": "建議修正", "review": "需人工確認", "report": "僅供參考"}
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
