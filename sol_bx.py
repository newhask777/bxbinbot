import pandas as pd
from bingx_py import BingXClient, exceptions
import time
from datetime import datetime
import numpy as np
import telebot
from telebot.apihelper import ApiTelegramException

# ---------- BingX API ----------
API_KEY = "q1qeUnm2zCdWoT2KYczIEAWhafIWA8zl2noe2H0AcCN4NEmKzHqDdWnIJ910Nvh1zPsalLPpkwQsBsy2EhGeQ"
API_SECRET = "PBVrADYZEzrFxFYWbDgzQobGRVX4zLdQPRfdOB0sd6DdrKHqPERqNE8jVPhMY5PXLAJhxlANyVhPhJL0A"

# ---------- Telegram ----------
TELEGRAM_BOT_TOKEN = "8968569374:AAGW76iTBj-dcA6hmQ3EgkO5pwbExNAuijA"
TELEGRAM_CHAT_ID = "5650732610"
bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN)

# ---------- Настройки стратегии ----------
symbol = "SOL-USDT"
qty = 0.5
ema_fast, ema_slow = 25, 50
macd_fast, macd_slow, macd_signal = 12, 26, 9
st_lookback, st_multiplier = 10, 3
stop_loss_pct = -40.0

position = None       # 'LONG', 'SHORT' или None
position_id = None    # ID активной позиции
available_amt = 0.0   # доступный для закрытия объём
status = None

# ---------- Кэш и лимиты ----------
KLINES_1H_TTL = 60
KLINES_4H_TTL = 300
LOOP_SLEEP = 10
RATE_LIMIT_BACKOFF_MIN = 30
RATE_LIMIT_BACKOFF_MAX = 600

# ---------- Telegram ----------
TELEGRAM_MIN_INTERVAL = 180
telegram_blocked_until = 0.0
last_telegram_ts = 0.0
last_signal_alert_ts = 0.0
SIGNAL_ALERT_COOLDOWN = 300

DEBUG = False   # True — логировать сырой ответ query_position_data


# ---------- Вспомогательные функции ----------
def to_dict(obj):
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump"):
        try:
            return obj.model_dump(by_alias=True)
        except Exception:
            return obj.model_dump()
    if hasattr(obj, "dict"):
        try:
            return obj.dict(by_alias=True)
        except Exception:
            return obj.dict()
    return getattr(obj, "__dict__", {})


def unwrap_data(resp):
    if resp is None:
        return None
    if hasattr(resp, "data"):
        return resp.data
    if isinstance(resp, dict) and "data" in resp:
        return resp["data"]
    return resp


def safe_float(val, default=0.0):
    try:
        return float(val) if val is not None else default
    except Exception:
        return default


def _find_order_info(data):
    if isinstance(data, dict):
        if "orderId" in data:
            return data.get("orderId"), data.get("executedQty")
        for v in data.values():
            oid, qty = _find_order_info(v)
            if oid:
                return oid, qty
    elif isinstance(data, list):
        for item in data:
            oid, qty = _find_order_info(item)
            if oid:
                return oid, qty
    return None, None


# ---------- Обход бага сериализации OrderRequest ----------
class _RawOrder:
    def __init__(self, payload: dict):
        self._payload = payload

    def model_dump(self, *args, **kwargs):
        return dict(self._payload)

    def dict(self, *args, **kwargs):
        return dict(self._payload)

    def __getattr__(self, item):
        if item in self._payload:
            return self._payload[item]
        parts = item.split("_")
        camel = parts[0] + "".join(p.title() for p in parts[1:])
        if camel in self._payload:
            return self._payload[camel]
        if item in ("reduce_only", "reduceOnly"):
            return False
        if item in ("position_side", "positionSide"):
            return self._payload.get("positionSide", "BOTH")
        raise AttributeError(item)


def _make_order_payload(side, order_type, quantity, position_side, reduce_only=False):
    payload = {
        "symbol": symbol,
        "side": side.upper(),
        "type": order_type.upper(),
        "quantity": float(quantity),
        "positionSide": position_side.upper(),
    }
    if reduce_only:
        payload["reduceOnly"] = "true"
    return payload


# ---------- Telegram ----------
def _send_telegram(text):
    global telegram_blocked_until, last_telegram_ts
    now = time.time()
    if now < telegram_blocked_until:
        return
    if now - last_telegram_ts < TELEGRAM_MIN_INTERVAL:
        return
    try:
        bot.send_message(TELEGRAM_CHAT_ID, text, parse_mode="Markdown")
        last_telegram_ts = time.time()
    except ApiTelegramException as e:
        if e.error_code == 429:
            retry_after = 60
            try:
                retry_after = int(e.result_json.get("parameters", {}).get("retry_after", 60))
            except Exception:
                pass
            telegram_blocked_until = time.time() + retry_after
            print(f"Telegram 429: блокировка на {retry_after} сек.")
        else:
            print(f"Telegram error: {e}")
    except Exception as e:
        print(f"Telegram error: {e}")


def send_telegram_alert(df_1h, df_4h, st_1h, macd_state):
    global last_signal_alert_ts
    now = time.time()
    if now - last_signal_alert_ts < SIGNAL_ALERT_COOLDOWN:
        return
    last_signal_alert_ts = now
    msg = (
        f"📊 *Trade Signal*\n"
        f"Time: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
        f"Symbol: *{symbol}*\n"
        f"Position: `{position}`\n"
        f"Price: `{df_1h['close'].iloc[-1]:.5f}`\n"
        f"1H SuperTrend: `{st_1h}`\n"
        f"4H MACD state: `{macd_state}`\n"
    )
    _send_telegram(msg)


def send_telegram_alert_signal(cross):
    msg = (
        f"📊 *Trade Signal*\n"
        f"Time: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
        f"Symbol: *{symbol}*\n"
        f"4H MACD: `{cross}`\n"
    )
    _send_telegram(msg)


# ---------- Данные ----------
def get_historical_data(client, interval="1h", limit=200):
    resp = client.swap.kline_candlestick_data(symbol=symbol, interval=interval, limit=limit)
    raw = unwrap_data(resp)
    if not raw:
        print("Error: no klines from BingX")
        return None

    first = raw[0]
    if isinstance(first, (list, tuple)):
        cols = ["timestamp", "open", "high", "low", "close", "volume", "close_time", "quote_volume"][:len(first)]
        df = pd.DataFrame(raw, columns=cols)
    else:
        rows = [to_dict(x) for x in raw]
        df = pd.DataFrame(rows)
        rename_map = {"time": "timestamp", "openTime": "timestamp", "open_time": "timestamp"}
        df = df.rename(columns={k: v for k, v in rename_map.items() if k in df.columns})

    if "timestamp" not in df.columns:
        print("Error: timestamp column not found")
        return None

    df["timestamp"] = pd.to_datetime(df["timestamp"].astype(int), unit="ms")
    for c in ["open", "high", "low", "close", "volume"]:
        df[c] = df[c].astype(float)

    df = df.sort_values("timestamp").reset_index(drop=True)
    return df[["timestamp", "open", "high", "low", "close", "volume"]]


# ---------- Позиции / PnL ----------
def get_positions_list(client):
    resp = client.swap.query_position_data(symbol=symbol)
    data = unwrap_data(resp)
    if DEBUG:
        print(f"[DEBUG] query_position_data response: {data}")
    if data is None:
        return []
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return data
    return [data]


def get_current_position(client):
    """
    Возвращает (side, position_id, available_amt).
    Активной считается позиция, у которой positionAmt != 0 и availableAmt > 0.
    """
    try:
        for pos in get_positions_list(client):
            p = to_dict(pos)
            amt = safe_float(p.get("positionAmt", 0))
            avail = safe_float(p.get("availableAmt", 0))
            pid = str(p.get("positionId", "")) or None

            if amt > 0 and avail > 0:
                return "LONG", pid, avail
            elif amt < 0 and avail > 0:
                return "SHORT", pid, avail
            # Если amt != 0, но avail == 0 — позиция «фантомная», игнорируем
        return None, None, 0.0
    except Exception as e:
        print(f"Position check error: {e}")
        return None, None, 0.0


def get_unrealized_pnl_percentage(client):
    try:
        for pos in get_positions_list(client):
            p = to_dict(pos)
            amt = safe_float(p.get("positionAmt", 0))
            if amt == 0:
                continue
            unrealized = safe_float(p.get("unrealizedProfit", p.get("unrealisedProfit", 0)))
            mark_price = safe_float(p.get("markPrice", 0))
            notional = abs(amt) * mark_price
            if notional > 0:
                return (unrealized / notional) * 1000
        return 0.0
    except Exception as e:
        print(f"PnL error: {e}")
        return 0.0


# ---------- Торговля ----------
def _try_place_order(client, payload):
    raw_req = _RawOrder(payload)
    try:
        return client.swap.place_order(raw_req)
    except Exception as e:
        initial = getattr(e, "initial_data", None)
        if initial is not None:
            oid, qty = _find_order_info(initial)
            if oid:
                print(f"✅ Order placed (parsing error ignored). "
                      f"orderId={oid}, executedQty={qty}")
                return initial
        print(f"⚠️ Order exception with initial_data={initial}")
        raise


def _place_order(client, side, order_type="MARKET", quantity=None,
                 position_side=None, reduce_only=False):
    quantity = qty if quantity is None else quantity
    pos_side = (position_side or "BOTH").upper()
    payload = _make_order_payload(side, order_type, quantity, pos_side, reduce_only=reduce_only)
    return _try_place_order(client, payload)


def _close_by_position_id(client, pid):
    """Закрывает позицию по её ID. Возвращает True при успехе."""
    if not pid:
        print("Close: position_id is None, cannot close by ID.")
        return False
    try:
        client.swap.close_position_by_id(pid)
        print(f"{datetime.now()} - Closed position by id={pid}")
        return True
    except Exception as e:
        err = str(e)
        if "101205" in err:
            print(f"Close by id: position already closed ({err})")
            return True  # считаем, что закрыто
        print(f"Close by id error: {err}")
        return False


def execute_trade(client, signal, hedge_mode):
    global position, position_id, available_amt
    try:
        side = "BUY" if signal == "BUY" else "SELL"
        pos_side = "LONG" if signal == "BUY" else "SHORT"
        _place_order(
            client,
            side=side,
            order_type="MARKET",
            quantity=qty,
            position_side=pos_side,
            reduce_only=False
        )
        # Синхронизация после открытия
        position, position_id, available_amt = get_current_position(client)
        print(f"{datetime.now()} - {signal} {qty}")
    except Exception as e:
        print(f"Trade error: {e}")
        position, position_id, available_amt = get_current_position(client)


def close_position(client, signal, hedge_mode):
    global position, position_id, available_amt
    try:
        if signal == "BUY" and position == "SHORT":
            side = "BUY"
        elif signal == "SELL" and position == "LONG":
            side = "SELL"
        else:
            position, position_id, available_amt = get_current_position(client)
            return

        success = _close_by_position_id(client, position_id)
        if not success:
            # fallback: попробовать обычный ордер
            reduce = not hedge_mode
            _place_order(
                client,
                side=side,
                order_type="MARKET",
                quantity=available_amt or qty,
                position_side=position,
                reduce_only=reduce
            )
            print(f"{datetime.now()} - CLOSE (fallback) {position}")
    except Exception as e:
        print(f"Close error: {e}")
    finally:
        position, position_id, available_amt = get_current_position(client)


def take_profit(client, qty_tp, hedge_mode):
    global position, position_id, available_amt
    try:
        if position not in ("LONG", "SHORT"):
            return
        side = "SELL" if position == "LONG" else "BUY"
        # Для частичного закрытия используем ордер
        reduce = not hedge_mode
        _place_order(
            client,
            side=side,
            order_type="MARKET",
            quantity=qty_tp,
            position_side=position,
            reduce_only=reduce
        )
        print(f"{datetime.now()} - TAKE PROFIT {qty_tp}")
    except Exception as e:
        print(f"Take profit error: {e}")
    finally:
        position, position_id, available_amt = get_current_position(client)


def stop_loss(client, hedge_mode):
    global position, position_id, available_amt, status
    try:
        if position not in ("LONG", "SHORT"):
            return
        side = "SELL" if position == "LONG" else "BUY"
        _close_by_position_id(client, position_id)
        status = None
        print(f"{datetime.now()} - STOP LOSS")
    except Exception as e:
        print(f"Stop loss error: {e}")
    finally:
        position, position_id, available_amt = get_current_position(client)


# ---------- EMA (1H) ----------
def add_ema(df, fast=ema_fast, slow=ema_slow):
    df["ema_fast"] = df["close"].ewm(span=fast, adjust=False).mean()
    df["ema_slow"] = df["close"].ewm(span=slow, adjust=False).mean()
    return df


def check_ema_cross(df):
    if df is None or len(df) < 3:
        return False, False
    pf, ps = df["ema_fast"].iloc[-2], df["ema_slow"].iloc[-2]
    cf, cs = df["ema_fast"].iloc[-1], df["ema_slow"].iloc[-1]
    return (pf <= ps and cf > cs), (pf >= ps and cf < cs)


# ---------- MACD (4H) ----------
def calculate_macd(df, fast=macd_fast, slow=macd_slow, signal=macd_signal):
    df["EMA12"] = df["close"].ewm(span=fast, adjust=False).mean()
    df["EMA26"] = df["close"].ewm(span=slow, adjust=False).mean()
    df["MACD"] = df["EMA12"] - df["EMA26"]
    df["Signal"] = df["MACD"].ewm(span=signal, adjust=False).mean()
    df["Hist"] = df["MACD"] - df["Signal"]
    return df


def get_macd_state(df):
    if df is None or len(df) < 2:
        return None
    return "BULL" if df["MACD"].iloc[-1] > df["Signal"].iloc[-1] else "BEAR"


def check_macd_cross(df):
    if df is None or len(df) < 3:
        return False, False
    pm, ps = df["MACD"].iloc[-2], df["Signal"].iloc[-2]
    cm, cs = df["MACD"].iloc[-1], df["Signal"].iloc[-1]
    return (pm <= ps and cm > cs), (pm >= ps and cm < cs)


# ---------- SuperTrend (1H) ----------
def calculate_supertrend(high, low, close, lookback=10, multiplier=3):
    high, low, close = pd.Series(high).astype(float), pd.Series(low).astype(float), pd.Series(close).astype(float)
    tr = pd.concat([high - low, abs(high - close.shift(1)), abs(low - close.shift(1))], axis=1).max(axis=1)
    atr = tr.ewm(span=lookback, adjust=False).mean()
    hl_avg = (high + low) / 2
    upper = hl_avg + multiplier * atr
    lower = hl_avg - multiplier * atr

    fu = pd.Series(index=upper.index, dtype=float)
    fl = pd.Series(index=lower.index, dtype=float)
    for i in range(len(fu)):
        if i == 0:
            fu.iloc[i], fl.iloc[i] = upper.iloc[i], lower.iloc[i]
        else:
            fu.iloc[i] = upper.iloc[i] if (upper.iloc[i] < fu.iloc[i-1] or close.iloc[i-1] > fu.iloc[i-1]) else fu.iloc[i-1]
            fl.iloc[i] = lower.iloc[i] if (lower.iloc[i] > fl.iloc[i-1] or close.iloc[i-1] < fl.iloc[i-1]) else fl.iloc[i-1]

    st = pd.Series(index=close.index, dtype=float)
    for i in range(len(st)):
        if i == 0:
            st.iloc[i] = fu.iloc[i]
        else:
            if st.iloc[i-1] == fu.iloc[i-1] and close.iloc[i] < fu.iloc[i]:
                st.iloc[i] = fu.iloc[i]
            elif st.iloc[i-1] == fu.iloc[i-1] and close.iloc[i] > fu.iloc[i]:
                st.iloc[i] = fl.iloc[i]
            elif st.iloc[i-1] == fl.iloc[i-1] and close.iloc[i] > fl.iloc[i]:
                st.iloc[i] = fl.iloc[i]
            elif st.iloc[i-1] == fl.iloc[i-1] and close.iloc[i] < fl.iloc[i]:
                st.iloc[i] = fu.iloc[i]
            else:
                st.iloc[i] = st.iloc[i-1]

    uptrend = pd.Series(index=st.index, dtype=float)
    downtrend = pd.Series(index=st.index, dtype=float)
    for i in range(len(st)):
        if close.iloc[i] > st.iloc[i]:
            uptrend.iloc[i], downtrend.iloc[i] = st.iloc[i], np.nan
        else:
            uptrend.iloc[i], downtrend.iloc[i] = np.nan, st.iloc[i]
    return st, uptrend, downtrend


def get_supertrend_direction(df):
    return "GREEN" if df["close"].iloc[-1] > df["supertrend"].iloc[-1] else "RED"


# ---------- Основной цикл ----------
def main_loop(client):
    global position, position_id, available_amt, status

    position, position_id, available_amt = get_current_position(client)
    print(f"Initial position: {position} (id={position_id}, available={available_amt})")

    cached_1h = None
    cached_4h = None
    last_1h_ts = 0.0
    last_4h_ts = 0.0
    rate_backoff = RATE_LIMIT_BACKOFF_MIN

    while True:
        try:
            now = time.time()

            if cached_1h is None or (now - last_1h_ts) >= KLINES_1H_TTL:
                cached_1h = get_historical_data(client, "1h", 200)
                last_1h_ts = now
                if cached_1h is None:
                    print("Failed to fetch 1H klines, retrying later...")
                    time.sleep(LOOP_SLEEP)
                    continue

            if cached_4h is None or (now - last_4h_ts) >= KLINES_4H_TTL:
                cached_4h = get_historical_data(client, "4h", 200)
                last_4h_ts = now
                if cached_4h is None:
                    print("Failed to fetch 4H klines, retrying later...")
                    time.sleep(LOOP_SLEEP)
                    continue

            df_1h = cached_1h.copy()
            df_4h = cached_4h.copy()

            df_1h = add_ema(df_1h)
            cross_up_1h, cross_down_1h = check_ema_cross(df_1h)
            df_1h["supertrend"], df_1h["uptrend"], df_1h["downtrend"] = calculate_supertrend(
                df_1h["high"], df_1h["low"], df_1h["close"], st_lookback, st_multiplier
            )
            st_1h = get_supertrend_direction(df_1h)

            df_4h = calculate_macd(df_4h)
            macd_state = get_macd_state(df_4h)
            macd_cross_up, macd_cross_down = check_macd_cross(df_4h)

            if macd_cross_up:
                send_telegram_alert_signal("MACD CROSS UP")
            elif macd_cross_down:
                send_telegram_alert_signal("MACD CROSS DOWN")

            ema_trend_up = df_1h["ema_fast"].iloc[-2] > df_1h["ema_slow"].iloc[-2]
            ema_trend_down = df_1h["ema_fast"].iloc[-2] < df_1h["ema_slow"].iloc[-2]

            # Синхронизация позиции перед принятием решений
            position, position_id, available_amt = get_current_position(client)
            pnl = get_unrealized_pnl_percentage(client) or 0.0

            # ====== STOP LOSS ======
            if position in ("LONG", "SHORT") and pnl <= stop_loss_pct:
                stop_loss(client, hedge_mode=False)
                send_telegram_alert(df_1h, df_4h, st_1h, macd_state)

            # ====== LONG ======
            elif (position != "LONG"
                  and ema_trend_up
                  and st_1h == "GREEN"
                  and macd_state == "BULL"):
                if position is not None:
                    close_position(client, "SELL", hedge_mode=False)
                    position, position_id, available_amt = get_current_position(client)
                if position is None:
                    execute_trade(client, "BUY", hedge_mode=False)
                    status = None
                    send_telegram_alert(df_1h, df_4h, st_1h, macd_state)

            elif position == "LONG" and status is None and pnl >= 4.0:
                take_profit(client, 0.3, hedge_mode=False)
                status = "FIRST_TAKE_PROFIT"
            elif position == "LONG" and status == "FIRST_TAKE_PROFIT" and pnl >= 8.0:
                take_profit(client, 0.1, hedge_mode=False)
                status = "SECOND_TAKE_PROFIT"
            elif position == "LONG" and status == "SECOND_TAKE_PROFIT" and pnl >= 12.0:
                take_profit(client, 0.1, hedge_mode=False)
                status = None

            # ====== SHORT ======
            elif (position != "SHORT"
                  and ema_trend_down
                  and st_1h == "RED"
                  and macd_state == "BEAR"):
                if position is not None:
                    close_position(client, "BUY", hedge_mode=False)
                    position, position_id, available_amt = get_current_position(client)
                if position is None:
                    execute_trade(client, "SELL", hedge_mode=False)
                    status = None
                    send_telegram_alert(df_1h, df_4h, st_1h, macd_state)

            elif position == "SHORT" and status is None and pnl >= 4.0:
                take_profit(client, 0.3, hedge_mode=False)
                status = "FIRST_TAKE_PROFIT"
            elif position == "SHORT" and status == "FIRST_TAKE_PROFIT" and pnl >= 8.0:
                take_profit(client, 0.1, hedge_mode=False)
                status = "SECOND_TAKE_PROFIT"
            elif position == "SHORT" and status == "SECOND_TAKE_PROFIT" and pnl >= 12.0:
                take_profit(client, 0.1, hedge_mode=False)
                status = None

            print(f"\n{datetime.now()} | {symbol} | pos={position} | PnL={pnl:.2f}")
            print(f"1H EMA{ema_fast}={df_1h['ema_fast'].iloc[-1]:.5f} EMA{ema_slow}={df_1h['ema_slow'].iloc[-1]:.5f} ST={st_1h}")
            print(f"4H MACD={df_4h['MACD'].iloc[-1]:.5f} Signal={df_4h['Signal'].iloc[-1]:.5f} state={macd_state}")

            rate_backoff = RATE_LIMIT_BACKOFF_MIN
            time.sleep(LOOP_SLEEP)

        except KeyboardInterrupt:
            print("Stopped by user")
            break
        except Exception as e:
            err = str(e)
            print(f"Main loop error: {err}")
            if "100410" in err or "Too many requests" in err:
                print(f"BingX rate limit: sleeping {rate_backoff} sec...")
                time.sleep(rate_backoff)
                rate_backoff = min(rate_backoff * 2, RATE_LIMIT_BACKOFF_MAX)
            else:
                time.sleep(15)


# ---------- Точка входа ----------
if __name__ == "__main__":
    print("Testing BingX connection...")
    try:
        with BingXClient(
            api_key=API_KEY,
            api_secret=API_SECRET,
            demo_trading=False
        ) as client:
            try:
                balance = client.swap.query_account_data()
                print("Balance check OK:", balance)
            except exceptions.ConversionError as ce:
                print("Warning: Balance conversion error (SDK model mismatch):", ce)
            except Exception as e:
                print("Warning: Balance check failed:", e)

            main_loop(client)
    except exceptions.APIError as e:
        print(f"API error: {e}")
    except Exception as e:
        print(f"Init failed: {e}")