import pandas as pd
from binance.client import Client
import time
from datetime import datetime
import numpy as np
import telebot


# Binance API tokens (Futures)
API_KEY = 'gP40lZgixXTnm3dJu3MmFFykug0WdHqbMNxVsKdnQnICSiQFlJse0td2UDXY2Nx9'
API_SECRET = 'I5ilqdj2hRBDIQaDlNrbEeooAjm8xZMWAejexKpVL9MP0KIp2N4JacRrTWE0rTAU'

# Telegram api tokens
TELEGRAM_BOT_TOKEN = '8968569374:AAGW76iTBj-dcA6hmQ3EgkO5pwbExNAuijA'
TELEGRAM_CHAT_ID = '5650732610'

bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN)

# Binance Futures client
client = Client(API_KEY, API_SECRET)

# Position settings
symbol = 'HYPEUSDT'
qty = 0.5

# EMA params (1H)
ema_fast = 25
ema_slow = 50

# MACD params (4H)
macd_fast = 12
macd_slow = 26
macd_signal = 9

# Supertrend params (1H)
st_lookback = 10
st_multiplier = 3

# Stop loss %
stop_loss_pct = -40.0

# TP-размеры пропорционально qty (как в Bybit: 4/7, 2/7, 1/7 от qty)
tp1_qty = round(qty * 4 / 7, 3)   # ~0.286 при qty=0.5
tp2_qty = round(qty * 2 / 7, 3)   # ~0.143
tp3_qty = round(qty * 1 / 7, 3)   # ~0.071

position = None
status = None
entry_price = None          # цена входа (entryPrice с биржи)
breakeven_active = False    # флаг безубытка после TP2

# --- Анти-вход на "старом" сигнале ---
prev_long_signal  = False
prev_short_signal = False
first_iteration   = True    # на первой итерации — только синхронизация, без входа


# ---------- Данные ----------
def get_historical_data(interval="1h", limit=200):
    raw = client.futures_klines(symbol=symbol, interval=interval, limit=limit)
    if not raw:
        print("Error: No data received from Binance")
        return None
    df = pd.DataFrame(raw, columns=[
        'timestamp', 'open', 'high', 'low', 'close', 'volume',
        'close_time', 'quote_volume', 'trades',
        'taker_buy_base', 'taker_buy_quote', 'ignore'
    ])
    df['timestamp'] = pd.to_datetime(df['timestamp'].astype(int), unit='ms')
    for c in ['open', 'high', 'low', 'close', 'volume']:
        df[c] = df[c].astype(float)
    df = df[['timestamp', 'open', 'high', 'low', 'close', 'volume']]
    return df


def get_historical_data_1h():
    return get_historical_data("1h", 200)


def get_historical_data_4h():
    return get_historical_data("4h", 200)


# ---------- Позиции / PnL ----------
def get_current_position():
    try:
        positions = client.futures_position_information(symbol=symbol)
        for pos in positions:
            amt = float(pos.get("positionAmt", 0))
            if amt > 0:
                return 'LONG'
            elif amt < 0:
                return 'SHORT'
        return None
    except Exception as e:
        print(f"Position check error: {str(e)}")
        return None


def get_position_size():
    """Возвращает остаточный размер открытой позиции (0 если нет)."""
    try:
        positions = client.futures_position_information(symbol=symbol)
        for pos in positions:
            size = abs(float(pos.get("positionAmt", 0)))
            if size > 0:
                return size
        return 0.0
    except Exception as e:
        print(f"Position size error: {e}")
        return 0.0


def get_entry_price():
    """Возвращает entryPrice открытой позиции или None."""
    try:
        positions = client.futures_position_information(symbol=symbol)
        for pos in positions:
            if abs(float(pos.get("positionAmt", 0))) > 0:
                return float(pos.get("entryPrice", 0))
        return None
    except Exception as e:
        print(f"Entry price error: {str(e)}")
        return None


def get_unrealized_pnl_percentage():
    try:
        positions = client.futures_position_information(symbol=symbol)
        for pos in positions:
            amt = float(pos.get("positionAmt", 0))
            if amt == 0:
                continue
            unrealized = float(pos.get("unRealizedProfit", 0))
            notional = abs(float(pos.get("notional", 0)))
            if notional > 0:
                return (unrealized / notional) * 1000
        return 0.0
    except Exception as e:
        print(f"Ошибка: {e}")
        return 0.0


# ---------- Торговля ----------
def execute_trade(signal):
    global position
    try:
        side = "BUY" if signal == 'BUY' else "SELL"
        client.futures_create_order(
            symbol=symbol,
            side=side,
            type="MARKET",
            quantity=qty
        )
        position = 'LONG' if signal == 'BUY' else 'SHORT'
        print(f"{datetime.now()} - {signal} {qty}")
    except Exception as e:
        print(f"Trade error: {str(e)}")


def close_position(signal):
    global position
    try:
        if signal == 'BUY' and position == 'SHORT':
            side = "BUY"
        elif signal == 'SELL' and position == 'LONG':
            side = "SELL"
        else:
            return
        client.futures_create_order(
            symbol=symbol,
            side=side,
            type="MARKET",
            quantity=qty,
            reduceOnly=True
        )
        print(f"{datetime.now()} - CLOSE {position} {qty}")
    except Exception as e:
        print(f"Close position error: {str(e)}")


def take_profit(qty_tp):
    global position
    try:
        if position == 'LONG':
            side = "SELL"
        elif position == 'SHORT':
            side = "BUY"
        else:
            return
        client.futures_create_order(
            symbol=symbol,
            side=side,
            type="MARKET",
            quantity=qty_tp,
            reduceOnly=True
        )
        print(f"{datetime.now()} - TAKE PROFIT {qty_tp} USDT")
    except Exception as e:
        print(f"Take profit error: {str(e)}")


def stop_loss():
    global position, status
    try:
        if position == 'LONG':
            side = "SELL"
        elif position == 'SHORT':
            side = "BUY"
        else:
            return
        client.futures_create_order(
            symbol=symbol,
            side=side,
            type="MARKET",
            quantity=qty,
            reduceOnly=True
        )
        print(f"{datetime.now()} - STOP LOSS {qty} USDT")
        status = None
    except Exception as e:
        print(f"Stop loss error: {str(e)}")


# ---------- EMA (1H) ----------
def add_ema(df, fast=ema_fast, slow=ema_slow):
    df['ema_fast'] = df['close'].ewm(span=fast, adjust=False).mean()
    df['ema_slow'] = df['close'].ewm(span=slow, adjust=False).mean()
    return df


def check_ema_cross(df):
    """Свежее пересечение EMA на последнем баре 1H"""
    if df is None or len(df) < 3:
        return False, False
    prev_fast = df['ema_fast'].iloc[-2]
    prev_slow = df['ema_slow'].iloc[-2]
    curr_fast = df['ema_fast'].iloc[-1]
    curr_slow = df['ema_slow'].iloc[-1]

    cross_up = prev_fast <= prev_slow and curr_fast > curr_slow
    cross_down = prev_fast >= prev_slow and curr_fast < curr_slow
    return cross_up, cross_down


# ---------- MACD (4H) ----------
def calculate_macd(df, fast=macd_fast, slow=macd_slow, signal=macd_signal):
    df['EMA12'] = df['close'].ewm(span=fast, adjust=False).mean()
    df['EMA26'] = df['close'].ewm(span=slow, adjust=False).mean()
    df['MACD'] = df['EMA12'] - df['EMA26']
    df['Signal'] = df['MACD'].ewm(span=signal, adjust=False).mean()
    df['Hist'] = df['MACD'] - df['Signal']
    return df


def get_macd_state(df):
    """BULL если MACD > Signal (бычье), иначе BEAR"""
    if df is None or len(df) < 2:
        return None
    return 'BULL' if df['MACD'].iloc[-1] > df['Signal'].iloc[-1] else 'BEAR'


def check_macd_cross(df):
    """Свежее пересечение MACD на последнем баре 4H"""
    if df is None or len(df) < 3:
        return False, False
    prev_macd = df['MACD'].iloc[-2]
    prev_signal = df['Signal'].iloc[-2]
    curr_macd = df['MACD'].iloc[-1]
    curr_signal = df['Signal'].iloc[-1]

    cross_up = prev_macd <= prev_signal and curr_macd > curr_signal
    cross_down = prev_macd >= prev_signal and curr_macd < curr_signal
    return cross_up, cross_down


# ---------- SuperTrend (1H) ----------
def calculate_supertrend(high, low, close, lookback=10, multiplier=3):
    high = pd.Series(high).astype(float)
    low = pd.Series(low).astype(float)
    close = pd.Series(close).astype(float)

    tr1 = high - low
    tr2 = abs(high - close.shift(1))
    tr3 = abs(low - close.shift(1))
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr = tr.ewm(span=lookback, adjust=False).mean()

    hl_avg = (high + low) / 2
    upper_band = hl_avg + multiplier * atr
    lower_band = hl_avg - multiplier * atr

    final_upper = pd.Series(index=upper_band.index, dtype=float)
    final_lower = pd.Series(index=lower_band.index, dtype=float)

    for i in range(len(final_upper)):
        if i == 0:
            final_upper.iloc[i] = upper_band.iloc[i]
            final_lower.iloc[i] = lower_band.iloc[i]
        else:
            if (upper_band.iloc[i] < final_upper.iloc[i-1]) or (close.iloc[i-1] > final_upper.iloc[i-1]):
                final_upper.iloc[i] = upper_band.iloc[i]
            else:
                final_upper.iloc[i] = final_upper.iloc[i-1]
            if (lower_band.iloc[i] > final_lower.iloc[i-1]) or (close.iloc[i-1] < final_lower.iloc[i-1]):
                final_lower.iloc[i] = lower_band.iloc[i]
            else:
                final_lower.iloc[i] = final_lower.iloc[i-1]

    supertrend = pd.Series(index=close.index, dtype=float)
    for i in range(len(supertrend)):
        if i == 0:
            supertrend.iloc[i] = final_upper.iloc[i]
        else:
            if supertrend.iloc[i-1] == final_upper.iloc[i-1] and close.iloc[i] < final_upper.iloc[i]:
                supertrend.iloc[i] = final_upper.iloc[i]
            elif supertrend.iloc[i-1] == final_upper.iloc[i-1] and close.iloc[i] > final_upper.iloc[i]:
                supertrend.iloc[i] = final_lower.iloc[i]
            elif supertrend.iloc[i-1] == final_lower.iloc[i-1] and close.iloc[i] > final_lower.iloc[i]:
                supertrend.iloc[i] = final_lower.iloc[i]
            elif supertrend.iloc[i-1] == final_lower.iloc[i-1] and close.iloc[i] < final_lower.iloc[i]:
                supertrend.iloc[i] = final_upper.iloc[i]
            else:
                supertrend.iloc[i] = supertrend.iloc[i-1]

    uptrend = pd.Series(index=supertrend.index, dtype=float)
    downtrend = pd.Series(index=supertrend.index, dtype=float)
    for i in range(len(supertrend)):
        if close.iloc[i] > supertrend.iloc[i]:
            uptrend.iloc[i] = supertrend.iloc[i]
            downtrend.iloc[i] = np.nan
        else:
            uptrend.iloc[i] = np.nan
            downtrend.iloc[i] = supertrend.iloc[i]

    return supertrend, uptrend, downtrend


def get_supertrend_direction(df):
    return 'GREEN' if df['close'].iloc[-1] > df['supertrend'].iloc[-1] else 'RED'


# ---------- Telegram ----------
def send_telegram_alert(df_1h, df_4h, st_1h, macd_state):
    try:
        message = (
            f"📊 *Trade Signal*\n"
            f"Time: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"Symbol: *{symbol}*\n"
            f"Position: `{position}`\n"
            f"Entry price: `{entry_price}`\n"
            f"Breakeven active: `{breakeven_active}`\n"
            f"Price: `{df_1h['close'].iloc[-1]:.5f}`\n"
            f"1H EMA{ema_fast}: `{df_1h['ema_fast'].iloc[-1]:.5f}`\n"
            f"1H EMA{ema_slow}: `{df_1h['ema_slow'].iloc[-1]:.5f}`\n"
            f"1H SuperTrend: `{st_1h}`\n"
            f"4H MACD: `{df_4h['MACD'].iloc[-1]:.5f}`\n"
            f"4H Signal: `{df_4h['Signal'].iloc[-1]:.5f}`\n"
            f"4H MACD state: `{macd_state}`\n"
        )
        bot.send_message(TELEGRAM_CHAT_ID, message, parse_mode='Markdown')
    except Exception as e:
        print(f"Telegram send error: {e}")


def send_telegram_alert_signal(cross):
    try:
        message = (
            f"📊 *Trade Signal*\n"
            f"Time: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"Symbol: *{symbol}*\n"
            f"4H MACD state: Cross Signal: `{cross}`\n"
        )
        bot.send_message(TELEGRAM_CHAT_ID, message, parse_mode='Markdown')
    except Exception as e:
        print(f"Telegram send error: {e}")


# ---------- Основной цикл ----------
def main_loop():
    global position, status, entry_price, breakeven_active
    global prev_long_signal, prev_short_signal, first_iteration

    position = get_current_position()
    print(f"Initial position: {position}")

    if position:
        entry_price = get_entry_price()
        print(f"Initial entry price: {entry_price}")

    prev_long_signal  = False
    prev_short_signal = False
    first_iteration   = True

    while True:
        try:
            df_1h = get_historical_data_1h()
            df_4h = get_historical_data_4h()

            if df_1h is None or df_4h is None:
                time.sleep(5)
                continue

            # --- 1H: EMA + SuperTrend ---
            df_1h = add_ema(df_1h, ema_fast, ema_slow)
            cross_up_1h, cross_down_1h = check_ema_cross(df_1h)

            df_1h['supertrend'], df_1h['uptrend'], df_1h['downtrend'] = calculate_supertrend(
                df_1h['high'], df_1h['low'], df_1h['close'], st_lookback, st_multiplier
            )
            st_1h = get_supertrend_direction(df_1h)

            # --- 4H: MACD ---
            df_4h = calculate_macd(df_4h)
            macd_state = get_macd_state(df_4h)  # BULL / BEAR

            macd_cross_up_4h, macd_cross_down_4h = check_macd_cross(df_4h)

            if macd_cross_up_4h:
                send_telegram_alert_signal("MACD CROSS UP")
            elif macd_cross_down_4h:
                send_telegram_alert_signal("MACD CROSS DOWN")

            ema_trend_up   = df_1h['ema_fast'].iloc[-2] > df_1h['ema_slow'].iloc[-2]
            ema_trend_down = df_1h['ema_fast'].iloc[-2] < df_1h['ema_slow'].iloc[-2]

            # --- Текущее состояние сигнала ---
            long_signal  = ema_trend_up   and st_1h == 'GREEN' and macd_state == 'BULL'
            short_signal = ema_trend_down and st_1h == 'RED'   and macd_state == 'BEAR'

            # --- Синхронизация / детект перехода ---
            if first_iteration:
                prev_long_signal  = long_signal
                prev_short_signal = short_signal
                new_long_transition  = long_signal  and macd_cross_up_4h
                new_short_transition = short_signal and macd_cross_down_4h

                if new_long_transition or new_short_transition:
                    print(f"Startup: fresh MACD cross detected -> entry allowed. "
                          f"MACD_CROSS_UP={macd_cross_up_4h} MACD_CROSS_DOWN={macd_cross_down_4h}")
                else:
                    print(f"Startup sync: LONG={long_signal} SHORT={short_signal}. "
                          f"No fresh MACD cross — waiting for a new signal (no entry).")

                first_iteration = False
            else:
                new_long_transition  = long_signal  and not prev_long_signal
                new_short_transition = short_signal and not prev_short_signal
                prev_long_signal  = long_signal
                prev_short_signal = short_signal

            # Обновляем реальную позицию с биржи
            position = get_current_position()

            pnl = get_unrealized_pnl_percentage() or 0.0

            if position and entry_price is None:
                entry_price = get_entry_price()

            # ====== BREAKEVEN STOP (после второго TP) ======
            if breakeven_active and position and entry_price:
                current_price = df_1h['close'].iloc[-1]
                hit_be = (
                    (position == 'LONG'  and current_price <= entry_price) or
                    (position == 'SHORT' and current_price >= entry_price)
                )
                if hit_be:
                    remaining = get_position_size()
                    print(f"{datetime.now()} - BREAKEVEN STOP @ {current_price:.5f} "
                          f"(entry {entry_price:.5f}, remaining {remaining})")
                    if remaining > 0:
                        take_profit(remaining)
                    breakeven_active = False
                    entry_price      = None
                    status           = None
                    send_telegram_alert(df_1h, df_4h, st_1h, macd_state)
                    time.sleep(5)
                    continue

            # ====== STOP LOSS ======
            if position == 'LONG' and pnl <= stop_loss_pct:
                stop_loss()
                breakeven_active = False
                entry_price      = None
                send_telegram_alert(df_1h, df_4h, st_1h, macd_state)
            elif position == 'SHORT' and pnl <= stop_loss_pct:
                stop_loss()
                breakeven_active = False
                entry_price      = None
                send_telegram_alert(df_1h, df_4h, st_1h, macd_state)

            # ====== LONG (вход только по свежему переходу) ======
            elif position != 'LONG' and new_long_transition:
                close_position('SELL')
                execute_trade('BUY')
                status           = None
                breakeven_active = False
                entry_price      = get_entry_price()
                send_telegram_alert(df_1h, df_4h, st_1h, macd_state)

            elif position == 'LONG' and status is None and pnl >= 4.0:
                take_profit(tp1_qty)
                status = 'FIRST_TAKE_PROFIT'
                if entry_price is None:
                    entry_price = get_entry_price()
            elif position == 'LONG' and status == 'FIRST_TAKE_PROFIT' and pnl >= 8.0:
                take_profit(tp2_qty)
                status = 'SECOND_TAKE_PROFIT'
                if entry_price is None:
                    entry_price = get_entry_price()
                breakeven_active = True
            elif position == 'LONG' and status == 'SECOND_TAKE_PROFIT' and pnl >= 12.0:
                take_profit(tp3_qty)
                status           = None
                breakeven_active = False
                entry_price      = None

            # ====== SHORT (вход только по свежему переходу) ======
            elif position != 'SHORT' and new_short_transition:
                close_position('BUY')
                execute_trade('SELL')
                status           = None
                breakeven_active = False
                entry_price      = get_entry_price()
                send_telegram_alert(df_1h, df_4h, st_1h, macd_state)

            elif position == 'SHORT' and status is None and pnl >= 4.0:
                take_profit(tp1_qty)
                status = 'FIRST_TAKE_PROFIT'
                if entry_price is None:
                    entry_price = get_entry_price()
            elif position == 'SHORT' and status == 'FIRST_TAKE_PROFIT' and pnl >= 8.0:
                take_profit(tp2_qty)
                status = 'SECOND_TAKE_PROFIT'
                if entry_price is None:
                    entry_price = get_entry_price()
                breakeven_active = True
            elif position == 'SHORT' and status == 'SECOND_TAKE_PROFIT' and pnl >= 12.0:
                take_profit(tp3_qty)
                status           = None
                breakeven_active = False
                entry_price      = None

            # ====== Вывод состояния ======
            print(f"\n{datetime.now()}")
            print(f"Symbol: {symbol}")
            print(f"Position: {position}")
            print(f"Entry price: {entry_price}")
            print(f"Breakeven active: {breakeven_active}")
            print(f"PnL %: {pnl:.2f}")
            print(f"1H EMA{ema_fast}: {df_1h['ema_fast'].iloc[-1]:.5f} | EMA{ema_slow}: {df_1h['ema_slow'].iloc[-1]:.5f}")
            print(f"1H SuperTrend: {st_1h}")
            print(f"4H MACD: {df_4h['MACD'].iloc[-1]:.5f} | Signal: {df_4h['Signal'].iloc[-1]:.5f}")
            print(f"4H MACD state: {macd_state}")
            print(f"4H MACD cross: UP={macd_cross_up_4h} DOWN={macd_cross_down_4h}")
            print(f"Signal now: LONG={long_signal} SHORT={short_signal} "
                  f"| New: LONG={new_long_transition} SHORT={new_short_transition}")
            print(f"Last close: {df_1h['close'].iloc[-1]:.5f}")

            time.sleep(5)

        except KeyboardInterrupt:
            print("Strategy stopped by user")
            break
        except Exception as e:
            print(f"Main loop error: {str(e)}")
            time.sleep(1)


if __name__ == "__main__":
    try:
        print("Testing connection...")
        account = client.futures_account()
        print("Balance check successful!")
        balances = client.futures_account_balance()
        usdt = [b for b in balances if b.get("asset") == "USDT"]
        print("Available USDT:", usdt)
        main_loop()
    except Exception as e:
        print(f"Init failed: {str(e)}")