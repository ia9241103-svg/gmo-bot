#!/usr/bin/env python3
"""
GMOコイン 暗号資産FX（レバレッジ取引）自動売買ボット
戦略: 移動平均クロス（短期SMAが長期SMAを上抜け→買い / 下抜け→売り）
      + 損切り(%) / 利確(%) / 1日の損失上限

使い方:
  python3 gmo_fx_bot.py run        # ボットを起動（config.json の dry_run に従う）
  python3 gmo_fx_bot.py backtest   # 過去データで戦略を検証（注文は出ない）
  python3 gmo_fx_bot.py status     # 証拠金と建玉を表示（APIキーが必要）

APIキーは環境変数で渡す:
  export GMO_API_KEY=xxxx
  export GMO_API_SECRET=yyyy

※外部ライブラリ不要（Python 3.9以上の標準ライブラリのみ）
"""

import csv
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

PUBLIC_URL = "https://api.coin.z.com/public"
PRIVATE_URL = "https://api.coin.z.com/private"
JST = timezone(timedelta(hours=9))
HERE = os.path.dirname(os.path.abspath(__file__))

DEFAULT_CONFIG = {
    "symbol": "BTC_JPY",          # レバレッジ銘柄（BTC_JPY, ETH_JPY など）
    "size": 0.01,                 # 1回の注文数量（notional_jpy が無い時だけ使う）
    "notional_jpy": 0,            # 1回の注文を金額で指定（例 700000 = 約70万円分）。0なら size を使う
    "interval": "1hour",          # ローソク足: 1min,5min,10min,15min,30min,1hour
    "fast_period": 9,             # 短期SMA
    "slow_period": 26,            # 長期SMA
    "allow_short": True,          # 売りから入るか
    "stop_loss_pct": 2.0,         # 損切り（建値から何%逆行で決済）
    "take_profit_pct": 4.0,       # 利確（建値から何%順行で決済）
    "trail_pct": 0.0,
    "entry_order": "limit",       # 新規注文: "limit"=板を見て指値 / "market"=成行
    "limit_wait_runs": 2,         # （旧）指値が約定しない時、何回まで待つか
    "limit_wait_min": 120,        # 指値が約定しない時、何分まで待つか（分析と同じ2時間）
    "limit_away_pct": 0.7,        # 指値から価格がこれ以上離れたら見送る（%）
    "storm_move_pct": 3.0,        # 嵐モード: どれかの銘柄が2時間でこれ以上動いたら
    "storm_cooldown_h": 3,        #           この時間は新規注文を止める（決済は続ける）
    "max_same_side": 3,           # 同じ向き（買い/売り）のポジションはこの数まで
    "gemini_filter": "off",       # 売買の前に Gemini Hydrogen に聞く: "veto"=見送りの判断に従う / "advisory"=意見を記録するだけ / "off"             # トレーリングストップ（%）。含み益がこの%を超えたら、最高値からこの%下に損切りを引き上げる。0で無効
    "daily_max_loss_jpy": 10000,  # 1日の確定損失がこれを超えたら当日は新規注文停止
    "poll_seconds": 60,           # 価格チェック間隔
    "dry_run": True,              # True: 注文を出さず記録だけ（最初は必ずTrue）
    "log_csv": "trades.csv",
    "virtual_capital_jpy": 100000,  # 仮想取引モードの元手（表示用）
    "ntfy_topic": "",             # スマホ通知用（ntfyアプリで購読する名前）
}


# ----------------------------------------------------------------------------
# 設定・ログ
# ----------------------------------------------------------------------------
def load_config(path=None):
    path = path or os.path.join(HERE, "config.json")
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            cfg.update(json.load(f))
    cfg["ntfy_topic"] = os.environ.get("NTFY_TOPIC") or cfg.get("ntfy_topic", "")
    if cfg["fast_period"] >= cfg["slow_period"]:
        raise ValueError("fast_period は slow_period より小さくしてください")
    return cfg


def log(msg):
    print(f"[{datetime.now(JST):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def notify(cfg, msg):
    """スマホ通知（ntfyアプリ: iPhone/Android対応）。topic未設定なら何もしない"""
    topic = cfg.get("ntfy_topic", "")
    if not topic:
        return
    try:
        req = urllib.request.Request(f"https://ntfy.sh/{urllib.parse.quote(topic)}",
                                     data=msg.encode("utf-8"), method="POST",
                                     headers={"Title": cfg.get("notify_title", "GMO FX Bot")})
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as e:
        print(f"通知の送信に失敗: {e}", flush=True)


TRADE_HEADER = ["time_jst", "mode", "symbol", "action", "side", "size", "price", "pnl_jpy", "reason"]


def migrate_trades(cfg, default_symbol="BTC_JPY"):
    """古い記録（銘柄の列なし）に銘柄の列を足す"""
    path = os.path.join(HERE, cfg["log_csv"])
    if not os.path.exists(path):
        return
    rows = list(csv.reader(open(path, encoding="utf-8")))
    if rows and "symbol" not in rows[0]:
        out = [TRADE_HEADER] + [r[:2] + [default_symbol] + r[2:] for r in rows[1:]]
        with open(path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(out)


def write_trade(cfg, row):
    path = os.path.join(HERE, cfg["log_csv"])
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(TRADE_HEADER)
        w.writerow(row[:2] + [cfg["symbol"]] + row[2:])


def px(v):
    a = abs(v)
    return f"{v:,.0f}" if a >= 1000 else f"{v:,.2f}" if a >= 100 else f"{v:,.3f}" if a >= 1 else f"{v:,.5f}"


# ----------------------------------------------------------------------------
# API クライアント
# ----------------------------------------------------------------------------
class GmoApiError(Exception):
    pass


class GmoClient:
    def __init__(self, api_key=None, api_secret=None):
        self.api_key = api_key or os.environ.get("GMO_API_KEY", "")
        self.api_secret = api_secret or os.environ.get("GMO_API_SECRET", "")

    # --- 共通 ---
    @staticmethod
    def _parse(raw):
        res = json.loads(raw)
        if res.get("status") != 0:
            raise GmoApiError(res.get("messages", res))
        return res.get("data")

    def _request(self, req, retries=3):
        for i in range(retries):
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    return self._parse(r.read().decode())
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="ignore")
                if i == retries - 1:
                    raise GmoApiError(f"HTTP {e.code}: {body}")
            except (urllib.error.URLError, TimeoutError) as e:
                if i == retries - 1:
                    raise GmoApiError(f"通信エラー: {e}")
            time.sleep(2 * (i + 1))

    def public_get(self, path, params=None):
        url = PUBLIC_URL + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return self._request(urllib.request.Request(url))

    def _sign(self, timestamp, method, path, body=""):
        text = timestamp + method + path + body
        return hmac.new(self.api_secret.encode(), text.encode(), hashlib.sha256).hexdigest()

    def private(self, method, path, params=None, body=None):
        if not self.api_key or not self.api_secret:
            raise GmoApiError("GMO_API_KEY / GMO_API_SECRET が設定されていません")
        ts = str(int(time.time() * 1000))
        body_str = json.dumps(body) if body is not None else ""
        headers = {
            "API-KEY": self.api_key,
            "API-TIMESTAMP": ts,
            "API-SIGN": self._sign(ts, method, path, body_str),
        }
        url = PRIVATE_URL + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = None
        if method == "POST":
            headers["Content-Type"] = "application/json"
            data = body_str.encode()
        # POSTは二重注文を避けるため再試行しない
        return self._request(urllib.request.Request(url, data=data, headers=headers, method=method),
                             retries=1 if method == "POST" else 3)

    # --- Public ---
    def exchange_open(self):
        return self.public_get("/v1/status")["status"] == "OPEN"

    def symbols(self):
        return self.public_get("/v1/symbols")

    def ticker(self, symbol):
        return self.public_get("/v1/ticker", {"symbol": symbol})[0]

    def orderbook(self, symbol):
        return self.public_get("/v1/orderbooks", {"symbol": symbol})


    def klines(self, symbol, interval, days=3):
        """直近 days 日分のローソク足（古い順、重複除去）"""
        out = {}
        # GMOの日付区切りは JST 6:00。余裕を持って days+1 日分取得
        base = datetime.now(JST) - timedelta(hours=6)
        for d in range(days, -1, -1):
            date = (base - timedelta(days=d)).strftime("%Y%m%d")
            try:
                for k in self.public_get("/v1/klines", {"symbol": symbol, "interval": interval, "date": date}):
                    out[int(k["openTime"])] = k
            except GmoApiError:
                pass  # 当日分がまだ無い時間帯など
        return [out[t] for t in sorted(out)]

    def klines_year(self, symbol, interval, min_bars=120):
        """4時間足・日足は年単位で取る（足りなければ前の年も）"""
        out = {}
        y = datetime.now(JST).year
        for yy in (y, y - 1):
            try:
                for k in self.public_get("/v1/klines", {"symbol": symbol, "interval": interval, "date": str(yy)}):
                    out[int(k["openTime"])] = k
            except GmoApiError:
                pass
            if len(out) >= min_bars:
                break
        return [out[t] for t in sorted(out)]

    def klines_years(self, symbol, interval, years, cache):
        """月足など：過去の年はキャッシュ（確定済みで変わらない）、今年だけ毎回取る"""
        y = datetime.now(JST).year
        out = {}
        for yy in range(y - years + 1, y + 1):
            key = f"{symbol}|{interval}|{yy}"
            if yy < y and key in cache:
                ks = cache[key]
            else:
                try:
                    ks = [[int(k["openTime"]), k["open"], k["high"], k["low"], k["close"], k.get("volume") or 0]
                          for k in self.public_get("/v1/klines", {"symbol": symbol, "interval": interval, "date": str(yy)})]
                except GmoApiError:
                    ks = []
                if yy < y:
                    cache[key] = ks
            for k in ks:
                out[k[0]] = {"openTime": k[0], "open": k[1], "high": k[2], "low": k[3], "close": k[4], "volume": k[5]}
        return [out[t] for t in sorted(out)]

    # --- Private ---
    def margin(self):
        return self.private("GET", "/v1/account/margin")

    def open_positions(self, symbol):
        data = self.private("GET", "/v1/openPositions", {"symbol": symbol, "page": 1, "count": 100})
        return (data or {}).get("list", [])

    def limit_order(self, symbol, side, size, price, tick="1"):
        return self.private("POST", "/v1/order", body={
            "symbol": symbol, "side": side, "executionType": "LIMIT",
            "price": fmt_price(price, tick), "size": str(size)})

    def cancel_open_orders(self, symbol):
        """未約定の新規注文（指値）を取り消す"""
        return self.private("POST", "/v1/cancelBulkOrder", body={"symbols": [symbol], "settleType": "OPEN"})

    def holding_cost(self, symbol, side, notional_jpy, start_ms, end_ms=None):
        """レバレッジ手数料: 建玉を朝6時（日本時間）をまたいで持ち越すたびに 0.04%"""
        end_ms = end_ms or time.time() * 1000
        day = 86_400_000
        shift = 21 * 3_600_000   # 朝6時(JST) = 21時(UTC)
        n = int((end_ms - shift) // day) - int((start_ms - shift) // day)
        return notional_jpy * 0.0004 * max(0, n)

    def fee_rates(self, symbol):
        """取引所（レバレッジ）の手数料 (Maker%, Taker%)"""
        return (0.0, 0.0) if symbol.split("_")[0] in ("BTC", "ETH", "BCH", "LTC", "XRP") else (0.0, 0.03)

    def market_order(self, symbol, side, size):
        return self.private("POST", "/v1/order", body={
            "symbol": symbol, "side": side, "executionType": "MARKET", "size": str(size)})

    def close_all(self, symbol, position_side, size):
        """建玉を一括決済。position_side は保有中の建玉の向き（BUY/SELL）"""
        close_side = "SELL" if position_side == "BUY" else "BUY"
        return self.private("POST", "/v1/closeBulkOrder", body={
            "symbol": symbol, "side": close_side, "executionType": "MARKET", "size": str(size)})

    def place_stop(self, symbol, position_side, size, price, tick="1"):
        """取引所側に損切りの逆指値（STOP）決済注文を置く。ボットが止まっていても約定する"""
        close_side = "SELL" if position_side == "BUY" else "BUY"
        return self.private("POST", "/v1/closeBulkOrder", body={
            "symbol": symbol, "side": close_side, "executionType": "STOP",
            "price": fmt_price(price, tick), "size": str(size)})

    def active_orders(self, symbol):
        data = self.private("GET", "/v1/activeOrders", {"symbol": symbol, "page": 1, "count": 100})
        return (data or {}).get("list", [])

    def cancel_close_orders(self, symbol):
        """未約定の決済注文（損切りの逆指値など）を取り消す"""
        return self.private("POST", "/v1/cancelBulkOrder", body={"symbols": [symbol], "settleType": "CLOSE"})


def book_fill(book, side, size):
    """板を上から順に食べた時の平均約定価格（買いは売り板 asks、売りは買い板 bids）。足りなければ None"""
    levels = book.get("asks" if side == "BUY" else "bids") or []
    left, cost = float(size), 0.0
    for lv in levels:
        q = min(left, float(lv["size"]))
        cost += q * float(lv["price"])
        left -= q
        if left <= 1e-12:
            return cost / float(size)
    return None


def fmt_price(p, tick="1"):
    """呼値（tick）に合わせて丸める"""
    from decimal import Decimal, ROUND_HALF_UP
    t = Decimal(str(tick))
    return str((Decimal(str(p)) / t).quantize(Decimal(1), ROUND_HALF_UP) * t)


def floor_step(x, step):
    from decimal import Decimal, ROUND_DOWN
    st = Decimal(str(step))
    return float((Decimal(str(x)) / st).quantize(Decimal(1), ROUND_DOWN) * st)


INTERVAL_MS = {"1min": 60_000, "5min": 300_000, "10min": 600_000, "15min": 900_000,
               "30min": 1_800_000, "1hour": 3_600_000}


def sl_tp_prices(pos, cfg):
    """損切り・利確の価格。トレーリングが有効なら、伸びた分だけ損切りを引き上げる"""
    sgn = 1 if pos["side"] == "BUY" else -1
    sl = pos["price"] * (1 - sgn * cfg["stop_loss_pct"] / 100)
    tp = pos["price"] * (1 + sgn * cfg["take_profit_pct"] / 100)
    t, peak = cfg.get("trail_pct") or 0, pos.get("peak")
    if t and peak:
        if sgn == 1 and peak >= pos["price"] * (1 + t / 100):
            sl = max(sl, peak * (1 - t / 100))
        elif sgn == -1 and peak <= pos["price"] * (1 - t / 100):
            sl = min(sl, peak * (1 + t / 100))
    return sl, tp


def update_peak(pos, hi, lo):
    """ポジションを持ってから一番有利だった価格（peak）と一番不利だった価格（worst）を記録"""
    if pos["side"] == "BUY":
        pos["peak"] = max(pos.get("peak") or pos["price"], hi)
    else:
        pos["peak"] = min(pos.get("peak") or pos["price"], lo)
    update_worst(pos, hi, lo)


def update_worst(pos, hi, lo):
    if pos["side"] == "BUY":
        pos["worst"] = min(pos.get("worst") or pos["price"], lo)
    else:
        pos["worst"] = max(pos.get("worst") or pos["price"], hi)


# ----------------------------------------------------------------------------
# 決済ごとの振り返り（ボット独自の分析。Geminiは使わない）
# ----------------------------------------------------------------------------
REVIEW_KEEP = 400
BAR_MIN = {"1min": 1, "5min": 5, "15min": 15, "30min": 30, "1hour": 60, "4hour": 240}


def reviews_path(cfg):
    return os.path.join(HERE, cfg.get("reviews_file", "reviews.json"))


def load_reviews(cfg):
    try:
        return json.load(open(reviews_path(cfg), encoding="utf-8"))
    except Exception:
        return []


def save_reviews(cfg, rs):
    with open(reviews_path(cfg), "w", encoding="utf-8") as f:
        json.dump(rs[-REVIEW_KEEP:], f, ensure_ascii=False, indent=0)


def review_trade(cfg, p, exit_price, reason, pnl):
    """1回の取引を振り返る。持っている間の最大含み益・含み損と出口の理由から、何が良く何が悪かったかを判定"""
    buy = p["side"] == "BUY"
    e = p["price"]
    d = 1 if buy else -1
    move = lambda x: ((x or e) / e - 1) * 100 * d          # 有利な方向をプラスにした％
    exit_mv = move(exit_price)
    fav = max(0.0, move(p.get("peak")), exit_mv)            # 最大の含み益（％）
    adv = max(0.0, -move(p.get("worst")), -exit_mv)         # 最大の含み損（％）
    tp, sl = float(cfg["take_profit_pct"]), float(cfg["stop_loss_pct"])
    now = datetime.now(JST)
    hold = (time.time() * 1000 - p["opened_ms"]) / 60000 if p.get("opened_ms") else None
    bar = BAR_MIN.get(cfg.get("interval"), 60)
    if reason.startswith("損切り"):
        if fav >= 0.7 * tp:
            code, text = "near_tp", f"一時は利確ラインの{min(fav / tp, 1) * 10:.0f}割（+{fav:.2f}%）まで行ってから損切り → 利確が遠いか、トレーリング向き"
        elif fav < 0.25 * sl and (hold is None or hold <= 3 * bar):
            code, text = "fake", f"入ってすぐ逆に動いて損切り（含み益は最大+{fav:.2f}%）→ だまし。入るのが早かった可能性"
        else:
            code, text = "loss_normal", f"途中で+{fav:.2f}%まで行ったが伸びきらず損切り。想定の範囲内の負け"
    elif reason.startswith("トレーリング"):
        if pnl > 0:
            code, text = "trail_win", f"トレーリングで利益を守って決済（最大+{fav:.2f}%のうち+{exit_mv:.2f}%を確保）"
        else:
            code, text = "trail_loss", f"トレーリングの損切りに掛かって決済（最大+{fav:.2f}%）"
    elif reason.startswith("利確"):
        code, text = "tp", f"利確（途中の最大含み損は-{adv:.2f}%。損切りまでの余裕は{max(0, sl - adv):.2f}%）"
    elif reason.startswith("利益確保"):
        code, text = "smart_tp", f"{reason}：+{exit_mv:.2f}%で確定（最大+{fav:.2f}%、利確ラインは+{tp:g}%）"
    elif "撤退" in reason:
        code, text = "shock", f"{reason}（最大+{fav:.2f}% / 最大-{adv:.2f}%・決済時{exit_mv:+.2f}%）"
    elif reason.startswith("見切り"):
        code, text = "cut", f"思った方向に進まず{(hold or 0) / 60:.1f}時間で見切り（最大+{fav:.2f}%・決済時{exit_mv:+.2f}%）"
    elif reason.startswith("逆"):
        if fav >= 0.5 * tp and exit_mv < fav * 0.4:
            code, text = "gave_back", f"最大+{fav:.2f}%の含み益があったが、逆のサインまで持って{exit_mv:+.2f}%に → 利確・トレーリングを早めた方が良い可能性"
        else:
            code, text = "reverse", f"逆のサインで決済（最大+{fav:.2f}% / 最大-{adv:.2f}%）"
    else:
        code, text = "manual", f"手動などで決済（最大+{fav:.2f}% / 最大-{adv:.2f}%）"
    return {"time": now.isoformat(timespec="seconds"), "close_ms": int(time.time() * 1000), "symbol": cfg["symbol"],
            "side": p["side"], "entry_reason": p.get("why", ""), "entry": e, "exit": exit_price, "reason": reason,
            "pnl": round(pnl), "hold_min": round(hold) if hold is not None else None, "interval": cfg.get("interval"),
            "mfe_pct": round(fav, 3), "mae_pct": round(adv, 3), "exit_pct": round(exit_mv, 3),
            "tp_pct": tp, "sl_pct": sl, "trail_pct": cfg.get("trail_pct") or 0, "pullback": cfg.get("pullback") or 0,
            "hold_cost": p.get("hold_cost", 0),
            "code": code, "text": text, "after": None}


def follow_up_reviews(cfg, bots, hours=3):
    """決済から数時間たった取引を、その後の値動きで答え合わせする"""
    rs = load_reviews(cfg)
    if not rs:
        return
    now_ms = time.time() * 1000
    by_sym = {b.cfg["symbol"]: b for b in bots}
    changed = False
    for r in rs:
        if r.get("after") is not None or now_ms - r["close_ms"] < hours * 36e5:
            continue
        if now_ms - r["close_ms"] > 48 * 36e5:
            r["after"] = {"code": "na", "text": "答え合わせできず"}
            changed = True
            continue
        b = by_sym.get(r["symbol"])
        cs = [c for c in (getattr(b, "last_candles", None) or [])] if b else []
        span = INTERVAL_MS.get(b.cfg["interval"], 3_600_000) if b else 3_600_000
        after = [c for c in cs if int(c["openTime"]) >= r["close_ms"] - span and int(c["openTime"]) < r["close_ms"] + hours * 36e5]
        if not cs or int(cs[-1]["openTime"]) + span < r["close_ms"] + hours * 36e5 or not after:
            continue   # まだ足が揃っていない
        buy = r["side"] == "BUY"
        hi, lo = max(float(c["high"]) for c in after), min(float(c["low"]) for c in after)
        best = ((hi / r["exit"] - 1) if buy else (1 - lo / r["exit"])) * 100      # 決済後、元の向きにさらに進んだ幅
        tp_px = r["entry"] * (1 + (1 if buy else -1) * r["tp_pct"] / 100)
        reached_tp = (hi >= tp_px) if buy else (lo <= tp_px)
        back_entry = (hi >= r["entry"]) if buy else (lo <= r["entry"])
        if r["code"] in ("tp", "trail_win") and best >= 0.8 * r["tp_pct"]:
            a = {"code": "tp_early", "text": f"決済後{hours}時間でさらに+{best:.2f}%伸びた → 利確が近い／トレーリング向き"}
        elif r["reason"].startswith("損切り") and reached_tp:
            a = {"code": "sl_tight", "text": f"損切り後{hours}時間以内に反転して利確ラインまで届いた → 損切りが近すぎた可能性"}
        elif r["code"] == "smart_tp":
            if best >= max(0.5, r["tp_pct"] - r["exit_pct"]):
                a = {"code": "smart_early", "text": f"早めに利確した後{hours}時間でさらに+{best:.2f}%伸びた → 早め利確が早すぎた"}
            else:
                a = {"code": "smart_ok", "text": f"早めに利確した後は伸びなかった（+{best:.2f}%まで）→ 良い判断"}
        elif r["code"] == "cut":
            worst_after = ((1 - lo / r["entry"]) if buy else (hi / r["entry"] - 1)) * 100
            if reached_tp:
                a = {"code": "cut_early", "text": f"見切った後{hours}時間以内に利確ラインまで届いた → 見切りが早すぎた"}
            elif worst_after >= r["sl_pct"]:
                a = {"code": "cut_saved", "text": f"見切った後に損切りラインまで下がった → 見切りで損を小さくできた"}
            else:
                a = {"code": "ok", "text": f"見切った後{hours}時間は大きな動きなし（妥当）"}
        elif r["reason"].startswith("損切り") and back_entry:
            a = {"code": "sl_recovered", "text": f"損切り後{hours}時間以内に建値まで戻った（ノイズで切られた可能性）"}
        else:
            a = {"code": "ok", "text": f"決済後{hours}時間の値動きから見ても妥当な決済（さらに進んだ幅 {best:+.2f}%）"}
        a["best_after_pct"] = round(best, 3)
        r["after"] = a
        changed = True
        if a["code"] in ("tp_early", "sl_tight"):
            notify(cfg, f"🔎 答え合わせ {r['symbol'].replace('_JPY', '')}（{r['time'][5:16].replace('T', ' ')}の{r['reason']}）\n{a['text']}")
    if changed:
        save_reviews(cfg, rs)


# ----------------------------------------------------------------------------
# 戦略
# ----------------------------------------------------------------------------
def sma(values, n):
    return sum(values[-n:]) / n if len(values) >= n else None


def crossover_signal(closes, fast, slow):
    """直近の確定足でクロスしたら 'BUY' / 'SELL'、なければ None"""
    if len(closes) < slow + 1:
        return None
    f_now, s_now = sma(closes, fast), sma(closes, slow)
    f_prev, s_prev = sma(closes[:-1], fast), sma(closes[:-1], slow)
    if f_prev <= s_prev and f_now > s_now:
        return "BUY"
    if f_prev >= s_prev and f_now < s_now:
        return "SELL"
    return None


# ----------------------------------------------------------------------------
# ルールの改良部品（Hydrogen との話し合いで選ぶ）
#   trend_ma : 0=なし / 200 など → 長期線より上でだけ買い、下でだけ売る
#   rsi_max  : 0=なし / 70 など → RSI がこれより上なら買わない（100-これ より下なら売らない）
#   atr_min  : 0=なし / 0.3 など → 値動きの幅(ATR14, %) がこれ未満の横ばいでは入らない
#   confirm  : 0/1 → クロスした次の足でもまだ同じ向きなら入る
# ----------------------------------------------------------------------------
FILTER_KEYS = ("trend_ma", "rsi_max", "atr_min", "confirm")


def rsi_series(closes, n=14):
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains = [max(0, closes[i] - closes[i - 1]) for i in range(1, n + 1)]
    losses = [max(0, closes[i - 1] - closes[i]) for i in range(1, n + 1)]
    ag, al = sum(gains) / n, sum(losses) / n
    for i in range(n, len(closes)):
        if i > n:
            d = closes[i] - closes[i - 1]
            ag = (ag * (n - 1) + max(0, d)) / n
            al = (al * (n - 1) + max(0, -d)) / n
        out[i] = 100 - 100 / (1 + ag / al) if al > 0 else 100.0
    return out


def atr_pct_series(highs, lows, closes, n=14):
    out = [None] * len(closes)
    trs = []
    for i in range(len(closes)):
        tr = highs[i] - lows[i] if i == 0 else max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        trs.append(tr)
        if i >= n - 1:
            out[i] = sum(trs[i - n + 1: i + 1]) / n / closes[i] * 100
    return out


def sma_series_list(closes, n):
    out, run = [None] * len(closes), 0.0
    for i, x in enumerate(closes):
        run += x
        if i >= n:
            run -= closes[i - n]
        if i >= n - 1:
            out[i] = run / n
    return out


def passes_filters(sig, i, closes, f, ind):
    """ind: {"ma": [...], "rsi": [...], "atr": [...]}（同じ長さ）。i はシグナルの足"""
    if f.get("trend_ma"):
        m = ind["ma"][i]
        if m is None or (sig == "BUY" and closes[i] <= m) or (sig == "SELL" and closes[i] >= m):
            return False
    if f.get("rsi_max"):
        r = ind["rsi"][i]
        if r is not None and ((sig == "BUY" and r > f["rsi_max"]) or (sig == "SELL" and r < 100 - f["rsi_max"])):
            return False
    if f.get("atr_min"):
        a = ind["atr"][i]
        if a is not None and a < f["atr_min"]:
            return False
    return True


def pnl_jpy(side, entry, exit_price, size):
    return (exit_price - entry) * size if side == "BUY" else (entry - exit_price) * size


def exit_reason(side, entry, price, cfg):
    move = (price - entry) / entry * 100 * (1 if side == "BUY" else -1)
    if move <= -cfg["stop_loss_pct"]:
        return "損切り"
    if move >= cfg["take_profit_pct"]:
        return "利確"
    return None


# ----------------------------------------------------------------------------
# ボット本体
# ----------------------------------------------------------------------------
# ----------------------------------------------------------------------------
# Gemini Hydrogen に売買の前の意見を聞く
# ----------------------------------------------------------------------------
GEMINI_MODEL = "gemini-4-hydrogen"   # 使うのはこのモデルだけ


def gemini_call(prompt, timeout=60):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return None
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3}}
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        data=json.dumps(body).encode(), headers={"x-goog-api-key": key, "Content-Type": "application/json"}, method="POST")
    res, last = None, None
    for wait in (0, 15, 45, 90):   # 混雑（503/429/500）の時は待ってやり直す
        if wait:
            log(f"Hydrogenが混雑中のため {wait}秒待って再試行")
            time.sleep(wait)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                res = json.loads(r.read().decode())
            break
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in (429, 500, 502, 503, 504):
                raise
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
    if res is None:
        raise last
    text = "".join(pt.get("text", "") for pt in res["candidates"][0]["content"]["parts"])
    # 返事の後ろに余計な文字が付いていても、最初のJSONだけを読む
    text = text.replace("```json", "").replace("```", "")
    obj, _ = json.JSONDecoder().raw_decode(text[text.find("{"):])
    return obj


def gemini_trade_opinion(cfg, side, closed, price):
    if cfg.get("gemini_filter", "veto") == "off" or not os.environ.get("GEMINI_API_KEY"):
        return None
    sl, tp = sl_tp_prices({"side": side, "price": price}, cfg)
    recent = [[datetime.fromtimestamp(int(k["openTime"]) / 1000, JST).strftime("%m/%d %H:%M"),
               float(k["open"]), float(k["high"]), float(k["low"]), float(k["close"])] for k in closed[-48:]]
    prompt = (
        "あなたは暗号資産の自動売買ボットのリスク担当です。ルール（移動平均クロス）が次の売買サインを出しました。"
        "直近のローソク足を見て、このエントリーを『go（実行）』か『skip（見送り）』か判断してください。"
        "ルールは過去データで検証済みなので、基本は go です。急騰・急落の直後で伸びきっている、"
        "直前の高値・安値に近すぎる、値動きが荒すぎるなど、はっきりした理由がある時だけ skip にしてください。\n"
        "出力はJSONのみ: {\"decision\": \"go\" または \"skip\", \"confidence\": 0〜100, \"reason\": \"日本語80字以内\"}\n\n"
        + json.dumps({"symbol": cfg["symbol"], "side": "買い" if side == "BUY" else "売り", "price": price,
                      "interval": cfg["interval"], "stop_loss": round(sl, 6), "take_profit": round(tp, 6),
                      "trailing_pct": cfg.get("trail_pct", 0), "candles_[time,open,high,low,close]": recent},
                     ensure_ascii=False))
    try:
        r = gemini_call(prompt)
        d = str(r.get("decision", "go")).lower()
        return {"decision": "skip" if d == "skip" else "go", "confidence": int(r.get("confidence", 50)),
                "reason": str(r.get("reason", ""))[:120]}
    except Exception as ex:
        log(f"Geminiに聞けませんでした（ルール通り実行）: {ex!r}")
        return None


def log_gemini(cfg, side, price, op, followed):
    path = os.path.join(HERE, "gemini_decisions.csv")
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time_jst", "symbol", "side", "price", "decision", "confidence", "followed", "reason",
                        "interval", "stop_loss_pct", "take_profit_pct", "trail_pct"])
        w.writerow([datetime.now(JST).isoformat(), cfg["symbol"], side, price, op["decision"], op["confidence"],
                    followed, op["reason"], cfg["interval"], cfg["stop_loss_pct"], cfg["take_profit_pct"],
                    cfg.get("trail_pct", 0)])


class Bot:
    def __init__(self, cfg, client=None):
        self.cfg = cfg
        self.client = client or GmoClient()
        self.mode = "DRY" if cfg["dry_run"] else "LIVE"
        self.position = None          # {"side","size","price"}
        self.last_candle_time = None
        self.day = datetime.now(JST).date()
        self.day_pnl = 0.0
        self.last_price = None
        self.total_pnl = 0.0
        self.last_candles = []
        self.last_check_ms = None
        self.day_total = lambda: self.day_pnl   # 複数銘柄の時は合計に差し替える
        self.last_gemini = None
        self.pending = None   # 約定待ちの指値 {"side","size","price","runs","placed_ms","reason"}

    # --- 建玉の把握 ---
    def sync_position(self):
        if self.cfg["dry_run"]:
            return
        pos = self.client.open_positions(self.cfg["symbol"])
        if not pos:
            self.position = None
            return
        side = pos[0]["side"]
        size = sum(float(p["size"]) for p in pos if p["side"] == side)
        avg = sum(float(p["price"]) * float(p["size"]) for p in pos if p["side"] == side) / size
        if any(p["side"] != side for p in pos):
            log("⚠ 買いと売りの建玉が混在しています。手動で整理してください。")
        old = self.position
        self.position = {"side": side, "size": size, "price": avg}
        if old and old.get("side") == side:
            for k in ("peak", "worst", "opened_ms", "why"):
                if old.get(k) is not None:
                    self.position[k] = old[k]

    def rule(self):
        """銘柄ごとの最小数量・刻み・呼値"""
        if getattr(self, "_rule", None) is None:
            self._rule = {"minOrderSize": "0.01", "sizeStep": "0.01", "tickSize": "1"}
            try:
                for r in self.client.symbols():
                    if r["symbol"] == self.cfg["symbol"]:
                        self._rule = r
            except Exception as e:
                log(f"銘柄情報の取得に失敗（既定値で続行）: {e!r}")
        return self._rule

    def order_size(self, price):
        if not self.cfg.get("notional_jpy"):
            return self.cfg["size"]
        r = self.rule()
        return max(float(r["minOrderSize"]), floor_step(self.cfg["notional_jpy"] / price, r["sizeStep"]))

    def market_fill(self, side, size, fallback):
        """仮想取引: 今の板で成行注文したらいくらで約定するか"""
        try:
            px_ = book_fill(self.client.orderbook(self.cfg["symbol"]), side, size)
            if px_:
                return px_
            log(f"{self.cfg['symbol']} 板が薄く {size} を約定しきれない量です")
        except Exception as ex:
            log(f"板の取得に失敗（概算で続行）: {ex!r}")
        hs = getattr(self, "half_spread", 0) or 0
        return fallback + hs if side == "BUY" else fallback - hs

    def ensure_stop(self):
        """本番: 建玉に損切りの逆指値が付いていなければ取引所に出す"""
        if self.cfg["dry_run"] or not self.position:
            return
        orders = self.client.active_orders(self.cfg["symbol"])
        stops = [o for o in orders if o.get("settleType") == "CLOSE" and o.get("executionType") == "STOP"]
        sl, _ = sl_tp_prices(self.position, self.cfg)
        tick = float(self.rule().get("tickSize", "1"))
        if stops:
            cur = float(stops[0].get("price") or 0)
            better = sl > cur + tick if self.position["side"] == "BUY" else sl < cur - tick
            if not better:
                return
            self.client.cancel_close_orders(self.cfg["symbol"])  # トレーリング: 逆指値を引き上げる
            time.sleep(1)
        self.client.place_stop(self.cfg["symbol"], self.position["side"], self.position["size"], sl,
                               self.rule().get("tickSize", "1"))
        log(f"{self.cfg['symbol']} 取引所に損切りの逆指値を設定 @ {px(sl)}")

    def record_external_close(self, prev):
        """本番: 前回あった建玉が消えていたら、取引所の逆指値で損切りされたとして記録"""
        sl, _ = sl_tp_prices(prev, self.cfg)
        pnl = pnl_jpy(prev["side"], prev["price"], sl, prev["size"])
        self.day_pnl += pnl
        self.total_pnl += pnl
        log(f"取引所の逆指値で決済されました @ 約{sl:,.0f} 損益(概算) {pnl:+,.0f}円")
        self.add_review(prev, sl, "損切り(取引所)", pnl)
        notify(self.cfg, f"[LIVE] {self.cfg['symbol'].replace('_JPY', '')} 損切り（取引所の逆指値）@ 約{px(sl)}円 損益 {pnl:+,.0f}円")
        write_trade(self.cfg, [datetime.now(JST).isoformat(), self.mode, "CLOSE", prev["side"], prev["size"],
                               round(sl), round(pnl), "損切り(取引所)"])

    def add_review(self, p, price, reason, pnl):
        try:
            rv = review_trade(self.cfg, p, price, reason, pnl)
            rs = load_reviews(self.cfg)
            rs.append(rv)
            save_reviews(self.cfg, rs)
            log(f"{self.cfg['symbol']} 振り返り: {rv['text']}")
            return rv
        except Exception as ex:
            log(f"振り返りの記録に失敗（続行）: {ex!r}")
            return None

    # --- 売買 ---
    def limit_price(self, side, fallback):
        """板を見て指値を決める: 買いは買い板の先頭より1目盛り上（売り板にはぶつけない）"""
        tick = float(self.rule().get("tickSize", "1"))
        try:
            b = self.client.orderbook(self.cfg["symbol"])
            bid, ask = float(b["bids"][0]["price"]), float(b["asks"][0]["price"])
        except Exception as ex:
            log(f"板の取得に失敗: {ex!r}")
            hs = getattr(self, "half_spread", 0) or 0
            bid, ask = fallback - hs, fallback + hs
        if side == "BUY":
            p_ = bid + tick if bid + tick < ask else bid
        else:
            p_ = ask - tick if ask - tick > bid else ask
        return float(fmt_price(p_, self.rule().get("tickSize", "1")))

    def place_entry(self, side, size, reason, price):
        L = self.limit_price(side, price)
        if not self.cfg["dry_run"]:
            self.client.limit_order(self.cfg["symbol"], side, size, L, self.rule().get("tickSize", "1"))
        self.pending = {"side": side, "size": size, "price": L, "runs": 0,
                        "placed_ms": int(time.time() * 1000), "reason": reason}
        sym = self.cfg["symbol"].replace("_JPY", "")
        log(f"{sym} 指値で新規{side} {size} @ {px(L)}（{reason}）")
        return L

    def cancel_pending(self, why):
        if not self.pending:
            return
        if not self.cfg["dry_run"]:
            try:
                self.client.cancel_open_orders(self.cfg["symbol"])
            except GmoApiError as ex:
                log(f"指値の取消に失敗: {ex}")
        log(f"{self.cfg['symbol']} 指値を取り消し（{why}）")
        self.pending = None

    def on_filled(self, price, size, reason):
        side = self.pending["side"]
        self.pending = None
        if self.cfg["dry_run"]:
            self.position = {"side": side, "size": size, "price": price}
        else:
            self.sync_position()
            if not self.position:
                return
            price, size = self.position["price"], self.position["size"]
            self.ensure_stop()
        self.position.update({"peak": self.position["price"], "worst": self.position["price"],
                              "opened_ms": int(time.time() * 1000), "why": reason + "・指値"})
        self.last_check_ms = int(time.time() * 1000)
        sym = self.cfg["symbol"].replace("_JPY", "")
        log(f"{sym} 約定 {side} {size} @ {px(price)}（{reason}・指値）")
        notify(self.cfg, f"[{self.mode}] {sym} 新規{'買い' if side == 'BUY' else '売り'} {size} @ {px(price)}円（{reason}・指値）")
        write_trade(self.cfg, [datetime.now(JST).isoformat(), self.mode, "OPEN", side, size, price, "", reason + "・指値"])

    def check_pending(self, candles, price, now_ms):
        """約定待ちの指値: 約定したか確認し、離れすぎ・待ちすぎなら取り消し、少し離れたら置き直す"""
        pd = self.pending
        if not pd:
            return
        buy = pd["side"] == "BUY"
        tick = float(self.rule().get("tickSize", "1"))
        if self.cfg["dry_run"]:
            span = INTERVAL_MS.get(self.cfg["interval"], 3_600_000)
            seen = [c for c in candles if int(c["openTime"]) + span > pd["placed_ms"]]
            lo = min([float(c["low"]) for c in seen] + [price])
            hi = max([float(c["high"]) for c in seen] + [price])
            if (lo <= pd["price"] - tick) if buy else (hi >= pd["price"] + tick):  # 指値を突き抜けたら約定とみなす
                return self.on_filled(pd["price"], pd["size"], pd["reason"])
        else:
            self.sync_position()
            if self.position:
                if any(o.get("settleType") == "OPEN" for o in self.client.active_orders(self.cfg["symbol"])):
                    self.client.cancel_open_orders(self.cfg["symbol"])  # 一部だけ約定した残りは取り消す
                return self.on_filled(self.position["price"], self.position["size"], pd["reason"])
            if not any(o.get("settleType") == "OPEN" for o in self.client.active_orders(self.cfg["symbol"])):
                log(f"{self.cfg['symbol']} 指値が見当たりません（取り消された可能性）")
                self.pending = None
                return
        pd["runs"] += 1
        away = (price / pd["price"] - 1) * 100 * (1 if buy else -1)
        if away >= self.cfg.get("limit_away_pct", 0.7):
            return self.cancel_pending(f"価格が{away:.2f}%離れたため見送り")
        if (time.time() * 1000 - pd.get("placed_ms", 0)) / 60000 >= self.cfg.get("limit_wait_min", 120):
            return self.cancel_pending("約定しないまま時間切れ")
        if away > 0.15:  # 少し離れたら板に合わせて置き直す
            side, size, reason = pd["side"], pd["size"], pd["reason"]
            runs, placed = pd["runs"], pd.get("placed_ms")
            self.cancel_pending("置き直し")
            self.place_entry(side, size, reason, price)
            self.pending["runs"] = runs
            if placed:
                self.pending["placed_ms"] = placed   # 待ち時間は最初に置いた時から数える

    def open(self, side, price, reason):
        if getattr(self, "halted", False):
            log(f"{self.cfg['symbol']} 今日は全体の損失上限に達したため新規を見送り")
            return
        if side == getattr(self, "block_side", None):
            log(f"{self.cfg['symbol']} 相場全体の急変中のため{'買い' if side == 'BUY' else '売り'}を見送り")
            return
        if self.day_total() <= -self.cfg["daily_max_loss_jpy"]:
            log(f"本日の損失上限に達しているため新規注文をスキップ（{self.day_total():,.0f}円）")
            return
        if getattr(self, "storm", False):
            log(f"{self.cfg['symbol']} 嵐モード中のため新規注文を見送り")
            return
        rr = getattr(self, "recent", None) or {}
        if (side == "BUY" and rr.get("no_long")) or (side == "SELL" and rr.get("no_short")):
            log(f"{self.cfg['symbol']} 直近の先物の偏りにより見送り: {' / '.join(rr.get('why', []))}")
            return
        rg = self.cfg.get("market_regime") or {}
        if rg.get("expires_ms", 0) > time.time() * 1000 and not rr:  # 直近のデータがある時は、前日の判定より直近を優先
            if (side == "BUY" and rg.get("no_long")) or (side == "SELL" and rg.get("no_short")):
                log(f"{self.cfg['symbol']} 今日の相場判定により{'買い' if side == 'BUY' else '売り'}を見送り")
                return
        peers = getattr(self, "peers", [])
        same = sum(1 for b in peers if b is not self and ((b.position and b.position["side"] == side) or (b.pending and b.pending["side"] == side)))
        if same >= self.cfg.get("max_same_side", 2):
            log(f"{self.cfg['symbol']} 同じ向きのポジションが{same}つあるため見送り")
            return
        op = gemini_trade_opinion(self.cfg, side, self.last_candles, price)
        if op:
            self.last_gemini = {**op, "side": side, "time": datetime.now(JST).strftime("%m/%d %H:%M")}
            veto = self.cfg.get("gemini_filter", "veto") == "veto" and op["decision"] == "skip" and op["confidence"] >= 60
            log_gemini(self.cfg, side, price, op, "yes" if veto or op["decision"] == "go" else "no")
            sym = self.cfg["symbol"].replace("_JPY", "")
            if veto:
                log(f"{sym} Geminiの判断で見送り: {op['reason']}")
                notify(self.cfg, f"[{self.mode}] {sym} {'買い' if side == 'BUY' else '売り'}サインを見送り\n🤖 Gemini: {op['reason']}")
                return
            reason = f"{reason}・Gemini {'OK' if op['decision'] == 'go' else '反対（参考）'}"
        size = self.order_size(price)
        if self.cfg.get("entry_order", "limit") == "limit":
            self.place_entry(side, size, reason, price)
            return
        if not self.cfg["dry_run"]:
            self.client.market_order(self.cfg["symbol"], side, size)
            time.sleep(2)
            self.sync_position()
            price = self.position["price"] if self.position else price
            self.ensure_stop()
        else:
            price = self.market_fill(side, size, price)
            self.position = {"side": side, "size": size, "price": price}
        if self.position:
            self.position.update({"peak": self.position["price"], "worst": self.position["price"],
                                  "opened_ms": int(time.time() * 1000), "why": reason})
        self.last_check_ms = int(time.time() * 1000)
        sym = self.cfg["symbol"].replace("_JPY", "")
        log(f"{sym} 新規 {side} {size} @ {px(price)}（{reason}）")
        notify(self.cfg, f"[{self.mode}] {sym} 新規{'買い' if side == 'BUY' else '売り'} {size} @ {px(price)}円（{reason}）")
        write_trade(self.cfg, [datetime.now(JST).isoformat(), self.mode, "OPEN", side, size, price, "", reason])

    def close(self, price, reason, market=True):
        p = self.position
        if self.cfg["dry_run"]:
            close_side = "SELL" if p["side"] == "BUY" else "BUY"
            if market:  # 成行で決済したことにする（逆シグナル・手動など）
                price = self.market_fill(close_side, p["size"], price)
            elif reason != "利確":  # 逆指値（損切り）は触れた後に成行になるので、半スプレッド分不利に
                hs = getattr(self, "half_spread", 0) or 0
                price = price - hs if close_side == "SELL" else price + hs
        if not self.cfg["dry_run"]:
            try:
                self.client.cancel_close_orders(self.cfg["symbol"])
            except GmoApiError as e:
                log(f"逆指値の取消に失敗（続行）: {e}")
            time.sleep(1)
            self.client.close_all(self.cfg["symbol"], p["side"], p["size"])
        pnl = pnl_jpy(p["side"], p["price"], price, p["size"])
        hold_cost = 0.0
        if p.get("opened_ms") and hasattr(self.client, "holding_cost"):
            try:   # 持っていた間の金利・手数料（GMO: レバレッジ手数料、Hyperliquid: 資金調達率）
                hold_cost = self.client.holding_cost(self.cfg["symbol"], p["side"], p["price"] * p["size"], p["opened_ms"])
            except Exception as ex:
                log(f"金利・手数料の計算に失敗（0円として続行）: {ex!r}")
        trade_fee = 0.0
        if hasattr(self.client, "fee_rates"):
            mk, tk = self.client.fee_rates(self.cfg["symbol"])
            in_rate = mk if str(p.get("why", "")).endswith("指値") else tk
            out_rate = mk if (self.cfg["dry_run"] and reason == "利確") else tk
            trade_fee = (p["price"] * p["size"] * in_rate + price * p["size"] * out_rate) / 100
        hold_cost += trade_fee
        pnl -= hold_cost
        p["hold_cost"] = round(hold_cost)
        p["trade_fee"] = round(trade_fee)
        self.day_pnl += pnl
        self.total_pnl += pnl
        sym = self.cfg["symbol"].replace("_JPY", "")
        log(f"{sym} 決済 {p['side']} {p['size']} @ {px(price)} 損益(概算) {pnl:+,.0f}円（{reason}）"
            + (f" 金利・手数料 {-hold_cost:+,.0f}円込み（うち取引手数料 {-trade_fee:+,.0f}円）" if hold_cost else ""))
        rv = self.add_review(p, price, reason, pnl)
        notify(self.cfg, f"[{self.mode}] {sym} 決済 @ {px(price)}円 損益 {pnl:+,.0f}円（{reason}）"
                         + (f"\n（金利・手数料 {-hold_cost:+,.0f}円込み）" if hold_cost else "")
                         + f"\n本日合計 {self.day_total():+,.0f}円"
                         + (f"\n🔍 {rv['text']}" if rv else ""))
        write_trade(self.cfg, [datetime.now(JST).isoformat(), self.mode, "CLOSE", p["side"], p["size"],
                               price, round(pnl), reason])
        self.position = None
        if not self.cfg["dry_run"]:
            time.sleep(2)
            self.sync_position()

    # --- 1サイクル ---
    def step(self):
        today = datetime.now(JST).date()
        if today != self.day:
            self.day, self.day_pnl = today, 0.0

        if not self.client.exchange_open():
            log("取引所がメンテナンス中のため待機")
            return

        t = self.client.ticker(self.cfg["symbol"])
        price = float(t["last"])
        self.last_price = price
        try:
            self.half_spread = (float(t["ask"]) - float(t["bid"])) / 2
            self.last_bid, self.last_ask = float(t["bid"]), float(t["ask"])
        except Exception:
            self.half_spread = 0
        need = max(self.cfg["slow_period"], int(self.cfg.get("trend_ma") or 0), 20) + 5
        hours = {"1min": 1 / 60, "5min": 1 / 12, "10min": 1 / 6, "15min": 0.25, "30min": 0.5, "1hour": 1}.get(self.cfg["interval"], 1)
        candles = self.client.klines(self.cfg["symbol"], self.cfg["interval"], days=max(3, int(need * hours / 24) + 2))
        now_ms = int(time.time() * 1000)
        if self.pending and not self.position:
            self.check_pending(candles, price, now_ms)

        # 損切り・利確チェック
        if self.position:
            sl, tp = sl_tp_prices(self.position, self.cfg)
            buy = self.position["side"] == "BUY"
            if self.cfg["dry_run"]:
                # 仮想: 前回チェック以降の高値・安値まで見て、触れていたか判定（両方なら損切り優先）
                span = INTERVAL_MS.get(self.cfg["interval"], 3_600_000)
                since = self.last_check_ms or now_ms
                seen = [c for c in candles if int(c["openTime"]) + span > since]
                hi = max([float(c["high"]) for c in seen] + [price])
                lo = min([float(c["low"]) for c in seen] + [price])
                trailed = sl != sl_tp_prices({**self.position, "peak": None}, self.cfg)[0]
                update_worst(self.position, hi, lo)
                if (lo <= sl) if buy else (hi >= sl):
                    # 暴落で損切り価格を大きく突き抜けていたら、その分だけ不利に約定したことにする
                    beyond = (sl - lo) if buy else (hi - sl)
                    fill = sl - beyond / 2 if buy else sl + beyond / 2
                    if beyond <= sl * 0.005:
                        fill = sl
                    self.close(fill, "トレーリング決済" if trailed else "損切り", market=False)
                elif (hi >= tp) if buy else (lo <= tp):
                    self.close(tp, "利確", market=False)
                else:
                    update_peak(self.position, hi, lo)
            else:
                # 本番: 損切りは取引所の逆指値に任せる。利確と、逆指値が無い場合の保険をここで確認
                update_peak(self.position, price, price)
                sl, tp = sl_tp_prices(self.position, self.cfg)
                if (price >= tp) if buy else (price <= tp):
                    self.close(price, "利確")
                elif (price <= sl) if buy else (price >= sl):
                    self.close(price, "損切り")
                else:
                    self.ensure_stop()
        self.last_check_ms = now_ms

        # シグナル（新しい足が確定した時だけ）
        closed = candles[:-1]  # 最後の足は未確定
        self.last_candles = closed
        if not closed:
            return
        newest = int(closed[-1]["openTime"])
        if newest == self.last_candle_time:
            return
        prev_seen = self.last_candle_time
        self.last_candle_time = newest

        closes = [float(c["close"]) for c in closed]
        fp, sp = self.cfg["fast_period"], self.cfg["slow_period"]
        # 前回動いてから新しく確定した足を全部見て、その間に起きた一番新しいクロスを拾う（見落とし防止）
        new_idx = [i for i, c in enumerate(closed) if prev_seen is None or int(c["openTime"]) > prev_seen]
        if prev_seen is None:
            new_idx = new_idx[-1:]
        fl = {k: self.cfg.get(k, 0) for k in FILTER_KEYS}
        aligned = lambda sg, i: (lambda f_, s_: f_ is not None and s_ is not None and ((sg == "BUY" and f_ > s_) or (sg == "SELL" and f_ < s_)))(sma(closes[: i + 1], fp), sma(closes[: i + 1], sp))
        sig, sig_i = None, None
        for i in new_idx:
            if fl.get("confirm"):   # クロスした次の足でも同じ向きなら入る
                s_ = crossover_signal(closes[:i], fp, sp) if i >= 1 else None
                s_ = s_ if s_ and aligned(s_, i) else None
            else:
                s_ = crossover_signal(closes[: i + 1], fp, sp)
            if s_:
                sig, sig_i = s_, i
        if sig and sig_i != len(closes) - 1 and not aligned(sig, len(closes) - 1):
            sig = None   # 途中で起きたサインは、今もその向きが続いている時だけ使う
        reason = "SMAクロス"
        if not sig and self.cfg.get("pullback") and not self.position and not self.pending and new_idx:
            k = len(closed) - 1   # 最後に確定した足で、押し目・戻りを見る
            f_, s_ = sma(closes[: k + 1], fp), sma(closes[: k + 1], sp)
            lo_, hi_, cl_ = float(closed[k]["low"]), float(closed[k]["high"]), closes[k]
            if f_ is not None and s_ is not None:
                if f_ > s_ and lo_ <= f_ < cl_:
                    sig, sig_i, reason = "BUY", k, "押し目"
                elif f_ < s_ and hi_ >= f_ > cl_:
                    sig, sig_i, reason = "SELL", k, "戻り売り"
        if sig and any(fl.get(k) for k in ("trend_ma", "rsi_max", "atr_min")):
            hs = [float(c["high"]) for c in closed]
            ls = [float(c["low"]) for c in closed]
            ind = {"ma": sma_series_list(closes, int(fl["trend_ma"])) if fl.get("trend_ma") else [],
                   "rsi": rsi_series(closes), "atr": atr_pct_series(hs, ls, closes)}
            if not passes_filters(sig, sig_i, closes, fl, ind):
                log(f"{self.cfg['symbol']} {sig}サインはルールの追加条件で見送り")
                sig = None
        # 早めの利確: 利益が出ているのに伸びが止まった（短期線の逆側で終わった）か、過熱（RSI）したら確定
        p_ = self.position
        if p_ and self.cfg.get("smart_tp") and new_idx and not (sig and sig != p_["side"]):
            d_ = 1 if p_["side"] == "BUY" else -1
            fav_ = ((p_.get("peak") or p_["price"]) / p_["price"] - 1) * 100 * d_
            cur_ = (closes[-1] / p_["price"] - 1) * 100 * d_
            half = 0.5 * self.cfg["take_profit_pct"]
            f_last = sma(closes, fp)
            rsi_ = rsi_series(closes)[-1]
            if f_last and fav_ >= half and cur_ > 0 and (closes[-1] - f_last) * d_ < 0:
                self.close(price, "利益確保（伸びが止まった）")
            elif rsi_ is not None and cur_ >= half and (rsi_ >= 75 if d_ == 1 else rsi_ <= 25):
                self.close(price, f"利益確保（過熱 RSI{rsi_:.0f}）")
        # 見切り: 入ってから3本たっても伸びず、短期線の逆側で終わったら、損切りを待たずに決済
        p_ = self.position
        if p_ and self.cfg.get("early_exit") and new_idx and p_.get("opened_ms") and not (sig and sig != p_["side"]):
            held = (time.time() * 1000 - p_["opened_ms"]) / INTERVAL_MS.get(self.cfg["interval"], 3_600_000)
            d_ = 1 if p_["side"] == "BUY" else -1
            fav_ = ((p_.get("peak") or p_["price"]) / p_["price"] - 1) * 100 * d_
            f_last = sma(closes, fp)
            if held >= 3 and fav_ < 0.3 * self.cfg["take_profit_pct"] and f_last and (closes[-1] - f_last) * d_ < 0:
                self.close(price, "見切り")
        pos_txt = f"{self.position['side']} @ {self.position['price']:,.0f}" if self.position else "なし"
        log(f"価格 {price:,.0f} / シグナル {sig or '-'} / 建玉 {pos_txt} / 本日損益 {self.day_pnl:+,.0f}円")
        if not sig:
            return

        if self.pending and self.pending["side"] != sig:
            self.cancel_pending("逆のサインが出たため")
        if self.position and self.position["side"] != sig:
            self.close(price, "逆シグナル")
        if not self.position and not self.pending and (sig == "BUY" or self.cfg["allow_short"]):
            self.open(sig, price, reason)

    def run(self):
        log(f"起動: {self.cfg['symbol']} {self.cfg['interval']} SMA{self.cfg['fast_period']}/"
            f"{self.cfg['slow_period']} モード={self.mode}")
        if not self.cfg["dry_run"]:
            log("⚠ LIVEモード: 実際に注文が出ます")
            self.sync_position()
        notify(self.cfg, f"起動しました（{self.mode} / {self.cfg['symbol']}）")
        err_count = 0
        while True:
            try:
                self.step()
                err_count = 0
            except KeyboardInterrupt:
                notify(self.cfg, "停止しました")
                raise
            except Exception as e:  # 予期しないエラーでも止まらない
                err_count += 1
                log(f"エラー: {e!r}")
                if err_count in (1, 10):  # 通知が連発しないように
                    notify(self.cfg, f"⚠ エラー（{err_count}回連続）: {e}")
            time.sleep(self.cfg["poll_seconds"])


# ----------------------------------------------------------------------------
# 1回だけ実行（GitHub Actions など、定期的に起動される環境用）
# 状態は state.json に保存して次回に引き継ぐ
# ----------------------------------------------------------------------------
STRAT_KEYS = ("symbol", "interval", "fast_period", "slow_period", "stop_loss_pct", "take_profit_pct", "allow_short", "trail_pct", "entry_order",
              "trend_ma", "rsi_max", "atr_min", "confirm", "pullback", "early_exit", "smart_tp")


def portfolio(cfg):
    """同時に動かす銘柄と、それぞれの設定の一覧"""
    pf = cfg.get("portfolio") or [{k: cfg.get(k) for k in STRAT_KEYS}]
    return [{**cfg, "trail_pct": 0.0, "entry_order": cfg.get("entry_order", "limit"),
             "trend_ma": 0, "rsi_max": 0, "atr_min": 0, "confirm": 0, **p} for p in pf]


def run_once(cfg, client):
    """複数銘柄をそれぞれ1回ずつ動かす。状態は state.json に銘柄ごとに保存"""
    migrate_trades(cfg)
    path = os.path.join(HERE, cfg.get("state_file", "state.json"))
    state = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {}
    if "bots" not in state:  # 古い形式（1銘柄）からの引き継ぎ
        old = {k: state.get(k) for k in ("position", "last_candle_time", "last_check_ms", "last_price")}
        state = {"bots": {state.get("symbol", "BTC_JPY"): old} if state else {},
                 "day": state.get("day"), "day_pnl": state.get("day_pnl", 0.0),
                 "total_pnl": state.get("total_pnl", 0.0), "equity_history": state.get("equity_history", [])}
    today = str(datetime.now(JST).date())
    if state.get("day") != today:
        state["day"], state["day_pnl"] = today, 0.0

    entries = portfolio(cfg)
    active = {e["symbol"] for e in entries}
    # 設定から外れた銘柄でも、ポジションが残っていれば決済まで面倒を見る
    for sym, b in state["bots"].items():
        if sym not in active and b.get("position"):
            prev = next((x for x in state.get("last_entries", []) if x["symbol"] == sym), None)
            entries.append({**cfg, **(prev or {}), "symbol": sym, "closing_only": True})

    bots, errors = [], []
    for e in entries:
        st = state["bots"].get(e["symbol"], {})
        bot = Bot(e, client)
        bot.position = st.get("position")
        bot.last_candle_time = st.get("last_candle_time")
        bot.last_check_ms = st.get("last_check_ms")
        bot.last_price = st.get("last_price")
        bot.pending = st.get("pending")
        bot.last_gemini = st.get("last_gemini")
        bot.day_pnl = 0.0
        bot.total_pnl = 0.0
        bots.append(bot)
    base_day, base_total = state["day_pnl"], state["total_pnl"]
    for bot in bots:
        bot.day_total = lambda: base_day + sum(b.day_pnl for b in bots)
        bot.peers = bots

    # 嵐モード: どれかの銘柄（とBTC）が直近2時間で storm_move_pct% 以上動いたら、しばらく新規注文を止める
    now_ms = int(time.time() * 1000)
    storm_on = cfg.get("storm_mode", True)   # false なら嵐モードを使わない（損切り・1日の損失上限は残る）
    storm_until = state.get("storm_until", 0) if storm_on else 0
    checks = ({b.cfg["symbol"] for b in bots} | {"BTC_JPY"}) if storm_on else set()
    for sym in checks:
        try:
            k = client.klines(sym, "15min", days=1)[-9:]
            if len(k) >= 2:
                hi = max(float(x["high"]) for x in k)
                lo = min(float(x["low"]) for x in k)
                mv = (hi - lo) / lo * 100
                if mv >= cfg.get("storm_move_pct", 3.0):
                    if storm_until < now_ms:
                        notify(cfg, f"🌪 嵐モード: {sym.replace('_JPY', '')} が2時間で{mv:.1f}%動いたため、{cfg.get('storm_cooldown_h', 3)}時間は新規注文を止めます（決済は続けます）")
                    storm_until = max(storm_until, now_ms + int(cfg.get("storm_cooldown_h", 3) * 3_600_000))
                    log(f"嵐モード: {sym} 2時間の値幅 {mv:.1f}%")
        except Exception as ex:
            log(f"嵐チェック失敗 {sym}: {ex!r}")
    rg = cfg.get("market_regime") or {}
    if storm_on and rg.get("expires_ms", 0) > now_ms and rg.get("storm_until_ms", 0) > storm_until:
        storm_until = rg["storm_until_ms"]
    state["storm_until"] = storm_until
    for bot in bots:
        bot.storm = storm_until > now_ms

    # --- 相場全体の急変ガード: BTCか、見ている銘柄の大半がそろって急落（急騰）したら、
    #     逆向きのポジション（急落なら買い）を全部閉じ、しばらくその向きの新規を止める。反対向きの売買は続ける
    shock = state.get("shock") or {}
    if shock.get("until_ms", 0) <= now_ms:
        shock = {}
    if cfg.get("shock_guard", True):
        btc = cfg.get("market_symbol", "BTC_JPY")
        moves = {}
        for sym in {b.cfg["symbol"] for b in bots} | {btc}:
            try:
                k = [x for x in client.klines(sym, "15min", days=1) if int(x["openTime"]) <= now_ms][-12:]
                if len(k) >= 5:
                    last = float(k[-1]["close"])
                    moves[sym] = {"1h": (last / float(k[-4]["open"]) - 1) * 100, "3h": (last / float(k[0]["open"]) - 1) * 100}
            except Exception as ex:
                log(f"急変チェック失敗 {sym}: {ex!r}")
        bm = moves.get(btc, {"1h": 0.0, "3h": 0.0})
        alts = [m for sym, m in moves.items() if sym != btc]
        th1, th3, tha = cfg.get("shock_btc_1h_pct", 2.0), cfg.get("shock_btc_3h_pct", 3.5), cfg.get("shock_alt_3h_pct", 3.0)
        need = max(3, 0.7 * len(alts))
        dn = sum(1 for m in alts if m["3h"] <= -tha)
        up = sum(1 for m in alts if m["3h"] >= tha)
        d = ("down" if bm["1h"] <= -th1 or bm["3h"] <= -th3 or dn >= need else
             "up" if bm["1h"] >= th1 or bm["3h"] >= th3 or up >= need else None)
        if d:
            why = (f"BTC 1時間{bm['1h']:+.1f}%・3時間{bm['3h']:+.1f}%、{len(alts)}銘柄中{dn if d == 'down' else up}銘柄が"
                   f"3時間で{'-' if d == 'down' else '+'}{tha:g}%以上")
            if shock.get("dir") != d:
                notify(cfg, f"🚨 相場全体の{'急落' if d == 'down' else '急騰'}を検知: {why}\n"
                            f"{'買い' if d == 'down' else '売り'}のポジションを全部閉じ、{cfg.get('shock_hold_h', 3):g}時間は"
                            f"新規の{'買い' if d == 'down' else '売り'}を止めます（{'売り' if d == 'down' else '買い'}は続けます）")
            shock = {"dir": d, "until_ms": now_ms + int(cfg.get("shock_hold_h", 3) * 3_600_000), "why": why}
            log(f"相場全体の急変: {why}")
    state["shock"] = shock
    blocked = ("BUY" if shock.get("dir") == "down" else "SELL") if shock else None
    for bot in bots:
        bot.block_side = blocked
        if not blocked:
            continue
        try:
            if bot.pending and bot.pending["side"] == blocked:
                bot.cancel_pending("相場全体の急変のため")
            if bot.position and bot.position["side"] == blocked:
                bot.close(float(client.ticker(bot.cfg["symbol"])["last"]),
                          "相場全体の急落で撤退" if blocked == "BUY" else "相場全体の急騰で撤退")
        except Exception as ex:
            log(f"{bot.cfg['symbol']} 急変時の撤退に失敗: {ex!r}")

    # --- 全体の損失上限（含み損も含める）に達した日は、新規を止める
    today = datetime.now(JST).strftime("%Y-%m-%d")
    for bot in bots:
        bot.halted = state.get("halt_day") == today

    # 直近の先物の偏り（Hyperliquid の公開データ）を、ボットが動くたびに確認
    try:
        from market_context import live_derivs, recent_rules
        live = live_derivs([b.cfg["symbol"] for b in bots])
        hist_all = state.setdefault("derivs_hist", {})
        prev_why = state.setdefault("recent_why", {})
        for bot in bots:
            sym = bot.cfg["symbol"]
            if sym not in live:
                continue
            h = hist_all.setdefault(sym, [])
            d = live[sym]
            h.append([now_ms, d["oi"], d["mark"], d["funding_h"]])
            hist_all[sym] = h[-24:]
            rr = recent_rules(now_ms, hist_all[sym])
            bot.recent = rr
            if rr.get("storm") and storm_on:
                bot.storm = True
            msg = " / ".join(rr.get("why", []))
            if msg and msg != prev_why.get(sym):
                notify(cfg, f"🌡 {sym.replace('_JPY', '')} 直近の先物: {msg}")
            prev_why[sym] = msg
        for sym in list(hist_all):
            if sym not in {b.cfg["symbol"] for b in bots}:
                del hist_all[sym]
    except Exception as ex:
        log(f"直近の先物データを取得できませんでした（続行）: {ex!r}")

    if not cfg["dry_run"]:
        for bot in bots:
            prev = bot.position
            bot.sync_position()
            if prev and not bot.position:
                bot.record_external_close(prev)

    log(f"定期実行: {', '.join(b.cfg['symbol'] for b in bots)} モード={'DRY' if cfg['dry_run'] else 'LIVE'}")

    # 手動の指示（commands.json）: {"close": ["LINK_JPY"]} なら、その銘柄を今の価格で決済
    cp = os.path.join(HERE, cfg.get("commands_file", "commands.json"))
    if os.path.exists(cp):
        try:
            cmds = json.load(open(cp, encoding="utf-8"))
        except Exception:
            cmds = {}
        for sym in cmds.get("close", []):
            for bot in bots:
                if bot.cfg["symbol"] == sym and bot.position:
                    try:
                        price = float(client.ticker(sym)["last"])
                        bot.last_price = price
                        bot.close(price, "手動決済")
                    except Exception as ex:
                        errors.append(f"{sym} 手動決済: {ex}")
        with open(cp, "w", encoding="utf-8") as f:
            json.dump({"close": []}, f)
    for bot in bots:
        if bot.cfg.get("closing_only") and bot.pending:
            bot.cancel_pending("組み合わせから外れたため")
        if bot.cfg.get("closing_only") and not bot.position:
            continue
        if bot.cfg.get("closing_only"):
            bot.cfg = {**bot.cfg, "allow_short": False}
            real_open = bot.open
            bot.open = lambda *a, **k: None  # 外れた銘柄は新規に入らない
        try:
            bot.step()
        except Exception as ex:
            errors.append(f"{bot.cfg['symbol']}: {ex}")
            log(f"{bot.cfg['symbol']} エラー: {ex!r}")

    # 全体の損失（確定＋含み損）が上限を超えたら、全部閉じて今日は新規を止める
    try:
        unreal = sum(pnl_jpy(b.position["side"], b.position["price"], b.last_price, b.position["size"])
                     for b in bots if b.position and b.last_price)
        total_today = base_day + sum(b.day_pnl for b in bots) + unreal
        if total_today <= -cfg["daily_max_loss_jpy"] and state.get("halt_day") != today:
            notify(cfg, f"🛑 今日の損失（含み損込み）が{total_today:+,.0f}円になり、上限{cfg['daily_max_loss_jpy']:,}円を超えました。"
                        "全ポジションを閉じて、今日は新規の売買を止めます")
            for b in bots:
                if b.position:
                    b.close(b.last_price, "全体の損失上限で撤退")
                if b.pending:
                    b.cancel_pending("全体の損失上限のため")
                b.halted = True
            state["halt_day"] = today
    except Exception as ex:
        log(f"全体の損失チェックに失敗（続行）: {ex!r}")

    try:
        follow_up_reviews(cfg, bots)
    except Exception as ex:
        log(f"答え合わせに失敗（続行）: {ex!r}")

    state["day_pnl"] = base_day + sum(b.day_pnl for b in bots)
    state["total_pnl"] = base_total + sum(b.total_pnl for b in bots)
    for bot in bots:
        state["bots"][bot.cfg["symbol"]] = {"position": bot.position, "last_candle_time": bot.last_candle_time,
                                            "last_check_ms": bot.last_check_ms, "last_price": bot.last_price,
                                            "pending": bot.pending, "last_gemini": bot.last_gemini}
    for sym in list(state["bots"]):
        if sym not in active and not state["bots"][sym].get("position") and not state["bots"][sym].get("pending"):
            del state["bots"][sym]
    state["last_entries"] = [{k: e.get(k) for k in STRAT_KEYS} for e in entries if not e.get("closing_only")]

    margin = None
    if not cfg["dry_run"]:
        try:
            margin = client.margin()
        except Exception as ex:
            log(f"証拠金の取得に失敗: {ex!r}")
    upnl = sum(unrealized(b.position, b.last_price) for b in bots)
    eq = float(margin.get("actualProfitLoss", 0)) if margin else cfg["virtual_capital_jpy"] + state["total_pnl"] + upnl
    hist = state.get("equity_history", [])
    hist.append([datetime.now(JST).strftime("%m/%d %H:%M"), round(eq)])
    state["equity_history"] = hist[-300:]
    state["errors"] = state.get("errors", 0) + 1 if errors else 0
    state["last_error"] = " / ".join(errors) or None
    if errors and state["errors"] in (1, 5):
        notify(cfg, "⚠ エラー: " + state["last_error"])

    try:
        write_market(cfg, bots, state, margin)   # 月足キャッシュを state に入れるので先に
    except Exception as ex:
        log(f"サイト用データの保存に失敗: {ex!r}")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    write_dashboard(cfg, bots, state, margin)
    if errors and len(errors) == len(bots):
        sys.exit(1)


def write_market(cfg, bots, state, margin):
    """サイト用のデータを data.json に保存（銘柄ごと＋合計）"""
    out_bots = []
    for bot in bots:
        c15 = []
        try:
            c15 = bot.client.klines(bot.cfg["symbol"], "15min", days=1)[-192:]
        except Exception as ex:
            log(f"15分足の取得に失敗: {ex!r}")
        conv = lambda ks: [[int(k["openTime"]), float(k["open"]), float(k["high"]), float(k["low"]), float(k["close"]),
                            float(k.get("volume") or 0)] for k in ks]
        tfs = {}
        for key, itv, getter, keep in (("1m", "1min", lambda: bot.client.klines(bot.cfg["symbol"], "1min", days=0), 240),
                                       ("5m", "5min", lambda: bot.client.klines(bot.cfg["symbol"], "5min", days=1), 288),
                                       ("4h", "4hour", lambda: bot.client.klines_year(bot.cfg["symbol"], "4hour"), 150),
                                       ("1d", "1day", lambda: bot.client.klines_year(bot.cfg["symbol"], "1day"), 150),
                                       ("1M", "1month", lambda: bot.client.klines_years(bot.cfg["symbol"], "1month", 8, state.setdefault("kl_cache", {})), 96)):
            try:
                tfs[key] = conv(getter()[-keep:])
            except Exception as ex:
                log(f"{bot.cfg['symbol']} {itv}の取得に失敗: {ex!r}")
        out_bots.append({
            "symbol": bot.cfg["symbol"], "interval": bot.cfg["interval"], "closing_only": bool(bot.cfg.get("closing_only")),
            "price": bot.last_price, "position": bot.position, "pending": bot.pending, "gemini": bot.last_gemini,
            "recent": getattr(bot, "recent", None),
            "candles": conv(bot.last_candles[-168:]), "candles_15m": conv(c15), "tf": tfs,
            "bid": getattr(bot, "last_bid", None), "ask": getattr(bot, "last_ask", None),
            "config": {k: bot.cfg.get(k) for k in ("fast_period", "slow_period", "stop_loss_pct", "take_profit_pct",
                                                   "allow_short", "trail_pct", "entry_order", "limit_wait_runs", "daily_max_loss_jpy", "virtual_capital_jpy",
                                                   "notional_jpy", "size")},
        })
    out = {
        "updated": datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
        "mode": "DRY" if cfg["dry_run"] else "LIVE",
        "day_pnl": state["day_pnl"], "total_pnl": state["total_pnl"],
        "equity": state.get("equity_history", []), "margin": margin, "error": state.get("last_error"),
        "virtual_capital_jpy": cfg["virtual_capital_jpy"], "daily_max_loss_jpy": cfg["daily_max_loss_jpy"],
        "bots": out_bots, "storm_until": state.get("storm_until", 0),
    }
    out.update(cfg.get("extra_data") or {})
    out["shock"] = state.get("shock") or None
    out["halt_day"] = state.get("halt_day")
    with open(os.path.join(HERE, cfg.get("data_file", "data.json")), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)


def unrealized(pos, price):
    if not pos or not price:
        return 0.0
    return pnl_jpy(pos["side"], pos["price"], price, pos["size"])


def yen(v, sign=False):
    return f"{v:+,.0f}円" if sign else f"{v:,.0f}円"


def write_dashboard(cfg, bots, state, margin):
    """リポジトリのトップ（README.md）に簡単な状況を書く。詳しくはサイトで"""
    if cfg.get("readme") is False:
        return
    live = not cfg["dry_run"]
    L = [f"# {'💰 本番取引中' if live else '🧪 仮想取引中'}",
         f"更新: **{datetime.now(JST).strftime('%Y/%m/%d %H:%M')}**　📱 [トレーダー画面を開く](https://ia9241103-svg.github.io/gmo-bot/)", "",
         f"- 今日の損益: **{yen(state['day_pnl'], True)}**", f"- 累計の損益（確定）: **{yen(state['total_pnl'], True)}**", "",
         "| 銘柄 | ポジション | 建値 | 現在値 | 含み損益 |", "|---|---|---|---|---|"]
    for b in bots:
        p = b.position
        L.append(f"| {b.cfg['symbol'].replace('_', '/')} | {('買い' if p['side'] == 'BUY' else '売り') + ' ' + str(p['size']) if p else 'なし'} | "
                 f"{px(p['price']) if p else '-'} | {px(b.last_price) if b.last_price else '-'} | {yen(unrealized(p, b.last_price), True) if p else '-'} |")
    L += ["", "使い方は [SETUP.md](SETUP.md)"]
    with open(os.path.join(HERE, "README.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")


def read_trades(cfg):
    path = os.path.join(HERE, cfg["log_csv"])
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


# ----------------------------------------------------------------------------
# バックテスト（確定足の終値で売買、手数料・スリッページ・レバレッジ手数料は考慮しない簡易版）
# ----------------------------------------------------------------------------
def backtest(cfg, candles):
    pos, trades = None, []
    closes = []
    for c in candles:
        hi, lo, close = float(c["high"]), float(c["low"]), float(c["close"])
        # 足の途中で損切り/利確に触れたか（両方触れた場合は損切り優先＝保守的）
        if pos:
            sgn = 1 if pos["side"] == "BUY" else -1
            sl = pos["price"] * (1 - sgn * cfg["stop_loss_pct"] / 100)
            tp = pos["price"] * (1 + sgn * cfg["take_profit_pct"] / 100)
            hit_sl = lo <= sl if sgn == 1 else hi >= sl
            hit_tp = hi >= tp if sgn == 1 else lo <= tp
            if hit_sl or hit_tp:
                px = sl if hit_sl else tp
                trades.append(pnl_jpy(pos["side"], pos["price"], px, cfg["size"]))
                pos = None
        closes.append(close)
        sig = crossover_signal(closes, cfg["fast_period"], cfg["slow_period"])
        if sig:
            if pos and pos["side"] != sig:
                trades.append(pnl_jpy(pos["side"], pos["price"], close, cfg["size"]))
                pos = None
            if not pos and (sig == "BUY" or cfg["allow_short"]):
                pos = {"side": sig, "price": close}
    if pos:
        trades.append(pnl_jpy(pos["side"], pos["price"], closes[-1], cfg["size"]))

    total = sum(trades)
    wins = [t for t in trades if t > 0]
    eq, peak, mdd = 0.0, 0.0, 0.0
    for t in trades:
        eq += t
        peak = max(peak, eq)
        mdd = min(mdd, eq - peak)
    return {"trades": len(trades), "win_rate": (len(wins) / len(trades) * 100) if trades else 0.0,
            "total_pnl": total, "max_drawdown": mdd}


# ----------------------------------------------------------------------------
def live_test(client, cfg, symbol="BTC_JPY"):
    """本番の注文の動作確認（最小数量）。最後に必ず注文を取り消し、ポジションを決済する"""
    steps = []

    def step(name, fn):
        try:
            r = fn()
            steps.append(f"✓ {name}")
            return r if r is not None else True
        except Exception as ex:
            steps.append(f"✕ {name}: {str(ex)[:150]}")
            return None

    def active(kind):
        return [o for o in client.active_orders(symbol) if o.get("settleType") == kind]

    ok = False
    try:
        m = client.margin()
        if float(m.get("availableAmount", 0)) <= 0:
            steps.append("✕ 取引余力が0円のため中止（入金・審査を確認）")
            raise RuntimeError("no funds")
        if client.open_positions(symbol) or client.active_orders(symbol):
            steps.append(f"✕ {symbol} に既存のポジションか注文があるため中止（手動で整理してから）")
            raise RuntimeError("busy")
        rule = next((r for r in client.symbols() if r["symbol"] == symbol), {"minOrderSize": "0.01", "tickSize": "1"})
        size, tick = float(rule["minOrderSize"]), rule.get("tickSize", "1")
        b = client.orderbook(symbol)
        bid = float(b["bids"][0]["price"])
        # 1) 約定しない指値 → 取り消し
        step("指値の発注（約定しない値段）", lambda: client.limit_order(symbol, "BUY", size, bid * 0.97, tick))
        time.sleep(2)
        step("指値が注文一覧に出る", lambda: active("OPEN") or (_ for _ in ()).throw(RuntimeError("見つからない")))
        step("指値の取り消し", lambda: client.cancel_open_orders(symbol))
        time.sleep(2)
        step("指値が消えた", lambda: (not active("OPEN")) or (_ for _ in ()).throw(RuntimeError("残っている")))
        # 2) 成行で建てる → 逆指値 → 取り消し → 決済
        step("成行で買い（最小数量）", lambda: client.market_order(symbol, "BUY", size))
        time.sleep(3)
        pos = step("建玉が出る", lambda: client.open_positions(symbol) or (_ for _ in ()).throw(RuntimeError("建玉なし")))
        if pos and pos is not True:
            entry = float(pos[0]["price"])
            step("損切りの逆指値を置く", lambda: client.place_stop(symbol, "BUY", size, entry * 0.97, tick))
            time.sleep(2)
            step("逆指値が注文一覧に出る", lambda: active("CLOSE") or (_ for _ in ()).throw(RuntimeError("見つからない")))
            step("逆指値の取り消し", lambda: client.cancel_close_orders(symbol))
            time.sleep(2)
            step("成行で決済", lambda: client.close_all(symbol, "BUY", size))
            time.sleep(3)
        ok = all(x.startswith("✓") for x in steps)
    except Exception:
        pass
    finally:
        # 後片付け: 何があっても注文を消し、ポジションを閉じる
        for fn in (lambda: client.cancel_open_orders(symbol), lambda: client.cancel_close_orders(symbol)):
            try:
                fn()
            except Exception:
                pass
        try:
            left = client.open_positions(symbol)
            if left:
                for p_ in left:
                    client.close_all(symbol, p_["side"], float(p_["size"]))
                time.sleep(3)
            left = client.open_positions(symbol)
            steps.append("✓ 後片付け: ポジションなし" if not left else "⚠ ポジションが残っています。GMOコインのアプリで決済してください")
            if left:
                ok = False
        except Exception as ex:
            steps.append(f"⚠ 後片付けの確認に失敗: {ex}。GMOコインのアプリで確認してください")
            ok = False
    notify(cfg, ("✅ 本番注文テスト成功" if ok else "⚠ 本番注文テストで問題あり") + "\n" + "\n".join(steps))
    print("\n".join(steps))
    return ok


def account_check(client, cfg):
    """GMOコインとの連携確認（注文は出さない・金額は返さない）"""
    items, ok = [], True
    if not (client.api_key and client.api_secret):
        return {"ok": False, "items": [{"name": "APIキー", "ok": False, "detail": "GitHubにAPIキーが登録されていません"}],
                "checked_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M")}
    tests = [("取引所の稼働", lambda: client.exchange_open() or (_ for _ in ()).throw(GmoApiError("メンテナンス中"))),
             ("余力情報の取得", client.margin)]
    for e in portfolio(cfg):
        tests += [(f"{e['symbol']} 建玉一覧", lambda s=e["symbol"]: client.open_positions(s)),
                  (f"{e['symbol']} 有効注文一覧", lambda s=e["symbol"]: client.active_orders(s))]
    funds = None
    for name, fn in tests:
        try:
            r = fn()
            if name == "余力情報の取得":
                funds = float((r or {}).get("availableAmount", 0))
            items.append({"name": name, "ok": True, "detail": ""})
        except Exception as ex:
            ok = False
            msg = str(ex)
            hint = ("APIキーの権限が足りません" if "ERR-5003" in msg or "permission" in msg.lower() or "5003" in msg
                    else "APIキーかシークレットが違います" if "ERR-5010" in msg or "5010" in msg or "ERR-5009" in msg
                    else msg[:120])
            items.append({"name": name, "ok": False, "detail": hint})
    if funds is not None:
        items.append({"name": "取引余力", "ok": funds > 0,
                      "detail": "あり" if funds > 0 else "0円（入金かレバレッジ取引の審査待ち）"})
    return {"ok": ok, "funds_ok": bool(funds and funds > 0), "items": items,
            "checked_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M")}


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    cfg = load_config()
    client = GmoClient()

    if cmd == "run":
        Bot(cfg, client).run()
    elif cmd == "once":
        run_once(cfg, client)
    elif cmd == "backtest":
        days = int(sys.argv[2]) if len(sys.argv) > 2 else 30
        log(f"{days}日分のローソク足を取得中…")
        candles = client.klines(cfg["symbol"], cfg["interval"], days=days)[:-1]
        r = backtest(cfg, candles)
        print(f"\n期間: {days}日 / 足: {cfg['interval']} / 本数: {len(candles)}")
        print(f"取引回数: {r['trades']}  勝率: {r['win_rate']:.1f}%")
        print(f"損益合計: {r['total_pnl']:+,.0f}円  最大ドローダウン: {r['max_drawdown']:,.0f}円")
        print("※手数料・スリッページ・レバレッジ手数料は含みません")
    elif cmd == "assets":
        # 資産をスマホに通知する（金額は公開ログに出さない）
        lines = []
        try:
            m = client.margin()
            f = lambda k: f"{float(m.get(k, 0)):,.0f}円"
            lines += [f"時価評価総額: {f('actualProfitLoss')}", f"取引余力: {f('availableAmount')}",
                      f"使用中の証拠金: {f('margin')}", f"評価損益: {f('profitLoss')}"]
        except Exception as e:
            lines.append(f"余力情報を取得できません: {e}")
        try:
            assets = client.private("GET", "/v1/account/assets")
            held = [a for a in assets if float(a.get("amount", 0)) > 0]
            if held:
                lines.append("保有資産:")
                lines += [f"  {a['symbol']}: {float(a['amount']):,.8g}" + (f"（約{float(a['amount']) * float(a.get('conversionRate', 0)):,.0f}円）" if a.get('conversionRate') else "") for a in held]
        except Exception:
            lines.append("（保有資産の内訳は、APIキーに「資産残高を取得」の権限がないため取得できません）")
        notify(cfg, "💴 GMOコインの資産\n" + "\n".join(lines))
        print("資産をスマホに通知しました（金額はログに出していません）")
    elif cmd == "live_test":
        sys.exit(0 if live_test(client, cfg) else 1)
    elif cmd == "check_json":
        r = account_check(client, cfg)
        print(json.dumps({k: v for k, v in r.items()}, ensure_ascii=False))
    elif cmd == "check":
        # APIキーの動作確認（注文は出さない。金額は公開ログに出さない）
        ok = True
        for name, fn in [("余力情報を取得", client.margin),
                         ("建玉一覧を取得", lambda: client.open_positions(cfg["symbol"])),
                         ("有効注文一覧", lambda: client.active_orders(cfg["symbol"]))]:
            try:
                r = fn()
                extra = ""
                if name == "余力情報を取得":
                    extra = "（取引余力: " + ("あり" if float((r or {}).get("availableAmount", 0)) > 0 else "なし・要入金/振替") + "）"
                elif isinstance(r, list):
                    extra = f"（{len(r)}件）"
                print(f"OK  {name}{extra}")
            except Exception as e:
                ok = False
                print(f"NG  {name}: {e}")
        print("APIキーは正常です" if ok else "APIキーに問題があります")
        sys.exit(0 if ok else 1)
    elif cmd == "status":
        m = client.margin()
        print(json.dumps(m, ensure_ascii=False, indent=2))
        print(json.dumps(client.open_positions(cfg["symbol"]), ensure_ascii=False, indent=2))
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
