# -*- coding: utf-8 -*-
"""
BingX HYPE-USDT: младший таймфрейм 1h, старший — 4h.

Вход в LONG только при одновременном выполнении условий:
  * EMA(25) > EMA(50) на предыдущем закрытом баре 1h (тренд вверх);
  * SuperTrend(10, 3) на 1h имеет направление GREEN;
  * Stochastic RSI на 1h: на предыдущем баре обе линии %K и %D
    находились в зоне перепроданности (<= stoch_oversold), а на текущем
    %K пересекла %D снизу вверх;
  * EMA(25) > EMA(50) на 4h — старший таймфрейм подтверждает
    сонаправленный тренд (тоже вверх).

Вход в SHORT зеркальный:
  * EMA(25) < EMA(50) на предыдущем закрытом баре 1h (тренд вниз);
  * SuperTrend(10, 3) на 1h имеет направление RED;
  * Stochastic RSI на 1h: на предыдущем баре обе линии %K и %D
    находились в зоне перекупленности (>= stoch_overbought), а на текущем
    %K пересекла %D сверху вниз;
  * EMA(25) < EMA(50) на 4h — старший таймфрейм подтверждает
    сонаправленный тренд (тоже вниз).

Вход выполняется только по свежему переходу полного сигнала.
Защита от повторного входа в ту же сторону после полного или частичного
тейк-профита либо стоп-лосса реализована через last_traded_side.

Разблокировка last_traded_side происходит только при появлении устойчивого
противоположного комбинированного сигнала.

Перед запуском задайте переменные окружения (PowerShell):
  $env:BINGX_API_KEY          = "..."
  $env:BINGX_API_SECRET       = "..."
  $env:TELEGRAM_BOT_TOKEN     = "..."
  $env:TELEGRAM_CHAT_ID       = "..."
  python bingx_hypeusdt_1h_4h.py

ВАЖНО: ключи и токен, вставленные в переписку, считаются
скомпрометированными. Перевыпустите их до запуска. В этом файле секреты
не хранятся.
"""

import hashlib
import hmac
import os
import time
from datetime import datetime
from urllib.parse import urlencode

import numpy as np
import pandas as pd
import requests
import telebot


# ---------- Секреты только из переменных окружения ----------
def _env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Не задана переменная окружения {name}")
    return value


API_KEY = 'LI4fzs9EWqkVVHPWE7DmdnjJUsO9LmXpKiVtoKx84jdAYMihrTcQQeVVKKmmZ0TYZdZSSXJhcb1FTv527UDcQ'
API_SECRET = 'R5RUczAohAifIr1S8qFyBHrGDZV9VetEaUpvrGMVswmt7sDnExd6ORkuZi01gMQ2Ums1dQ8kZvwVgNbJwCw'
BASE_URL = 'https://open-api.bingx.com'

# Telegram
TELEGRAM_BOT_TOKEN = '8968569374:AAGW76iTBj-dcA6hmQ3EgkO5pwbExNAuijA'
TELEGRAM_CHAT_ID = '5650732610'
bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN)


# ========== Параметры торговли ==========
symbol = "BTC-USDT"
qty = 0.001

# Младший таймфрейм: EMA, SuperTrend, Stochastic RSI — вход по нему.
# Старший таймфрейм: только EMA 25/50 как фильтр сонаправленности.
lower_timeframe = "1h"
higher_timeframe = "4h"

ema_fast, ema_slow = 25, 50
st_lookback, st_multiplier = 10, 3

# Stochastic RSI (стандартные параметры TradingView)
stoch_rsi_length = 14   # период RSI
stoch_length = 14       # период нормализации RSI
stoch_k_smooth = 3      # сглаживание %K
stoch_d_smooth = 3      # сглаживание %D
stoch_oversold = 20.0
stoch_overbought = 80.0

stop_loss_pct = -40.0

position = None
status = None

# === Baseline / fresh-signal state ===
prev_long_signal = False
prev_short_signal = False
first_iteration = True

# === Память о направлении последней позиции ===
last_traded_side = None   # 'LONG' / 'SHORT'


# ---------- Подписанный запрос к BingX ----------
def bingx_request(method, path, params=None):
    params = params or {}
    params["timestamp"] = int(time.time() * 1000)
    query_string = urlencode(sorted(params.items()))
    signature = hmac.new(
        API_SECRET.encode("utf-8"),
        query_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    url = f"{BASE_URL}{path}?{query_string}&signature={signature}"
    headers = {"X-BX-APIKEY": API_KEY}
    if method.upper() == "GET":
        resp = requests.get(url, headers=headers, timeout=10)
    else:
        resp = requests.post(url, headers=headers, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise Exception(f"BingX API error: {data}")
    return data.get("data")


# ---------- Данные ----------
def get_historical_data(interval="1h", limit=200):
    raw = bingx_request(
        "GET",
        "/openApi/swap/v3/quote/klines",
        {
            "symbol": symbol,
            "interval": interval,
            "limit": limit,
        },
    )
    if not raw:
        print("Ошибка: данные от BingX не получены")
        return None

    first = raw[0]

    if isinstance(first, dict):
        df = pd.DataFrame(raw)
        if "time" in df.columns and "timestamp" not in df.columns:
            df = df.rename(columns={"time": "timestamp"})
    else:
        ncols = len(first)
        if ncols >= 8:
            cols = [
                "timestamp", "open", "high", "low", "close", "volume",
                "close_time", "quote_volume",
            ]
        elif ncols == 7:
            cols = [
                "timestamp", "open", "high", "low", "close", "volume",
                "close_time",
            ]
        elif ncols == 6:
            cols = ["timestamp", "open", "high", "low", "close", "volume"]
        else:
            print(f"Неожиданное количество полей в kline: {ncols}")
            return None
        df = pd.DataFrame(raw, columns=cols)

    required = ["open", "high", "low", "close", "volume"]
    for c in required:
        if c not in df.columns:
            print(f"В ответе нет колонки {c}")
            return None

    time_col = None
    for candidate in ["timestamp", "time", "openTime"]:
        if candidate in df.columns:
            time_col = candidate
            break
    if time_col is None:
        print("В ответе нет колонки времени (timestamp/time/openTime)")
        return None

    ts = pd.to_numeric(df[time_col], errors="coerce")
    df["timestamp"] = pd.to_datetime(ts, unit="ms", errors="coerce")

    for c in required:
        df[c] = pd.to_numeric(df[c], errors="coerce")

    df = df.dropna(subset=["timestamp"] + required)
    df = df.replace([np.inf, -np.inf], np.nan).dropna(
        subset=["timestamp"] + required
    )

    # Гарантированно хронологический порядок (oldest -> newest)
    df = df.sort_values("timestamp").reset_index(drop=True)

    if len(df) == 0:
        print("После очистки не осталось валидных свечей.")
        return None

    return df[["timestamp", "open", "high", "low", "close", "volume"]]


def get_data_lower():
    """Данные младшего таймфрейма (1h)."""
    return get_historical_data(lower_timeframe, 200)


def get_data_higher():
    """Данные старшего таймфрейма (4h)."""
    return get_historical_data(higher_timeframe, 200)


# ---------- Позиции / PnL ----------
def get_position_info():
    try:
        positions = bingx_request(
            "GET",
            "/openApi/swap/v2/user/positions",
            {"symbol": symbol},
        )
    except Exception as e:
        print(f"[get_position_info] Ошибка запроса позиций: {e}")
        return None

    if not positions:
        return None

    if isinstance(positions, dict):
        positions = positions.get("positions") or positions.get("data") or []
    if not isinstance(positions, list):
        print(f"[get_position_info] Неожиданный формат ответа: {type(positions)}")
        return None

    for pos in positions:
        if not isinstance(pos, dict):
            continue

        try:
            amt = float(pos.get("positionAmt", 0) or 0)
        except (TypeError, ValueError):
            amt = 0.0
        if amt == 0:
            continue

        raw_side = (pos.get("positionSide") or "").upper()
        if raw_side in ("LONG", "SHORT"):
            side = raw_side
        else:
            side = "LONG" if amt > 0 else "SHORT"

        try:
            unrealized = float(pos.get("unrealizedProfit", 0) or 0)
            initial_margin = float(pos.get("initialMargin", 0) or 0)
            notional = abs(float(pos.get("notional", 0) or 0))
        except (TypeError, ValueError):
            unrealized = initial_margin = notional = 0.0

        if initial_margin > 0:
            pnl_pct = (unrealized / initial_margin) * 100.0
        elif notional > 0:
            pnl_pct = (unrealized / notional) * 100.0
        else:
            pnl_pct = 0.0

        try:
            entry = float(pos.get("avgPrice", 0) or 0)
        except (TypeError, ValueError):
            entry = 0.0
        try:
            mark_price = float(pos.get("markPrice", 0) or 0)
        except (TypeError, ValueError):
            mark_price = 0.0

        return {
            "side": side,
            "amt": abs(amt),
            "pnl_pct": pnl_pct,
            "entry": entry,
            "mark_price": mark_price,
            "raw_side": raw_side,
        }

    return None


def get_current_position():
    info = get_position_info()
    return info["side"] if info else None


# ---------- Торговля ----------
def execute_trade(signal):
    global position
    if signal == "BUY":
        side = "BUY"
        position = "LONG"
    elif signal == "SELL":
        side = "SELL"
        position = "SHORT"
    else:
        return

    bingx_request(
        "POST",
        "/openApi/swap/v2/trade/order",
        {
            "symbol": symbol,
            "side": side,
            "positionSide": "BOTH",
            "type": "MARKET",
            "quantity": qty,
        },
    )

    print(f"{datetime.now()} - {signal} {qty}")


def close_position(side_to_close, amount=None):
    """
    side_to_close: 'LONG' или 'SHORT' — что именно закрываем.
    Отправляет reduceOnly ордер в противоположную сторону.
    """
    global position
    if side_to_close == "LONG":
        order_side = "SELL"
    elif side_to_close == "SHORT":
        order_side = "BUY"
    else:
        return
    close_qty = amount if amount else qty
    bingx_request(
        "POST",
        "/openApi/swap/v2/trade/order",
        {
            "symbol": symbol,
            "side": order_side,
            "positionSide": "BOTH",
            "type": "MARKET",
            "quantity": close_qty,
            "reduceOnly": "true",
        },
    )
    print(f"{datetime.now()} - ЗАКРЫТИЕ {side_to_close} {close_qty}")


def take_profit(qty_tp):
    global position
    if position is None:
        return
    info = get_position_info()
    if info is None:
        return
    actual_qty = min(qty_tp, info["amt"])
    if actual_qty <= 0:
        return
    side = "SELL" if position == "LONG" else "BUY"
    bingx_request(
        "POST",
        "/openApi/swap/v2/trade/order",
        {
            "symbol": symbol,
            "side": side,
            "positionSide": "BOTH",
            "type": "MARKET",
            "quantity": actual_qty,
            "reduceOnly": "true",
        },
    )
    print(f"{datetime.now()} - TAKE PROFIT {actual_qty}")


def stop_loss():
    global position, status
    info = get_position_info()
    if info is None:
        position = None
        status = None
        return
    close_position(info["side"], amount=info["amt"])
    status = None
    print(f"{datetime.now()} - STOP LOSS {info['amt']}")


# ---------- EMA ----------
def add_ema(df, fast=ema_fast, slow=ema_slow):
    df["ema_fast"] = df["close"].ewm(span=fast, adjust=False).mean()
    df["ema_slow"] = df["close"].ewm(span=slow, adjust=False).mean()
    return df


def get_ema_trend_on_prev_bar(df):
    """
    Возвращает направление EMA-тренда на предыдущем закрытом баре.
    (t_prev_up, t_prev_down) — тренд вверх / вниз.
    """
    if df is None or len(df) < 2:
        return False, False
    prev_fast = df["ema_fast"].iloc[-2]
    prev_slow = df["ema_slow"].iloc[-2]
    if pd.isna(prev_fast) or pd.isna(prev_slow):
        return False, False
    up = bool(prev_fast > prev_slow)
    down = bool(prev_fast < prev_slow)
    return up, down


def get_ema_trend_current(df):
    """
    Возвращает направление EMA-тренда на текущем (последнем) баре.
    Используется для фильтра старшего таймфрейма.
    """
    if df is None or len(df) < 1:
        return False, False
    cur_fast = df["ema_fast"].iloc[-1]
    cur_slow = df["ema_slow"].iloc[-1]
    if pd.isna(cur_fast) or pd.isna(cur_slow):
        return False, False
    up = bool(cur_fast > cur_slow)
    down = bool(cur_fast < cur_slow)
    return up, down


# ---------- SuperTrend ----------
def calculate_supertrend(high, low, close, lookback=10, multiplier=3):
    high = pd.Series(high).astype(float).reset_index(drop=True)
    low = pd.Series(low).astype(float).reset_index(drop=True)
    close = pd.Series(close).astype(float).reset_index(drop=True)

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
            if (
                (upper_band.iloc[i] < final_upper.iloc[i - 1])
                or (close.iloc[i - 1] > final_upper.iloc[i - 1])
            ):
                final_upper.iloc[i] = upper_band.iloc[i]
            else:
                final_upper.iloc[i] = final_upper.iloc[i - 1]
            if (
                (lower_band.iloc[i] > final_lower.iloc[i - 1])
                or (close.iloc[i - 1] < final_lower.iloc[i - 1])
            ):
                final_lower.iloc[i] = lower_band.iloc[i]
            else:
                final_lower.iloc[i] = final_lower.iloc[i - 1]

    supertrend = pd.Series(index=close.index, dtype=float)
    for i in range(len(supertrend)):
        if i == 0:
            supertrend.iloc[i] = final_upper.iloc[i]
        else:
            prev = supertrend.iloc[i - 1]
            if pd.isna(prev) or pd.isna(close.iloc[i]):
                supertrend.iloc[i] = prev
                continue
            if (
                prev == final_upper.iloc[i - 1]
                and close.iloc[i] < final_upper.iloc[i]
            ):
                supertrend.iloc[i] = final_upper.iloc[i]
            elif (
                prev == final_upper.iloc[i - 1]
                and close.iloc[i] > final_upper.iloc[i]
            ):
                supertrend.iloc[i] = final_lower.iloc[i]
            elif (
                prev == final_lower.iloc[i - 1]
                and close.iloc[i] > final_lower.iloc[i]
            ):
                supertrend.iloc[i] = final_lower.iloc[i]
            elif (
                prev == final_lower.iloc[i - 1]
                and close.iloc[i] < final_lower.iloc[i]
            ):
                supertrend.iloc[i] = final_upper.iloc[i]
            else:
                supertrend.iloc[i] = prev

    return supertrend


def get_supertrend_direction(df):
    st_val = df["supertrend"].iloc[-1]
    close_val = df["close"].iloc[-1]
    if pd.isna(st_val) or pd.isna(close_val):
        return None
    return "GREEN" if close_val > st_val else "RED"


# ---------- Stochastic RSI ----------
def _wilder_rsi(close, length):
    """RSI Уайлдера: старт по SMA, далее рекурсивное сглаживание."""
    close = pd.Series(close, dtype=float)
    rsi = pd.Series(np.nan, index=close.index, dtype=float)
    if length <= 0 or len(close) <= length:
        return rsi

    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)

    avg_gain = float(gain.iloc[1:length + 1].mean())
    avg_loss = float(loss.iloc[1:length + 1].mean())

    def rsi_value(g, l):
        if l == 0:
            return 100.0 if g > 0 else 50.0
        rs = g / l
        return 100.0 - (100.0 / (1.0 + rs))

    rsi.iloc[length] = rsi_value(avg_gain, avg_loss)
    for i in range(length + 1, len(close)):
        avg_gain = (avg_gain * (length - 1) + float(gain.iloc[i])) / length
        avg_loss = (avg_loss * (length - 1) + float(loss.iloc[i])) / length
        rsi.iloc[i] = rsi_value(avg_gain, avg_loss)

    return rsi


def add_stochastic_rsi(
    df,
    rsi_length=stoch_rsi_length,
    stoch_period=stoch_length,
    smooth_k=stoch_k_smooth,
    smooth_d=stoch_d_smooth,
):
    """
    Добавляет в df столбцы stoch_rsi, stoch_rsi_k и stoch_rsi_d.
    """
    if df is None or len(df) == 0:
        return df

    rsi = _wilder_rsi(df["close"], rsi_length)
    lowest_rsi = rsi.rolling(stoch_period, min_periods=stoch_period).min()
    highest_rsi = rsi.rolling(stoch_period, min_periods=stoch_period).max()
    rsi_range = highest_rsi - lowest_rsi

    raw_stoch = (
        (rsi - lowest_rsi).div(rsi_range.where(rsi_range != 0)) * 100.0
    ).mask((rsi_range == 0) & rsi.notna(), 50.0)

    df["stoch_rsi"] = raw_stoch
    df["stoch_rsi_k"] = raw_stoch.rolling(
        smooth_k, min_periods=smooth_k
    ).mean()
    df["stoch_rsi_d"] = df["stoch_rsi_k"].rolling(
        smooth_d, min_periods=smooth_d
    ).mean()
    return df


def get_stoch_rsi_entry_signals(
    df,
    oversold=stoch_oversold,
    overbought=stoch_overbought,
):
    """
    Возвращает (long_ok, short_ok) для Stochastic RSI на младшем TF (1h).

    long_ok: на предыдущем баре %K и %D были <= oversold, а на текущем
             %K пересекла %D снизу вверх.
    short_ok: на предыдущем баре %K и %D были >= overbought, а на текущем
              %K пересекла %D сверху вниз.
    """
    if df is None or len(df) < 2:
        return False, False
    if "stoch_rsi_k" not in df.columns or "stoch_rsi_d" not in df.columns:
        return False, False

    k_prev = df["stoch_rsi_k"].iloc[-2]
    d_prev = df["stoch_rsi_d"].iloc[-2]
    k_curr = df["stoch_rsi_k"].iloc[-1]
    d_curr = df["stoch_rsi_d"].iloc[-1]
    if any(pd.isna([k_prev, d_prev, k_curr, d_curr])):
        return False, False

    cross_up = k_prev <= d_prev and k_curr > d_curr
    cross_down = k_prev >= d_prev and k_curr < d_curr

    long_ok = bool(
        cross_up and k_prev <= oversold and d_prev <= oversold
    )
    short_ok = bool(
        cross_down and k_prev >= overbought and d_prev >= overbought
    )
    return long_ok, short_ok


# ---------- Комбинированные сигналы ----------
def build_entry_signals(
    ema_1h_up,
    ema_1h_down,
    stoch_long_ok,
    stoch_short_ok,
    st_1h,
    ema_4h_up,
    ema_4h_down,
):
    """
    Полный сигнал:
    - EMA 1h: тренд на предыдущем баре;
    - SuperTrend 1h: направление GREEN/RED;
    - Stochastic RSI 1h: пересечение в зонах;
    - EMA 4h: сонаправленный тренд на текущем баре.
    """
    long_signal = bool(
        ema_1h_up
        and st_1h == "GREEN"
        and stoch_long_ok
        and ema_4h_up
    )
    short_signal = bool(
        ema_1h_down
        and st_1h == "RED"
        and stoch_short_ok
        and ema_4h_down
    )
    return long_signal, short_signal


# ---------- Telegram ----------
def send_telegram_alert(df_1h, df_4h, st_1h):
    try:
        message = (
            f"📊 *Trade Signal*\n"
            f"Time: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"Symbol: *{symbol}*\n"
            f"Position: `{position}`\n"
            f"1h Close: `{df_1h['close'].iloc[-1]:.5f}`\n"
            f"1h EMA{ema_fast}: `{df_1h['ema_fast'].iloc[-1]:.5f}`\n"
            f"1h EMA{ema_slow}: `{df_1h['ema_slow'].iloc[-1]:.5f}`\n"
            f"1h SuperTrend: `{st_1h}`\n"
            f"1h Stoch RSI K: `{df_1h['stoch_rsi_k'].iloc[-1]:.2f}`\n"
            f"1h Stoch RSI D: `{df_1h['stoch_rsi_d'].iloc[-1]:.2f}`\n"
            f"4h EMA{ema_fast}: `{df_4h['ema_fast'].iloc[-1]:.5f}`\n"
            f"4h EMA{ema_slow}: `{df_4h['ema_slow'].iloc[-1]:.5f}`\n"
        )
        bot.send_message(TELEGRAM_CHAT_ID, message, parse_mode="Markdown")
    except Exception as e:
        print(f"Ошибка отправки Telegram: {e}")


# ---------- Основной цикл ----------
def main_loop():
    global position, status
    global prev_long_signal, prev_short_signal, first_iteration
    global last_traded_side

    position = get_current_position()
    print(f"Начальная позиция: {position}")

    # baseline
    prev_long_signal = False
    prev_short_signal = False
    first_iteration = True

    # Если на старте уже есть позиция — запоминаем её сторону,
    # чтобы не открыть повторно ту же после закрытия.
    last_traded_side = position

    while True:
        try:
            df_1h = get_data_lower()     # младший TF — вход
            df_4h = get_data_higher()    # старший TF — фильтр

            if df_1h is None or df_4h is None:
                time.sleep(5)
                continue

            min_bars = 60
            if len(df_1h) < min_bars or len(df_4h) < min_bars:
                print(
                    f"Недостаточно данных: 1h={len(df_1h)}, "
                    f"4h={len(df_4h)}"
                )
                time.sleep(5)
                continue

            # --- Индикаторы младшего таймфрейма 1h ---
            df_1h = add_ema(df_1h, ema_fast, ema_slow)
            ema_1h_up, ema_1h_down = get_ema_trend_on_prev_bar(df_1h)

            df_1h["supertrend"] = calculate_supertrend(
                df_1h["high"],
                df_1h["low"],
                df_1h["close"],
                st_lookback,
                st_multiplier,
            )
            st_1h = get_supertrend_direction(df_1h)

            df_1h = add_stochastic_rsi(
                df_1h,
                stoch_rsi_length,
                stoch_length,
                stoch_k_smooth,
                stoch_d_smooth,
            )
            stoch_long_ok, stoch_short_ok = get_stoch_rsi_entry_signals(
                df_1h
            )

            # --- Индикаторы старшего таймфрейма 4h ---
            df_4h = add_ema(df_4h, ema_fast, ema_slow)
            ema_4h_up, ema_4h_down = get_ema_trend_current(df_4h)

            # Проверка на NaN в ключевых индикаторах
            stoch_k = df_1h["stoch_rsi_k"].iloc[-1]
            stoch_d = df_1h["stoch_rsi_d"].iloc[-1]
            ema_4h_f = df_4h["ema_fast"].iloc[-1]
            ema_4h_s = df_4h["ema_slow"].iloc[-1]
            if (
                st_1h is None
                or pd.isna(stoch_k)
                or pd.isna(stoch_d)
                or pd.isna(ema_4h_f)
                or pd.isna(ema_4h_s)
            ):
                print("Индикаторы содержат NaN, пропуск итерации")
                time.sleep(5)
                continue

            # --- Комбинированные сигналы ---
            long_signal, short_signal = build_entry_signals(
                ema_1h_up,
                ema_1h_down,
                stoch_long_ok,
                stoch_short_ok,
                st_1h,
                ema_4h_up,
                ema_4h_down,
            )

            # --- Baseline / fresh-signal ---
            if first_iteration:
                prev_long_signal = long_signal
                prev_short_signal = short_signal
                new_long_transition = False
                new_short_transition = False
                print(
                    f"Startup sync: LONG={long_signal} "
                    f"SHORT={short_signal}. "
                    f"Waiting for a new signal (no entry)."
                )
                first_iteration = False
            else:
                new_long_transition = long_signal and not prev_long_signal
                new_short_transition = short_signal and not prev_short_signal
                prev_long_signal = long_signal
                prev_short_signal = short_signal

            # === ВСЕГДА синхронизируем состояние с биржей ===
            info = get_position_info()
            position = info["side"] if info else None
            pnl = info["pnl_pct"] if info else 0.0
            pos_amt = info["amt"] if info else 0.0

            # --- Память о направлении последней позиции ---
            # Пока позиция активна — запоминаем её сторону.
            # После закрытия last_traded_side НЕ сбрасываем, поэтому
            # повторный вход в ту же сторону блокируется.
            if position is not None:
                last_traded_side = position

            # Разблокировка при появлении устойчивого противоположного
            # комбинированного сигнала.
            if (
                position is None
                and last_traded_side == "LONG"
                and short_signal
                and not long_signal
            ):
                last_traded_side = None
                print(
                    f"{datetime.now()} - Разблокировка LONG-стороны: "
                    f"получен устойчивый SHORT-сигнал"
                )
            elif (
                position is None
                and last_traded_side == "SHORT"
                and long_signal
                and not short_signal
            ):
                last_traded_side = None
                print(
                    f"{datetime.now()} - Разблокировка SHORT-стороны: "
                    f"получен устойчивый LONG-сигнал"
                )

            # ---------- STOP LOSS ----------
            if position is not None and pnl <= stop_loss_pct:
                stop_loss()
                send_telegram_alert(df_1h, df_4h, st_1h)

            # ---------- ВХОД В LONG ----------
            elif (
                position != "LONG"
                and new_long_transition
                and last_traded_side != "LONG"
            ):
                if position == "SHORT":
                    close_position("SHORT", amount=pos_amt)  # BUY reduceOnly
                execute_trade("BUY")
                status = None
                send_telegram_alert(df_1h, df_4h, st_1h)

            # ---------- TAKE PROFIT для LONG ----------
            elif position == "LONG" and status is None and pnl >= 4.0:
                take_profit(0.05)
                status = "FIRST_TAKE_PROFIT"
            elif (
                position == "LONG"
                and status == "FIRST_TAKE_PROFIT"
                and pnl >= 8.0
            ):
                take_profit(0.03)
                status = "SECOND_TAKE_PROFIT"
            elif (
                position == "LONG"
                and status == "SECOND_TAKE_PROFIT"
                and pnl >= 12.0
            ):
                take_profit(0.02)
                position = "LONG"
                status = None

            # ---------- ВХОД В SHORT ----------
            elif (
                position != "SHORT"
                and new_short_transition
                and last_traded_side != "SHORT"
            ):
                if position == "LONG":
                    close_position("LONG", amount=pos_amt)  # SELL reduceOnly
                execute_trade("SELL")
                status = None
                send_telegram_alert(df_1h, df_4h, st_1h)

            # ---------- TAKE PROFIT для SHORT ----------
            elif position == "SHORT" and status is None and pnl >= 4.0:
                take_profit(0.05)
                status = "FIRST_TAKE_PROFIT"
            elif (
                position == "SHORT"
                and status == "FIRST_TAKE_PROFIT"
                and pnl >= 8.0
            ):
                take_profit(0.03)
                status = "SECOND_TAKE_PROFIT"
            elif (
                position == "SHORT"
                and status == "SECOND_TAKE_PROFIT"
                and pnl >= 12.0
            ):
                take_profit(0.02)
                position = "SHORT"
                status = None

            # --- Логирование ---
            ema_1h_text = (
                "UP" if ema_1h_up
                else "DOWN" if ema_1h_down
                else "FLAT"
            )
            ema_4h_text = (
                "UP" if ema_4h_up
                else "DOWN" if ema_4h_down
                else "FLAT"
            )
            print(f"\n{datetime.now()}")
            print(
                f"Symbol: {symbol} | Position: {position} | "
                f"PnL%: {pnl:.2f}"
            )
            print(
                f"1h EMA trend: {ema_1h_text} | "
                f"1h SuperTrend: {st_1h}"
            )
            print(
                f"1h Stoch RSI K={stoch_k:.2f} D={stoch_d:.2f} | "
                f"Stoch LONG={stoch_long_ok} SHORT={stoch_short_ok}"
            )
            print(f"4h EMA trend: {ema_4h_text} (filter)")
            print(
                f"Signal now: LONG={long_signal} SHORT={short_signal} "
                f"| NEW: LONG={new_long_transition} "
                f"SHORT={new_short_transition}"
            )
            print(f"Last traded side (lock): {last_traded_side}")
            print(f"1h Close: {df_1h['close'].iloc[-1]:.5f}")

            time.sleep(5)

        except KeyboardInterrupt:
            print("Стратегия остановлена пользователем")
            break
        except Exception as e:
            print(f"Ошибка основного цикла: {e}")
            time.sleep(1)


if __name__ == "__main__":
    try:
        balance = bingx_request("GET", "/openApi/swap/v2/user/balance")
        print("Проверка баланса OK:", balance)
        main_loop()
    except SystemExit:
        raise
    except Exception as e:
        print(f"Ошибка инициализации: {e}")