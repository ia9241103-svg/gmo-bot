#!/usr/bin/env python3
"""
ルールの改良会議（Gemini Hydrogen と話し合う）

1回目: 今のルールの成績を Hydrogen に見せて、改良案を出してもらう
       → 過去90日（前60日で学習・直近30日で検証）で検証して結果を返す
2回目: 結果を見て Hydrogen が案を練り直す → また検証
3回目: Hydrogen に結論をまとめてもらう
採用: 学習期間と検証期間の「両方で」今のルールより良かった案だけ、銘柄ごとに採用
"""

import itertools
import json
import os
from datetime import datetime

from gmo_fx_bot import GmoClient, JST, HERE, load_config, notify, portfolio, STRAT_KEYS, gemini_call, GEMINI_MODEL, FILTER_KEYS
from optimize import fetch, simulate, split_index, score

DAYS = 90
MENU = {"trend_ma": [0, 100, 200], "rsi_max": [0, 65, 70, 75], "atr_min": [0, 0.2, 0.4, 0.6], "confirm": [0, 1]}
MENU_TEXT = ("trend_ma: 長期線（この本数の移動平均）より上でだけ買い・下でだけ売る（0=使わない）\n"
             "rsi_max: RSI(14)がこれより上なら買わない・(100-これ)より下なら売らない（0=使わない）\n"
             "atr_min: 値動きの幅ATR(14)が価格のこの%未満の横ばいでは入らない（0=使わない）\n"
             "confirm: 1ならクロスした次の足でもまだ同じ向きの時だけ入る（だまし対策）")


def snap(v, allowed):
    try:
        return min(allowed, key=lambda a: abs(a - float(v)))
    except Exception:
        return 0


def clean_filters(f):
    return {k: snap((f or {}).get(k, 0), MENU[k]) for k in FILTER_KEYS}


def ask(prompt):
    """混雑で返事がない時は空の返事にして、会議はそこまでの結果で続ける"""
    try:
        return gemini_call(prompt, timeout=120) or {}
    except Exception as ex:
        print(f"Hydrogenから返事がありませんでした: {ex!r}", flush=True)
        return {"_failed": True}


def main():
    cfg = load_config()
    client = GmoClient()
    notional = cfg.get("notional_jpy") or 300000
    pf = [{k: e.get(k, 0) for k in STRAT_KEYS} for e in portfolio(cfg)]
    spreads = {}
    for e in pf:
        try:
            t = client.ticker(e["symbol"])
            spreads[e["symbol"]] = max(0.02, (float(t["ask"]) - float(t["bid"])) / float(t["last"]) * 100)
        except Exception:
            spreads[e["symbol"]] = 0.1
    data = {}
    for e in pf:
        data[e["symbol"]] = fetch(client, e["symbol"], e["interval"], DAYS)
        print(f"{e['symbol']}: {len(data[e['symbol']])}本", flush=True)

    def evaluate(e, filters):
        c = data[e["symbol"]]
        p = {**e, **filters}
        k = split_index(c)
        return simulate(c, p, notional, spreads[e["symbol"]], 0, k), simulate(c, p, notional, spreads[e["symbol"]], k)

    base = {}
    for e in pf:
        f0 = clean_filters({k: e.get(k, 0) for k in FILTER_KEYS})
        tr, te = evaluate(e, f0)
        base[e["symbol"]] = {"filters": f0, "train": tr, "test": te}

    log = []   # 話し合いの記録
    tried = []

    def run_round(proposals, round_no):
        results = []
        for pr in (proposals or [])[:6]:
            sym = pr.get("symbol", "")
            sym = sym if sym.endswith("_JPY") else sym + "_JPY"
            e = next((x for x in pf if x["symbol"] == sym), None)
            if not e:
                continue
            f = clean_filters(pr.get("filters"))
            tr, te = evaluate(e, f)
            b = base[sym]
            better = tr["pnl"] > b["train"]["pnl"] and score(te) > score(b["test"])
            r = {"symbol": sym, "filters": f, "reason": str(pr.get("reason", ""))[:200], "train": tr, "test": te,
                 "better_both": better, "round": round_no}
            results.append(r)
            tried.append(r)
        return results

    def exhaustive(note):
        """Hydrogenの代わりに、改良部品の全組み合わせを検証する"""
        props = [{"symbol": e["symbol"], "filters": dict(zip(MENU, combo)), "reason": "総当たり"}
                 for e in pf for combo in itertools.product(*MENU.values())]
        res = []
        for pr in props:
            res += run_round([pr], 0)
        good = sum(r["better_both"] for r in res)
        log.append({"speaker": "検証", "round": 0, "text": f"{note}全{len(res)}通りの組み合わせを検証。両方の期間で今より良かったのは{good}通り",
                    "items": sorted([{"symbol": r["symbol"], "filters": r["filters"], "train": r["train"]["pnl"], "test": r["test"]["pnl"],
                                      "trades": r["test"]["trades"], "better_both": r["better_both"]} for r in res if r["better_both"]],
                                    key=lambda x: -x["test"])[:8]})


    intro = {
        "strategy": "移動平均クロス（短期線が長期線を上抜けで買い・下抜けで売り）。損切り・利確・トレーリングは銘柄ごとの設定のまま。",
        "cost": f"スプレッドとレバレッジ手数料（0.04%/日）を差し引いた円の損益。1回あたり約{int(notional)}円分の取引。",
        "current": {s: {"settings": {k: v for k, v in e.items() if k not in FILTER_KEYS}, **base[s]} for s, e in ((x["symbol"], x) for x in pf)},
        "menu": MENU, "menu_explained": MENU_TEXT,
    }
    # --- 1回目
    r1 = {"_failed": True} if not os.environ.get("GEMINI_API_KEY") else ask("あなたは暗号資産の自動売買ボットのルール改良を担当する分析者です。以下が今のルールと、銘柄ごとの過去90日の成績（train=前60日、test=直近30日）です。"
             "menu の部品を組み合わせて、成績（特に test の損益と最大ドローダウン）を良くしそうな改良案を最大6つ出してください。"
             "過去への合わせすぎを避け、理由を一言そえてください。\n"
             "出力はJSONのみ: {\"thoughts\": \"日本語200字以内の考え\", \"proposals\": [{\"symbol\": \"BTC_JPY\", \"filters\": {\"trend_ma\": 200, \"rsi_max\": 0, \"atr_min\": 0, \"confirm\": 0}, \"reason\": \"...\"}]}\n\n"
             + json.dumps(intro, ensure_ascii=False))
    ai_ok = not r1.get("_failed")
    if ai_ok:
        log.append({"speaker": "Hydrogen", "round": 1, "text": r1.get("thoughts", "")})
    res1 = run_round(r1.get("proposals"), 1) if ai_ok else []
    if ai_ok: log.append({"speaker": "検証", "round": 1, "text": f"{len(res1)}案を検証。両方の期間で今より良かったのは{sum(r['better_both'] for r in res1)}案",
                "items": [{"symbol": r["symbol"], "filters": r["filters"], "train": r["train"]["pnl"], "test": r["test"]["pnl"],
                           "trades": r["test"]["trades"], "better_both": r["better_both"]} for r in res1]})
    # --- 2回目
    r2 = {"_failed": True} if not ai_ok else ask("さきほどの案を過去データで検証した結果です（better_both=学習・検証の両方で今より良い）。結果を踏まえて、良かった方向を伸ばし、"
             "ダメだった方向はやめて、練り直した案を最大6つ出してください。出力形式は前回と同じJSONのみ。\n\n"
             + json.dumps({"baseline": base, "results": log[-1]["items"], "menu": MENU}, ensure_ascii=False))
    if ai_ok:
        log.append({"speaker": "Hydrogen", "round": 2, "text": r2.get("thoughts", "") if not r2.get("_failed") else "（混雑で返事がありませんでした）"})
    res2 = run_round(r2.get("proposals"), 2) if not r2.get("_failed") else []
    if res2: log.append({"speaker": "検証", "round": 2, "text": f"{len(res2)}案を検証。両方の期間で今より良かったのは{sum(r['better_both'] for r in res2)}案",
                "items": [{"symbol": r["symbol"], "filters": r["filters"], "train": r["train"]["pnl"], "test": r["test"]["pnl"],
                           "trades": r["test"]["trades"], "better_both": r["better_both"]} for r in res2]})

    if r2.get("_failed"):   # Hydrogenが混雑していたら、プログラムが全組み合わせを検証する
        exhaustive("Hydrogenが混雑していたため、代わりに" if ai_ok else "Hydrogenが混雑していて会議ができなかったため、代わりに")

    # --- 採用: 銘柄ごとに、両方の期間で良く、検証で一番良いもの（差が小さければ見送り）
    adopted = {}
    for e in pf:
        sym = e["symbol"]
        b = base[sym]
        margin = max(2000, abs(b["test"]["pnl"]) * 0.1)
        cands = [r for r in tried if r["symbol"] == sym and r["better_both"] and score(r["test"]) > score(b["test"]) + margin
                 and r["test"]["trades"] >= 3 and r["filters"] != b["filters"]]
        if cands:
            best = max(cands, key=lambda r: score(r["test"]))
            adopted[sym] = best

    # --- 3回目: 結論
    r3 = {"_failed": True} if r2.get("_failed") else ask("2回の検証が終わりました。最終的に採用されたもの（adopted）と、全体の結果を見て、"
             "このボットのルールについての結論と今後の注意点を日本語300字以内でまとめてください。出力はJSONのみ: {\"conclusion\": \"...\"}\n\n"
             + json.dumps({"baseline": {k: {"train": v["train"]["pnl"], "test": v["test"]["pnl"]} for k, v in base.items()},
                           "adopted": {k: {"filters": v["filters"], "train": v["train"]["pnl"], "test": v["test"]["pnl"]} for k, v in adopted.items()},
                           "all_results": [x for l in log if l["speaker"] == "検証" for x in l["items"]]}, ensure_ascii=False))
    if not r3.get("_failed"):
        log.append({"speaker": "Hydrogen", "round": 3, "text": r3.get("conclusion", "")})

    report_only = os.environ.get("OPT_REPORT_ONLY") == "1"
    if adopted and not report_only:
        path = os.path.join(HERE, "config.json")
        raw = json.load(open(path, encoding="utf-8"))
        rf = raw.setdefault("rule_filters", {})
        for sym, r in adopted.items():
            rf[sym] = r["filters"]
            for ent in raw.get("portfolio", []):
                if ent["symbol"] == sym:
                    ent.update(r["filters"])
        with open(path, "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=2, ensure_ascii=False)
            f.write("\n")

    def flabel(f):
        parts = []
        if f.get("trend_ma"): parts.append(f"長期{f['trend_ma']}本線の向きに合わせる")
        if f.get("rsi_max"): parts.append(f"RSI{f['rsi_max']}超は買わない")
        if f.get("atr_min"): parts.append(f"値幅{f['atr_min']}%未満は休む")
        if f.get("confirm"): parts.append("1本待って確認")
        return "・".join(parts) or "追加条件なし"

    out = {"run_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M"), "model": GEMINI_MODEL, "log": log,
           "baseline": {k: {"filters": v["filters"], "label": flabel(v["filters"])} for k, v in base.items()},
           "adopted": {k: {"filters": v["filters"], "label": flabel(v["filters"]), "reason": v["reason"]} for k, v in adopted.items()},
           "report_only": report_only}
    with open(os.path.join(HERE, "rules_discussion.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)

    msg = "🧪 Hydrogenとのルール改良会議\n" if not r2.get("_failed") else "🧪 ルール改良（Hydrogen混雑のため総当たり検証）\n"
    msg += ("採用: " + " / ".join(f"{k.replace('_JPY', '')}: {v['label']}" for k, v in out["adopted"].items())) if adopted else "今のルールより確実に良い案はなかったので、ルールは変えません"
    if not r3.get("_failed"):
        msg += "\n\n🤖 " + (r3.get("conclusion", "") or "")[:200]
    print(msg)
    notify(cfg, msg)


if __name__ == "__main__":
    main()
