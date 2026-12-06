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
                                     headers={"Title": "GMO FX Bot"})
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as e:
        print(f"通知の送信に失敗: {e}", flush=True)


def write_trade(cfg, row):
    path = os.path.join(HERE, cfg["log_csv"])
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time_jst", "mode", "action", "side", "size", "price", "pnl_jpy", "reason"])
        w.writerow(row)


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

    # --- Private ---
    def margin(self):
        return self.private("GET", "/v1/account/margin")

    def open_positions(self, symbol):
        data = self.private("GET", "/v1/openPositions", {"symbol": symbol, "page": 1, "count": 100})
        return (data or {}).get("list", [])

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
    sgn = 1 if pos["side"] == "BUY" else -1
    return (pos["price"] * (1 - sgn * cfg["stop_loss_pct"] / 100),
            pos["price"] * (1 + sgn * cfg["take_profit_pct"] / 100))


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
        self.position = {"side": side, "size": size, "price": avg}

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

    def ensure_stop(self):
        """本番: 建玉に損切りの逆指値が付いていなければ取引所に出す"""
        if self.cfg["dry_run"] or not self.position:
            return
        orders = self.client.active_orders(self.cfg["symbol"])
        if any(o.get("settleType") == "CLOSE" and o.get("executionType") == "STOP" for o in orders):
            return
        sl, _ = sl_tp_prices(self.position, self.cfg)
        self.client.place_stop(self.cfg["symbol"], self.position["side"], self.position["size"], sl,
                               self.rule().get("tickSize", "1"))
        log(f"取引所に損切りの逆指値を設定 @ {sl:,.0f}")

    def record_external_close(self, prev):
        """本番: 前回あった建玉が消えていたら、取引所の逆指値で損切りされたとして記録"""
        sl, _ = sl_tp_prices(prev, self.cfg)
        pnl = pnl_jpy(prev["side"], prev["price"], sl, prev["size"])
        self.day_pnl += pnl
        self.total_pnl += pnl
        log(f"取引所の逆指値で決済されました @ 約{sl:,.0f} 損益(概算) {pnl:+,.0f}円")
        notify(self.cfg, f"[LIVE] 損切り（取引所の逆指値）@ 約{sl:,.0f}円 損益 {pnl:+,.0f}円")
        write_trade(self.cfg, [datetime.now(JST).isoformat(), self.mode, "CLOSE", prev["side"], prev["size"],
                               round(sl), round(pnl), "損切り(取引所)"])

    # --- 売買 ---
    def open(self, side, price, reason):
        if self.day_pnl <= -self.cfg["daily_max_loss_jpy"]:
            log(f"本日の損失上限に達しているため新規注文をスキップ（{self.day_pnl:,.0f}円）")
            return
        size = self.order_size(price)
        if not self.cfg["dry_run"]:
            self.client.market_order(self.cfg["symbol"], side, size)
            time.sleep(2)
            self.sync_position()
            price = self.position["price"] if self.position else price
            self.ensure_stop()
        else:
            self.position = {"side": side, "size": size, "price": price}
        self.last_check_ms = int(time.time() * 1000)
        log(f"新規 {side} {size} @ {price:,.0f}（{reason}）")
        notify(self.cfg, f"[{self.mode}] 新規 {side} {size} @ {price:,.0f}円（{reason}）")
        write_trade(self.cfg, [datetime.now(JST).isoformat(), self.mode, "OPEN", side, size, price, "", reason])

    def close(self, price, reason):
        p = self.position
        if not self.cfg["dry_run"]:
            try:
                self.client.cancel_close_orders(self.cfg["symbol"])
            except GmoApiError as e:
                log(f"逆指値の取消に失敗（続行）: {e}")
            time.sleep(1)
            self.client.close_all(self.cfg["symbol"], p["side"], p["size"])
        pnl = pnl_jpy(p["side"], p["price"], price, p["size"])
        self.day_pnl += pnl
        self.total_pnl += pnl
        log(f"決済 {p['side']} {p['size']} @ {price:,.0f} 損益(概算) {pnl:+,.0f}円（{reason}）")
        notify(self.cfg, f"[{self.mode}] 決済 {p['side']} @ {price:,.0f}円 損益 {pnl:+,.0f}円（{reason}）\n本日 {self.day_pnl:+,.0f}円")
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
        candles = self.client.klines(self.cfg["symbol"], self.cfg["interval"])
        now_ms = int(time.time() * 1000)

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
                if (lo <= sl) if buy else (hi >= sl):
                    self.close(sl, "損切り")
                elif (hi >= tp) if buy else (lo <= tp):
                    self.close(tp, "利確")
            else:
                # 本番: 損切りは取引所の逆指値に任せる。利確と、逆指値が無い場合の保険をここで確認
                r = exit_reason(self.position["side"], self.position["price"], price, self.cfg)
                if r:
                    self.close(price, r)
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
        self.last_candle_time = newest

        closes = [float(c["close"]) for c in closed]
        sig = crossover_signal(closes, self.cfg["fast_period"], self.cfg["slow_period"])
        pos_txt = f"{self.position['side']} @ {self.position['price']:,.0f}" if self.position else "なし"
        log(f"価格 {price:,.0f} / シグナル {sig or '-'} / 建玉 {pos_txt} / 本日損益 {self.day_pnl:+,.0f}円")
        if not sig:
            return

        if self.position and self.position["side"] != sig:
            self.close(price, "逆シグナル")
        if not self.position and (sig == "BUY" or self.cfg["allow_short"]):
            self.open(sig, price, "SMAクロス")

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
def run_once(cfg, client):
    path = os.path.join(HERE, "state.json")
    state = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            state = json.load(f)

    bot = Bot(cfg, client)
    bot.position = state.get("position")
    bot.last_candle_time = state.get("last_candle_time")
    bot.total_pnl = state.get("total_pnl", 0.0)
    bot.last_check_ms = state.get("last_check_ms")
    if state.get("day") == str(bot.day):
        bot.day_pnl = state.get("day_pnl", 0.0)
    if not cfg["dry_run"]:
        prev = bot.position
        bot.sync_position()  # 本番は取引所の建玉を正とする
        if prev and not bot.position:
            bot.record_external_close(prev)

    log(f"定期実行: {cfg['symbol']} モード={bot.mode}")
    error = None
    try:
        bot.step()
    except Exception as e:
        error = str(e)
        log(f"エラー: {e!r}")
        if state.get("errors", 0) in (0, 5):  # 通知が連発しないように
            notify(cfg, f"⚠ エラー: {e}")
        state["errors"] = state.get("errors", 0) + 1
    else:
        state["errors"] = 0

    margin = None
    if not cfg["dry_run"]:
        try:
            margin = client.margin()
        except Exception as e:
            log(f"証拠金の取得に失敗: {e!r}")

    eq = equity(cfg, bot, margin)
    hist = state.get("equity_history", [])
    if eq is not None:
        hist.append([datetime.now(JST).strftime("%m/%d %H:%M"), round(eq)])
        hist = hist[-200:]

    state.update({"position": bot.position, "last_candle_time": bot.last_candle_time,
                  "day": str(bot.day), "day_pnl": bot.day_pnl, "total_pnl": bot.total_pnl,
                  "last_check_ms": bot.last_check_ms,
                  "last_price": bot.last_price or state.get("last_price"),
                  "equity_history": hist, "last_error": error})
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    write_dashboard(cfg, state, margin)
    write_market(cfg, bot, state, margin)
    if state["errors"]:
        sys.exit(1)


def write_market(cfg, bot, state, margin):
    """画面（ダッシュボード）用のデータを data.json に保存"""
    c = bot.last_candles[-96:]
    c15 = []
    try:  # 画面表示用の15分足（売買の判断には使わない）
        c15 = bot.client.klines(cfg["symbol"], "15min", days=1)[-192:]
    except Exception as e:
        log(f"15分足の取得に失敗: {e!r}")
    out = {
        "updated": datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
        "symbol": cfg["symbol"], "interval": cfg["interval"], "mode": bot.mode,
        "price": state.get("last_price"),
        "candles": [[int(k["openTime"]), float(k["open"]), float(k["high"]), float(k["low"]),
                     float(k["close"])] for k in c],
        "candles_15m": [[int(k["openTime"]), float(k["open"]), float(k["high"]), float(k["low"]),
                         float(k["close"])] for k in c15],
        "position": state.get("position"),
        "day_pnl": state.get("day_pnl", 0), "total_pnl": state.get("total_pnl", 0),
        "equity": state.get("equity_history", []),
        "margin": margin, "error": state.get("last_error"),
        "config": {k: cfg[k] for k in ("size", "fast_period", "slow_period", "stop_loss_pct",
                                        "take_profit_pct", "daily_max_loss_jpy", "allow_short",
                                        "virtual_capital_jpy")},
    }
    with open(os.path.join(HERE, "data.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)


def unrealized(pos, price):
    if not pos or not price:
        return 0.0
    return pnl_jpy(pos["side"], pos["price"], price, pos["size"])


def equity(cfg, bot, margin):
    if margin:
        return float(margin.get("actualProfitLoss", 0))  # 時価評価総額
    if bot.last_price is None:
        return None
    return cfg["virtual_capital_jpy"] + bot.total_pnl + unrealized(bot.position, bot.last_price)


def yen(v, sign=False):
    return f"{v:+,.0f}円" if sign else f"{v:,.0f}円"


def mark(v):
    return "🟢" if v > 0 else ("🔴" if v < 0 else "⚪")


def write_dashboard(cfg, state, margin):
    """リポジトリのトップに表示される README.md をダッシュボードとして書き出す"""
    live = not cfg["dry_run"]
    price = state.get("last_price")
    pos = state.get("position")
    upnl = unrealized(pos, price)
    hist = state.get("equity_history", [])
    now = datetime.now(JST).strftime("%Y/%m/%d %H:%M")

    L = []
    L.append(f"# {'💰 本番取引中' if live else '🧪 仮想取引中'}　{cfg['symbol'].replace('_', '/')}")
    L.append(f"更新: **{now}**（約5分ごとに自動更新）")
    if state.get("last_error"):
        L.append(f"\n> ⚠️ **エラー**: {state['last_error']}")
    L.append("")

    # 資金
    if live and margin:
        L.append(f"## 資金　{yen(float(margin.get('actualProfitLoss', 0)))}")
        L.append("| | |\n|---|---|")
        L.append(f"| 取引に使える額 | **{yen(float(margin.get('availableAmount', 0)))}** |")
        L.append(f"| 使っている証拠金 | {yen(float(margin.get('margin', 0)))} |")
        L.append(f"| 含み損益 | {mark(float(margin.get('profitLoss', 0)))} {yen(float(margin.get('profitLoss', 0)), True)} |")
        mr = margin.get("marginRatio")
        if mr:
            L.append(f"| 証拠金維持率 | {float(mr):,.0f}% |")
    else:
        cap = cfg["virtual_capital_jpy"]
        eq = cap + state.get("total_pnl", 0) + upnl
        L.append(f"## 資金　{yen(eq)}")
        L.append(f"元手 {yen(cap)} から {mark(eq - cap)} **{yen(eq - cap, True)}**（{(eq - cap) / cap * 100:+.2f}%）")
    L.append("")

    # 損益
    trades = read_trades(cfg)
    closes = [t for t in trades if t["action"] == "CLOSE" and t["pnl_jpy"] not in ("", None)]
    pnls = [float(t["pnl_jpy"]) for t in closes]
    wins = [x for x in pnls if x > 0]
    L.append("## 損益")
    L.append("| | |\n|---|---|")
    L.append(f"| 今日 | {mark(state.get('day_pnl', 0))} **{yen(state.get('day_pnl', 0), True)}** |")
    L.append(f"| 累計（確定分） | {mark(state.get('total_pnl', 0))} **{yen(state.get('total_pnl', 0), True)}** |")
    L.append(f"| 取引回数 | {len(pnls)}回 |")
    L.append(f"| 勝率 | {len(wins) / len(pnls) * 100:.0f}%（{len(wins)}勝{len(pnls) - len(wins)}敗） |" if pnls else "| 勝率 | まだ取引なし |")
    L.append("")

    # 建玉
    L.append("## いまのポジション")
    if pos:
        side = "📈 買い" if pos["side"] == "BUY" else "📉 売り"
        L.append("| | |\n|---|---|")
        L.append(f"| 向き | **{side}** |")
        L.append(f"| 数量 | {pos['size']} |")
        L.append(f"| 建値 | {yen(pos['price'])} |")
        if price:
            L.append(f"| 現在値 | {yen(price)} |")
            L.append(f"| 含み損益 | {mark(upnl)} **{yen(upnl, True)}** |")
    else:
        L.append(f"ポジションなし（現在値 {yen(price) if price else '-'}）")
    L.append("")

    # グラフ
    if len(hist) >= 2:
        pts = hist[-60:]
        vals = [p[1] for p in pts]
        lo, hi = min(vals), max(vals)
        pad = max((hi - lo) * 0.1, 100)
        L.append(f"## 資金の推移")
        L.append(f"{pts[0][0]} 〜 {pts[-1][0]}")
        L.append("```mermaid")
        L.append("xychart-beta")
        L.append(f"    y-axis \"円\" {int(lo - pad)} --> {int(hi + pad)}")
        L.append("    line [" + ", ".join(str(v) for v in vals) + "]")
        L.append("```")
        L.append("")

    # 履歴
    L.append("## 最近の取引")
    if trades:
        L.append("| 日時 | 内容 | 価格 | 損益 |\n|---|---|---|---|")
        for t in trades[-10:][::-1]:
            when = t["time_jst"][5:16].replace("T", " ").replace("-", "/")
            what = ("新規" if t["action"] == "OPEN" else "決済") + ("買い" if t["side"] == "BUY" else "売り")
            if t["action"] == "CLOSE":
                what += f"（{t['reason']}）"
            pl = f"{mark(float(t['pnl_jpy']))} {yen(float(t['pnl_jpy']), True)}" if t["pnl_jpy"] else ""
            L.append(f"| {when} | {what} | {yen(float(t['price']))} | {pl} |")
    else:
        L.append("まだ取引はありません。売買のサインが出るまで待っています。")
    L.append("")

    # 設定
    L.append("<details><summary>⚙️ いまの設定</summary>\n")
    itv = {"1min": "1分", "5min": "5分", "10min": "10分", "15min": "15分", "30min": "30分", "1hour": "1時間"}.get(cfg["interval"], cfg["interval"])
    L.append(f"- 戦略: {itv}足の移動平均クロス（{cfg['fast_period']}本 / {cfg['slow_period']}本）")
    L.append(f"- 1回の数量: {cfg['size']}")
    L.append(f"- 損切り: -{cfg['stop_loss_pct']}% / 利確: +{cfg['take_profit_pct']}%")
    L.append(f"- 1日の損失上限: {yen(cfg['daily_max_loss_jpy'])}")
    L.append(f"- 売りから入る: {'する' if cfg['allow_short'] else 'しない'}")
    L.append("\n</details>\n")
    L.append("※損益は概算です（手数料・レバレッジ手数料は含みません）。使い方は [SETUP.md](SETUP.md)")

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
