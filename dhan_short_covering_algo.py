#!/usr/bin/env python3
"""
NSE Options Short Covering Algo - Dhan Cloud sandbox-safe version.

This file intentionally does not read environment variables and does not contain
hard-coded API keys or tokens. In Dhan Cloud, add credentials through the
platform's secure credential/secrets UI (or injected globals) before enabling
live sandbox order placement.
"""

import json
import time
from collections import defaultdict
from datetime import datetime, time as dtime, timedelta

import requests

# ==================== CONFIGURATION ====================
NSE_SYMBOL = "NIFTY"
STRIKE_RANGE = 5
EMA_PERIOD = 20
TIMEFRAME_SECONDS = 120
NIFTY_LOT_SIZE = 65
NIFTY_STRIKE_STEP = 50

# Trading Settings
MAX_POSITIONS = 3
SL_PERCENT = 20
TARGET_RR = 5
TRAIL_LOCK_PCT = 50
RUN_LIVE_ORDERS = False  # Keep False for Dhan Cloud sandbox validation/simulation.

# Time Settings
LAST_ENTRY_TIME = dtime(15, 0)
FORCE_EXIT_TIME = dtime(15, 15)
MARKET_OPEN_TIME = dtime(9, 15)
MARKET_CLOSE_TIME = dtime(15, 30)
EXPIRY_ROLLOVER_TIME = dtime(15, 30)

# URLs
DHAN_BASE_URL = "https://sandbox-api.dhan.co"
NSE_OPTION_URL = f"https://www.nseindia.com/api/option-chain-indices?symbol={NSE_SYMBOL}"

# Rate limiting settings
MIN_REQUEST_INTERVAL = 1.5
last_request_time = 0.0

# Optional Dhan Cloud injected globals. Leave these blank in source code.
# Example in Dhan Cloud: define DHAN_CLOUD_CLIENT_ID / DHAN_CLOUD_ACCESS_TOKEN
# in the platform's secure credential store, not in this strategy file.
DHAN_CLOUD_CLIENT_ID = globals().get("DHAN_CLOUD_CLIENT_ID", "")
DHAN_CLOUD_ACCESS_TOKEN = globals().get("DHAN_CLOUD_ACCESS_TOKEN", "")
DHAN_CLOUD_API_KEY = globals().get("DHAN_CLOUD_API_KEY", "")


# ==================== LOGGING ====================
def log(msg, level="INFO"):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [{level}] {msg}")


# ==================== RATE LIMITER ====================
def rate_limited_request(method, url, **kwargs):
    """Make HTTP request with a process-wide minimum interval."""
    global last_request_time

    current_time = time.time()
    time_since_last = current_time - last_request_time

    if time_since_last < MIN_REQUEST_INTERVAL:
        time.sleep(MIN_REQUEST_INTERVAL - time_since_last)

    try:
        response = method(url, **kwargs)
        last_request_time = time.time()
        return response
    except requests.exceptions.RequestException as exc:
        log(f"Request failed: {exc}", "ERROR")
        return None


# ==================== DHAN API SETUP ====================
def get_dhan_headers():
    """Return Dhan headers only when credentials are injected securely."""
    if not DHAN_CLOUD_ACCESS_TOKEN:
        return {}

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "access-token": DHAN_CLOUD_ACCESS_TOKEN,
    }
    if DHAN_CLOUD_API_KEY:
        headers["api-key"] = DHAN_CLOUD_API_KEY
    return headers


# ==================== NSE DATA FETCHER ====================
class NSEOptionFetcher:
    def __init__(self):
        self.session = requests.Session()
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.nseindia.com/option-chain",
            "X-Requested-With": "XMLHttpRequest",
            "Connection": "keep-alive",
        }
        self._setup_session()

    def _setup_session(self):
        response = rate_limited_request(
            self.session.get,
            "https://www.nseindia.com",
            headers=self.headers,
            timeout=15,
        )
        if response is None:
            log("NSE session setup failed", "ERROR")
            return
        log(f"NSE session setup: Status {response.status_code}")
        time.sleep(1)

    def fetch_option_chain(self):
        response = rate_limited_request(
            self.session.get,
            NSE_OPTION_URL,
            headers=self.headers,
            timeout=15,
        )
        if response is None:
            return None

        if response.status_code != 200:
            log(f"NSE API Error: {response.status_code}", "ERROR")
            return None

        try:
            return response.json()
        except ValueError as exc:
            log(f"NSE JSON parse error: {exc}", "ERROR")
            return None

    def get_atm_strikes(self, data):
        records = data.get("records", {}) if data else {}
        underlying = records.get("underlyingValue", 0)
        raw_records = records.get("data", [])
        if not underlying or not raw_records:
            return []

        strike_set = set()
        for record in raw_records:
            strike_price = record.get("strikePrice")
            if strike_price:
                strike_set.add(strike_price)

        all_strikes = sorted(strike_set)
        if not all_strikes:
            return []

        atm_strike = min(all_strikes, key=lambda strike: abs(strike - underlying))
        selected_strikes = []
        for idx in range(-STRIKE_RANGE, STRIKE_RANGE + 1):
            strike = atm_strike + (idx * NIFTY_STRIKE_STEP)
            if strike in strike_set:
                selected_strikes.append(strike)
        return selected_strikes

    def extract_strike_data(self, data, strikes):
        result = {}
        records = data.get("records", {}).get("data", []) if data else []

        for strike in strikes:
            strike_data = {"CE": None, "PE": None}
            for record in records:
                if record.get("strikePrice") != strike:
                    continue
                for opt_type in ("CE", "PE"):
                    if opt_type in record:
                        option = record[opt_type]
                        strike_data[opt_type] = {
                            "oi": option.get("openInterest", 0),
                            "price": option.get("lastPrice", 0),
                            "volume": option.get("totalTradedVolume", 0),
                            "change": option.get("change", 0),
                            "change_oi": option.get("changeinOpenInterest", 0),
                        }
            result[strike] = strike_data
        return result


# ==================== OI EMA CALCULATOR ====================
class OIEMACalculator:
    def __init__(self, period=EMA_PERIOD):
        self.period = period
        self.oi_history = defaultdict(list)
        self.price_history = defaultdict(list)

    def add_data(self, strike, option_type, oi, price):
        key = f"{strike}_{option_type}"
        self.oi_history[key].append(float(oi or 0))
        self.price_history[key].append(float(price or 0))

        if len(self.oi_history[key]) > self.period * 3:
            self.oi_history[key].pop(0)
        if len(self.price_history[key]) > self.period * 3:
            self.price_history[key].pop(0)

    def get_ema(self, values):
        if len(values) < self.period:
            return None

        multiplier = 2 / (self.period + 1)
        ema = sum(values[: self.period]) / self.period
        for value in values[self.period :]:
            ema = (value - ema) * multiplier + ema
        return ema

    def get_current_ema(self, strike, option_type):
        return self.get_ema(self.oi_history[f"{strike}_{option_type}"])

    def is_short_covering(self, strike, option_type, current_oi, current_price):
        key = f"{strike}_{option_type}"
        ema = self.get_current_ema(strike, option_type)
        if ema is None or len(self.price_history[key]) < 2:
            return False

        previous_price = self.price_history[key][-2]
        oi_dropping = float(current_oi or 0) < ema
        price_rising = float(current_price or 0) > previous_price
        return oi_dropping and price_rising


# ==================== 2-MINUTE CANDLE BUILDER ====================
class TwoMinuteCandle:
    def __init__(self):
        self.current_candle = None
        self.previous_candle = None
        self.last_reset = None

    def reset_candle(self, timestamp):
        if self.current_candle is not None:
            self.previous_candle = self.current_candle.copy()

        self.current_candle = {
            "open": None,
            "high": float("-inf"),
            "low": float("inf"),
            "close": None,
            "oi": None,
            "timestamp": timestamp,
        }
        self.last_reset = timestamp

    def add_tick(self, price, oi, timestamp):
        price = float(price or 0)
        if self.last_reset is None or (timestamp - self.last_reset).total_seconds() >= TIMEFRAME_SECONDS:
            self.reset_candle(timestamp)

        if self.current_candle["open"] is None:
            self.current_candle["open"] = price

        self.current_candle["high"] = max(self.current_candle["high"], price)
        self.current_candle["low"] = min(self.current_candle["low"], price)
        self.current_candle["close"] = price
        self.current_candle["oi"] = oi

    def is_breakout(self, current_price):
        if self.previous_candle is None:
            return False
        return float(current_price or 0) > self.previous_candle["high"]

    def get_previous_high(self):
        if self.previous_candle is None:
            return None
        return self.previous_candle["high"]


# ==================== POSITION MANAGER ====================
class PositionManager:
    def __init__(self):
        self.positions = {}
        self.max_positions = MAX_POSITIONS

    def add_position(self, key, strike, option_type, entry_price, quantity):
        if len(self.positions) >= self.max_positions:
            log(f"Max positions reached ({self.max_positions})", "WARN")
            return False

        entry_price = float(entry_price)
        sl_price = round(entry_price * (1 - SL_PERCENT / 100), 2)
        target_price = round(entry_price * (1 + (TARGET_RR * SL_PERCENT / 100)), 2)

        self.positions[key] = {
            "strike": strike,
            "option_type": option_type,
            "entry_price": entry_price,
            "quantity": quantity,
            "sl_price": sl_price,
            "target_price": target_price,
            "max_price": entry_price,
            "trailing_sl": sl_price,
            "entry_time": datetime.now(),
            "status": "OPEN",
        }

        log(f"POSITION OPEN: {strike} {option_type}")
        log(f"   Entry: {entry_price} | SL: {sl_price} | Target: {target_price} | Qty: {quantity}")
        return True

    def update_trailing_sl(self, key, current_price):
        if key not in self.positions:
            return

        current_price = float(current_price or 0)
        pos = self.positions[key]
        profit_pct = (current_price - pos["entry_price"]) / pos["entry_price"]

        if profit_pct >= (TRAIL_LOCK_PCT / 100):
            new_sl = pos["entry_price"] + (current_price - pos["entry_price"]) * (TRAIL_LOCK_PCT / 100)
            new_sl = round(new_sl, 2)
            if new_sl > pos["trailing_sl"]:
                pos["trailing_sl"] = new_sl
                log(f"TRAIL SL: {key} -> {new_sl}")

        if current_price > pos["max_price"]:
            pos["max_price"] = current_price

    def check_exit(self, key, current_price):
        if key not in self.positions:
            return None

        current_price = float(current_price or 0)
        pos = self.positions[key]
        if current_price >= pos["target_price"]:
            return "TARGET"
        if current_price <= pos["sl_price"]:
            return "SL"
        if current_price <= pos["trailing_sl"] and pos["trailing_sl"] > pos["sl_price"]:
            return "TRAIL_SL"
        return None

    def close_position(self, key, reason, exit_price):
        if key not in self.positions:
            return

        exit_price = float(exit_price or 0)
        pos = self.positions[key]
        pnl = round((exit_price - pos["entry_price"]) * pos["quantity"], 2)
        pnl_pct = round((exit_price - pos["entry_price"]) / pos["entry_price"] * 100, 2)

        log(f"POSITION CLOSED: {key}")
        log(f"   Reason: {reason} | Exit: {exit_price} | P&L: Rs {pnl} ({pnl_pct}%)")
        del self.positions[key]

    def force_exit_all(self, current_data):
        log("FORCE EXIT: 3:15 PM - Closing all positions")
        for key in list(self.positions.keys()):
            pos = self.positions[key]
            strike = pos["strike"]
            opt_type = pos["option_type"]
            option_data = current_data.get(strike, {}).get(opt_type)
            if option_data:
                self.close_position(key, "FORCE_EXIT", option_data["price"])
            else:
                log(f"Cannot exit {key} - no price data", "ERROR")

    def get_positions_summary(self):
        if not self.positions:
            return "No open positions"
        summary = []
        for key, pos in self.positions.items():
            summary.append(
                f"{key}: Entry {pos['entry_price']} | "
                f"SL {pos['sl_price']} | Target {pos['target_price']}"
            )
        return " | ".join(summary)


# ==================== DHAN ORDER EXECUTOR ====================
class DhanExecutor:
    def __init__(self):
        self.base_url = DHAN_BASE_URL
        self.headers = get_dhan_headers()

    def is_configured(self):
        return bool(DHAN_CLOUD_CLIENT_ID and self.headers.get("access-token"))

    def get_security_id(self, trading_symbol):
        """
        Dhan requires a securityId to place orders.

        Populate SECURITY_ID_MAP through a secure Dhan Cloud global if you want
        sandbox order placement. Example shape:
        {"NIFTY10JUN2524500CE": "12345"}
        """
        security_map = globals().get("SECURITY_ID_MAP", {})
        return security_map.get(trading_symbol)

    def place_order(self, trading_symbol, security_id, quantity, price=0, order_type="MARKET"):
        if not RUN_LIVE_ORDERS:
            log("Live sandbox order placement disabled; simulating order.", "WARN")
            return {"status": "SIMULATED", "order_id": f"sim_{int(time.time())}"}

        if not self.is_configured():
            log("Dhan credentials are not configured securely; simulating order.", "WARN")
            return {"status": "SIMULATED", "order_id": f"sim_{int(time.time())}"}

        if security_id is None:
            log(f"Security ID not found for {trading_symbol}; simulating order.", "WARN")
            return {"status": "SIMULATED", "order_id": f"sim_{int(time.time())}"}

        payload = {
            "dhanClientId": DHAN_CLOUD_CLIENT_ID,
            "correlationId": f"sc_{int(time.time())}",
            "transactionType": "BUY",
            "exchangeSegment": "NSE_OPT",
            "productType": "MIS",
            "orderType": order_type,
            "validity": "DAY",
            "tradingSymbol": trading_symbol,
            "securityId": str(security_id),
            "quantity": int(quantity),
            "disclosedQuantity": 0,
            "price": float(price) if price > 0 else 0,
            "triggerPrice": 0,
            "afterMarket": False,
            "boProfitValue": 0,
            "boStopLossValue": 0,
        }

        log(f"Placing order: {trading_symbol} Qty:{quantity}")
        response = rate_limited_request(
            requests.post,
            f"{self.base_url}/v2/orders",
            headers=self.headers,
            json=payload,
            timeout=10,
        )
        if response is None:
            return None
        try:
            result = response.json()
        except ValueError:
            result = {"status": "ERROR", "message": response.text[:200]}
        log(f"Order response: {json.dumps(result, default=str)}")
        return result


# ==================== EXPIRY CALCULATOR (TUESDAY) ====================
def get_tuesday_expiry(now=None):
    """Get the current/next Tuesday expiry date."""
    now = now or datetime.now()
    days_until_tuesday = (1 - now.weekday()) % 7
    if days_until_tuesday == 0 and now.time() > EXPIRY_ROLLOVER_TIME:
        days_until_tuesday = 7
    return now + timedelta(days=days_until_tuesday)


def format_expiry_symbol(expiry_date):
    """Format expiry for trading symbol, e.g. 10JUN25."""
    return expiry_date.strftime("%d%b%y").upper()


# ==================== MAIN ALGO ====================
class ShortCoveringAlgo:
    def __init__(self):
        self.nse = NSEOptionFetcher()
        self.ema_calc = OIEMACalculator()
        self.candles = {}
        self.position_mgr = PositionManager()
        self.dhan = DhanExecutor()
        self.active_signals = {}
        self.strikes = []
        self.initialized = False
        self.warmup_count = 0
        self.next_expiry = get_tuesday_expiry()
        self.expiry_symbol = format_expiry_symbol(self.next_expiry)
        log(f"Next Tuesday Expiry: {self.next_expiry.strftime('%d-%b-%Y')} ({self.expiry_symbol})")

    def initialize(self):
        log("=" * 60)
        log("SHORT COVERING ALGO - DHAN SANDBOX")
        log(f"Symbol: {NSE_SYMBOL} | Lot Size: {NIFTY_LOT_SIZE}")
        log(f"Expiry: Every Tuesday | Next: {self.expiry_symbol}")
        log(f"Max Positions: {MAX_POSITIONS} | SL: {SL_PERCENT}% | Target: 1:{TARGET_RR}")
        log(f"Last Entry: {LAST_ENTRY_TIME.strftime('%H:%M')} | Force Exit: {FORCE_EXIT_TIME.strftime('%H:%M')}")
        log("=" * 60)

        data = self.nse.fetch_option_chain()
        if not data:
            log("Failed to fetch initial data", "ERROR")
            return False

        self.strikes = self.nse.get_atm_strikes(data)
        if not self.strikes:
            log("No strikes found!", "ERROR")
            return False

        for strike in self.strikes:
            self.candles[f"{strike}_CE"] = TwoMinuteCandle()
            self.candles[f"{strike}_PE"] = TwoMinuteCandle()

        log(f"Monitoring {len(self.strikes)} strikes: {self.strikes}")
        log("Building EMA history...")
        for idx in range(EMA_PERIOD):
            self.process_tick(build_only=True)
            self.warmup_count = idx + 1
            time.sleep(2)
            if idx % 5 == 0:
                log(f"EMA warmup: {idx + 1}/{EMA_PERIOD}")

        log("EMA ready! Starting main loop...")
        self.initialized = True
        return True

    def process_tick(self, build_only=False):
        data = self.nse.fetch_option_chain()
        if not data:
            return False

        strike_data = self.nse.extract_strike_data(data, self.strikes)
        now = datetime.now()

        if not build_only:
            self.update_positions(strike_data)

        for strike, options in strike_data.items():
            for opt_type in ("CE", "PE"):
                opt_data = options.get(opt_type)
                if not opt_data:
                    continue

                key = f"{strike}_{opt_type}"
                current_oi = opt_data["oi"]
                current_price = opt_data["price"]

                self.ema_calc.add_data(strike, opt_type, current_oi, current_price)
                self.candles[key].add_tick(current_price, current_oi, now)

                if build_only or key in self.position_mgr.positions:
                    continue

                is_short_cover = self.ema_calc.is_short_covering(strike, opt_type, current_oi, current_price)
                if is_short_cover and key not in self.active_signals:
                    ema_val = self.ema_calc.get_current_ema(strike, opt_type)
                    log(f"SHORT COVERING: {strike} {opt_type}")
                    log(f"   OI: {current_oi} | EMA: {ema_val:.0f} | Price: {current_price}")
                    self.active_signals[key] = {
                        "strike": strike,
                        "type": opt_type,
                        "detected_time": now,
                        "detected_price": current_price,
                    }

                if key in self.active_signals:
                    signal = self.active_signals[key]
                    if (now - signal["detected_time"]).total_seconds() > 240:
                        del self.active_signals[key]
                        log(f"Signal expired: {key}")
                        continue

                    if self.candles[key].is_breakout(current_price):
                        prev_high = self.candles[key].get_previous_high()
                        log(f"BREAKOUT: {key} at {current_price}")
                        log(f"   Previous High: {prev_high}")
                        self.execute_trade(strike, opt_type, current_price)
                        del self.active_signals[key]

        return True

    def update_positions(self, strike_data):
        for key in list(self.position_mgr.positions.keys()):
            pos = self.position_mgr.positions[key]
            option_data = strike_data.get(pos["strike"], {}).get(pos["option_type"])
            if option_data:
                current_price = option_data["price"]
                self.position_mgr.update_trailing_sl(key, current_price)
                exit_reason = self.position_mgr.check_exit(key, current_price)
                if exit_reason:
                    self.position_mgr.close_position(key, exit_reason, current_price)

    def execute_trade(self, strike, option_type, entry_price):
        now = datetime.now()
        if now.time() >= LAST_ENTRY_TIME:
            log(f"Entry cutoff reached. Skipping {strike} {option_type}")
            return

        if len(self.position_mgr.positions) >= MAX_POSITIONS:
            log(f"Max positions reached. Skipping {strike} {option_type}")
            return

        trading_symbol = f"{NSE_SYMBOL}{self.expiry_symbol}{strike}{option_type}"
        quantity = NIFTY_LOT_SIZE
        security_id = self.dhan.get_security_id(trading_symbol)

        log(f"EXECUTING: BUY {trading_symbol} @ {entry_price}")
        log(f"   Quantity: {quantity} (1 lot) | Sandbox mode")

        result = self.dhan.place_order(trading_symbol, security_id, quantity, entry_price)
        if result and result.get("status") in {"SUCCESS", "TRANSIT", "PENDING", "SIMULATED"}:
            key = f"{strike}_{option_type}"
            self.position_mgr.add_position(key, strike, option_type, entry_price, quantity)
            log(f"ORDER ACCEPTED: {result.get('order_id') or result.get('orderId')}")
        else:
            log(f"Order rejected or failed: {result}", "ERROR")

    def check_force_exit(self, strike_data):
        now = datetime.now()
        if now.time() >= FORCE_EXIT_TIME:
            if self.position_mgr.positions:
                self.position_mgr.force_exit_all(strike_data)
            return True
        return False

    def print_status(self):
        now = datetime.now()
        log(f"--- Status Update [{now.strftime('%H:%M:%S')}] ---")
        log(f"Active Signals: {len(self.active_signals)}")
        log(f"Open Positions: {len(self.position_mgr.positions)}")
        if self.position_mgr.positions:
            log(f"Positions: {self.position_mgr.get_positions_summary()}")

    def run(self):
        if not self.initialized and not self.initialize():
            log("Initialization failed. Stop and retry later.", "ERROR")
            return

        log("Starting main trading loop...")
        last_status_time = datetime.now()

        while True:
            try:
                now = datetime.now()
                if now.time() < MARKET_OPEN_TIME:
                    market_open = datetime.combine(now.date(), MARKET_OPEN_TIME)
                    wait_sec = max(1, int((market_open - now).total_seconds()))
                    log(f"Waiting for market open... ({wait_sec} seconds)")
                    time.sleep(min(wait_sec, 60))
                    continue

                if now.time() > MARKET_CLOSE_TIME:
                    log("Market closed. Exiting.")
                    break

                self.process_tick()

                if (now - last_status_time).total_seconds() >= 30:
                    self.print_status()
                    last_status_time = now

                data = self.nse.fetch_option_chain()
                if data:
                    strike_data = self.nse.extract_strike_data(data, self.strikes)
                    if self.check_force_exit(strike_data):
                        log("All positions closed. Exiting.")
                        break

                time.sleep(1.5)

            except KeyboardInterrupt:
                log("Stopped by user.")
                break
            except Exception as exc:
                log(f"Error: {exc}", "ERROR")
                time.sleep(2)

        log("Algo stopped.")


# ==================== ENTRY POINT ====================
if __name__ == "__main__":
    algo = ShortCoveringAlgo()
    algo.run()
