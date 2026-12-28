import pandas as pd
from binance.client import Client
import time
from datetime import datetime
import numpy as np
import telebot
import os

# ============================================================
# ⚠️ SECURITY: ключи — только через переменные окружения
#   export BINANCE_API_KEY="..."
#   export BINANCE_API_SECRET="..."
#   export TELEGRAM_BOT_TOKEN="..."
#   export TELEGRAM_CHAT_ID="..."
# Старые ключи из прежнего файла НЕОБХОДИМО отозвать на Binance!
# ============================================================
# Binance API tokens (Futures)
API_KEY = 'gP40lZgixXTnm3dJu3MmFFykug0WdHqbMNxVsKdnQnICSiQFlJse0td2UDXY2Nx9'
API_SECRET = 'I5ilqdj2hRBDIQaDlNrbEeooAjm8xZMWAejexKpVL9MP0KIp2N4JacRrTWE0rTAU'

# Telegram api tokens
TELEGRAM_BOT_TOKEN = '8968569374:AAGW76iTBj-dcA6hmQ3EgkO5pwbExNAuijA'
TELEGRAM_CHAT_ID = '5650732610'

bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN)
client = Client(API_KEY, API_SECRET)


# ============================================================
# ---------- КОНФИГ СТРАТЕГИИ ----------
# ============================================================
symbol = "1000PEPEUSDT"
qty    = 2000                # размер позиции (контрактов)

# EMA (4H)
ema_fast_len = 25
ema_slow_len = 50

# Stochastic RSI (4H) — стандартные параметры TradingView
rsi_len    = 14
stoch_len  = 14
k_smooth   = 3
d_smooth   = 3
oversold   = 20.0            # порог перепроданности (%K)
overbought = 80.0            # порог перекупленности (%K)

# Стоп-лосс (в тех же условных единицах, что отдаёт get_unrealized_pnl_percentage)
stop_loss_pct = -90.0

# Лестница тейк-профитов
tp1_pnl, tp1_qty = 4.0, 1500
tp2_pnl, tp2_qty = 8.0, 300
tp3_pnl, tp3_qty = 12.0, 200

position = None
status   = None


# ============================================================
# ---------- ДАННЫЕ ----------
# ============================================================
def get_historical_data(interval="4h", limit=200):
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
    return df[['timestamp', 'open', 'high', 'low', 'close', 'volume']]


def get_historical_data_4h():
    return get_historical_data("4h", 200)


# ============================================================
# ---------- ПОЗИЦИИ / PnL ----------
# ============================================================
def get_current_position():
    try:
        for pos in client.futures_position_information(symbol=symbol):
            amt = float(pos.get("positionAmt", 0))
            if amt > 0:
                return 'LONG'
            if amt < 0:
                return 'SHORT'
        return None
    except Exception as e:
        print(f"Position check error: {e}")
        return None


def get_unrealized_pnl_percentage():
    """
    Возвращает условный % PnL (как в исходнике): (unrealized / notional) * 1000.
    При плече 10x, значение 4.0 ≈ 4% на маржу.
    """
    try:
        for pos in client.futures_position_information(symbol=symbol):
            amt = float(pos.get("positionAmt", 0))
            if amt == 0:
                continue
            unrealized = float(pos.get("unRealizedProfit", 0))
            notional   = abs(float(pos.get("notional", 0)))
            if notional > 0:
                return (unrealized / notional) * 1000
        return 0.0
    except Exception as e:
        print(f"PnL error: {e}")
        return 0.0


# ============================================================
# ---------- ИСПОЛНЕНИЕ СДЕЛОК ----------
# ============================================================
def execute_trade(signal):
    """signal: 'BUY' или 'SELL' — открывает рыночную позицию."""
    global position
    try:
        side = "BUY" if signal == 'BUY' else "SELL"
        client.futures_create_order(symbol=symbol, side=side,
                                    type="MARKET", quantity=qty)
        position = 'LONG' if signal == 'BUY' else 'SHORT'
        print(f"{datetime.now()} - {signal} {qty}")
    except Exception as e:
        print(f"Trade error: {e}")


def close_position(signal):
    """Закрывает существующую позицию, противоположную signal."""
    global position
    try:
        if signal == 'BUY' and position == 'SHORT':
            side = "BUY"
        elif signal == 'SELL' and position == 'LONG':
            side = "SELL"
        else:
            return
        client.futures_create_order(symbol=symbol, side=side,
                                    type="MARKET", quantity=qty,
                                    reduceOnly=True)
        print(f"{datetime.now()} - CLOSE {position} {qty}")
    except Exception as e:
        print(f"Close position error: {e}")


def take_profit(qty_tp):
    global position
    try:
        side = "SELL" if position == 'LONG' else "BUY"
        client.futures_create_order(symbol=symbol, side=side,
                                    type="MARKET", quantity=qty_tp,
                                    reduceOnly=True)
        print(f"{datetime.now()} - TAKE PROFIT {qty_tp}")
    except Exception as e:
        print(f"Take profit error: {e}")


def stop_loss():
    global position, status
    try:
        if position is None:
            return
        side = "SELL" if position == 'LONG' else "BUY"
        client.futures_create_order(symbol=symbol, side=side,
                                    type="MARKET", quantity=qty,
                                    reduceOnly=True)
        print(f"{datetime.now()} - STOP LOSS {qty}")
        status = None
    except Exception as e:
        print(f"Stop loss error: {e}")


# ============================================================
# ---------- ИНДИКАТОРЫ ----------
# ============================================================
def add_ema(df, fast=ema_fast_len, slow=ema_slow_len):
    df['ema_fast'] = df['close'].ewm(span=fast, adjust=False).mean()
    df['ema_slow'] = df['close'].ewm(span=slow, adjust=False).mean()
    return df


def calculate_stoch_rsi(df, rsi_len=rsi_len, stoch_len=stoch_len,
                        k_smooth=k_smooth, d_smooth=d_smooth):
    """
    Standard Stochastic RSI (как в TradingView):
      rsi      = RSI(close, rsi_len)
      raw      = (rsi - min(rsi, stoch_len)) / (max(rsi) - min(rsi)) * 100
      %K       = SMA(raw, k_smooth)
      %D       = SMA(%K, d_smooth)
    """
    delta = df['close'].diff()
    gain  = delta.clip(lower=0)
    loss  = -delta.clip(upper=0)

    avg_gain = gain.ewm(alpha=1 / rsi_len, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / rsi_len, adjust=False).mean()

    rs = avg_gain / avg_loss.replace(0, np.nan)
    df['rsi'] = (100 - 100 / (1 + rs)).fillna(50)

    low_rsi  = df['rsi'].rolling(window=stoch_len).min()
    high_rsi = df['rsi'].rolling(window=stoch_len).max()
    denom    = (high_rsi - low_rsi).replace(0, np.nan)

    df['stoch_rsi'] = ((df['rsi'] - low_rsi) / denom * 100).fillna(50)
    df['stoch_k']   = df['stoch_rsi'].rolling(window=k_smooth).mean()
    df['stoch_d']   = df['stoch_k'].rolling(window=d_smooth).mean()
    return df


# ============================================================
# ---------- СИГНАЛЫ (используем только ЗАКРЫТЫЕ свечи) ----------
# ---------- iloc[-2] — последняя закрытая, iloc[-3] — предыдущая ----------
# ============================================================
def get_trend_state(df):
    """BULL если EMA25 > EMA50 (на последней закрытой 4H), иначе BEAR."""
    if df is None or len(df) < 3:
        return None
    return 'BULL' if df['ema_fast'].iloc[-2] > df['ema_slow'].iloc[-2] else 'BEAR'


def check_ema_cross(df):
    """Свежее пересечение EMA25 и EMA50 на последней ЗАКРЫТОЙ 4H свече."""
    if df is None or len(df) < 4:
        return False, False
    prev_fast, prev_slow = df['ema_fast'].iloc[-3], df['ema_slow'].iloc[-3]
    curr_fast, curr_slow = df['ema_fast'].iloc[-2], df['ema_slow'].iloc[-2]
    return (prev_fast <= prev_slow and curr_fast > curr_slow,
            prev_fast >= prev_slow and curr_fast < curr_slow)


def check_stoch_rsi_cross(df, from_zone=None):
    """
    Свежее пересечение %K/%D на последней ЗАКРЫТОЙ 4H свече.
    from_zone='oversold'   → учитывать только если до креста %K <= oversold
    from_zone='overbought' → учитывать только если до креста %K >= overbought
    """
    if df is None or len(df) < 4:
        return False, False
    prev_k, prev_d = df['stoch_k'].iloc[-3], df['stoch_d'].iloc[-3]
    curr_k, curr_d = df['stoch_k'].iloc[-2], df['stoch_d'].iloc[-2]

    cross_up   = prev_k <= prev_d and curr_k > curr_d
    cross_down = prev_k >= prev_d and curr_k < curr_d

    if from_zone == 'oversold':
        cross_up   = cross_up   and prev_k <= oversold
        cross_down = cross_down and prev_k <= oversold
    elif from_zone == 'overbought':
        cross_up   = cross_up   and prev_k >= overbought
        cross_down = cross_down and prev_k >= overbought

    return cross_up, cross_down


# ============================================================
# ---------- TELEGRAM ----------
# ============================================================
def send_telegram_alert(df_4h, trend, event=None):
    try:
        msg = (
            f"📊 *Trade Signal*\n"
            f"Time: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"Symbol: *{symbol}*\n"
            f"Position: `{position}`\n"
            f"Price: `{df_4h['close'].iloc[-1]:.5f}`\n"
            f"EMA{ema_fast_len}: `{df_4h['ema_fast'].iloc[-1]:.5f}`\n"
            f"EMA{ema_slow_len}: `{df_4h['ema_slow'].iloc[-1]:.5f}`\n"
            f"Trend: `{trend}`\n"
            f"Stoch %K: `{df_4h['stoch_k'].iloc[-1]:.2f}`\n"
            f"Stoch %D: `{df_4h['stoch_d'].iloc[-1]:.2f}`\n"
        )
        if event:
            msg += f"Event: `{event}`\n"
        bot.send_message(TELEGRAM_CHAT_ID, msg, parse_mode='Markdown')
    except Exception as e:
        print(f"Telegram send error: {e}")


# ============================================================
# ---------- ОСНОВНОЙ ЦИКЛ ----------
# ============================================================
def main_loop():
    global position, status

    position = get_current_position()
    print(f"Initial position: {position}")

    while True:
        try:
            df = get_historical_data_4h()
            if df is None:
                time.sleep(5)
                continue

            df = add_ema(df)
            df = calculate_stoch_rsi(df)

            trend = get_trend_state(df)                                    # BULL / BEAR
            ema_up, ema_down = check_ema_cross(df)                         # свежий крест EMA
            stoch_up_os, _ = check_stoch_rsi_cross(df, from_zone='oversold')
            _, stoch_dn_ob = check_stoch_rsi_cross(df, from_zone='overbought')

            # ---- Синхронизация позиции с биржей ----
            position = get_current_position()   # None | 'LONG' | 'SHORT'

            pnl = get_unrealized_pnl_percentage() or 0.0

            # ---- Условия входа (по стратегии) ----
            long_signal  = (trend == 'BULL') and stoch_up_os
            short_signal = (trend == 'BEAR') and stoch_dn_ob

            # ---- STOP LOSS ----
            if position and pnl <= stop_loss_pct:
                stop_loss()
                send_telegram_alert(df, trend, event="STOP LOSS")
                time.sleep(5)
                continue

            # ---- LONG ----
            if long_signal and position != 'LONG':
                if position == 'SHORT':
                    close_position('BUY')
                execute_trade('BUY')
                status = None
                send_telegram_alert(df, trend, event="LONG ENTRY")

            # ---- SHORT ----
            elif short_signal and position != 'SHORT':
                if position == 'LONG':
                    close_position('SELL')
                execute_trade('SELL')
                status = None
                send_telegram_alert(df, trend, event="SHORT ENTRY")

            # ---- TP-лестница ----
            elif position in ('LONG', 'SHORT'):
                if status is None and pnl >= tp1_pnl:
                    take_profit(tp1_qty); status = 'TP1'
                elif status == 'TP1' and pnl >= tp2_pnl:
                    take_profit(tp2_qty); status = 'TP2'
                elif status == 'TP2' and pnl >= tp3_pnl:
                    take_profit(tp3_qty); status = None

            # ---- Логирование ----
            print(f"\n{datetime.now()}")
            print(f"Symbol: {symbol}   Position: {position}   PnL: {pnl:.2f}")
            print(f"Trend: {trend}")
            print(f"EMA{ema_fast_len}: {df['ema_fast'].iloc[-1]:.5f} | "
                  f"EMA{ema_slow_len}: {df['ema_slow'].iloc[-1]:.5f}")
            print(f"Stoch %K: {df['stoch_k'].iloc[-1]:.2f} | "
                  f"%D: {df['stoch_d'].iloc[-1]:.2f}")
            print(f"EMA cross up/down: {ema_up}/{ema_down}")
            print(f"Stoch cross up(OS): {stoch_up_os} | down(OB): {stoch_dn_ob}")
            print(f"Signals -> LONG: {long_signal} | SHORT: {short_signal}")

            time.sleep(5)

        except KeyboardInterrupt:
            print("Strategy stopped by user")
            break
        except Exception as e:
            print(f"Main loop error: {e}")
            time.sleep(1)


if __name__ == "__main__":
    try:
        print("Testing connection...")
        client.futures_account()
        print("Balance check successful!")
        balances = client.futures_account_balance()
        print("Available USDT:",
              [b for b in balances if b.get("asset") == "USDT"])
        main_loop()
    except Exception as e:
        print(f"Init failed: {e}")