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

from market_context import gather as gather_market, decide_regime
from gmo_fx_bot import rsi_series, atr_pct_series, sma_series_list, passes_filters, FILTER_KEYS
from gmo_fx_bot import GmoClient, GmoApiError, JST, HERE, load_config, notify, portfolio, STRAT_KEYS, account_check

DAYS = 90
TEST_DAYS = 30
LEV_FEE_PCT_PER_DAY = 0.04   # レバレッジ手数料（%/日）
MIN_TRADES = 6               # 学習期間でこれ未満しか取引しない設定は信用しない
MAX_SPREAD_PCT = 0.5         # これよりスプレッドが広い銘柄は候補から外す
TOP_CHECK = 3                # 銘柄ごとに、学習の上位いくつを検証期間で確かめるか
MAX_COINS = int(os.environ.get("OPT_MAX_COINS", "0")) or None  # 0 なら config の max_coins  # 同時に動かす銘柄の数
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
    "pullback": [0, 1],   # 1: トレンド中に短期線まで戻ったら、その向きで入る（押し目・戻り）
}
EARLY_BARS = 3            # 見切り: 入ってからこの本数たっても伸びない時に判断
EARLY_FAV = 0.3           # 見切り: 含み益が利確幅のこの割合に届いていなければ
SMART_TP_HALF = 0.5       # 早めの利確: 利確幅のこの割合以上の利益が出ている時だけ
SMART_TP_RSI = 75         # 早めの利確: 買いならRSIがこれ以上（売りなら 100-これ 以下）で過熱とみる
LIMIT_WAIT_HOURS = 2      # 指値を待つ時間（ボットの limit_wait_runs × 約1時間）
LIMIT_AWAY_PCT = 0.7
INTERVAL_H = {"15min": 0.25, "1hour": 1.0}
_SMA = {}
_IND = {}


def indicators(c, trend_ma):
    key = (id(c), trend_ma)
    if key not in _IND:
        closes = [x[4] for x in c]
        _IND[key] = {"ma": sma_series_list(closes, int(trend_ma)) if trend_ma else [],
                     "rsi": _IND.get((id(c), "rsi")) or rsi_series(closes),
                     "atr": _IND.get((id(c), "atr")) or atr_pct_series([x[2] for x in c], [x[3] for x in c], closes),
                     "closes": closes}
        _IND[(id(c), "rsi")], _IND[(id(c), "atr")] = _IND[key]["rsi"], _IND[key]["atr"]
    return _IND[key]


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


FUNDING = {}   # 銘柄 → (時刻のリスト, 資金調達率の累積和)。Hyperliquid版の分析で入れる。無い銘柄はGMOのレバレッジ手数料で計算


FEES = {}      # 銘柄 → (Maker手数料%, Taker手数料%)。Hyperliquid版の分析で入れる
GMO_FREE = {"BTC", "ETH", "BCH", "LTC", "XRP"}   # GMOレバレッジ: この5銘柄は手数料無料、ほかはTaker 0.03%


def fee_rates(sym):
    if sym in FEES:
        return FEES[sym]
    if sym.endswith("_JPY"):
        return (0.0, 0.0) if sym.split("_")[0] in GMO_FREE else (0.0, 0.03)
    return (0.0, 0.0)


def funding_sum(fd, a_ms, b_ms):
    """(a, b] の間に付いた1時間ごとの資金調達率の合計"""
    import bisect
    ts, pre = fd
    return pre[bisect.bisect_right(ts, b_ms)] - pre[bisect.bisect_right(ts, a_ms)]


def simulate(c, p, notional, spread_pct, start=0, end=None):
    """c: [(t,o,h,l,c)]。区間 [start,end) で1回 notional 円分ずつ取引した結果（円）"""
    end = len(c) if end is None else end
    F, S = sma_series(c, p["fast_period"]), sma_series(c, p["slow_period"])
    hours = INTERVAL_H[p["interval"]]
    limit = p.get("entry_order", "market") == "limit"
    wait_bars = max(1, round(LIMIT_WAIT_HOURS / hours))
    pos, pend, pnls = None, None, []

    fd = FUNDING.get(p["symbol"])
    mk, tk = fee_rates(p["symbol"])
    bar_ms = hours * 3_600_000

    def exit_(px, bars, maker_exit=False):
        units = notional / pos["price"]
        gross = (px - pos["price"]) * units * (1 if pos["side"] == "BUY" else -1)
        sp = spread_pct / 2 if pos.get("maker") else spread_pct   # 指値で入ればスプレッドは出口の半分だけ
        cost = notional * sp / 100
        # 取引手数料: 指値で入った・利確の指値で出た時はMaker、それ以外はTaker
        cost += notional * ((mk if pos.get("maker") else tk) + (mk if maker_exit else tk)) / 100
        if fd:   # Hyperliquid: 持っている間の資金調達率（プラスなら買いが払い、売りが受け取る）
            t0 = c[pos["i"]][0] + bar_ms
            cost += notional * funding_sum(fd, t0, t0 + bars * bar_ms) * (1 if pos["side"] == "BUY" else -1)
        else:    # GMO: レバレッジ手数料
            cost += notional * LEV_FEE_PCT_PER_DAY / 100 * (bars * hours / 24)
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
                exit_(sl if hit_sl else tp, i - pos["i"], maker_exit=not hit_sl)
                pos = None
            else:
                pos["peak"] = max(pos["peak"], h) if sgn == 1 else min(pos["peak"], l)
                if p.get("smart_tp") and F[i] is not None:
                    fav = (pos["peak"] / pos["price"] - 1) * 100 * sgn
                    cur = (cl / pos["price"] - 1) * 100 * sgn
                    half = SMART_TP_HALF * p["take_profit_pct"]
                    rsi = indicators(c, 0)["rsi"][i]
                    stalled = fav >= half and cur > 0 and (cl < F[i] if sgn == 1 else cl > F[i])
                    hot = cur >= half and rsi is not None and (rsi >= SMART_TP_RSI if sgn == 1 else rsi <= 100 - SMART_TP_RSI)
                    if stalled or hot:
                        exit_(cl, i - pos["i"])   # 伸びが止まった・過熱 → 利益が残っているうちに確定
                        pos = None
                if pos and p.get("early_exit") and i - pos["i"] >= EARLY_BARS and F[i] is not None:
                    fav = (pos["peak"] / pos["price"] - 1) * 100 * sgn
                    if fav < EARLY_FAV * p["take_profit_pct"] and (cl < F[i] if sgn == 1 else cl > F[i]):
                        exit_(cl, i - pos["i"])   # 思った方向に進まないので見切る
                        pos = None
        sig = None
        j = i - 1 if p.get("confirm") else i   # confirm: 1本前のクロスを、今も同じ向きなら採用
        if j >= 1 and F[j - 1] is not None and S[j - 1] is not None:
            if F[j - 1] <= S[j - 1] and F[j] > S[j]:
                sig = "BUY"
            elif F[j - 1] >= S[j - 1] and F[j] < S[j]:
                sig = "SELL"
            if sig and p.get("confirm") and not ((sig == "BUY" and F[i] > S[i]) or (sig == "SELL" and F[i] < S[i])):
                sig = None
        if not sig and p.get("pullback") and not pos and not pend and F[i] is not None and S[i] is not None:
            if F[i] > S[i] and l <= F[i] < cl:
                sig = "BUY"    # 上昇中に短期線まで下げて、また上で終わった（押し目）
            elif F[i] < S[i] and h >= F[i] > cl:
                sig = "SELL"   # 下落中に短期線まで戻して、また下で終わった（戻り）
        if sig and any(p.get(k) for k in ("trend_ma", "rsi_max", "atr_min")):
            ind = indicators(c, p.get("trend_ma") or 0)
            if not passes_filters(sig, i, ind["closes"], p, ind):
                sig = None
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


def add_variants(res, sym, data, spreads, notional, top=9):
    """学習で上位の設定に「見切りあり」版も作って試す（全部の組み合わせを倍にすると時間がかかるため）"""
    extra = []
    for _, p, tr in res[:top]:
        for v in ({"early_exit": 1}, {"smart_tp": 1}, {"early_exit": 1, "smart_tp": 1}):
            q = {**p, **v}
            if q == p:
                continue
            c = data[(sym, q["interval"])]
            t2 = simulate(c, q, notional, spreads[sym], 0, split_index(c))
            if t2["trades"] >= MIN_TRADES:
                extra.append((score(t2), q, t2))
    return sorted(res + extra, key=lambda x: x[0], reverse=True), len(extra)


# 決済の振り返りの傾向 → 優先して試す設定の向き
HINT_RULES = {
    "trail_on":   ({"near_tp", "gave_back", "tp_early"}, lambda p: (p.get("trail_pct") or 0) > 0,
                   "含み益を逃しやすい → トレーリングありを優先して試す"),
    "wider_sl":   ({"sl_tight", "sl_recovered", "fake"}, None, "損切りが近い・だましが多い → 損切り幅の広い設定を優先して試す"),
    "no_cut":     ({"cut_early"}, lambda p: not p.get("early_exit"), "見切りが早すぎる → 見切りなしを優先して試す"),
    "cut_on":     ({"cut_saved", "loss_normal"}, lambda p: bool(p.get("early_exit")), "伸びない取引の損が大きい → 見切りありを優先して試す"),
    "smart_on":   ({"near_tp", "gave_back"}, lambda p: bool(p.get("smart_tp")), "利確の手前で反落しやすい → 早め利確ありを優先して試す"),
    "smart_off":  ({"smart_early"}, lambda p: not p.get("smart_tp"), "早め利確のあとも伸びやすい → 早め利確なしを優先して試す"),
}


def review_hints(cfg, min_n=3, share=0.4):
    """銘柄ごとに、直近の振り返り（最大20回）から傾向を読む"""
    try:
        rs = json.load(open(os.path.join(HERE, cfg.get("reviews_file", "reviews.json")), encoding="utf-8"))
    except Exception:
        return {}, {}
    by = {}
    for r in rs:
        by.setdefault(r["symbol"], []).append(r)
    hints, stats = {}, {}
    for sym, xs in by.items():
        xs = xs[-20:]
        codes = [x["code"] for x in xs] + [x["after"]["code"] for x in xs if x.get("after")]
        stats[sym] = {"n": len(xs), "pnl": sum(x["pnl"] for x in xs),
                      "codes": {c: codes.count(c) for c in sorted(set(codes))},
                      "avg_mfe_pct": round(sum(x["mfe_pct"] for x in xs) / len(xs), 3),
                      "avg_mae_pct": round(sum(x["mae_pct"] for x in xs) / len(xs), 3)}
        if len(xs) < min_n:
            continue
        for key, (cs, _, _) in HINT_RULES.items():
            if sum(1 for c in codes if c in cs) >= max(2, share * len(xs)):
                hints.setdefault(sym, []).append(key)
    return hints, stats


def hinted_candidates(res, sym, hints, current=None):
    """振り返りの傾向に合う設定のうち、学習で一番良いものを候補に足す（採用するかは検証期間の成績で決める）"""
    out = []
    for key in hints.get(sym, []):
        cond = HINT_RULES[key][1]
        if key == "wider_sl":
            base = (current or {}).get("stop_loss_pct") or 0
            cond = lambda p, b=base: p["stop_loss_pct"] > b
        for _, p, tr in res:
            if cond(p):
                out.append((p, tr))
                break
    return out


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


# ----------------------------------------------------------------------------
# Google Gemini にも分析してもらう（GEMINI_API_KEY がある時だけ）
# ----------------------------------------------------------------------------
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"


def _gemini_req(path, body=None, key=""):
    import urllib.request
    req = urllib.request.Request(GEMINI_URL + path, data=json.dumps(body).encode() if body else None,
                                 headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                                 method="POST" if body else "GET")
    with urllib.request.urlopen(req, timeout=90) as r:
        return json.loads(r.read().decode())


GEMINI_MODEL = "gemini-4-hydrogen"   # 使うのはこのモデルだけ（ほかのモデルには切り替えない）


def snap(v, allowed):
    return min(allowed, key=lambda a: abs(a - float(v)))


def normalize(p, usable):
    """Gemini の案を、検証できる値にそろえる"""
    try:
        q = {"symbol": p["symbol"] if p["symbol"].endswith("_JPY") else p["symbol"] + "_JPY",
             "interval": p["interval"] if p["interval"] in PARAMS["interval"] else "1hour",
             "fast_period": int(snap(p["fast_period"], PARAMS["fast_period"])),
             "slow_period": int(snap(p["slow_period"], PARAMS["slow_period"])),
             "stop_loss_pct": snap(p["stop_loss_pct"], PARAMS["stop_loss_pct"]),
             "take_profit_pct": snap(p["take_profit_pct"], PARAMS["take_profit_pct"]),
             "allow_short": bool(p.get("allow_short", True)),
             "trail_pct": snap(p.get("trail_pct", 0), PARAMS["trail_pct"]),
             "entry_order": p.get("entry_order") if p.get("entry_order") in ("limit", "market") else "limit",
             "pullback": 1 if p.get("pullback") else 0,
             "early_exit": 1 if p.get("early_exit") else 0,
             "smart_tp": 1 if p.get("smart_tp") else 0}
        q.update({k: v for k, v in (load_config().get("rule_filters", {}).get(q["symbol"], {})).items()})
    except Exception:
        return None
    if q["symbol"] not in usable or q["fast_period"] >= q["slow_period"] or q["take_profit_pct"] < q["stop_loss_pct"]:
        return None
    return q


def ask_gemini(summary):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return None
    model = GEMINI_MODEL
    prompt = (
        "あなたは暗号資産の自動売買ボットの分析担当です。以下はGMOコインのレバレッジ取引で動かしている"
        "移動平均クロス戦略の、仮想取引の成績・決済ごとの振り返り（最大含み益/含み損と判定）と、過去90日（前60日で学習・直近30日で検証）のバックテスト結果です。\n"
        "1) 成績の良い点・悪い点・リスクを日本語で300字以内でまとめてください。\n"
        "2) 改善案を最大3つ、allowed に書かれた値の中から設定を選んで提案してください。"
        "過去データへの合わせすぎを避け、理由を一言そえてください。\n"
        "出力はJSONのみ: {\"comment\": \"...\", \"proposals\": [{\"symbol\": \"BTC_JPY\", \"interval\": \"1hour\", "
        "\"fast_period\": 9, \"slow_period\": 26, \"stop_loss_pct\": 1.0, \"take_profit_pct\": 3.0, "
        "\"allow_short\": true, \"trail_pct\": 1.0, \"entry_order\": \"limit\", \"pullback\": 0, \"early_exit\": 0, \"smart_tp\": 0, \"reason\": \"...\"}]}\n\n"
        + json.dumps(summary, ensure_ascii=False))
    res = _gemini_req(f"/models/{model}:generateContent", {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.4}}, key=key)
    text = "".join(pt.get("text", "") for pt in res["candidates"][0]["content"]["parts"])
    out = json.loads(text[text.find("{"): text.rfind("}") + 1])
    out["model"] = model
    return out


def one_trade(c, t_ms, side, price, sl_pct, tp_pct, trail, notional, spread_pct, max_hours=72):
    """ある時刻に入っていたら、その後どうなったか（円）。まだ決着していなければ None"""
    sgn = 1 if side == "BUY" else -1
    sl, tp, peak = price * (1 - sgn * sl_pct / 100), price * (1 + sgn * tp_pct / 100), price
    after = [x for x in c if x[0] >= t_ms]
    if not after:
        return None
    for x in after:
        if trail:
            if sgn == 1 and peak >= price * (1 + trail / 100):
                sl = max(sl, peak * (1 - trail / 100))
            elif sgn == -1 and peak <= price * (1 - trail / 100):
                sl = min(sl, peak * (1 + trail / 100))
        hit_sl = x[3] <= sl if sgn == 1 else x[2] >= sl
        hit_tp = x[2] >= tp if sgn == 1 else x[3] <= tp
        if hit_sl or hit_tp:
            exitp = sl if hit_sl else tp
            return (exitp - price) * notional / price * sgn - notional * spread_pct / 100
        peak = max(peak, x[2]) if sgn == 1 else min(peak, x[3])
        if x[0] - t_ms >= max_hours * 3_600_000:
            return (x[4] - price) * notional / price * sgn - notional * spread_pct / 100
    return None


def grade_gemini(data, spreads, notional, fetcher):
    """Gemini が「見送り」と言ったサインが、実際にはどうなったかを採点"""
    path = os.path.join(HERE, "gemini_decisions.csv")
    if not os.path.exists(path):
        return {"skips": 0, "graded": 0, "correct": 0, "pnl_if_taken": 0, "items": []}
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    items, total, graded, correct = [], 0.0, 0, 0
    for r in rows:
        if r["decision"] != "skip":
            continue
        t = int(datetime.fromisoformat(r["time_jst"]).timestamp() * 1000)
        key = (r["symbol"], r["interval"])
        if key not in data:
            try:
                data[key] = fetcher(r["symbol"], r["interval"])
            except Exception:
                continue
        v = one_trade(data[key], t, r["side"], float(r["price"]), float(r["stop_loss_pct"]), float(r["take_profit_pct"]),
                      float(r.get("trail_pct") or 0), notional, spreads.get(r["symbol"], 0.1))
        if v is None:
            continue
        graded += 1
        total += v
        correct_ = 1 if v < 0 else 0
        correct += correct_
        items.append({"time": r["time_jst"][5:16], "symbol": r["symbol"], "side": r["side"], "followed": r["followed"],
                      "pnl_if_taken": round(v), "reason": r["reason"]})
    return {"skips": sum(1 for r in rows if r["decision"] == "skip"), "graded": graded, "correct": correct,
            "pnl_if_taken": round(total), "items": items[-10:]}


def label(p):
    return (f"{p['symbol'].replace('_JPY', '')} {'15分' if p['interval'] == '15min' else '1時間'}足 "
            f"{p['fast_period']}/{p['slow_period']} 損{p['stop_loss_pct']}% 利{p['take_profit_pct']}% "
            f"{'売あり' if p['allow_short'] else '買のみ'}"
            + (f" トレール{p['trail_pct']}%" if p.get("trail_pct") else "")
            + (" 成行" if p.get("entry_order") == "market" else " 指値")
            + (" 押し目あり" if p.get("pullback") else "")
            + (" 見切りあり" if p.get("early_exit") else "")
            + (" 早め利確あり" if p.get("smart_tp") else ""))


def main():
    cfg = load_config()
    client = GmoClient()
    notional = cfg.get("notional_jpy") or cfg["size"] * 7_000_000
    global MAX_COINS
    MAX_COINS = MAX_COINS or int(cfg.get("max_coins", 3))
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
    # --- 相場の空気（CryptoQuant・CoinGecko・GMOの売買代金）
    try:
        market = gather_market(client, symbols, notional)
    except Exception as ex:
        market = {"notes": [f"相場データの取得に失敗: {ex!r}"[:120]], "thin_symbols": []}
    regime = decide_regime(market)
    print("今日の相場:", " / ".join(regime["reasons"]), flush=True)
    _st = json.load(open(os.path.join(HERE, "state.json"), encoding="utf-8")) if os.path.exists(os.path.join(HERE, "state.json")) else {}
    _held = {k for k, v in _st.get("bots", {}).items() if v.get("position") or v.get("pending")}
    # 板が薄い銘柄・スプレッドが広い銘柄は外す（ポジションを持っている銘柄だけは決済まで残す）
    usable = [x for x in symbols if (spreads[x] <= MAX_SPREAD_PCT and x not in market.get("thin_symbols", [])) or x in _held]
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

    rv_hints, rv_stats = review_hints(cfg)
    for sym_, ks in rv_hints.items():
        print(f"振り返りの傾向 {sym_}: " + " / ".join(HINT_RULES[k][2] for k in ks), flush=True)
    rule_f = cfg.get("rule_filters", {})   # Hydrogenとの会議で採用したルールの追加条件（銘柄ごと）
    # 銘柄ごとに、学習で上位の設定を検証期間で確かめ、一番良いものを選ぶ
    per_symbol, tested = {}, 0
    for sym in usable:
        res = []
        for combo in itertools.product(*PARAMS.values()):
            p = {"symbol": sym, **dict(zip(PARAMS, combo)), **rule_f.get(sym, {})}
            if (sym, p["interval"]) not in data or p["fast_period"] >= p["slow_period"] or p["take_profit_pct"] < p["stop_loss_pct"]:
                continue
            c = data[(sym, p["interval"])]
            tr = simulate(c, p, notional, spreads[sym], 0, split_index(c))
            tested += 1
            if tr["trades"] >= MIN_TRADES:
                res.append((score(tr), p, tr))
        res.sort(key=lambda x: x[0], reverse=True)
        res, n_extra = add_variants(res, sym, data, spreads, notional)
        tested += n_extra
        top = [(p, tr) for _, p, tr in res[:TOP_CHECK]]
        cur = next((e for e in current_pf if e["symbol"] == sym), None)
        for p, tr in hinted_candidates(res, sym, rv_hints, cur):
            if p not in [x[0] for x in top]:
                top.append((p, tr))
        cands = [(p, tr, test_of(p)[1]) for p, tr in top]
        if cands:
            p, tr, te = max(cands, key=lambda x: score(x[2]))
            per_symbol[sym] = {"params": p, "train": tr, "test": te}

    # --- Gemini の「見送り」判断の採点。見送りで利益を逃している方が多ければ、参考意見に格下げ
    gemini_grade = grade_gemini(data, spreads, notional, lambda sym, itv: fetch(client, sym, itv, 14))
    gmode = cfg.get("gemini_filter", "veto")
    new_gmode = gmode
    if gemini_grade["graded"] >= 5:
        if gmode == "veto" and gemini_grade["pnl_if_taken"] > 0:
            new_gmode = "advisory"
        elif gmode == "advisory" and gemini_grade["pnl_if_taken"] < 0:
            new_gmode = "veto"
    gemini_grade["mode"], gemini_grade["new_mode"] = gmode, new_gmode
    print(f"Geminiの見送り判断: {gemini_grade['graded']}件採点、もし入っていたら {gemini_grade['pnl_if_taken']:+,}円 → モード {gmode}→{new_gmode}", flush=True)

    # --- Google Gemini の意見と改善案（案は同じ検証にかけ、良い時だけ候補に入れる）
    gem = None
    try:
        summary = {
            "virtual_live": analyze_live(cfg),
            "recent_trades": list(csv.DictReader(open(os.path.join(HERE, cfg["log_csv"]), encoding="utf-8")))[-30:]
            if os.path.exists(os.path.join(HERE, cfg["log_csv"])) else [],
            "current_portfolio": current_pf,
            "spreads_pct": {k: round(v, 3) for k, v in spreads.items() if k in usable},
            "best_per_symbol": {k: {"params": v["params"], "train": v["train"], "test": v["test"]} for k, v in per_symbol.items()},
            "notional_jpy_per_trade": notional,
            "market_context": market, "todays_rules": regime["reasons"],
            "trade_reviews_by_symbol": rv_stats,
            "allowed": {**{k: v for k, v in PARAMS.items()}, "symbol": usable},
        }
        gem = ask_gemini(summary)
    except Exception as ex:
        print(f"Geminiの分析は失敗（続行）: {ex!r}", flush=True)
    if gem:
        checked = []
        for raw in (gem.get("proposals") or [])[:3]:
            q = normalize(raw, usable)
            if not q:
                checked.append({"raw": raw, "result": "検証できない値のため除外"})
                continue
            r = test_of(q)
            if not r:
                continue
            tr, te = r
            better = q["symbol"] not in per_symbol or score(te) > score(per_symbol[q["symbol"]]["test"])
            ok = better and te["pnl"] > 0 and tr["trades"] >= MIN_TRADES
            if ok:
                per_symbol[q["symbol"]] = {"params": q, "train": tr, "test": te, "source": "gemini"}
            checked.append({"params": q, "label": label(q), "reason": raw.get("reason", ""),
                            "result": "検証でほかの候補より良かったため候補に採用" if ok else "検証で上回らなかったため不採用"})
        gem["checked"] = checked
        print(f"Gemini({gem.get('model')}): {gem.get('comment', '')}", flush=True)
        for c in checked:
            print("  案:", c.get("label", c.get("raw")), "→", c["result"], flush=True)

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

    try:
        acct = account_check(GmoClient(), cfg)
    except Exception as ex:
        acct = {"ok": False, "items": [{"name": "連携確認", "ok": False, "detail": str(ex)[:120]}]}
    report = {
        "market": {**market, "regime": regime},
        "gemini_filter": gemini_grade,
        "account": acct,
        "gemini": ({"model": gem.get("model"), "comment": gem.get("comment", ""), "checked": gem.get("checked", [])}
                   if gem else None),
        "run_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
        "days": DAYS, "test_days": TEST_DAYS, "notional_jpy": round(notional), "max_coins": MAX_COINS,
        "spreads": {k: round(v, 3) for k, v in spreads.items()}, "holding": sorted(holding),
        "tested": tested, "live": live, "margin": round(margin), "notes": notes,
        "review_hints": {k: [HINT_RULES[x][2] for x in v] for k, v in rv_hints.items()}, "review_stats": rv_stats,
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
    if not report_only:
        path = os.path.join(HERE, "config.json")
        raw = json.load(open(path, encoding="utf-8"))
        raw["market_regime"] = regime
        with open(path, "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=2, ensure_ascii=False)
            f.write("\n")
    if not report_only and new_gmode != gmode:
        path = os.path.join(HERE, "config.json")
        raw = json.load(open(path, encoding="utf-8"))
        raw["gemini_filter"] = new_gmode
        with open(path, "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=2, ensure_ascii=False)
            f.write("\n")
        cfg["gemini_filter"] = new_gmode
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
        if any(per_symbol.get(p["symbol"], {}).get("source") == "gemini" and per_symbol[p["symbol"]]["params"] == p for p in new_pf):
            msg += "\n（Geminiの提案を採用）"
    else:
        msg = (f"🔍 毎日の分析: 今の組み合わせを維持\n" + "\n".join("・" + label(p) for p in current_pf) +
               f"\n仮想取引 直近7日 {l7['pnl']:+,}円（{l7['trades']}回, 勝率{l7['win_rate']}%）")
    msg += "\n\n🌡 今日の相場: " + " / ".join(regime["reasons"])
    if new_gmode != gmode:
        msg += ("\n\n🤖 Geminiの見送り判断で利益を逃していたため、Geminiの意見は参考扱いにしました" if new_gmode == "advisory"
                else "\n\n🤖 Geminiの見送り判断が損失を避けていたため、Geminiの見送りに従う設定に戻しました")
    msg += "\n\n🔗 GMO連携: " + ("OK" if acct.get("ok") else "⚠ 問題あり（" + ", ".join(i["name"] for i in acct.get("items", []) if not i["ok"]) + "）")
    if acct.get("ok") and not acct.get("funds_ok"):
        msg += "／取引余力0円"
    if gem and gem.get("comment"):
        msg += "\n\n🤖 Gemini: " + gem["comment"][:200]
    print("\n" + msg)
    notify(cfg, msg)


if __name__ == "__main__":
    main()
