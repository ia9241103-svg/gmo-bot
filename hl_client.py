"""Hyperliquid の公開データを、GMO版ボットと同じ形で渡すクライアント（仮想取引専用・注文は出さない）

- 銘柄名は "BTC_HL" のように書く（Hyperliquid の BTC 無期限先物）
- 価格はすべて円に換算する。換算レートは「GMOのBTC/円 ÷ HyperliquidのBTC/ドル」で、実行のたびに取り直す
"""
import json
import math
import time
import urllib.request
from datetime import datetime, timedelta

HL_INFO = "https://api.hyperliquid.xyz/info"
ITV = {"1min": "1m", "5min": "5m", "15min": "15m", "30min": "30m", "1hour": "1h",
       "4hour": "4h", "1day": "1d", "1week": "1w", "1month": "1M"}
ITV_MS = {"1min": 6e4, "5min": 3e5, "15min": 9e5, "30min": 18e5, "1hour": 36e5,
          "4hour": 144e5, "1day": 864e5, "1week": 6048e5, "1month": 2592e6}
TAKER_FEE_PCT = 0.045   # Hyperliquid の基本の手数料（成行・Taker）
MAKER_FEE_PCT = 0.015   # 指値で板に置いて約定した時（Maker）


class HlApiError(Exception):
    pass


def coin_of(symbol):
    return symbol.split("_")[0]


class HlClient:
    api_key = api_secret = None   # 注文はしない

    def __init__(self, gmo_client=None):
        self.gmo = gmo_client
        self._rate = None
        self._meta = None

    def _post(self, body, retries=3):
        data = json.dumps(body).encode()
        for i in range(retries):
            try:
                req = urllib.request.Request(HL_INFO, data=data, headers={"Content-Type": "application/json",
                                                                          "User-Agent": "gmo-bot"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    return json.loads(r.read().decode())
            except Exception as ex:
                if i == retries - 1:
                    raise HlApiError(repr(ex))
                time.sleep(2 * (i + 1))

    # --- 円換算 ---
    def rate(self):
        """1ドル（USDC）あたりの円。GMOのBTC/円とHyperliquidのBTC/ドルの比から出す"""
        if self._rate is None:
            mids = self._post({"type": "allMids"})
            usd = float(mids["BTC"])
            jpy = None
            if self.gmo is not None:
                try:
                    jpy = float(self.gmo.ticker("BTC_JPY")["last"])
                except Exception:
                    jpy = None
            self._rate = jpy / usd if jpy else 155.0
        return self._rate

    # --- GMO版と同じ形のメソッド ---
    def exchange_open(self):
        return True

    def meta(self):
        if self._meta is None:
            self._meta = {u["name"]: u for u in self._post({"type": "meta"})["universe"] if not u.get("isDelisted")}
        return self._meta

    def symbols(self):
        """最小数量・数量の刻み・呼値（円換算の価格に合わせて有効数字5桁）"""
        mids = self._post({"type": "allMids"})
        out = []
        for name, u in self.meta().items():
            if name not in mids:
                continue
            step = 10 ** -int(u.get("szDecimals", 0))
            p_usd = float(mids[name])
            p = p_usd * self.rate()
            min_units = math.ceil(10 / p_usd / step) * step   # Hyperliquid は1注文10ドル以上
            tick = 10 ** (math.floor(math.log10(p)) - 4) if p > 0 else 1
            out.append({"symbol": f"{name}_HL", "minOrderSize": _num(min_units), "sizeStep": _num(step),
                        "tickSize": _num(tick)})
        return out

    def orderbook(self, symbol):
        b = self._post({"type": "l2Book", "coin": coin_of(symbol)})
        r = self.rate()
        conv = lambda lv: [{"price": float(x["px"]) * r, "size": float(x["sz"])} for x in lv]
        bids, asks = b["levels"]
        return {"bids": conv(bids), "asks": conv(asks)}

    def ticker(self, symbol):
        b = self.orderbook(symbol)
        bid, ask = b["bids"][0]["price"], b["asks"][0]["price"]
        return {"symbol": symbol, "bid": bid, "ask": ask, "last": (bid + ask) / 2}

    def _candles(self, symbol, interval, start_ms):
        now = int(time.time() * 1000)
        ks = self._post({"type": "candleSnapshot", "req": {"coin": coin_of(symbol), "interval": ITV[interval],
                                                           "startTime": int(start_ms), "endTime": now}})
        r = self.rate()
        return [{"openTime": str(k["t"]), "open": float(k["o"]) * r, "high": float(k["h"]) * r,
                 "low": float(k["l"]) * r, "close": float(k["c"]) * r, "volume": float(k["v"])} for k in ks]

    def klines(self, symbol, interval, days=3):
        start = datetime.now() - timedelta(days=days + 1)
        return self._candles(symbol, interval, start.timestamp() * 1000)

    def klines_year(self, symbol, interval, min_bars=120):
        return self._candles(symbol, interval, time.time() * 1000 - max(min_bars, 150) * ITV_MS[interval] * 1.1)

    def klines_years(self, symbol, interval, years, cache):
        return self._candles(symbol, interval, time.time() * 1000 - years * 366 * 864e5)

    def klines_days(self, symbol, interval, days):
        """分析用：直近 days 日分（5000本を超える時は分けて取る）"""
        end = time.time() * 1000
        start = end - days * 864e5
        out = {}
        t = start
        while t < end:
            chunk = self._candles(symbol, interval, t)
            if not chunk:
                break
            for k in chunk:
                out[int(k["openTime"])] = k
            last = int(chunk[-1]["openTime"])
            if last <= t:
                break
            t = last + ITV_MS[interval]
            if len(chunk) < 4000:
                break
        return [out[k] for k in sorted(out)]

    def funding_history(self, symbol, start_ms, end_ms=None):
        """1時間ごとの資金調達率 [(時刻ms, 率)]（500件ずつ取る）"""
        end_ms = end_ms or int(time.time() * 1000)
        out, t = [], int(start_ms)
        while t < end_ms:
            rows = self._post({"type": "fundingHistory", "coin": coin_of(symbol), "startTime": t, "endTime": int(end_ms)})
            if not rows:
                break
            out += [(int(r["time"]), float(r["fundingRate"])) for r in rows]
            nt = int(rows[-1]["time"]) + 1
            if nt <= t or len(rows) < 450:
                break
            t = nt
        return out

    def holding_cost(self, symbol, side, notional_jpy, start_ms, end_ms=None):
        """持っていた間に払った（マイナスなら受け取った）資金調達の額（円）"""
        try:
            rates = self.funding_history(symbol, start_ms, end_ms)
        except Exception:
            return 0.0
        return notional_jpy * sum(r for _, r in rates) * (1 if side == "BUY" else -1)

    def fee_rates(self, symbol):
        return MAKER_FEE_PCT, TAKER_FEE_PCT

    def derivs(self):
        """全銘柄の資金調達率・建玉・24時間の出来高（ドル）"""
        meta, ctxs = self._post({"type": "metaAndAssetCtxs"})
        return {u["name"]: c for u, c in zip(meta["universe"], ctxs)}


def _num(x):
    s = f"{x:.10f}".rstrip("0").rstrip(".")
    return s or "0"
