# -*- coding: utf-8 -*-
"""
BingX trading bot — стратегия адаптирована из Bybit-бота.

Стратегия (идентична Bybit-боту):
  1H: EMA(7) vs EMA(20)  — направление тренда
  4H: SuperTrend(12, 2.5) — подтверждение тренда
  4H: MACD(12, 26, 9)     — подтверждение импульса

  LONG:  EMA вверх  + ST GREEN + MACD бычий
  SHORT: EMA вниз   + ST RED   + MACD медвежий

  TP: +5%   SL: -12%   (PnL считается от notional — как в Bybit-боте)

  Анти-повторный вход: после закрытия позиции по TP/SL
  сигналы в ту же сторону блокируются до появления противоположного сигнала.

  🔒 Защита от ложного входа после перезагрузки:
     Вход в позицию разрешён только на ВТОРОЙ свече после пересечения MACD на 4H.
     Это значит, что MACD-пересечение должно подтвердиться на предыдущей свече (индекс -2),
     а текущая свеча (индекс -1) лишь подтверждает, что пересечение устоялось.
     При первом запуске бота (после перезагрузки) вход блокируется до появления
     СВЕЖЕГО пересечения MACD, даже если все индикаторы уже в нужном состоянии.

⚠️  Ключи и токены ниже взяты из переписки и считаются
    скомпрометированными — ПЕРЕВЫПУСТИТЕ их перед запуском.
    В идеале храните в переменных окружения (os.environ).
"""

import hashlib
import hmac
import time
from datetime import datetime
from urllib.parse import urlencode

import numpy as np
import pandas as pd
import requests
import telebot


# ========== BingX API ==========
API_KEY = 'LI4fzs9EWqkVVHPWE7DmdnjJUsO9LmXpKiVtoKx84jdAYMihrTcQQeVVKKmmZ0TYZdZSSXJhcb1FTv527UDcQ'
API_SECRET = 'R5RUczAohAifIr1S8qFyBHrGDZV9VetEaUpvrGMVswmt7sDnExd6ORkuZi01gMQ2Ums1dQ8kZvwVgNbJwCw'
BASE_URL = 'https://open-api.bingx.com'

# ========== Telegram ==========
TELEGRAM_BOT_TOKEN = '8968569374:AAGW76iTBj-dcA6hmQ3EgkO5pwbExNAuijA'
TELEGRAM_CHAT_ID = '5650732610'
bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN)


# ========== Symbol & timeframe ==========
symbol = "BTC-USDT"      # символ BingX (измените при необходимости)
timeframe_entry = "1h"    # 1H — EMA-тренд
timeframe_trend = "4h"    # 4H — SuperTrend + MACD

# ========== Position size ==========
qty = 0.001                   # контрактов (BingX quantity)

# ========== EMA (1H) ==========
ema_fast = 7
ema_slow = 20

# ========== SuperTrend (4H) ==========
st_lookback = 12
st_multiplier = 2.5

# ========== MACD (4H) ==========
macd_fast = 12
macd_slow = 26
macd_signal = 9

# ========== TP/SL (% PnL от notional) ==========
take_profit_pct = 5.0
stop_loss_pct = -30.0

# ========== State ==========
position = None
entry_price = None
last_closed_side = None

# Отслеживание предыдущего состояния композитного сигнала
prev_long_signal = False
prev_short_signal = False

# 🔒 Защита от ложного входа после перезагрузки:
#    Отслеживаем MACD-пересечение на 4H (было ли оно свежим на предыдущей свече)
prev_macd_cross_up = False    # было ли пересечение MACD вверх на предыдущей итерации
prev_macd_cross_down = False  # было ли пересечение MACD вниз на предыдущей итерации
first_iteration = True


# ╔═══════════════════════════════════════════════════════════╗
# ║              BINGX API — подписанный запрос               ║
# ╚═══════════════════════════════════════════════════════════╝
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


# ╔═══════════════════════════════════════════════════════════╗
# ║                     DATA FETCH                            ║
# ╚═══════════════════════════════════════════════════════════╝
def get_kline(interval, limit=200):
    raw = bingx_request(
        "GET",
        "/openApi/swap/v3/quote/klines",
        {"symbol": symbol, "interval": interval, "limit": limit},
    )
    if not raw:
        print(f"Error: no data for interval {interval}")
        return None

    # BingX возвращает либо list of dict, либо list of lists
    if isinstance(raw[0], dict):
        df = pd.DataFrame(raw)
        if "time" in df.columns and "timestamp" not in df.columns:
            df = df.rename(columns={"time": "timestamp"})
    else:
        ncols = len(raw[0])
        if ncols >= 8:
            cols = ["timestamp", "open", "high", "low", "close", "volume",
                    "close_time", "quote_volume"]
        elif ncols == 7:
            cols = ["timestamp", "open", "high", "low", "close", "volume",
                    "close_time"]
        elif ncols == 6:
            cols = ["timestamp", "open", "high", "low", "close", "volume"]
        else:
            print(f"Unexpected kline field count: {ncols}")
            return None
        df = pd.DataFrame(raw, columns=cols)

    required = ["open", "high", "low", "close", "volume"]
    for c in required:
        if c not in df.columns:
            print(f"Missing column: {c}")
            return None

    time_col = None
    for cand in ["timestamp", "time", "openTime"]:
        if cand in df.columns:
            time_col = cand
            break
    if time_col is None:
        print("No time column found")
        return None

    ts = pd.to_numeric(df[time_col], errors="coerce")
    df["timestamp"] = pd.to_datetime(ts, unit="ms", errors="coerce")
    for c in required:
        df[c] = pd.to_numeric(df[c], errors="coerce")

    df = df.dropna(subset=["timestamp"] + required)
    df = df.replace([np.inf, -np.inf], np.nan).dropna(subset=["timestamp"] + required)
    df = df.sort_values("timestamp").reset_index(drop=True)

    if len(df) == 0:
        return None

    return df[["timestamp", "open", "high", "low", "close", "volume"]]


# ╔═══════════════════════════════════════════════════════════╗
# ║                   POSITION / PnL                          ║
# ╚═══════════════════════════════════════════════════════════╝
def get_position_info():
    """Возвращает dict с side / amt / pnl_pct / entry или None."""
    try:
        positions = bingx_request(
            "GET",
            "/openApi/swap/v2/user/positions",
            {"symbol": symbol},
        )
    except Exception as e:
        print(f"[get_position_info] {e}")
        return None

    if not positions:
        return None

    if isinstance(positions, dict):
        positions = positions.get("positions") or positions.get("data") or []
    if not isinstance(positions, list):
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
            notional = abs(float(pos.get("notional", 0) or 0))
            initial_margin = float(pos.get("initialMargin", 0) or 0)
        except (TypeError, ValueError):
            unrealized = notional = initial_margin = 0.0

        # PnL% от notional — так же, как в Bybit-боте (upnl / positionValue).
        if notional > 0:
            pnl_pct = (unrealized / notional) * 100.0
        elif initial_margin > 0:
            pnl_pct = (unrealized / initial_margin) * 100.0
        else:
            pnl_pct = 0.0

        try:
            entry = float(pos.get("avgPrice", 0) or 0)
        except (TypeError, ValueError):
            entry = 0.0

        return {
            "side": side,
            "amt": abs(amt),
            "pnl_pct": pnl_pct,
            "entry": entry,
            "raw_side": raw_side,
        }
    return None


# ╔═══════════════════════════════════════════════════════════╗
# ║                      TRADE EXEC                          ║
# ╚═══════════════════════════════════════════════════════════╝
def _order_params(reduce_only=False, quantity=None):
    p = {
        "symbol": symbol,
        "positionSide": "BOTH",
        "type": "MARKET",
        "quantity": quantity if quantity is not None else qty,
    }
    if reduce_only:
        p["reduceOnly"] = "true"
    return p


def execute_trade(signal):
    """signal: 'BUY' → LONG, 'SELL' → SHORT."""
    global position
    side = "BUY" if signal == "BUY" else "SELL"
    side_name = "LONG" if signal == "BUY" else "SHORT"
    print(f"{datetime.now()} - ENTER {side_name}  qty={qty}")
    p = _order_params()
    p["side"] = side
    bingx_request("POST", "/openApi/swap/v2/trade/order", p)
    position = side_name


def close_position(signal, amount=None):
    """
    signal='SELL' → закрыть LONG (reduceOnly Sell).
    signal='BUY'  → закрыть SHORT (reduceOnly Buy).
    """
    side = "SELL" if signal == "SELL" else "BUY"
    closing = "LONG" if signal == "SELL" else "SHORT"
    close_qty = amount if amount else qty
    print(f"{datetime.now()} - CLOSE {closing}  qty={close_qty}")
    p = _order_params(reduce_only=True, quantity=close_qty)
    p["side"] = side
    bingx_request("POST", "/openApi/swap/v2/trade/order", p)


# ╔═══════════════════════════════════════════════════════════╗
# ║                    INDICATORS                            ║
# ╚═══════════════════════════════════════════════════════════╝
def add_ema(df, fast=ema_fast, slow=ema_slow):
    df["ema_fast"] = df["close"].ewm(span=fast, adjust=False).mean()
    df["ema_slow"] = df["close"].ewm(span=slow, adjust=False).mean()
    return df


def ema_trend_is_up(df):
    return bool(df["ema_fast"].iloc[-1] > df["ema_slow"].iloc[-1])


def calculate_supertrend(high, low, close,
                         lookback=st_lookback, multiplier=st_multiplier):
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
            if (upper_band.iloc[i] < final_upper.iloc[i - 1]) or \
               (close.iloc[i - 1] > final_upper.iloc[i - 1]):
                final_upper.iloc[i] = upper_band.iloc[i]
            else:
                final_upper.iloc[i] = final_upper.iloc[i - 1]
            if (lower_band.iloc[i] > final_lower.iloc[i - 1]) or \
               (close.iloc[i - 1] < final_lower.iloc[i - 1]):
                final_lower.iloc[i] = lower_band.iloc[i]
            else:
                final_lower.iloc[i] = final_lower.iloc[i - 1]

    supertrend = pd.Series(index=close.index, dtype=float)
    for i in range(len(supertrend)):
        if i == 0:
            supertrend.iloc[i] = final_upper.iloc[i]
            continue
        prev = supertrend.iloc[i - 1]
        if pd.isna(prev) or pd.isna(close.iloc[i]):
            supertrend.iloc[i] = prev
            continue
        if prev == final_upper.iloc[i - 1]:
            supertrend.iloc[i] = (final_lower.iloc[i]
                                  if close.iloc[i] > final_upper.iloc[i]
                                  else final_upper.iloc[i])
        elif prev == final_lower.iloc[i - 1]:
            supertrend.iloc[i] = (final_upper.iloc[i]
                                  if close.iloc[i] < final_lower.iloc[i]
                                  else final_lower.iloc[i])
        else:
            supertrend.iloc[i] = prev

    return supertrend


def supertrend_is_green(df):
    st_val = df["supertrend"].iloc[-1]
    close_val = df["close"].iloc[-1]
    if pd.isna(st_val) or pd.isna(close_val):
        return False
    return bool(close_val > st_val)


def add_macd(df, fast=macd_fast, slow=macd_slow, signal=macd_signal):
    ema_f = df["close"].ewm(span=fast, adjust=False).mean()
    ema_s = df["close"].ewm(span=slow, adjust=False).mean()
    df["macd_line"] = ema_f - ema_s
    df["macd_signal"] = df["macd_line"].ewm(span=signal, adjust=False).mean()
    df["macd_hist"] = df["macd_line"] - df["macd_signal"]
    return df


def macd_is_bullish(df):
    return bool(df["macd_line"].iloc[-1] > df["macd_signal"].iloc[-1])


def macd_crossed_up(df):
    """
    🔒 Проверка СВЕЖЕГО пересечения MACD вверх на предыдущей свече (индекс -2).
    Пересечение считается свежим, если:
      - На позапрошлой свече (idx -2) MACD линия была <= сигнальной
      - На предыдущей свече (idx -1) MACD линия стала > сигнальной
    Это гарантирует, что мы входим только на ВТОРОЙ свече после пересечения,
    а не на первой и не на старой.
    """
    if len(df) < 3:
        return False
    prev2_line = df["macd_line"].iloc[-3]   # позапрошлая свеча
    prev2_sig  = df["macd_signal"].iloc[-3]
    prev1_line = df["macd_line"].iloc[-2]   # предыдущая свеча
    prev1_sig  = df["macd_signal"].iloc[-2]
    if pd.isna(prev2_line) or pd.isna(prev2_sig) or pd.isna(prev1_line) or pd.isna(prev1_sig):
        return False
    # Пересечение вверх: было <=, стало >
    return bool(prev2_line <= prev2_sig and prev1_line > prev1_sig)


def macd_crossed_down(df):
    """
    🔒 Проверка СВЕЖЕГО пересечения MACD вниз на предыдущей свече (индекс -2).
    Пересечение считается свежим, если:
      - На позапрошлой свече (idx -2) MACD линия была >= сигнальной
      - На предыдущей свече (idx -1) MACD линия стала < сигнальной
    """
    if len(df) < 3:
        return False
    prev2_line = df["macd_line"].iloc[-3]
    prev2_sig  = df["macd_signal"].iloc[-3]
    prev1_line = df["macd_line"].iloc[-2]
    prev1_sig  = df["macd_signal"].iloc[-2]
    if pd.isna(prev2_line) or pd.isna(prev2_sig) or pd.isna(prev1_line) or pd.isna(prev1_sig):
        return False
    # Пересечение вниз: было >=, стало <
    return bool(prev2_line >= prev2_sig and prev1_line < prev1_sig)


# ╔═══════════════════════════════════════════════════════════╗
# ║                    TELEGRAM ALERT                        ║
# ╚═══════════════════════════════════════════════════════════╝
def send_telegram_alert(df_1h, df_4h):
    try:
        info = get_position_info()
        pnl_val = info["pnl_pct"] if info else 0.0
        msg = (
            f"📊 *Trade Signal*\n"
            f"Time: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"Symbol: *{symbol}*\n"
            f"Position: `{position}`\n"
            f"Price: `{df_1h['close'].iloc[-1]:.5f}`\n"
            f"PnL: `{pnl_val:.2f}%`\n"
            f"1H EMA{ema_fast}: `{df_1h['ema_fast'].iloc[-1]:.5f}`\n"
            f"1H EMA{ema_slow}: `{df_1h['ema_slow'].iloc[-1]:.5f}`\n"
            f"4H SuperTrend: `{'GREEN' if supertrend_is_green(df_4h) else 'RED'}`\n"
            f"4H MACD line: `{df_4h['macd_line'].iloc[-1]:.5f}`\n"
            f"4H MACD signal: `{df_4h['macd_signal'].iloc[-1]:.5f}`\n"
            f"TP: +{take_profit_pct}% | SL: {stop_loss_pct}%"
        )
        bot.send_message(TELEGRAM_CHAT_ID, msg, parse_mode="Markdown")
    except Exception as e:
        print(f"Telegram send error: {e}")


# ╔═══════════════════════════════════════════════════════════╗
# ║                    MAIN LOOP                             ║
# ╚═══════════════════════════════════════════════════════════╝
def main_loop():
    global position, entry_price
    global prev_long_signal, prev_short_signal
    global prev_macd_cross_up, prev_macd_cross_down, first_iteration
    global last_closed_side

    # Синхронизация с биржей на старте
    info = get_position_info()
    position = info["side"] if info else None
    print(f"Initial position: {position}")
    if info:
        entry_price = info["entry"]
        print(f"Initial entry price: {entry_price}")

    prev_long_signal = False
    prev_short_signal = False
    prev_macd_cross_up = False
    prev_macd_cross_down = False
    first_iteration = True
    last_closed_side = None

    while True:
        try:
            # ── Данные ──
            df_1h = get_kline(timeframe_entry, limit=200)
            df_4h = get_kline(timeframe_trend, limit=200)

            if df_1h is None or df_4h is None:
                time.sleep(5)
                continue

            if len(df_1h) < 60 or len(df_4h) < 60:
                print(f"Not enough data: 1h={len(df_1h)}, 4h={len(df_4h)}")
                time.sleep(5)
                continue

            # ── 1H: EMA ──
            df_1h = add_ema(df_1h, ema_fast, ema_slow)
            ema_up = ema_trend_is_up(df_1h)

            # ── 4H: SuperTrend ──
            df_4h["supertrend"] = calculate_supertrend(
                df_4h["high"], df_4h["low"], df_4h["close"],
                st_lookback, st_multiplier,
            )
            st_green = supertrend_is_green(df_4h)

            # ── 4H: MACD ──
            df_4h = add_macd(df_4h)
            macd_bull = macd_is_bullish(df_4h)

            # 🔒 Детект СВЕЖЕГО пересечения MACD на предыдущей свече
            macd_cross_up_now = macd_crossed_up(df_4h)
            macd_cross_down_now = macd_crossed_down(df_4h)

            # ── Композитный сигнал ──
            long_signal = bool(ema_up and st_green and macd_bull)
            short_signal = bool((not ema_up) and (not st_green) and (not macd_bull))

            # ── Детект свежего перехода КОМПОЗИТНОГО сигнала ──
            if first_iteration:
                prev_long_signal = long_signal
                prev_short_signal = short_signal
                prev_macd_cross_up = macd_cross_up_now
                prev_macd_cross_down = macd_cross_down_now
                new_long_transition = False
                new_short_transition = False
                print(f"Startup sync: LONG={long_signal} SHORT={short_signal}")
                print(f"  MACD cross UP={macd_cross_up_now} DOWN={macd_cross_down_now}")
                print(f"  🔒 Waiting for FRESH MACD cross (2nd candle after cross) + composite signal transition")
                first_iteration = False
            else:
                new_long_transition = long_signal and not prev_long_signal
                new_short_transition = short_signal and not prev_short_signal
                prev_long_signal = long_signal
                prev_short_signal = short_signal

            # 🔒 Дополнительная защита: вход только при СВЕЖЕМ пересечении MACD
            #    (пересечение должно быть на предыдущей свече, индекс -2)
            #    и это пересечение должно быть НОВЫМ (не тем же, что на прошлой итерации)
            fresh_macd_cross_up = macd_cross_up_now and not prev_macd_cross_up
            fresh_macd_cross_down = macd_cross_down_now and not prev_macd_cross_down

            # Обновляем состояние MACD-пересечений
            prev_macd_cross_up = macd_cross_up_now
            prev_macd_cross_down = macd_cross_down_now

            # 🔒 LONG вход только если: свежий переход композитного сигнала + свежее MACD-пересечение вверх
            long_entry_allowed = new_long_transition and fresh_macd_cross_up
            # 🔒 SHORT вход только если: свежий переход композитного сигнала + свежее MACD-пересечение вниз
            short_entry_allowed = new_short_transition and fresh_macd_cross_down

            # Если композитный сигнал новый, но MACD-пересечение не свежее — блокируем
            if new_long_transition and not fresh_macd_cross_up:
                print("  → LONG blocked: composite signal is new, but MACD cross is NOT fresh "
                      "(cross happened too long ago or bot was restarted)")
            if new_short_transition and not fresh_macd_cross_down:
                print("  → SHORT blocked: composite signal is new, but MACD cross is NOT fresh "
                      "(cross happened too long ago or bot was restarted)")

            # ── Синхронизация состояния с биржей ──
            info = get_position_info()
            position = info["side"] if info else None
            pnl = info["pnl_pct"] if info else 0.0
            pos_amt = info["amt"] if info else 0.0
            if info and info.get("entry"):
                entry_price = info["entry"]

            # ═══════════════ STOP LOSS ═══════════════
            if position and pnl <= stop_loss_pct:
                side_before_close = position
                print(f"{datetime.now()} - STOP LOSS  PnL={pnl:.2f}%")
                close_position("SELL" if position == "LONG" else "BUY",
                               amount=pos_amt)
                position = None
                entry_price = None
                last_closed_side = side_before_close
                print(f"  → Anti-reentry: blocking {last_closed_side} signals")
                send_telegram_alert(df_1h, df_4h)
                time.sleep(5)
                continue

            # ═══════════════ TAKE PROFIT ═══════════════
            if position and pnl >= take_profit_pct:
                side_before_close = position
                print(f"{datetime.now()} - TAKE PROFIT  PnL={pnl:.2f}%")
                close_position("SELL" if position == "LONG" else "BUY",
                               amount=pos_amt)
                position = None
                entry_price = None
                last_closed_side = side_before_close
                print(f"  → Anti-reentry: blocking {last_closed_side} signals")
                send_telegram_alert(df_1h, df_4h)
                time.sleep(5)
                continue

            # ═══════════════ LONG ENTRY ═══════════════
            if position != "LONG" and long_entry_allowed:
                if last_closed_side == "LONG":
                    print("  → Signal LONG ignored: last closed was LONG")
                else:
                    if position == "SHORT":
                        close_position("BUY", amount=pos_amt)
                    execute_trade("BUY")
                    last_closed_side = None
                    send_telegram_alert(df_1h, df_4h)

            # ═══════════════ SHORT ENTRY ═══════════════
            if position != "SHORT" and short_entry_allowed:
                if last_closed_side == "SHORT":
                    print("  → Signal SHORT ignored: last closed was SHORT")
                else:
                    if position == "LONG":
                        close_position("SELL", amount=pos_amt)
                    execute_trade("SELL")
                    last_closed_side = None
                    send_telegram_alert(df_1h, df_4h)

            # ═══════════════ STATUS PRINT ═══════════════
            print(f"\n{datetime.now()}")
            print(f"Symbol: {symbol} | Position: {position} | PnL: {pnl:.2f}%")
            print(f"1H Close: {df_1h['close'].iloc[-1]:.5f} | "
                  f"EMA{ema_fast}: {df_1h['ema_fast'].iloc[-1]:.5f} | "
                  f"EMA{ema_slow}: {df_1h['ema_slow'].iloc[-1]:.5f} | "
                  f"EMA-up: {ema_up}")
            print(f"4H Close: {df_4h['close'].iloc[-1]:.5f} | "
                  f"ST: {'GREEN' if st_green else 'RED'} | "
                  f"MACD: {df_4h['macd_line'].iloc[-1]:.5f} | "
                  f"Signal: {df_4h['macd_signal'].iloc[-1]:.5f} | "
                  f"MACD-bull: {macd_bull}")
            print(f"MACD cross: UP={macd_cross_up_now} DOWN={macd_cross_down_now} | "
                  f"Fresh: UP={fresh_macd_cross_up} DOWN={fresh_macd_cross_down}")
            print(f"Composite: LONG={long_signal} SHORT={short_signal} | "
                  f"New: LONG={new_long_transition} SHORT={new_short_transition}")
            print(f"Entry allowed: LONG={long_entry_allowed} SHORT={short_entry_allowed}")
            print(f"Blocked side (anti-reentry): {last_closed_side}")

            time.sleep(5)

        except KeyboardInterrupt:
            print("Strategy stopped by user")
            break
        except Exception as e:
            print(f"Main loop error: {e}")
            time.sleep(1)


if __name__ == "__main__":
    try:
        print("=" * 60)
        print("  BingX STRATEGY — based on Bybit bot")
        print(f"  TP=+{take_profit_pct}%  |  SL={stop_loss_pct}%")
        print(f"  EMA {ema_fast}/{ema_slow}  |  ST ({st_lookback},{st_multiplier})")
        print(f"  MACD ({macd_fast},{macd_slow},{macd_signal})")
        print("  🔒 Anti-false-entry: entry only on 2nd candle after MACD cross")
        print("=" * 60)
        balance = bingx_request("GET", "/openApi/swap/v2/user/balance")
        print("Balance check OK:", balance)
        main_loop()
    except KeyboardInterrupt:
        print("Stopped")
    except Exception as e:
        print(f"Init failed: {e}")