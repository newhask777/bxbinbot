import pandas as pd
import time
from datetime import datetime
import numpy as np
import telebot
import os

from pybingx import BingXClient  # ключевая замена

# ---------- Конфигурация (через переменные окружения, без жёсткого кода) ----------
API_KEY = "q1qeUnm2zCdWoT2KYczIEAWhafIWA8zl2noe2H0AcCN4NEmKzHqDdWnIJ910Nvh1zPsalLPpkwQsBsy2EhGeQ"
API_SECRET = "PBVrADYZEzrFxFYWbDgzQobGRVX4zLdQPRfdOB0sd6DdrKHqPERqNE8jVPhMY5PXLAJhxlANyVhPhJL0A"

TELEGRAM_BOT_TOKEN = "8968569374:AAGW76iTBj-dcA6hmQ3EgkO5pwbExNAuijA"
TELEGRAM_CHAT_ID = "5650732610"

bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN)

# Клиент BingX (pybingx)
client = BingXClient(API_KEY, API_SECRET)

# ---------- Параметры торговли ----------
symbol = "SOL-USDT"          # Формат символа BingX: SOL-USDT (а не SOLUSDT)
qty = 0.5                    # Объём ордера (контракты/монеты, должен соответствовать минимальному объёму BingX)

# Параметры EMA (1H)
ema_fast = 25
ema_slow = 50

# Параметры MACD (4H)
macd_fast = 12
macd_slow = 26
macd_signal = 9

# Параметры Supertrend (1H)
st_lookback = 10
st_multiplier = 3

# Процент стоп-лосса
stop_loss_pct = -40.0

position = None
status = None


# ---------- Получение данных ----------
def _normalize_klines(raw):
    """
    Приводит ответ get_klines() к DataFrame с колонками:
    timestamp, open, high, low, close, volume.
    Поддерживает список списков и список словарей.
    """
    if not raw:
        return None

    # Вариант 1: список списков (стандартный ответ API BingX)
    if isinstance(raw[0], (list, tuple)):
        df = pd.DataFrame(raw)
        # В API BingX порядок: openTime, open, high, low, close, volume, ...
        # Берём только первые 6 колонок и переименовываем
        df = df.iloc[:, :6]
        df.columns = ["timestamp", "open", "high", "low", "close", "volume"]

    # Вариант 2: список словарей
    elif isinstance(raw[0], dict):
        df = pd.DataFrame(raw)
        # Ищем колонку со временем: timestamp / time / openTime
        time_col = None
        for candidate in ("timestamp", "time", "openTime", "t"):
            if candidate in df.columns:
                time_col = candidate
                break
        if time_col is None:
            raise ValueError(f"Не найдена колонка времени в ответе: {list(df.columns)}")

        rename_map = {time_col: "timestamp"}
        # Приводим остальные ключи к нижнему регистру
        for col in df.columns:
            low = col.lower()
            if low in ("open", "high", "low", "close", "volume"):
                rename_map[col] = low

        df = df.rename(columns=rename_map)
        df = df[["timestamp", "open", "high", "low", "close", "volume"]]

    else:
        raise TypeError(f"Неожиданный тип элемента в get_klines(): {type(raw[0])}")

    # Приводим timestamp к datetime
    df["timestamp"] = pd.to_datetime(
        df["timestamp"].astype(float).astype(int), unit="ms"
    )
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = df[c].astype(float)

    return df


def get_historical_data(interval="1h", limit=200):
    try:
        raw = client.get_klines(symbol=symbol, interval=interval, limit=limit)
    except Exception as e:
        print(f"Kline fetch error: {e}")
        return None

    if not raw:
        print("Error: No data received from BingX")
        return None

    try:
        return _normalize_klines(raw)
    except Exception as e:
        print(f"Kline normalize error: {e}")
        return None


def get_historical_data_1h():
    return get_historical_data("1h", 200)


def get_historical_data_4h():
    return get_historical_data("4h", 200)


# ---------- Позиция / PnL (адаптация под BingX) ----------
def get_current_position():
    """Возвращает 'LONG' / 'SHORT' / None"""
    try:
        positions = client.get_positions(symbol=symbol)
        if not positions:
            return None
        for pos in positions:
            amt = float(pos.get("positionAmt", 0))
            if amt > 0:
                return "LONG"
            elif amt < 0:
                return "SHORT"
        return None
    except Exception as e:
        print(f"Position check error: {e}")
        return None


def get_unrealized_pnl_percentage():
    """Расчёт процента нереализованной прибыли (приблизительно: unrealizedProfit / notional * 1000)"""
    try:
        positions = client.get_positions(symbol=symbol)
        if not positions:
            return 0.0
        for pos in positions:
            amt = float(pos.get("positionAmt", 0))
            if amt == 0:
                continue

            unrealized = float(pos.get("unrealizedProfit", 0))

            # BingX может не возвращать notional напрямую — оцениваем через объём × markPrice/entryPrice
            notional = abs(float(pos.get("notional", 0)))
            if notional == 0:
                mark_price = float(pos.get("markPrice", pos.get("entryPrice", 0)))
                notional = abs(amt) * mark_price

            if notional > 0:
                return (unrealized / notional) * 1000

        return 0.0
    except Exception as e:
        print(f"PnL error: {e}")
        return 0.0


# ---------- Исполнение сделок (адаптация под BingX) ----------
def execute_trade(signal):
    """
    Открытие позиции: signal = 'BUY' -> LONG, 'SELL' -> SHORT.
    BingX требует явно указывать positionSide.
    """
    global position
    try:
        if signal == "BUY":
            side = "BUY"
            position_side = "LONG"
        else:
            side = "SELL"
            position_side = "SHORT"

        client.place_order(
            symbol=symbol,
            side=side,
            position_side=position_side,
            order_type="MARKET",
            quantity=qty,
        )
        position = "LONG" if signal == "BUY" else "SHORT"
        print(f"{datetime.now()} - {signal} {qty}")
    except Exception as e:
        print(f"Trade error: {e}")


def close_position(signal):
    """
    Закрытие позиции: signal обозначает направление, которым хотим закрыть.
    Например, signal='SELL' используется для закрытия LONG, signal='BUY' — для закрытия SHORT.
    """
    global position
    try:
        if signal == "SELL" and position == "LONG":
            side = "SELL"
            position_side = "LONG"
        elif signal == "BUY" and position == "SHORT":
            side = "BUY"
            position_side = "SHORT"
        else:
            return

        client.place_order(
            symbol=symbol,
            side=side,
            position_side=position_side,
            order_type="MARKET",
            quantity=qty,
            reduce_only=True,
        )
        print(f"{datetime.now()} - CLOSE {position} {qty}")
    except Exception as e:
        print(f"Close position error: {e}")


def take_profit(qty_tp):
    """Частичное закрытие по тейк-профиту, reduceOnly=True"""
    global position
    try:
        if position == "LONG":
            side = "SELL"
            position_side = "LONG"
        elif position == "SHORT":
            side = "BUY"
            position_side = "SHORT"
        else:
            return

        client.place_order(
            symbol=symbol,
            side=side,
            position_side=position_side,
            order_type="MARKET",
            quantity=qty_tp,
            reduce_only=True,
        )
        print(f"{datetime.now()} - TAKE PROFIT {qty_tp}")
    except Exception as e:
        print(f"Take profit error: {e}")


def stop_loss():
    """Полное закрытие по стоп-лоссу, reduceOnly=True"""
    global position, status
    try:
        if position == "LONG":
            side = "SELL"
            position_side = "LONG"
        elif position == "SHORT":
            side = "BUY"
            position_side = "SHORT"
        else:
            return

        client.place_order(
            symbol=symbol,
            side=side,
            position_side=position_side,
            order_type="MARKET",
            quantity=qty,
            reduce_only=True,
        )
        print(f"{datetime.now()} - STOP LOSS {qty}")
        status = None
    except Exception as e:
        print(f"Stop loss error: {e}")


# ---------- Технические индикаторы (не зависят от биржи, без изменений) ----------
def add_ema(df, fast=ema_fast, slow=ema_slow):
    df["ema_fast"] = df["close"].ewm(span=fast, adjust=False).mean()
    df["ema_slow"] = df["close"].ewm(span=slow, adjust=False).mean()
    return df


def check_ema_cross(df):
    if df is None or len(df) < 3:
        return False, False
    prev_fast = df["ema_fast"].iloc[-2]
    prev_slow = df["ema_slow"].iloc[-2]
    curr_fast = df["ema_fast"].iloc[-1]
    curr_slow = df["ema_slow"].iloc[-1]

    cross_up = prev_fast <= prev_slow and curr_fast > curr_slow
    cross_down = prev_fast >= prev_slow and curr_fast < curr_slow
    return cross_up, cross_down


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
    prev_macd = df["MACD"].iloc[-2]
    prev_signal = df["Signal"].iloc[-2]
    curr_macd = df["MACD"].iloc[-1]
    curr_signal = df["Signal"].iloc[-1]

    cross_up = prev_macd <= prev_signal and curr_macd > curr_signal
    cross_down = prev_macd >= prev_signal and curr_macd < curr_signal
    return cross_up, cross_down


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
            if (upper_band.iloc[i] < final_upper.iloc[i - 1]) or (close.iloc[i - 1] > final_upper.iloc[i - 1]):
                final_upper.iloc[i] = upper_band.iloc[i]
            else:
                final_upper.iloc[i] = final_upper.iloc[i - 1]
            if (lower_band.iloc[i] > final_lower.iloc[i - 1]) or (close.iloc[i - 1] < final_lower.iloc[i - 1]):
                final_lower.iloc[i] = lower_band.iloc[i]
            else:
                final_lower.iloc[i] = final_lower.iloc[i - 1]

    supertrend = pd.Series(index=close.index, dtype=float)
    for i in range(len(supertrend)):
        if i == 0:
            supertrend.iloc[i] = final_upper.iloc[i]
        else:
            if supertrend.iloc[i - 1] == final_upper.iloc[i - 1] and close.iloc[i] < final_upper.iloc[i]:
                supertrend.iloc[i] = final_upper.iloc[i]
            elif supertrend.iloc[i - 1] == final_upper.iloc[i - 1] and close.iloc[i] > final_upper.iloc[i]:
                supertrend.iloc[i] = final_lower.iloc[i]
            elif supertrend.iloc[i - 1] == final_lower.iloc[i - 1] and close.iloc[i] > final_lower.iloc[i]:
                supertrend.iloc[i] = final_lower.iloc[i]
            elif supertrend.iloc[i - 1] == final_lower.iloc[i - 1] and close.iloc[i] < final_lower.iloc[i]:
                supertrend.iloc[i] = final_upper.iloc[i]
            else:
                supertrend.iloc[i] = supertrend.iloc[i - 1]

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
    return "GREEN" if df["close"].iloc[-1] > df["supertrend"].iloc[-1] else "RED"


# ---------- Telegram ----------
def send_telegram_alert(df_1h, df_4h, st_1h, macd_state):
    try:
        message = (
            f"📊 *Trade Signal (BingX)*\n"
            f"Time: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"Symbol: *{symbol}*\n"
            f"Position: `{position}`\n"
            f"Price: `{df_1h['close'].iloc[-1]:.5f}`\n"
            f"1H EMA{ema_fast}: `{df_1h['ema_fast'].iloc[-1]:.5f}`\n"
            f"1H EMA{ema_slow}: `{df_1h['ema_slow'].iloc[-1]:.5f}`\n"
            f"1H SuperTrend: `{st_1h}`\n"
            f"4H MACD: `{df_4h['MACD'].iloc[-1]:.5f}`\n"
            f"4H Signal: `{df_4h['Signal'].iloc[-1]:.5f}`\n"
            f"4H MACD state: `{macd_state}`\n"
        )
        bot.send_message(TELEGRAM_CHAT_ID, message, parse_mode="Markdown")
    except Exception as e:
        print(f"Telegram send error: {e}")


def send_telegram_alert_signal(cross):
    try:
        message = (
            f"📊 *Trade Signal (BingX)*\n"
            f"Time: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"Symbol: *{symbol}*\n"
            f"4H MACD state: Cross Signal: `{cross}`\n"
        )
        bot.send_message(TELEGRAM_CHAT_ID, message, parse_mode="Markdown")
    except Exception as e:
        print(f"Telegram send error: {e}")


# ---------- Основной цикл (логика не меняется, адаптированы вызовы BingX) ----------
def main_loop():
    global position, status

    position = get_current_position()
    print(f"Initial position: {position}")

    while True:
        try:
            df_1h = get_historical_data_1h()
            df_4h = get_historical_data_4h()

            if df_1h is None or df_4h is None:
                time.sleep(5)
                continue

            df_1h = add_ema(df_1h, ema_fast, ema_slow)
            cross_up_1h, cross_down_1h = check_ema_cross(df_1h)

            df_1h["supertrend"], df_1h["uptrend"], df_1h["downtrend"] = calculate_supertrend(
                df_1h["high"], df_1h["low"], df_1h["close"], st_lookback, st_multiplier
            )
            st_1h = get_supertrend_direction(df_1h)

            df_4h = calculate_macd(df_4h)
            macd_state = get_macd_state(df_4h)

            macd_cross_up_4h, macd_cross_down_4h = check_macd_cross(df_4h)

            if macd_cross_up_4h:
                send_telegram_alert_signal("MACD CROSS UP")
            elif macd_cross_down_4h:
                send_telegram_alert_signal("MACD CROSS DOWN")

            ema_trend_up = df_1h["ema_fast"].iloc[-2] > df_1h["ema_slow"].iloc[-2]
            ema_trend_down = df_1h["ema_fast"].iloc[-2] < df_1h["ema_slow"].iloc[-2]

            position = get_current_position()
            pnl = get_unrealized_pnl_percentage() or 0.0

            # ====== STOP LOSS ======
            if position == "LONG" and pnl <= stop_loss_pct:
                stop_loss()
                send_telegram_alert(df_1h, df_4h, st_1h, macd_state)
            elif position == "SHORT" and pnl <= stop_loss_pct:
                stop_loss()
                send_telegram_alert(df_1h, df_4h, st_1h, macd_state)

            # ====== LONG ======
            elif (
                position != "LONG"
                and ema_trend_up
                and st_1h == "GREEN"
                and macd_state == "BULL"
            ):
                close_position("SELL")
                execute_trade("BUY")
                status = None
                send_telegram_alert(df_1h, df_4h, st_1h, macd_state)

            elif position == "LONG" and status is None and pnl >= 4.0:
                take_profit(0.3)
                status = "FIRST_TAKE_PROFIT"
            elif position == "LONG" and status == "FIRST_TAKE_PROFIT" and pnl >= 8.0:
                take_profit(0.1)
                status = "SECOND_TAKE_PROFIT"
            elif position == "LONG" and status == "SECOND_TAKE_PROFIT" and pnl >= 12.0:
                take_profit(0.1)
                status = None

            # ====== SHORT ======
            elif (
                position != "SHORT"
                and ema_trend_down
                and st_1h == "RED"
                and macd_state == "BEAR"
            ):
                close_position("BUY")
                execute_trade("SELL")
                status = None
                send_telegram_alert(df_1h, df_4h, st_1h, macd_state)

            elif position == "SHORT" and status is None and pnl >= 4.0:
                take_profit(0.3)
                status = "FIRST_TAKE_PROFIT"
            elif position == "SHORT" and status == "FIRST_TAKE_PROFIT" and pnl >= 8.0:
                take_profit(0.1)
                status = "SECOND_TAKE_PROFIT"
            elif position == "SHORT" and status == "SECOND_TAKE_PROFIT" and pnl >= 12.0:
                take_profit(0.1)
                status = None

            # ====== Вывод состояния ======
            print(f"\n{datetime.now()}")
            print(f"Symbol: {symbol}")
            print(f"Position: {position}")
            print(f"PnL %: {pnl:.2f}")
            print(f"1H cross_up: {cross_up_1h} | cross_down: {cross_down_1h}")
            print(f"1H EMA{ema_fast}: {df_1h['ema_fast'].iloc[-1]:.5f} | EMA{ema_slow}: {df_1h['ema_slow'].iloc[-1]:.5f}")
            print(f"1H SuperTrend: {st_1h}")
            print(f"4H MACD: {df_4h['MACD'].iloc[-1]:.5f} | Signal: {df_4h['Signal'].iloc[-1]:.5f}")
            print(f"4H MACD state: {macd_state}")
            print(f"Last close: {df_1h['close'].iloc[-1]:.5f}")

            time.sleep(5)

        except KeyboardInterrupt:
            print("Strategy stopped by user")
            break
        except Exception as e:
            print(f"Main loop error: {e}")
            time.sleep(1)


if __name__ == "__main__":
    try:
        print("Testing BingX connection...")
        # В pybingx можно использовать get_user_balance() для проверки соединения
        balance = client.get_user_balance()
        print("Balance check successful!")
        main_loop()
    except Exception as e:
        print(f"Init failed: {e}")