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

from gmo_fx_bot import GmoClient, GmoApiError, JST, HERE, load_config, notify

DAYS = 90
TEST_DAYS = 30
LEV_FEE_PCT_PER_DAY = 0.04   # レバレッジ手数料（%/日）
MIN_TRADES = 6               # 学習期間でこれ未満しか取引しない設定は信用しない
MAX_SPREAD_PCT = 0.5         # これよりスプレッドが広い銘柄は候補から外す
TOP_CHECK = 10               # 学習の上位いくつを検証期間で確かめるか
DEFAULT_SYMBOLS = "BTC_JPY,ETH_JPY,XRP_JPY,SOL_JPY,DOGE_JPY,LTC_JPY,BCH_JPY,ADA_JPY,LINK_JPY,DOT_JPY,ATOM_JPY"

PARAMS = {
    "interval": os.environ.get("OPT_INTERVALS", "15min,1hour").split(","),
    "fast_period": [5, 9, 12],
    "slow_period": [20, 26, 40],
    "stop_loss_pct": [1.0, 2.0, 3.0],
    "take_profit_pct": [2.0, 4.0, 6.0],
    "allow_short": [True, False],
}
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
    pos, pnls = None, []

    def exit_(px, bars):
        units = notional / pos["price"]
        gross = (px - pos["price"]) * units * (1 if pos["side"] == "BUY" else -1)
        cost = notional * spread_pct / 100 + notional * LEV_FEE_PCT_PER_DAY / 100 * (bars * hours / 24)
        pnls.append(gross - cost)

    for i in range(max(start, p["slow_period"] + 1), end):
        _, o, h, l, cl = c[i]
        if pos:
            sgn = 1 if pos["side"] == "BUY" else -1
            sl = pos["price"] * (1 - sgn * p["stop_loss_pct"] / 100)
            tp = pos["price"] * (1 + sgn * p["take_profit_pct"] / 100)
            hit_sl = l <= sl if sgn == 1 else h >= sl
            hit_tp = h >= tp if sgn == 1 else l <= tp
            if hit_sl or hit_tp:
                exit_(sl if hit_sl else tp, i - pos["i"])
                pos = None
        sig = None
        if F[i - 1] is not None and S[i - 1] is not None:
            if F[i - 1] <= S[i - 1] and F[i] > S[i]:
                sig = "BUY"
            elif F[i - 1] >= S[i - 1] and F[i] < S[i]:
                sig = "SELL"
        if sig:
            if pos and pos["side"] != sig:
                exit_(cl, i - pos["i"])
                pos = None
            if not pos and (sig == "BUY" or p["allow_short"]):
                pos = {"side": sig, "price": cl, "i": i}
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
            f"{'売あり' if p['allow_short'] else '買のみ'}")


def main():
    cfg = load_config()
    client = GmoClient()
    notional = cfg.get("notional_jpy") or cfg["size"] * 7_000_000
    keys = ["symbol"] + list(PARAMS)
    current = {k: cfg[k] for k in keys}

    # 候補銘柄（取引所が扱っているレバレッジ銘柄だけ）
    wanted = os.environ.get("OPT_SYMBOLS") or ",".join(cfg.get("symbols", [])) or DEFAULT_SYMBOLS
    try:
        listed = {r["symbol"] for r in client.symbols()}
    except Exception:
        listed = set(wanted.split(","))
    symbols = [s for s in wanted.split(",") if s in listed]
    if current["symbol"] not in symbols:
        symbols.insert(0, current["symbol"])

    # スプレッドを測る（往復コスト = ask と bid の差）
    spreads = {}
    for sym in symbols:
        try:
            t = client.ticker(sym)
            ask, bid = float(t["ask"]), float(t["bid"])
            spreads[sym] = max(0.02, (ask - bid) / ((ask + bid) / 2) * 100)
        except Exception:
            spreads[sym] = 0.1
    usable = [s for s in symbols if spreads[s] <= MAX_SPREAD_PCT or s == current["symbol"]]
    print("スプレッド(%):", {s: round(v, 3) for s, v in spreads.items()}, flush=True)

    intervals = sorted(set(PARAMS["interval"]) | {current["interval"]})
    data = {}
    for sym in usable:
        for itv in intervals:
            c = fetch(client, sym, itv, DAYS)
            if len(c) > 100:
                data[(sym, itv)] = c
        print(f"{sym}: 取得完了", flush=True)

    # ポジションを持っている間は銘柄を変えない
    state = {}
    sp = os.path.join(HERE, "state.json")
    if os.path.exists(sp):
        state = json.load(open(sp, encoding="utf-8"))
    holding = bool(state.get("position"))
    cand_symbols = [current["symbol"]] if holding else usable

    results = []
    for sym in cand_symbols:
        for combo in itertools.product(*PARAMS.values()):
            p = dict(zip(PARAMS, combo))
            p = {"symbol": sym, **p}
            if (sym, p["interval"]) not in data:
                continue
            if p["fast_period"] >= p["slow_period"] or p["take_profit_pct"] < p["stop_loss_pct"]:
                continue
            c = data[(sym, p["interval"])]
            tr = simulate(c, p, notional, spreads[sym], 0, split_index(c))
            if tr["trades"] >= MIN_TRADES:
                results.append((score(tr), p, tr))
    results.sort(key=lambda x: x[0], reverse=True)

    cur_c = data.get((current["symbol"], current["interval"]))
    if cur_c:
        ck = split_index(cur_c)
        cur_train = simulate(cur_c, current, notional, spreads[current["symbol"]], 0, ck)
        cur_test = simulate(cur_c, current, notional, spreads[current["symbol"]], ck)
    else:
        cur_train = cur_test = {"pnl": 0, "trades": 0, "win_rate": 0, "max_dd": 0}

    top = []
    for s_, p, tr in results[:TOP_CHECK]:
        c = data[(p["symbol"], p["interval"])]
        top.append((p, tr, simulate(c, p, notional, spreads[p["symbol"]], split_index(c))))
    best = max(top, key=lambda x: score(x[2])) if top else None

    # 銘柄ごとの一番良い成績（参考表示用）
    per_symbol = {}
    for s_, p, tr in results:
        if p["symbol"] not in per_symbol:
            c = data[(p["symbol"], p["interval"])]
            per_symbol[p["symbol"]] = {"params": p, "train": tr,
                                       "test": simulate(c, p, notional, spreads[p["symbol"]], split_index(c))}

    live = analyze_live(cfg)
    margin = max(notional * 0.014, abs(cur_test["pnl"]) * 0.15)   # 70万円分なら約1万円
    if live["last7"]["trades"] >= 3 and live["last7"]["pnl"] > 0 and cur_test["pnl"] > 0:
        margin *= 2
    adopt = (os.environ.get("OPT_REPORT_ONLY") != "1" and bool(best) and best[0] != current
             and best[2]["pnl"] > 0 and score(best[2]) > score(cur_test) + margin)

    report = {
        "run_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
        "days": DAYS, "test_days": TEST_DAYS, "notional_jpy": round(notional),
        "spreads": {s: round(v, 3) for s, v in spreads.items()}, "holding": holding,
        "lev_fee_pct_per_day": LEV_FEE_PCT_PER_DAY, "tested": len(results),
        "current": {"params": current, "label": label(current), "train": cur_train, "test": cur_test},
        "top": [{"params": p, "label": label(p), "train": tr, "test": te} for p, tr, te in top],
        "per_symbol": {k: {**v, "label": label(v["params"])} for k, v in per_symbol.items()},
        "live": live, "margin": round(margin),
        "adopted": adopt, "new_params": best[0] if adopt else None,
    }
    with open(os.path.join(HERE, "optimize_report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)

    print(f"\n試した設定: {len(results)}通り（{len(cand_symbols)}銘柄）")
    print(f"今: {label(current)} 学習 {cur_train['pnl']:+,} / 検証 {cur_test['pnl']:+,}")
    for p, tr, te in top:
        print(f"候補: {label(p)} 学習 {tr['pnl']:+,} / 検証 {te['pnl']:+,}（{te['trades']}回 勝率{te['win_rate']}%）")
    for k, v in per_symbol.items():
        print(f"銘柄別ベスト {k}: 検証 {v['test']['pnl']:+,}")

    l7 = live["last7"]
    if adopt:
        path = os.path.join(HERE, "config.json")
        raw = json.load(open(path, encoding="utf-8"))
        raw.update(best[0])
        with open(path, "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=2, ensure_ascii=False)
            f.write("\n")
        lp = os.path.join(HERE, "changes.csv")
        new = not os.path.exists(lp)
        with open(lp, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["date", "before", "after", "test_before", "test_after", "live7_pnl"])
            w.writerow([report["run_at"], label(current), label(best[0]), cur_test["pnl"], best[2]["pnl"], l7["pnl"]])
        msg = (f"🔧 自己改善: 設定を切り替えました\n{label(current)}\n→ {label(best[0])}\n"
               f"直近{TEST_DAYS}日の検証 {cur_test['pnl']:+,}円 → {best[2]['pnl']:+,}円")
    else:
        msg = (f"🔍 毎日の分析: 今の設定を維持（{label(current)}）\n"
               f"仮想取引 直近7日 {l7['pnl']:+,}円（{l7['trades']}回, 勝率{l7['win_rate']}%）\n"
               f"過去データ検証 直近{TEST_DAYS}日 {cur_test['pnl']:+,}円")
    print("\n" + msg)
    notify(cfg, msg)


if __name__ == "__main__":
    main()
