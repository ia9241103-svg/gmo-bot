#!/usr/bin/env python3
"""
毎日の分析と自己改善（複数銘柄・ウォークフォワード方式）

1. GMOコインでレバレッジ取引できる候補銘柄の、過去 DAYS 日分のローソク足を取得
2. 銘柄ごとの「今のスプレッド」を測り、レバレッジ手数料と合わせてコストに入れる
3. 前半（学習期間）で 銘柄 × 足 × 移動平均 × 損切り・利確 × 売りの有無 を総当たり
4. 学習で上位の設定を、学習に使っていない直近 TEST_DAYS 日で答え合わせ
5. 仮想取引の実績も分析し、はっきり良い時だけ config.json を書き換える
   - ポジションを持っている間は銘柄を変えない
   - 変えないもの: dry_run（本番/仮想）、1回の金額 notional_jpy、1日の損失上限
"""

import csv
import itertools
import json
import os
import time
from datetime import datetime, timedelta

from gmo_fx_bot import GmoClient, GmoApiError, JST, HERE, load_config, notify, portfolio, STRAT_KEYS

DAYS = 90
TEST_DAYS = 30
LEV_FEE_PCT_PER_DAY = 0.04   # レバレッジ手数料（%/日）
MIN_TRADES = 6               # 学習期間でこれ未満しか取引しない設定は信用しない
MAX_SPREAD_PCT = 0.5         # これよりスプレッドが広い銘柄は候補から外す
TOP_CHECK = 3                # 銘柄ごとに、学習の上位いくつを検証期間で確かめるか
MAX_COINS = int(os.environ.get("OPT_MAX_COINS", "3"))  # 同時に動かす銘柄の数
DEFAULT_SYMBOLS = "BTC_JPY,ETH_JPY,XRP_JPY,SOL_JPY,DOGE_JPY,LTC_JPY,BCH_JPY,ADA_JPY,LINK_JPY,DOT_JPY,ATOM_JPY"

PARAMS = {
    "interval": os.environ.get("OPT_INTERVALS", "15min,1hour").split(","),
    "fast_period": [5, 9, 12],
    "slow_period": [20, 26, 40],
    "stop_loss_pct": [1.0, 2.0, 3.0],
    "take_profit_pct": [1.5, 2.0, 3.0, 4.0, 6.0],
    "allow_short": [True, False],
    "trail_pct": [0.0, 1.0, 2.0],
    "entry_order": ["limit", "market"],
}
LIMIT_WAIT_HOURS = 2      # 指値を待つ時間（ボットの limit_wait_runs × 約1時間）
LIMIT_AWAY_PCT = 0.7
INTERVAL_H = {"15min": 0.25, "1hour": 1.0}
_SMA = {}


def sma_series(c, n):
    key = (id(c), n)
    if key not in _SMA:
        out, run = [None] * len(c), 0.0
        for i, x in enumerate(c):
            run += x[4]
            if i >= n:
                run -= c[i - n][4]
            if i >= n - 1:
                out[i] = run / n
        _SMA[key] = out
    return _SMA[key]


def fetch(client, symbol, interval, days):
    out = {}
    base = datetime.now(JST) - timedelta(hours=6)
    for d in range(days, -1, -1):
        date = (base - timedelta(days=d)).strftime("%Y%m%d")
        try:
            for k in client.public_get("/v1/klines", {"symbol": symbol, "interval": interval, "date": date}):
                out[int(k["openTime"])] = (float(k["open"]), float(k["high"]), float(k["low"]), float(k["close"]))
        except GmoApiError:
            pass
        time.sleep(0.07)
    ts = sorted(out)
    return [(t,) + out[t] for t in ts][:-1]


def simulate(c, p, notional, spread_pct, start=0, end=None):
    """c: [(t,o,h,l,c)]。区間 [start,end) で1回 notional 円分ずつ取引した結果（円）"""
    end = len(c) if end is None else end
    F, S = sma_series(c, p["fast_period"]), sma_series(c, p["slow_period"])
    hours = INTERVAL_H[p["interval"]]
    limit = p.get("entry_order", "market") == "limit"
    wait_bars = max(1, round(LIMIT_WAIT_HOURS / hours))
    pos, pend, pnls = None, None, []

    def exit_(px, bars):
        units = notional / pos["price"]
        gross = (px - pos["price"]) * units * (1 if pos["side"] == "BUY" else -1)
        sp = spread_pct / 2 if pos.get("maker") else spread_pct   # 指値で入ればスプレッドは出口の半分だけ
        cost = notional * sp / 100 + notional * LEV_FEE_PCT_PER_DAY / 100 * (bars * hours / 24)
        pnls.append(gross - cost)

    for i in range(max(start, p["slow_period"] + 1), end):
        _, o, h, l, cl = c[i]
        if pend:  # 約定待ちの指値: 指値を突き抜けたら約定、離れすぎ・待ちすぎは見送り
            b = pend["side"] == "BUY"
            if (l < pend["price"]) if b else (h > pend["price"]):
                pos = {"side": pend["side"], "price": pend["price"], "i": i, "peak": pend["price"], "maker": True}
                pend = None
            elif ((h - pend["price"]) / pend["price"] * 100 >= LIMIT_AWAY_PCT if b else (pend["price"] - l) / pend["price"] * 100 >= LIMIT_AWAY_PCT) or i - pend["i"] >= wait_bars:
                pend = None
        if pos:
            sgn = 1 if pos["side"] == "BUY" else -1
            sl = pos["price"] * (1 - sgn * p["stop_loss_pct"] / 100)
            tp = pos["price"] * (1 + sgn * p["take_profit_pct"] / 100)
            t = p.get("trail_pct") or 0
            if t:  # トレーリング: 前の足までの最高値（売りなら最安値）から t% で損切りを引き上げる
                pk = pos["peak"]
                if sgn == 1 and pk >= pos["price"] * (1 + t / 100):
                    sl = max(sl, pk * (1 - t / 100))
                elif sgn == -1 and pk <= pos["price"] * (1 - t / 100):
                    sl = min(sl, pk * (1 + t / 100))
            hit_sl = l <= sl if sgn == 1 else h >= sl
            hit_tp = h >= tp if sgn == 1 else l <= tp
            if hit_sl or hit_tp:
                exit_(sl if hit_sl else tp, i - pos["i"])
                pos = None
            else:
                pos["peak"] = max(pos["peak"], h) if sgn == 1 else min(pos["peak"], l)
        sig = None
        if F[i - 1] is not None and S[i - 1] is not None:
            if F[i - 1] <= S[i - 1] and F[i] > S[i]:
                sig = "BUY"
            elif F[i - 1] >= S[i - 1] and F[i] < S[i]:
                sig = "SELL"
        if sig:
            if pend and pend["side"] != sig:
                pend = None
            if pos and pos["side"] != sig:
                exit_(cl, i - pos["i"])
                pos = None
            if not pos and not pend and (sig == "BUY" or p["allow_short"]):
                if limit:   # 買い板の先頭あたり（終値から半スプレッド有利）に指値
                    off = spread_pct / 200
                    pend = {"side": sig, "price": cl * (1 - off) if sig == "BUY" else cl * (1 + off), "i": i}
                else:
                    pos = {"side": sig, "price": cl, "i": i, "peak": cl}
    if pos and end > 0:
        exit_(c[end - 1][4], end - 1 - pos["i"])

    eq = peak = mdd = 0.0
    for x in pnls:
        eq += x
        peak = max(peak, eq)
        mdd = min(mdd, eq - peak)
    wins = sum(1 for x in pnls if x > 0)
    return {"pnl": round(sum(pnls)), "trades": len(pnls),
            "win_rate": round(wins / len(pnls) * 100) if pnls else 0, "max_dd": round(mdd)}


def score(r):
    return r["pnl"] + 0.5 * r["max_dd"]


def split_index(c):
    cut = (datetime.now(JST) - timedelta(days=TEST_DAYS)).timestamp() * 1000
    for i, x in enumerate(c):
        if x[0] >= cut:
            return i
    return len(c)


def analyze_live(cfg):
    path = os.path.join(HERE, cfg["log_csv"])
    rows = list(csv.DictReader(open(path, encoding="utf-8"))) if os.path.exists(path) else []
    closes = [r for r in rows if r["action"] == "CLOSE" and r["pnl_jpy"] not in ("", None)]
    now = datetime.now(JST)

    def stat(rs):
        p = [float(r["pnl_jpy"]) for r in rs]
        w = [x for x in p if x > 0]
        l = [x for x in p if x <= 0]
        return {"trades": len(p), "pnl": round(sum(p)), "win_rate": round(len(w) / len(p) * 100) if p else 0,
                "avg_win": round(sum(w) / len(w)) if w else 0, "avg_loss": round(sum(l) / len(l)) if l else 0,
                "by_reason": {k: sum(1 for r in rs if r["reason"].startswith(k)) for k in ("損切り", "利確", "逆シグナル")}}
    last7 = [r for r in closes if datetime.fromisoformat(r["time_jst"]) >= now - timedelta(days=7)]
    return {"all": stat(closes), "last7": stat(last7)}


def label(p):
    return (f"{p['symbol'].replace('_JPY', '')} {'15分' if p['interval'] == '15min' else '1時間'}足 "
            f"{p['fast_period']}/{p['slow_period']} 損{p['stop_loss_pct']}% 利{p['take_profit_pct']}% "
            f"{'売あり' if p['allow_short'] else '買のみ'}"
            + (f" トレール{p['trail_pct']}%" if p.get("trail_pct") else "")
            + (" 成行" if p.get("entry_order") == "market" else " 指値"))


def main():
    cfg = load_config()
    client = GmoClient()
    notional = cfg.get("notional_jpy") or cfg["size"] * 7_000_000
    current_pf = [{k: e.get(k, 0.0) for k in STRAT_KEYS} for e in portfolio(cfg)]

    wanted = os.environ.get("OPT_SYMBOLS") or ",".join(cfg.get("symbols", [])) or DEFAULT_SYMBOLS
    try:
        listed = {r["symbol"] for r in client.symbols()}
    except Exception:
        listed = set(wanted.split(","))
    symbols = [x for x in wanted.split(",") if x in listed]
    for e in current_pf:
        if e["symbol"] not in symbols:
            symbols.append(e["symbol"])

    spreads = {}
    for sym in symbols:
        try:
            t = client.ticker(sym)
            ask, bid = float(t["ask"]), float(t["bid"])
            spreads[sym] = max(0.02, (ask - bid) / ((ask + bid) / 2) * 100)
        except Exception:
            spreads[sym] = 0.1
    cur_syms = {e["symbol"] for e in current_pf}
    usable = [x for x in symbols if spreads[x] <= MAX_SPREAD_PCT or x in cur_syms]
    print("スプレッド(%):", {k: round(v, 3) for k, v in spreads.items()}, flush=True)

    intervals = sorted(set(PARAMS["interval"]) | {e["interval"] for e in current_pf})
    data = {}
    for sym in usable:
        for itv in intervals:
            c = fetch(client, sym, itv, DAYS)
            if len(c) > 100:
                data[(sym, itv)] = c
        print(f"{sym}: 取得完了", flush=True)

    def test_of(p):
        c = data.get((p["symbol"], p["interval"]))
        if not c:
            return None
        k = split_index(c)
        return simulate(c, p, notional, spreads[p["symbol"]], 0, k), simulate(c, p, notional, spreads[p["symbol"]], k)

    # 銘柄ごとに、学習で上位の設定を検証期間で確かめ、一番良いものを選ぶ
    per_symbol, tested = {}, 0
    for sym in usable:
        res = []
        for combo in itertools.product(*PARAMS.values()):
            p = {"symbol": sym, **dict(zip(PARAMS, combo))}
            if (sym, p["interval"]) not in data or p["fast_period"] >= p["slow_period"] or p["take_profit_pct"] < p["stop_loss_pct"]:
                continue
            c = data[(sym, p["interval"])]
            tr = simulate(c, p, notional, spreads[sym], 0, split_index(c))
            tested += 1
            if tr["trades"] >= MIN_TRADES:
                res.append((score(tr), p, tr))
        res.sort(key=lambda x: x[0], reverse=True)
        cands = [(p, tr, test_of(p)[1]) for _, p, tr in res[:TOP_CHECK]]
        if cands:
            p, tr, te = max(cands, key=lambda x: score(x[2]))
            per_symbol[sym] = {"params": p, "train": tr, "test": te}

    state = {}
    sp = os.path.join(HERE, "state.json")
    if os.path.exists(sp):
        state = json.load(open(sp, encoding="utf-8"))
    holding = {k for k, v in state.get("bots", {}).items() if v.get("position")}
    if "bots" not in state and state.get("position"):  # 古い形式（1銘柄）
        holding = {cfg["symbol"]}

    live = analyze_live(cfg)
    margin = max(notional * 0.014, 5000)
    cur_eval = {}
    for e in current_pf:
        r = test_of(e)
        cur_eval[e["symbol"]] = {"params": e, "train": r[0], "test": r[1]} if r else None

    # 新しい組み合わせを作る
    new_pf, notes = [], []
    for e in current_pf:   # ポジションを持っている銘柄は、入り方は変えず、出口（利確・トレーリング）だけ見直す
        if e["symbol"] not in holding:
            continue
        e = {"trail_pct": 0.0, "entry_order": "market", **e}
        base = test_of(e)
        best_e, best_s = e, score(base[1]) if base else None
        if base:
            for tpv in PARAMS["take_profit_pct"]:
                for tr in PARAMS["trail_pct"]:
                    v = {**e, "take_profit_pct": tpv, "trail_pct": tr}
                    if tpv < e["stop_loss_pct"] or v == e:
                        continue
                    r = test_of(v)
                    if r and r[0]["pnl"] > base[0]["pnl"] and score(r[1]) > best_s:  # 学習でも検証でも上回る時だけ
                        best_e, best_s = v, score(r[1])
        new_pf.append(best_e)
        notes.append(f"{e['symbol']}: ポジション保有中。" + ("出口を見直し → " + label(best_e) if best_e != e else "設定を維持"))
    ranking = sorted(per_symbol.items(), key=lambda kv: score(kv[1]["test"]), reverse=True)
    for sym, v in ranking:
        if len(new_pf) >= MAX_COINS:
            break
        if any(e["symbol"] == sym for e in new_pf):
            continue
        cur = cur_eval.get(sym)
        if cur and cur["test"]["pnl"] > 0 and score(v["test"]) <= score(cur["test"]) + margin:
            new_pf.append(cur["params"])  # 今の設定で十分良い
        elif v["test"]["pnl"] > 0 and v["test"]["trades"] >= 3:
            new_pf.append(v["params"])
    if not new_pf:
        new_pf = current_pf
        notes.append("検証でプラスの候補がないため、今の組み合わせを維持")

    report_only = os.environ.get("OPT_REPORT_ONLY") == "1"
    changed = (not report_only) and sorted(map(label, new_pf)) != sorted(map(label, current_pf))

    report = {
        "run_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
        "days": DAYS, "test_days": TEST_DAYS, "notional_jpy": round(notional), "max_coins": MAX_COINS,
        "spreads": {k: round(v, 3) for k, v in spreads.items()}, "holding": sorted(holding),
        "tested": tested, "live": live, "margin": round(margin), "notes": notes,
        "current": {"label": " / ".join(map(label, current_pf)), "portfolio": current_pf},
        "per_symbol": {k: {**v, "label": label(v["params"])} for k, v in per_symbol.items()},
        "adopted": changed, "new_portfolio": new_pf if changed else None,
        "portfolio_labels": [label(p) for p in (new_pf if changed else current_pf)],
    }
    with open(os.path.join(HERE, "optimize_report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)

    print(f"\n試した設定: {tested}通り（{len(usable)}銘柄）")
    for sym, v in ranking:
        print(f"{label(v['params'])}: 学習 {v['train']['pnl']:+,} / 検証 {v['test']['pnl']:+,}（{v['test']['trades']}回 勝率{v['test']['win_rate']}%）")
    for n in notes:
        print(n)

    l7 = live["last7"]
    if changed:
        path = os.path.join(HERE, "config.json")
        raw = json.load(open(path, encoding="utf-8"))
        raw["portfolio"] = new_pf
        raw.update(new_pf[0])  # 1銘柄目を既定値としても残す
        with open(path, "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=2, ensure_ascii=False)
            f.write("\n")
        lp = os.path.join(HERE, "changes.csv")
        new = not os.path.exists(lp)
        with open(lp, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["date", "before", "after", "test_before", "test_after", "live7_pnl"])
            w.writerow([report["run_at"], " / ".join(map(label, current_pf)), " / ".join(map(label, new_pf)), "", "", l7["pnl"]])
        msg = "🔧 自己改善: 銘柄と設定を見直しました\n" + "\n".join("・" + label(p) for p in new_pf)
    else:
        msg = (f"🔍 毎日の分析: 今の組み合わせを維持\n" + "\n".join("・" + label(p) for p in current_pf) +
               f"\n仮想取引 直近7日 {l7['pnl']:+,}円（{l7['trades']}回, 勝率{l7['win_rate']}%）")
    print("\n" + msg)
    notify(cfg, msg)


if __name__ == "__main__":
    main()
