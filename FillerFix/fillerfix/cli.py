"""命令列介面。

  python -m fillerfix serve                          啟動網頁介面（http://127.0.0.1:8000）
  python -m fillerfix analyze 影片.mp4 --user 王老師 --render
  python -m fillerfix analyze 影片.mp4 --user 王老師 --render --baseline   同時輸出「直接剪」對照版
  python -m fillerfix evaluate --pred data/jobs/<id>/analysis.json --ref 標註.json
  python -m fillerfix evaluate-dir 對照表.csv          （每行：analysis.json路徑,標註.json路徑）
  python -m fillerfix kappa 標註A.json 標註B.json --duration 60
  python -m fillerfix profile 王老師 [--add 對不對]
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

from .config import Settings


def _settings(args) -> Settings:
    s = Settings()
    kw = {}
    if getattr(args, "model", None):
        kw["asr_model"] = args.model
    if getattr(args, "device", None):
        kw["asr_device"] = args.device
    if getattr(args, "transition", None):
        kw["transition"] = args.transition
    if getattr(args, "no_watermark", False):
        kw["watermark"] = False
    s = replace(s, **kw)
    if getattr(args, "semantic_model", False):
        s.extra["semantic_model"] = True
    return s


def cmd_serve(args):
    import uvicorn

    from .jobs import JobManager
    from .server import create_app

    app = create_app(JobManager(settings=_settings(args)))
    print(f"請用瀏覽器開啟 http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


def cmd_analyze(args):
    from .jobs import JobManager
    from .pipeline import analyze, default_decisions, render

    settings = _settings(args)
    mgr = JobManager(settings=settings)
    src = Path(args.input)
    with open(src, "rb") as f:
        job_id = mgr.create(src.name, f, args.user)
    d = mgr.dir(job_id)

    def prog(stage, frac):
        sys.stdout.write(f"\r[{frac * 100:5.1f}%] {stage:<24}")
        sys.stdout.flush()

    result = analyze(d, next(d.glob("input.*")), args.user, settings, prog, mgr.store, display_name=src.name)
    m = result["metrics"]
    print(f"\n工作：{job_id}（{d}）")
    print(f"ASR 裝置：{result['asr_device']}　唇部偵測覆蓋率：{result['lip_coverage']}")
    print(f"P = {m['P']}　L = {m['L']}%　贅詞 {m['filler_count']} 次（密度 {m['filler_density']}%）　"
          f"語速 {m['speech_rate_cpm']} 字/分　長停頓 {m['long_pause_count']} 次")
    tiers = {"auto": 0, "review": 0, "report": 0}
    for e in result["edits"]:
        tiers[e["tier"]] += 1
    print(f"建議修正 {tiers['auto']}　需人工確認 {tiers['review']}　僅供參考 {tiers['report']}")
    mgr._set(job_id, state="ready", stage="分析完成", progress=1.0)
    if args.render:
        dec = default_decisions(result["edits"])
        if args.accept_review:
            dec = {e["id"]: e["tier"] in ("auto", "review") for e in result["edits"]}
        summary = render(d, dec, settings, prog, store=mgr.store)
        print(f"\n輸出：{d / summary['output']}（{summary['original_duration']} → {summary['output_duration']} 秒）")
        mgr._set(job_id, state="done", stage="輸出完成", render=summary)
        if args.baseline:
            b = render(d, dec, settings, prog, variant="baseline", store=mgr.store)
            print(f"\n對照組（直接剪）：{d / b['output']}")
    print(f"報告：{d / 'report.pdf'}")


def cmd_evaluate(args):
    from .evaluate import evaluate_pair

    tiers = ("auto", "review", "report") if args.all_tiers else ("auto", "review")
    print(json.dumps(evaluate_pair(Path(args.pred), Path(args.ref), tiers), ensure_ascii=False, indent=2))


def cmd_evaluate_dir(args):
    from .evaluate import evaluate_dir

    pairs = []
    for line in Path(args.table).read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            a, r = [x.strip() for x in line.split(",")[:2]]
            pairs.append((Path(a), Path(r)))
    print(json.dumps(evaluate_dir(pairs), ensure_ascii=False, indent=2))


def cmd_kappa(args):
    from .evaluate import cohen_kappa, load_reference

    a, b = load_reference(Path(args.a)), load_reference(Path(args.b))
    print(f"贅詞標註 Cohen's κ = {cohen_kappa(a['fillers'], b['fillers'], args.duration)}")
    if a["pauses"] or b["pauses"]:
        print(f"停頓標註 Cohen's κ = {cohen_kappa(a['pauses'], b['pauses'], args.duration)}")


def cmd_profile(args):
    from .profile import ProfileStore

    store = ProfileStore()
    if args.add:
        store.add_custom_term(args.user, args.add, args.kind)
        print(f"已加入「{args.add}」")
    for s in store.stats(args.user):
        print(f"{s['term']:<6} 偵測 {s['seen']:>3}  接受 {s['accepted']:>3}  拒絕 {s['rejected']:>3}  "
              f"接受率 {s['accept_rate']:.0%}{'  (自訂)' if s['custom'] else ''}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="fillerfix", description="個人化口語慣性用語偵測與影片修復系統")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--model", help="Whisper 模型（預設 large-v3；CPU 可用 small / medium）")
        sp.add_argument("--device", choices=["auto", "cuda", "cpu"])
        sp.add_argument("--transition", choices=["dissolve", "flow", "cut"])
        sp.add_argument("--no-watermark", action="store_true")
        sp.add_argument("--semantic-model", action="store_true", help="啟用 RoBERTa 語意消歧（需安裝 torch、transformers）")

    s = sub.add_parser("serve", help="啟動網頁介面")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    common(s)
    s.set_defaults(func=cmd_serve)

    a = sub.add_parser("analyze", help="分析一支影片／音檔")
    a.add_argument("input")
    a.add_argument("--user", required=True)
    a.add_argument("--render", action="store_true", help="分析後直接以預設決定輸出")
    a.add_argument("--accept-review", action="store_true", help="輸出時也接受「需人工確認」的項目")
    a.add_argument("--baseline", action="store_true", help="另外輸出「直接剪」對照版")
    common(a)
    a.set_defaults(func=cmd_analyze)

    e = sub.add_parser("evaluate", help="與人工標註比對")
    e.add_argument("--pred", required=True)
    e.add_argument("--ref", required=True)
    e.add_argument("--all-tiers", action="store_true", help="連「僅供參考」也算進預測")
    e.set_defaults(func=cmd_evaluate)

    ed = sub.add_parser("evaluate-dir", help="批次評估（微平均）")
    ed.add_argument("table")
    ed.set_defaults(func=cmd_evaluate_dir)

    k = sub.add_parser("kappa", help="兩位標註者的 Cohen's κ")
    k.add_argument("a")
    k.add_argument("b")
    k.add_argument("--duration", type=float, required=True, help="音檔長度（秒）")
    k.set_defaults(func=cmd_kappa)

    pr = sub.add_parser("profile", help="查看／編輯個人慣用語檔案")
    pr.add_argument("user")
    pr.add_argument("--add")
    pr.add_argument("--kind", default="lexical", choices=["lexical", "hesitation"])
    pr.set_defaults(func=cmd_profile)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
