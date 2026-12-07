"""Hyperliquid 版の仮想取引（注文は出さない）

  python3 hl_bot.py run        … 1回動かす（GMO版と同じ売買ルール。価格は円換算）
  python3 hl_bot.py optimize   … 毎日の分析：出来高の多い銘柄から、過去60日で設定を作り直近30日で確かめて最大5銘柄を選ぶ

記録は state_hl.json / trades_hl.csv / data_hl.json / optimize_report_hl.json / changes_hl.csv
"""
import csv
import itertools
import json
import os
import sys
from datetime import datetime

from gmo_fx_bot import GmoClient, HERE, JST, STRAT_KEYS, load_config, log, notify, portfolio, run_once
from hl_client import HlClient, TAKER_FEE_PCT

CFG_PATH = os.path.join(HERE, "config_hl.json")
SKIP = {"USDC", "USDT", "USDE", "FDUSD", "PURR"}   # ドル連動のコインなどは除外


def load():
    cfg = load_config(CFG_PATH)
    cfg["dry_run"] = True   # 仮想取引専用
    try:   # 相場の判断（GMO版の毎朝の分析で決めた「売り/買いを控える」）を共有
        cfg["market_regime"] = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8")).get("market_regime")
    except Exception:
        pass
    return cfg


def run():
    cfg = load()
    client = HlClient(GmoClient())
    cfg["extra_data"] = {"venue": "hl", "usdjpy": round(client.rate(), 3)}
    run_once(cfg, client)


def label(p):
    import optimize as O
    return O.label(p).replace("_HL", "")


def optimize():
    import optimize as O
    cfg = load()
    client = HlClient(GmoClient())
    notional = cfg["notional_jpy"]
    max_coins = int(cfg.get("max_coins", 5))
    current_pf = [{k: e.get(k, 0.0) for k in STRAT_KEYS} for e in portfolio(cfg)]

    # 候補：24時間の売買代金が大きい順
    der = client.derivs()
    ranked = sorted(((float(c.get("dayNtlVlm") or 0), n) for n, c in der.items() if n not in SKIP), reverse=True)
    n_cand = int(os.environ.get("HL_CANDIDATES", "10"))
    symbols = [f"{n}_HL" for _, n in ranked[:n_cand]]
    for e in current_pf:
        if e["symbol"] not in symbols:
            symbols.append(e["symbol"])
    print("候補:", symbols, flush=True)

    # コスト：スプレッド＋手数料（成行の往復）
    spreads = {}
    for sym in symbols:
        try:
            t = client.ticker(sym)
            spreads[sym] = max(0.01, (t["ask"] - t["bid"]) / t["last"] * 100) + 2 * TAKER_FEE_PCT
        except Exception:
            spreads[sym] = 0.15

    data = {}
    for sym in symbols:
        for itv in sorted(set(O.PARAMS["interval"]) | {e["interval"] for e in current_pf}):
            try:
                ks = client.klines_days(sym, itv, O.DAYS)[:-1]   # 最後の足は未確定なので外す
            except Exception as ex:
                print(f"{sym} {itv} 取得失敗: {ex!r}", flush=True)
                continue
            c = [(int(k["openTime"]), k["open"], k["high"], k["low"], k["close"]) for k in ks]
            if len(c) > 100:
                data[(sym, itv)] = c
        print(f"{sym}: 取得完了", flush=True)

    def test_of(p):
        c = data.get((p["symbol"], p["interval"]))
        if not c:
            return None
        k = O.split_index(c)
        return O.simulate(c, p, notional, spreads[p["symbol"]], 0, k), O.simulate(c, p, notional, spreads[p["symbol"]], k)

    per_symbol, tested = {}, 0
    for sym in symbols:
        res = []
        for combo in itertools.product(*O.PARAMS.values()):
            p = {"symbol": sym, **dict(zip(O.PARAMS, combo))}
            if (sym, p["interval"]) not in data or p["fast_period"] >= p["slow_period"] or p["take_profit_pct"] < p["stop_loss_pct"]:
                continue
            c = data[(sym, p["interval"])]
            tr = O.simulate(c, p, notional, spreads[sym], 0, O.split_index(c))
            tested += 1
            if tr["trades"] >= O.MIN_TRADES:
                res.append((O.score(tr), p, tr))
        res.sort(key=lambda x: x[0], reverse=True)
        cands = [(p, tr, test_of(p)[1]) for _, p, tr in res[:O.TOP_CHECK]]
        if cands:
            p, tr, te = max(cands, key=lambda x: O.score(x[2]))
            per_symbol[sym] = {"params": p, "train": tr, "test": te}

    sp = os.path.join(HERE, cfg.get("state_file", "state_hl.json"))
    state = json.load(open(sp, encoding="utf-8")) if os.path.exists(sp) else {}
    holding = {k for k, v in state.get("bots", {}).items() if v.get("position") or v.get("pending")}
    live = O.analyze_live(cfg)
    margin = max(notional * 0.014, 5000)
    cur_eval = {}
    for e in current_pf:
        r = test_of(e)
        cur_eval[e["symbol"]] = {"params": e, "train": r[0], "test": r[1]} if r else None

    new_pf, notes = [], []
    for e in current_pf:   # ポジションがある銘柄は設定を変えずに残す
        if e["symbol"] in holding:
            new_pf.append(e)
            notes.append(f"{e['symbol']}: ポジション保有中のため設定を維持")
    for sym, v in sorted(per_symbol.items(), key=lambda kv: O.score(kv[1]["test"]), reverse=True):
        if len(new_pf) >= max_coins:
            break
        if any(e["symbol"] == sym for e in new_pf):
            continue
        cur = cur_eval.get(sym)
        if cur and cur["test"]["pnl"] > 0 and O.score(v["test"]) <= O.score(cur["test"]) + margin:
            new_pf.append(cur["params"])
        elif v["test"]["pnl"] > 0 and v["test"]["trades"] >= 3:
            new_pf.append(v["params"])
    if not new_pf:
        new_pf = current_pf
        notes.append("検証でプラスの候補がないため、今の組み合わせを維持")

    changed = sorted(map(label, new_pf)) != sorted(map(label, current_pf))
    report = {
        "venue": "hl", "run_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
        "days": O.DAYS, "test_days": O.TEST_DAYS, "notional_jpy": round(notional), "max_coins": max_coins,
        "usdjpy": round(client.rate(), 3), "candidates": symbols,
        "spreads": {k: round(v, 3) for k, v in spreads.items()}, "holding": sorted(holding),
        "tested": tested, "live": live, "notes": notes,
        "current": {"label": " / ".join(map(label, current_pf)), "portfolio": current_pf},
        "per_symbol": {k: {**v, "label": label(v["params"])} for k, v in per_symbol.items()},
        "adopted": changed, "new_portfolio": new_pf if changed else None,
        "portfolio_labels": [label(p) for p in (new_pf if changed else current_pf)],
    }
    with open(os.path.join(HERE, "optimize_report_hl.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)

    l7 = live["last7"]
    if changed:
        raw = json.load(open(CFG_PATH, encoding="utf-8"))
        raw["portfolio"] = new_pf
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=2, ensure_ascii=False)
            f.write("\n")
        lp = os.path.join(HERE, "changes_hl.csv")
        new = not os.path.exists(lp)
        with open(lp, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["date", "before", "after", "test_before", "test_after", "live7_pnl"])
            w.writerow([report["run_at"], " / ".join(map(label, current_pf)), " / ".join(map(label, new_pf)), "", "", l7["pnl"]])
        msg = "🔧 Hyperliquid版: 銘柄と設定を見直しました\n" + "\n".join("・" + label(p) for p in new_pf)
    else:
        msg = "🔍 Hyperliquid版: 今の組み合わせを維持\n" + "\n".join("・" + label(p) for p in current_pf)
    msg += f"\n仮想取引 直近7日 {l7['pnl']:+,}円（{l7['trades']}回）"
    print(msg, flush=True)
    for n in notes:
        print(n)
    notify(cfg, msg)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    {"run": run, "optimize": optimize}[cmd]()
