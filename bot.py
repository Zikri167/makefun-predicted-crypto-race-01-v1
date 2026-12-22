#!/usr/bin/env python3
"""Conservative long-only momentum bot for predicted.gg paper crypto.

The race lasts one day and is scored on paper equity, so the design
goal is boring survival with a small directional tilt:

* Signals come from Kraken's public 30-minute OHLC candles for BTC,
  ETH and SOL.  An asset only earns a target position when its fast
  EMA (10) sits clearly above its slow EMA (30), price itself is above
  the slow EMA, 12-candle momentum agrees, and RSI(14) is not
  stretched above 72.  Conviction is also cut when price has run far
  ahead of the fast EMA, so the bot buys strength without chasing a
  vertical candle, and stale candle data earns no position at all.
  Everything else is cash.  There are no shorts and no leverage.
* Conviction scales size.  Gross exposure is capped at 12% of equity
  and any single asset at 6%; both shrink further when recent candle
  ranges say the tape is jumpy.
* Small adjustments are ignored (0.4% of equity deadband) so the bot
  does not churn, and large adjustments are split into two or three
  market orders instead of one.
* A 2% drawdown from the recorded equity peak flattens everything and
  stops trading for the rest of the race.  Positions are also wound
  down in stages starting 35 minutes before the deadline so nothing
  is left open at the bell.
* The race wants real activity, so if the final six hours arrive with
  fewer than twelve recorded fills while a position is open, the bot
  trims a small slice on a schedule rather than sitting frozen.

Configuration is environment-only: PREDICTED_API_KEY (Bearer token),
RACE_COMMIT8 (the 8-character commit tag embedded in every
client_order_id), BOT_STATE (state file path, default bot-state.json)
and BOT_DRY_RUN=1 (print decisions, send nothing, no key required).

Modes: --once runs a single decision cycle, --flatten closes every
position, and no arguments loops every 20 minutes until the deadline,
then flattens and exits.  Standard library only.
"""

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_BASE = os.environ.get("PREDICTED_API_BASE", "https://api.predicted.gg")
KRAKEN_BASE = "https://api.kraken.com/0/public"
DEADLINE = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)

# symbol on predicted.gg -> Kraken OHLC pair name
ASSETS = {
    "BTC-USD": "XBTUSD",
    "ETH-USD": "ETHUSD",
    "SOL-USD": "SOLUSD",
}

EMA_FAST = 10
EMA_SLOW = 30
MOMENTUM_LOOKBACK = 12
RSI_PERIOD = 14
RSI_BUY_CEILING = 72.0

MAX_GROSS_FRACTION = 0.12
MAX_ASSET_FRACTION = 0.06
DEADBAND_FRACTION = 0.004
DRAWDOWN_LIMIT = 0.02
FLATTEN_LEAD = timedelta(minutes=35)
FILL_PUSH_WINDOW = timedelta(hours=6)
FILL_TARGET = 12
LOOP_SECONDS = 20 * 60


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


# ---------------------------------------------------------------- state

class State:
    """Tiny JSON state: order counter, equity peak, fills, halt flag."""

    def __init__(self, path):
        self.path = Path(path)
        self.data = {
            "next_n": 1,
            "peak_equity": None,
            "fills": 0,
            "halted": False,
            "last_trim_at": None,
        }
        if self.path.is_file():
            try:
                saved = json.loads(self.path.read_text())
                if isinstance(saved, dict):
                    self.data.update(saved)
            except (OSError, ValueError) as exc:
                log(f"state file unreadable ({exc}); starting fresh")

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True))
            tmp.replace(self.path)
        except OSError as exc:
            log(f"could not persist state: {exc}")

    def take_order_number(self):
        n = int(self.data.get("next_n", 1))
        self.data["next_n"] = n + 1
        self.save()
        return n


# ---------------------------------------------------------------- http

def http_json(method, url, payload=None, headers=None, timeout=20):
    body = None
    all_headers = {"User-Agent": "kebumen-momentum-desk/1.0",
                   "Accept": "application/json"}
    if payload is not None:
        body = json.dumps(payload).encode()
        all_headers["Content-Type"] = "application/json"
    if headers:
        all_headers.update(headers)
    request = urllib.request.Request(url, data=body, method=method,
                                     headers=all_headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else {}


class PredictedClient:
    def __init__(self, api_key, dry_run):
        self.api_key = api_key
        self.dry_run = dry_run

    def _headers(self):
        return {"Authorization": f"Bearer {self.api_key}"}

    def get_account(self):
        return http_json("GET", f"{API_BASE}/v1/account",
                         headers=self._headers())

    def get_positions(self):
        return http_json("GET", f"{API_BASE}/v1/positions",
                         headers=self._headers())

    def place_order(self, symbol, side, qty, client_order_id):
        payload = {
            "asset_class": "crypto",
            "symbol": symbol,
            "side": side,
            "type": "market",
            "time_in_force": "gtc",
            "qty": format_qty(qty),
            "client_order_id": client_order_id,
        }
        if self.dry_run:
            log(f"DRY-RUN would POST /v1/orders {payload}")
            return {"status": "dry_run", "filled_qty": "0"}
        return http_json("POST", f"{API_BASE}/v1/orders", payload=payload,
                         headers=self._headers())


def format_qty(qty):
    """Quantity string with enough precision for BTC, no sci notation."""
    text = f"{qty:.8f}".rstrip("0").rstrip(".")
    return text if text else "0"


# ------------------------------------------------------- account parsing

def _as_float(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_equity(account):
    """Pull equity out of whatever shape /v1/account returns."""
    if not isinstance(account, dict):
        return None
    for key in ("equity", "portfolio_value", "net_liquidation_value",
                "account_value", "balance", "cash"):
        value = _as_float(account.get(key))
        if value is not None and value > 0:
            return value
    nested = account.get("account") or account.get("data")
    if isinstance(nested, dict):
        return parse_equity(nested)
    return None


def parse_positions(raw):
    """Normalise /v1/positions into {symbol: signed_qty}."""
    rows = []
    if isinstance(raw, list):
        rows = raw
    elif isinstance(raw, dict):
        for key in ("positions", "data", "items"):
            if isinstance(raw.get(key), list):
                rows = raw[key]
                break
        else:
            rows = [raw] if raw.get("symbol") else []
    positions = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol", "")).upper()
        if not symbol:
            continue
        qty = None
        for key in ("qty", "quantity", "position_qty", "units"):
            qty = _as_float(row.get(key))
            if qty is not None:
                break
        if qty is None:
            continue
        side = str(row.get("side", "")).lower()
        if side in ("short", "sell") and qty > 0:
            qty = -qty
        if qty != 0:
            positions[symbol] = positions.get(symbol, 0.0) + qty
    return positions


# ---------------------------------------------------------------- signals

def fetch_candles(kraken_pair):
    """30-minute OHLC closes, ranges and candle times from Kraken."""
    url = f"{KRAKEN_BASE}/OHLC?pair={kraken_pair}&interval=30"
    payload = http_json("GET", url)
    errors = payload.get("error") or []
    if errors:
        raise RuntimeError(f"kraken error for {kraken_pair}: {errors}")
    result = payload.get("result") or {}
    series = None
    for key, value in result.items():
        if key != "last" and isinstance(value, list):
            series = value
            break
    if not series:
        raise RuntimeError(f"kraken returned no candles for {kraken_pair}")
    closes, ranges, times = [], [], []
    for candle in series:
        # [time, open, high, low, close, vwap, volume, count]
        high, low, close = float(candle[2]), float(candle[3]), float(candle[4])
        closes.append(close)
        ranges.append((high - low) / close if close > 0 else 0.0)
        times.append(int(candle[0]))
    return closes, ranges, times


def ema(values, period):
    if len(values) < period:
        return None
    k = 2.0 / (period + 1)
    current = sum(values[:period]) / period
    for value in values[period:]:
        current = value * k + current * (1 - k)
    return current


def rsi(values, period=RSI_PERIOD):
    if len(values) <= period:
        return None
    gains, losses = [], []
    for prev, cur in zip(values, values[1:]):
        delta = cur - prev
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for gain, loss in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


STALE_CANDLE_SECONDS = 2 * 60 * 60
CHASE_LIMIT = 0.012  # price more than 1.2% above the fast EMA is extended


def asset_signal(closes, ranges, times=None):
    """Return (conviction 0..1, reference price, volatility) for one asset.

    Conviction is zero unless the trend is unambiguously up; when it is
    up, the EMA gap, momentum and RSI headroom each contribute.  Two
    extra guards sit on top: stale candles earn nothing, and a price
    that has sprinted far above its fast EMA gets its conviction cut
    rather than chased at full size.
    """
    price = closes[-1]
    fast = ema(closes, EMA_FAST)
    slow = ema(closes, EMA_SLOW)
    momentum = None
    if len(closes) > MOMENTUM_LOOKBACK:
        base = closes[-1 - MOMENTUM_LOOKBACK]
        momentum = (price - base) / base if base > 0 else None
    rsi_value = rsi(closes)
    recent = ranges[-12:] if ranges else [0.0]
    volatility = sum(recent) / len(recent)

    if fast is None or slow is None or momentum is None or rsi_value is None:
        return 0.0, price, volatility, "not enough candles"
    gap = (fast - slow) / slow if slow > 0 else 0.0
    extension = (price - fast) / fast if fast > 0 else 0.0
    detail = (f"ema_gap={gap:+.4%} mom12={momentum:+.4%} "
              f"rsi={rsi_value:.1f} vol={volatility:.4%} "
              f"ext={extension:+.4%}")
    if times:
        age = datetime.now(timezone.utc).timestamp() - times[-1]
        if age > STALE_CANDLE_SECONDS:
            return 0.0, price, volatility, detail + f" stale candles ({age:.0f}s)"
    if gap <= 0 or momentum <= 0:
        return 0.0, price, volatility, detail + " trend not up"
    if price <= slow:
        # Fast EMA can poke above the slow one on a bounce while price
        # is still underneath both: that is a dip in a downtrend, not
        # an uptrend worth paying for.
        return 0.0, price, volatility, detail + " price below slow ema"
    if rsi_value > RSI_BUY_CEILING:
        return 0.0, price, volatility, detail + " rsi stretched"

    gap_score = min(gap / 0.01, 1.0)            # 1% EMA gap = full marks
    momentum_score = min(momentum / 0.03, 1.0)  # 3% over 6h = full marks
    rsi_score = max(0.0, min((RSI_BUY_CEILING - rsi_value) / 25.0, 1.0))
    conviction = 0.45 * gap_score + 0.35 * momentum_score + 0.20 * rsi_score
    if extension > CHASE_LIMIT:
        # Strength is welcome, a vertical candle is not: scale down
        # smoothly the further price stretches past the limit, to a
        # floor of one third, instead of refusing the trade outright.
        chase_scale = max(1.0 / 3.0, CHASE_LIMIT / extension)
        conviction *= chase_scale
        detail += f" chase_scale={chase_scale:.2f}"
    return conviction, price, volatility, detail


def volatility_scale(volatility):
    """Shrink size when 30-minute candle ranges get wide.

    A calm BTC tape ranges ~0.3% per candle; at 1.5% average range the
    scale bottoms out at 0.35 so the bot still participates but small.
    """
    if volatility <= 0.003:
        return 1.0
    return max(0.35, min(1.0, 0.003 / volatility))


# ---------------------------------------------------------------- trading

class Bot:
    def __init__(self, client, state, commit8, dry_run):
        self.client = client
        self.state = state
        self.commit8 = commit8
        self.dry_run = dry_run

    def client_order_id(self):
        return f"mf1.{self.commit8}.{self.state.take_order_number()}"

    def send(self, symbol, side, qty, why):
        if qty <= 0:
            return False
        order_id = self.client_order_id()
        log(f"order {side} {format_qty(qty)} {symbol} id={order_id} ({why})")
        try:
            response = self.client.place_order(symbol, side, qty, order_id)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log(f"order failed for {symbol}: {exc}")
            return False
        status = ""
        filled = 0.0
        if isinstance(response, dict):
            order = response.get("order") if isinstance(
                response.get("order"), dict) else response
            status = str(order.get("status", ""))
            filled = _as_float(order.get("filled_qty"), 0.0) or 0.0
        log(f"order response {symbol}: status={status or '?'} "
            f"filled_qty={filled}")
        if filled > 0 and not self.dry_run:
            self.state.data["fills"] = int(self.state.data.get("fills", 0)) + 1
            self.state.save()
        return True

    def send_split(self, symbol, side, qty, notional, equity, why):
        """Split a large adjustment into 2-3 slices; small ones go whole."""
        fraction = notional / equity if equity > 0 else 0.0
        if fraction >= 0.08:
            slices = 3
        elif fraction >= 0.04:
            slices = 2
        else:
            slices = 1
        per_slice = qty / slices
        sent = 0
        for index in range(slices):
            piece = per_slice if index < slices - 1 else qty - per_slice * index
            if self.send(symbol, side, piece, f"{why} slice {index + 1}/{slices}"):
                sent += 1
        return sent

    def snapshot(self):
        """Equity and positions, with dry-run fallbacks when offline."""
        equity, positions = None, {}
        if self.client.api_key:
            try:
                equity = parse_equity(self.client.get_account())
            except Exception as exc:  # keep the loop alive on any API hiccup
                log(f"account fetch failed: {exc}")
            try:
                positions = parse_positions(self.client.get_positions())
            except Exception as exc:
                log(f"positions fetch failed: {exc}")
        if equity is None:
            if self.dry_run:
                equity = 100000.0
                log("dry-run: using paper equity 100000, empty positions")
            else:
                log("no equity available; skipping cycle")
                return None, positions
        return equity, positions

    def flatten(self, positions, prices, why):
        sent = 0
        for symbol, qty in sorted(positions.items()):
            if qty == 0:
                continue
            side = "sell" if qty > 0 else "buy"
            if self.send(symbol, side, abs(qty), why):
                sent += 1
        if sent == 0:
            log(f"flatten ({why}): nothing open")
        return sent

    def cycle(self):
        now = datetime.now(timezone.utc)
        equity, positions = self.snapshot()
        if equity is None:
            return
        log(f"equity={equity:.2f} positions={positions} "
            f"fills={self.state.data.get('fills', 0)} "
            f"deadline_in={DEADLINE - now}")

        peak = self.state.data.get("peak_equity")
        peak = equity if peak is None else max(float(peak), equity)
        self.state.data["peak_equity"] = peak
        self.state.save()

        prices, signals = {}, {}
        for symbol, pair in ASSETS.items():
            try:
                closes, ranges, times = fetch_candles(pair)
            except Exception as exc:
                log(f"{symbol}: candle fetch failed: {exc}")
                continue
            conviction, price, volatility, detail = asset_signal(
                closes, ranges, times)
            prices[symbol] = price
            signals[symbol] = (conviction, volatility)
            log(f"{symbol} price={price:.2f} conviction={conviction:.3f} {detail}")

        # Drawdown guard: protect the peak, stop for the rest of the race.
        if peak > 0 and equity <= peak * (1 - DRAWDOWN_LIMIT):
            log(f"drawdown guard tripped: equity {equity:.2f} vs peak "
                f"{peak:.2f}; flattening and halting")
            self.flatten(positions, prices, "drawdown guard")
            self.state.data["halted"] = True
            self.state.save()
            return
        if self.state.data.get("halted"):
            log("halted by earlier drawdown guard; not trading")
            return

        # Staged wind-down into the deadline.
        remaining = DEADLINE - now
        if remaining <= FLATTEN_LEAD:
            fraction = 1.0 if remaining <= timedelta(minutes=10) else 0.5
            log(f"wind-down window: closing {fraction:.0%} of open positions")
            for symbol, qty in sorted(positions.items()):
                if qty == 0:
                    continue
                side = "sell" if qty > 0 else "buy"
                self.send(symbol, side, abs(qty) * fraction, "deadline wind-down")
            return

        # Target notionals from conviction, under gross and per-asset caps.
        targets = {}
        for symbol, (conviction, volatility) in signals.items():
            if conviction <= 0:
                targets[symbol] = 0.0
                continue
            scale = volatility_scale(volatility)
            targets[symbol] = (equity * MAX_ASSET_FRACTION
                               * conviction * scale)
        gross = sum(targets.values())
        gross_cap = equity * MAX_GROSS_FRACTION
        if gross > gross_cap and gross > 0:
            shrink = gross_cap / gross
            targets = {s: v * shrink for s, v in targets.items()}
            log(f"gross cap applied: scaled targets by {shrink:.3f}")

        for symbol in ASSETS:
            if symbol not in prices:
                continue
            price = prices[symbol]
            current_qty = positions.get(symbol, 0.0)
            current_notional = current_qty * price
            target_notional = targets.get(symbol, 0.0)
            delta = target_notional - current_notional
            log(f"{symbol} target=${target_notional:,.2f} "
                f"current=${current_notional:,.2f} delta=${delta:,.2f}")
            if abs(delta) < equity * DEADBAND_FRACTION:
                continue
            side = "buy" if delta > 0 else "sell"
            qty = abs(delta) / price
            # Never sell more than we hold: long-only, no accidental short.
            if side == "sell":
                qty = min(qty, max(current_qty, 0.0))
            if qty <= 0:
                continue
            self.send_split(symbol, side, qty, abs(delta), equity,
                            "rebalance to target")

        self.maybe_fill_push(now, equity, positions, prices)

    def maybe_fill_push(self, now, equity, positions, prices):
        """Late-race activity nudge: small periodic trims if fills lag."""
        if DEADLINE - now > FILL_PUSH_WINDOW:
            return
        fills = int(self.state.data.get("fills", 0))
        if fills >= FILL_TARGET:
            return
        held = [(s, q) for s, q in positions.items()
                if q > 0 and s in prices]
        if not held:
            log(f"fill push: fills={fills} but no position to trim")
            return
        last = self.state.data.get("last_trim_at")
        if last:
            try:
                last_dt = datetime.fromisoformat(last)
                if now - last_dt < timedelta(minutes=45):
                    return
            except ValueError:
                pass
        symbol, qty = max(held, key=lambda item: item[1] * prices[item[0]])
        trim_qty = qty * 0.05
        if trim_qty * prices[symbol] < 25:
            trim_qty = min(qty, 25 / prices[symbol])
        log(f"fill push: fills={fills}/{FILL_TARGET}, trimming "
            f"{format_qty(trim_qty)} {symbol}")
        if self.send(symbol, "sell", trim_qty, "fill-count trim"):
            self.state.data["last_trim_at"] = now.isoformat()
            self.state.save()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--once", action="store_true",
                       help="run one decision cycle and exit")
    group.add_argument("--flatten", action="store_true",
                       help="close every open position and exit")
    args = parser.parse_args(argv)

    dry_run = os.environ.get("BOT_DRY_RUN", "") == "1"
    api_key = os.environ.get("PREDICTED_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "00000000").strip()[:8] or "00000000"
    state = State(os.environ.get("BOT_STATE", "bot-state.json"))

    if not api_key and not dry_run:
        log("PREDICTED_API_KEY is required unless BOT_DRY_RUN=1")
        return 2

    client = PredictedClient(api_key, dry_run)
    bot = Bot(client, state, commit8, dry_run)
    log(f"starting dry_run={dry_run} commit8={commit8} "
        f"deadline={DEADLINE.isoformat()}")

    if args.flatten:
        _, positions = bot.snapshot()
        bot.flatten(positions, {}, "manual flatten")
        return 0
    if args.once:
        bot.cycle()
        return 0

    while True:
        now = datetime.now(timezone.utc)
        if now >= DEADLINE:
            log("deadline reached; final flatten")
            _, positions = bot.snapshot()
            bot.flatten(positions, {}, "deadline flatten")
            return 0
        try:
            bot.cycle()
        except Exception as exc:  # a bad cycle must not kill the bot
            log(f"cycle error (continuing): {exc!r}")
        wake = min(LOOP_SECONDS,
                   max(30.0, (DEADLINE - datetime.now(timezone.utc))
                       .total_seconds()))
        log(f"sleeping {wake:.0f}s")
        time.sleep(wake)


if __name__ == "__main__":
    raise SystemExit(main())
