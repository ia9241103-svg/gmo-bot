#!/usr/bin/env python3
"""
戦略の自動調整（毎日・ウォークフォワード方式＋仮想取引の実績分析）

1. GMOコインの過去 N 日分のローソク足を取得
2. 前半（学習期間）で、いろいろな設定の成績を計算し、一番良い設定を探す
3. 後半（検証期間・学習に使っていない）で、その設定と今の設定を比べる
4. 検証期間でも「今の設定より良く」かつ「プラス」の時だけ config.json を書き換える

コスト: スプレッド（往復）とレバレッジ手数料（建玉を持っている時間に比例）を差し引く
変えないもの: dry_run（本番/仮想）、注文量 size、1日の損失上限
"""

import itertools
import json
import os
import sys
import time
from datetime import datetime, timedelta

from gmo_fx_bot import GmoClient, GmoApiError, JST, HERE, load_config, notify

_SMA = {}


def sma_series(c, n):
    """移動平均を一度だけ計算して使い回す（高速化）"""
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

DAYS = 90
TEST_DAYS = 30
SPREAD_PCT = 0.07          # 往復のスプレッド（%）。GMOコインのBTC/JPYで実測 約4,800円/710万円
LEV_FEE_PCT_PER_DAY = 0.04  # レバレッジ手数料（%/日）
MIN_TRADES = 6             # 学習期間でこれ未満の取引しかない設定は信用しない

GRID = {
    "interval": os.environ.get("OPT_INTERVALS", "15min,1hour").split(","),
    "fast_period": [5, 9, 12],
    "slow_period": [20, 26, 40],
    "stop_loss_pct": [1.0, 2.0, 3.0],
    "take_profit_pct": [2.0, 4.0, 6.0],
    "allow_short": [True, False],
}
INTERVAL_H = {"15min": 0.25, "1hour": 1.0}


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
        time.sleep(0.12)  # レート制限に配慮
    ts = sorted(out)
    return [(t,) + out[t] for t in ts][:-1]  # 最後の未確定足を除く


def simulate(c, p, size, start=0, end=None):
    """c: [(t,o,h,l,c)], 学習/検証区間 [start,end) で取引した結果"""
    end = len(c) if end is None else end
    closes = [x[4] for x in c]
    F, S = sma_series(c, p["fast_period"]), sma_series(c, p["slow_period"])
    hours = INTERVAL_H[p["interval"]]
    pos = None
    pnls = []

    def exit_(px, bars):
        notional = pos["price"] * size
        gross = (px - pos["price"]) * size * (1 if pos["side"] == "BUY" else -1)
        cost = notional * SPREAD_PCT / 100 + notional * LEV_FEE_PCT_PER_DAY / 100 * (bars * hours / 24)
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
    if pos:
        exit_(closes[end - 1], end - 1 - pos["i"])

    eq, peak, mdd = 0.0, 0.0, 0.0
    for x in pnls:
        eq += x
        peak = max(peak, eq)
        mdd = min(mdd, eq - peak)
    wins = sum(1 for x in pnls if x > 0)
    return {"pnl": round(sum(pnls)), "trades": len(pnls),
            "win_rate": round(wins / len(pnls) * 100) if pnls else 0, "max_dd": round(mdd)}


def score(r):
    # 利益を重視しつつ、最大ドローダウンが大きい設定は割り引く
    return r["pnl"] + 0.5 * r["max_dd"]


def analyze_live(cfg):
    """仮想（または本番）取引の実績を分析する"""
    import csv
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


def split_index(c):
    cut = (datetime.now(JST) - timedelta(days=TEST_DAYS)).timestamp() * 1000
    for i, x in enumerate(c):
        if x[0] >= cut:
            return i
    return len(c)


def main():
    cfg = load_config()
    client = GmoClient()
    keys = list(GRID)
    current = {k: cfg[k] for k in keys}
    data = {}
    for itv in sorted(set(GRID["interval"]) | {current["interval"]}):
        print(f"{itv} の過去{DAYS}日分を取得中…", flush=True)
        data[itv] = fetch(client, cfg["symbol"], itv, DAYS)
        print(f"  {len(data[itv])}本", flush=True)

    results = []
    for combo in itertools.product(*GRID.values()):
        p = dict(zip(keys, combo))
        if p["fast_period"] >= p["slow_period"] or p["take_profit_pct"] < p["stop_loss_pct"]:
            continue
        c = data[p["interval"]]
        k = split_index(c)
        tr = simulate(c, p, cfg["size"], 0, k)
        if tr["trades"] < MIN_TRADES:
            continue
        results.append((score(tr), p, tr))
    results.sort(key=lambda x: x[0], reverse=True)

    cur_c = data[current["interval"]]
    ck = split_index(cur_c)
    cur_train = simulate(cur_c, current, cfg["size"], 0, ck)
    cur_test = simulate(cur_c, current, cfg["size"], ck)

    # 上位5つを検証期間で確認し、一番良かったものを候補にする
    top = []
    for s, p, tr in results[:5]:
        c = data[p["interval"]]
        te = simulate(c, p, cfg["size"], split_index(c))
        top.append((p, tr, te))
    best = max(top, key=lambda x: score(x[2])) if top else None

    live = analyze_live(cfg)
    # 毎日入れ替わってブレないように、はっきり良い時だけ乗り換える
    margin = max(cfg["size"] * 100_000, abs(cur_test["pnl"]) * 0.15)   # 0.1 BTCなら1万円
    if live["last7"]["trades"] >= 3 and live["last7"]["pnl"] > 0 and cur_test["pnl"] > 0:
        margin *= 2  # 今の設定が実績でも勝っている時は、さらに慎重に
    adopt = (os.environ.get("OPT_REPORT_ONLY") != "1" and bool(best) and best[0] != current
             and best[2]["pnl"] > 0 and score(best[2]) > score(cur_test) + margin)
    report = {
        "run_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
        "days": DAYS, "test_days": TEST_DAYS, "spread_pct": SPREAD_PCT,
        "lev_fee_pct_per_day": LEV_FEE_PCT_PER_DAY, "tested": len(results),
        "current": {"params": current, "train": cur_train, "test": cur_test},
        "top": [{"params": p, "train": tr, "test": te} for p, tr, te in top],
        "live": live, "margin": round(margin),
        "adopted": adopt,
        "new_params": best[0] if adopt else None,
    }
    with open(os.path.join(HERE, "optimize_report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)

    def line(name, x):
        return f"{name}: 学習 {x['train']['pnl']:+,}円 / 検証 {x['test']['pnl']:+,}円（{x['test']['trades']}回, 勝率{x['test']['win_rate']}%）"

    print(f"\n試した設定: {len(results)}通り")
    print(line("今の設定", report["current"]))
    for i, t in enumerate(report["top"], 1):
        print(line(f"候補{i} {t['params']}", t))

    if adopt:
        path = os.path.join(HERE, "config.json")
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        raw.update(best[0])
        with open(path, "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=2, ensure_ascii=False)
            f.write("\n")
        msg = (f"🔧 戦略を自動調整しました\n{best[0]['interval']}足 SMA{best[0]['fast_period']}/{best[0]['slow_period']} "
               f"損切り{best[0]['stop_loss_pct']}% 利確{best[0]['take_profit_pct']}% 売り{'あり' if best[0]['allow_short'] else 'なし'}\n"
               f"直近{TEST_DAYS}日の検証: {best[2]['pnl']:+,}円（今の設定 {cur_test['pnl']:+,}円）")
        print("\n" + msg)
        notify(cfg, msg)
        import csv
        lp = os.path.join(HERE, "changes.csv")
        new = not os.path.exists(lp)
        with open(lp, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["date", "before", "after", "test_before", "test_after", "live7_pnl"])
            fmt = lambda p: f"{p['interval']} {p['fast_period']}/{p['slow_period']} 損{p['stop_loss_pct']}% 利{p['take_profit_pct']}% {'売あり' if p['allow_short'] else '買のみ'}"
            w.writerow([report["run_at"], fmt(current), fmt(best[0]), cur_test["pnl"], best[2]["pnl"], live["last7"]["pnl"]])
    else:
        l7 = live["last7"]
        msg = (f"🔍 毎日の分析: 今の設定を維持\n仮想取引 直近7日 {l7['pnl']:+,}円（{l7['trades']}回, 勝率{l7['win_rate']}%）\n"
               f"過去データ検証 直近{TEST_DAYS}日 {cur_test['pnl']:+,}円")
        print("\n" + msg)
        notify(cfg, msg)


if __name__ == "__main__":
    main()
