"""
相場の空気（毎朝の分析で使う）

- CryptoQuant（無料プラン・日足）: BTC の資金調達率・建玉・強制決済
- CoinGecko（キー無しでも可）: 銘柄ごとの出来高・値動き、市場全体の時価総額の変化
- GMOコイン: 銘柄ごとの24時間の売買代金（自分の注文が大きすぎないか）

ここで決めた「今日のルール」は config.json の market_regime に書かれ、ボットが1日それに従う。
"""

import json
import os
import statistics
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

from gmo_fx_bot import JST

CQ_URL = "https://api.cryptoquant.com/v1"
CG_URL = "https://api.coingecko.com/api/v3"
CG_IDS = {"BTC_JPY": "bitcoin", "ETH_JPY": "ethereum", "XRP_JPY": "ripple", "SOL_JPY": "solana",
          "DOGE_JPY": "dogecoin", "LTC_JPY": "litecoin", "BCH_JPY": "bitcoin-cash", "ADA_JPY": "cardano",
          "LINK_JPY": "chainlink", "DOT_JPY": "polkadot", "ATOM_JPY": "cosmos"}
MIN_TURNOVER_MULT = 200   # GMOでの1日の売買代金が、1回の注文額のこの倍未満なら板が薄いとみなす


def _get(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "gmo-bot", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def cq(path, **params):
    key = os.environ.get("CQ_API_KEY")
    if not key:
        return None
    q = urllib.parse.urlencode({"window": "day", "limit": 30, **params})
    res = _get(f"{CQ_URL}{path}?{q}", {"Authorization": f"Bearer {key}"})
    data = (res.get("result") or {}).get("data") or []
    return sorted(data, key=lambda d: d.get("date", ""))


def cq_series(path, field, **params):
    """取引所の指定が違っても取れるように、いくつか試す"""
    for ex in ("all_exchange", "binance"):
        try:
            rows = cq(path, exchange=ex, **params)
            vals = [float(r[field]) for r in (rows or []) if r.get(field) is not None]
            if len(vals) >= 5:
                return vals, ex
        except Exception:
            continue
    return None, None


def zscore(vals):
    if not vals or len(vals) < 5:
        return None
    hist = vals[:-1]
    sd = statistics.pstdev(hist) or 1e-12
    return (vals[-1] - statistics.mean(hist)) / sd


def gather(client, symbols, notional):
    ctx = {"checked_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M"), "sources": [], "notes": []}

    # --- CryptoQuant（BTCの先物の偏り）
    if os.environ.get("CQ_API_KEY"):
        fr, ex1 = cq_series("/btc/market-data/funding-rates", "funding_rates")
        oi, ex2 = cq_series("/btc/market-data/open-interest", "open_interest")
        liq = None
        try:
            for ex in ("all_exchange", "binance"):
                rows = cq("/btc/market-data/liquidations", exchange=ex)
                if rows and len(rows) >= 5:
                    liq = rows
                    break
        except Exception:
            liq = None
        if fr:
            ctx["funding_rate"] = {"latest": fr[-1], "z": round(zscore(fr), 2), "exchange": ex1}
        if oi:
            base = statistics.mean(oi[-8:-1]) if len(oi) >= 8 else oi[0]
            ctx["open_interest"] = {"change_vs_7d_pct": round((oi[-1] / base - 1) * 100, 1), "exchange": ex2}
        if liq:
            longs = [float(r.get("long_liquidations_usd") or 0) for r in liq]
            shorts = [float(r.get("short_liquidations_usd") or 0) for r in liq]
            ctx["liquidations"] = {"long_usd": round(longs[-1]), "long_z": round(zscore(longs) or 0, 2),
                                   "short_usd": round(shorts[-1]), "short_z": round(zscore(shorts) or 0, 2)}
        ctx["sources"].append("CryptoQuant" if (fr or oi or liq) else "CryptoQuant（取得失敗）")
    else:
        ctx["notes"].append("CryptoQuantのAPIキーが未登録のため、資金調達率・建玉・清算は見ていません")

    # --- CoinGecko（出来高・市場全体）
    try:
        ids = ",".join(CG_IDS[s] for s in symbols if s in CG_IDS)
        hdr = {"x-cg-demo-api-key": os.environ["COINGECKO_API_KEY"]} if os.environ.get("COINGECKO_API_KEY") else {}
        mk = _get(f"{CG_URL}/coins/markets?vs_currency=jpy&ids={ids}&price_change_percentage=24h,7d", hdr)
        inv = {v: k for k, v in CG_IDS.items()}
        ctx["coins"] = {inv[m["id"]]: {"volume_jpy": m.get("total_volume"),
                                       "chg_24h": round(m.get("price_change_percentage_24h_in_currency") or 0, 2),
                                       "chg_7d": round(m.get("price_change_percentage_7d_in_currency") or 0, 2)}
                        for m in mk if m.get("id") in inv}
        g = _get(f"{CG_URL}/global", hdr).get("data", {})
        ctx["global"] = {"mcap_chg_24h": round(g.get("market_cap_change_percentage_24h_usd") or 0, 2),
                         "btc_dominance": round((g.get("market_cap_percentage") or {}).get("btc", 0), 1)}
        ctx["sources"].append("CoinGecko")
    except Exception as ex:
        ctx["notes"].append(f"CoinGeckoの取得に失敗: {ex!r}"[:120])

    # --- GMOコインでの売買代金（自分の注文が大きすぎないか）
    thin = []
    turnover = {}
    for s in symbols:
        try:
            t = client.ticker(s)
            tv = float(t.get("volume") or 0) * float(t.get("last") or 0)
            turnover[s] = round(tv)
            if tv and tv < notional * MIN_TURNOVER_MULT:
                thin.append(s)
        except Exception:
            pass
    ctx["gmo_turnover_jpy"] = turnover
    ctx["thin_symbols"] = thin
    return ctx


def decide_regime(ctx):
    """今日のルールを決める。はっきり偏っている時だけ動く"""
    no_long = no_short = False
    storm_hours = 0
    why = []
    fr = ctx.get("funding_rate")
    oi = ctx.get("open_interest")
    lq = ctx.get("liquidations")
    if fr and fr["z"] is not None:
        if fr["z"] >= 2 and fr["latest"] > 0:
            no_long = True
            why.append(f"資金調達率が直近30日でかなり高い（買いに偏り, z={fr['z']}）→ 新規の買いを控える")
        elif fr["z"] <= -2 and fr["latest"] < 0:
            no_short = True
            why.append(f"資金調達率が直近30日でかなり低い（売りに偏り, z={fr['z']}）→ 新規の売りを控える")
    if oi and oi["change_vs_7d_pct"] >= 15 and (no_long or no_short):
        storm_hours = max(storm_hours, 24)
        why.append(f"建玉が1週間平均より{oi['change_vs_7d_pct']}%増えていて偏りも強い → 今日は嵐モード")
    if lq and max(lq.get("long_z") or 0, lq.get("short_z") or 0) >= 2.5:
        storm_hours = max(storm_hours, 6)
        side = "買い" if (lq.get("long_z") or 0) >= (lq.get("short_z") or 0) else "売り"
        why.append(f"前日に{side}の強制決済が大量に出ていた → 6時間は嵐モード")
    if ctx.get("thin_symbols"):
        why.append("板が薄い銘柄を候補から外す: " + ", ".join(s.replace("_JPY", "") for s in ctx["thin_symbols"]))
    until = datetime.now(JST) + timedelta(hours=storm_hours)
    return {"date": datetime.now(JST).strftime("%Y-%m-%d"), "no_long": no_long, "no_short": no_short,
            "storm_until_ms": int(until.timestamp() * 1000) if storm_hours else 0,
            "reasons": why or ["目立った偏りなし（通常どおり）"],
            "expires_ms": int((datetime.now(JST) + timedelta(hours=26)).timestamp() * 1000)}


# ----------------------------------------------------------------------------
# 直近の先物の偏り（ボットが動くたびに見る）: Hyperliquid の公開データ（無料・キー不要）
#   funding: 1時間ごとの資金調達率 / openInterest: 今の建玉
# ----------------------------------------------------------------------------
HL_URL = "https://api.hyperliquid.xyz/info"
FUND_H_EXTREME = 0.00005     # 1時間あたり0.005%（通常の約4倍）を超えたら偏りが強い
OI_JUMP_PCT = 8.0            # 数時間で建玉がこれ以上増えて
PRICE_MOVE_PCT = 2.0         # 価格もこれ以上動いていたら、その銘柄はしばらく嵐


def live_derivs(symbols):
    body = json.dumps({"type": "metaAndAssetCtxs"}).encode()
    req = urllib.request.Request(HL_URL, data=body, headers={"Content-Type": "application/json", "User-Agent": "gmo-bot"})
    with urllib.request.urlopen(req, timeout=20) as r:
        meta, ctxs = json.loads(r.read().decode())
    names = [u["name"] for u in meta["universe"]]
    out = {}
    for s in symbols:
        base = s.replace("_JPY", "")
        if base in names:
            c = ctxs[names.index(base)]
            out[s] = {"funding_h": float(c.get("funding") or 0), "oi": float(c.get("openInterest") or 0),
                      "mark": float(c.get("markPx") or 0)}
    return out


def recent_rules(now, hist):
    """hist: [[ms, oi, mark, funding_h], ...]（古い順）。直近のルールを返す"""
    if not hist:
        return {}
    ms, oi, mark, f = hist[-1]
    rule, why = {}, []
    if f >= FUND_H_EXTREME:
        rule["no_long"] = True
        why.append(f"資金調達率が高い（{f * 100:.4f}%/時）→ 新規の買いを控える")
    elif f <= -FUND_H_EXTREME:
        rule["no_short"] = True
        why.append(f"資金調達率がマイナスに偏り（{f * 100:.4f}%/時）→ 新規の売りを控える")
    old = [h for h in hist if now - h[0] >= 3 * 3_600_000]
    ref = old[-1] if old else (hist[0] if now - hist[0][0] >= 3_600_000 else None)
    if ref and ref[1] and ref[2]:
        oi_chg = (oi / ref[1] - 1) * 100
        px_chg = (mark / ref[2] - 1) * 100
        rule["oi_chg"], rule["px_chg"] = round(oi_chg, 1), round(px_chg, 1)
        if oi_chg >= OI_JUMP_PCT and abs(px_chg) >= PRICE_MOVE_PCT:
            rule["storm"] = True
            why.append(f"建玉が数時間で{oi_chg:+.1f}%・価格{px_chg:+.1f}% → レバレッジが急に膨らんでいるので一時停止")
    rule["funding_h"] = f
    rule["why"] = why
    return rule
