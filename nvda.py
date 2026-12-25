import pandas as pd
import time
from datetime import datetime
import numpy as np
import telebot
import requests
import hmac
import hashlib
from urllib.parse import urlencode

# ========== Настройки BingX API ==========
API_KEY = 'LI4fzs9EWqkVVHPWE7DmdnjJUsO9LmXpKiVtoKx84jdAYMihrTcQQeVVKKmmZ0TYZdZSSXJhcb1FTv527UDcQ'
API_SECRET = 'R5RUczAohAifIr1S8qFyBHrGDZV9VetEaUpvrGMVswmt7sDnExd6ORkuZi01gMQ2Ums1dQ8kZvwVgNbJwCw'
BASE_URL = 'https://open-api.bingx.com'

# Telegram
TELEGRAM_BOT_TOKEN = '8968569374:AAGW76iTBj-dcA6hmQ3EgkO5pwbExNAuijA'
TELEGRAM_CHAT_ID = '5650732610'
bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN)

# ========== Параметры торговли ==========
symbol = 'BTC-USDT'
qty = 0.001

ema_fast, ema_slow = 25, 50
macd_fast, macd_slow, macd_signal = 12, 26, 9
st_lookback, st_multiplier = 10, 3
stop_loss_pct = -40.0

position = None
status = None

# === Baseline / fresh-signal state (порт с рабочего Bybit-шаблона) ===
prev_long_signal  = False
prev_short_signal = False
first_iteration   = True

# === Память о направлении последней позиции (для блокировки повторного входа) ===
last_traded_side  = None   # 'LONG' / 'SHORT'


# ---------- Подписанный запрос к BingX ----------
def bingx_request(method, path, params=None):
    params = params or {}
    params['timestamp'] = int(time.time() * 1000)
    query_string = urlencode(sorted(params.items()))
    signature = hmac.new(
        API_SECRET.encode('utf-8'),
        query_string.encode('utf-8'),
        hashlib.sha256
    ).hexdigest()
    url = f"{BASE_URL}{path}?{query_string}&signature={signature}"
    headers = {'X-BX-APIKEY': API_KEY}
    if method.upper() == 'GET':
        resp = requests.get(url, headers=headers, timeout=10)
    else:
        resp = requests.post(url, headers=headers, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    if data.get('code') != 0:
        raise Exception(f"BingX API error: {data}")
    return data.get('data')


# ---------- Данные ----------
def get_historical_data(interval="1h", limit=200):
    raw = bingx_request('GET', '/openApi/swap/v3/quote/klines', {
        'symbol': symbol,
        'interval': interval,
        'limit': limit
    })
    if not raw:
        print("Ошибка: данные от BingX не получены")
        return None

    first = raw[0]

    if isinstance(first, dict):
        df = pd.DataFrame(raw)
        if 'time' in df.columns and 'timestamp' not in df.columns:
            df = df.rename(columns={'time': 'timestamp'})
    else:
        ncols = len(first)
        if ncols >= 8:
            cols = ['timestamp', 'open', 'high', 'low', 'close', 'volume',
                    'close_time', 'quote_volume']
        elif ncols == 7:
            cols = ['timestamp', 'open', 'high', 'low', 'close', 'volume', 'close_time']
        elif ncols == 6:
            cols = ['timestamp', 'open', 'high', 'low', 'close', 'volume']
        else:
            print(f"Неожиданное количество полей в kline: {ncols}")
            return None
        df = pd.DataFrame(raw, columns=cols)

    required = ['open', 'high', 'low', 'close', 'volume']
    for c in required:
        if c not in df.columns:
            print(f"В ответе нет колонки {c}")
            return None

    time_col = None
    for candidate in ['timestamp', 'time', 'openTime']:
        if candidate in df.columns:
            time_col = candidate
            break
    if time_col is None:
        print("В ответе нет колонки времени (timestamp/time/openTime)")
        return None

    ts = pd.to_numeric(df[time_col], errors='coerce')
    df['timestamp'] = pd.to_datetime(ts, unit='ms', errors='coerce')

    for c in required:
        df[c] = pd.to_numeric(df[c], errors='coerce')

    df = df.dropna(subset=['timestamp'] + required)
    df = df.replace([np.inf, -np.inf], np.nan).dropna(
        subset=['timestamp'] + required
    )

    # Гарантированно хронологический порядок (oldest -> newest)
    df = df.sort_values('timestamp').reset_index(drop=True)

    if len(df) == 0:
        print("После очистки не осталось валидных свечей.")
        return None

    return df[['timestamp', 'open', 'high', 'low', 'close', 'volume']]


def get_historical_data_1h():
    return get_historical_data("1h", 200)


def get_historical_data_4h():
    return get_historical_data("4h", 200)


# ---------- Позиции / PnL ----------
def get_position_info():
    try:
        positions = bingx_request('GET', '/openApi/swap/v2/user/positions', {
            'symbol': symbol
        })
    except Exception as e:
        print(f"[get_position_info] Ошибка запроса позиций: {e}")
        return None

    if not positions:
        return None

    if isinstance(positions, dict):
        positions = positions.get('positions') or positions.get('data') or []
    if not isinstance(positions, list):
        print(f"[get_position_info] Неожиданный формат ответа: {type(positions)}")
        return None

    for pos in positions:
        if not isinstance(pos, dict):
            continue

        try:
            amt = float(pos.get('positionAmt', 0) or 0)
        except (TypeError, ValueError):
            amt = 0.0
        if amt == 0:
            continue

        raw_side = (pos.get('positionSide') or '').upper()
        if raw_side in ('LONG', 'SHORT'):
            side = raw_side
        else:
            side = 'LONG' if amt > 0 else 'SHORT'

        try:
            unrealized = float(pos.get('unrealizedProfit', 0) or 0)
            initial_margin = float(pos.get('initialMargin', 0) or 0)
            notional = abs(float(pos.get('notional', 0) or 0))
        except (TypeError, ValueError):
            unrealized = initial_margin = notional = 0.0

        if initial_margin > 0:
            pnl_pct = (unrealized / initial_margin) * 100.0
        elif notional > 0:
            pnl_pct = (unrealized / notional) * 100.0
        else:
            pnl_pct = 0.0

        try:
            entry = float(pos.get('avgPrice', 0) or 0)
        except (TypeError, ValueError):
            entry = 0.0
        try:
            mark_price = float(pos.get('markPrice', 0) or 0)
        except (TypeError, ValueError):
            mark_price = 0.0

        return {
            'side': side,
            'amt': abs(amt),
            'pnl_pct': pnl_pct,
            'entry': entry,
            'mark_price': mark_price,
            'raw_side': raw_side,
        }

    return None


def get_current_position():
    info = get_position_info()
    return info['side'] if info else None


def get_unrealized_pnl_percentage():
    info = get_position_info()
    return info['pnl_pct'] if info else 0.0


# ---------- Торговля ----------
def execute_trade(signal):
    global position
    if signal == 'BUY':
        side = "BUY"
        position = "LONG"
    elif signal == "SELL":
        side = "SELL"
        position = "SHORT"

    bingx_request('POST', '/openApi/swap/v2/trade/order', {
        'symbol': symbol,
        'side': side,
        'positionSide': 'BOTH',
        'type': 'MARKET',
        'quantity': qty
    })

    print(f"{datetime.now()} - {signal} {qty}")


# close_position оставлена без изменений — по вашему требованию
def close_position(side_to_close, amount=None):
    """
    side_to_close: 'LONG' или 'SHORT' — что именно закрываем.
    Отправляет reduceOnly ордер в противоположную сторону.
    """
    global position
    if side_to_close == 'LONG':
        order_side = 'SELL'
    elif side_to_close == 'SHORT':
        order_side = 'BUY'
    else:
        return
    close_qty = amount if amount else qty
    bingx_request('POST', '/openApi/swap/v2/trade/order', {
        'symbol': symbol,
        'side': order_side,
        'positionSide': 'BOTH',
        'type': 'MARKET',
        'quantity': close_qty,
        'reduceOnly': 'true'
    })
    print(f"{datetime.now()} - ЗАКРЫТИЕ {side_to_close} {close_qty}")


def take_profit(qty_tp):
    global position
    if position is None:
        return
    info = get_position_info()
    if info is None:
        return
    actual_qty = min(qty_tp, info['amt'])
    if actual_qty <= 0:
        return
    side = "SELL" if position == 'LONG' else "BUY"
    bingx_request('POST', '/openApi/swap/v2/trade/order', {
        'symbol': symbol,
        'side': side,
        'positionSide': 'BOTH',
        'type': 'MARKET',
        'quantity': actual_qty,
        'reduceOnly': 'true'
    })
    print(f"{datetime.now()} - TAKE PROFIT {actual_qty}")


def stop_loss():
    global position, status
    info = get_position_info()
    if info is None:
        position = None
        status = None
        return
    close_position(info['side'], amount=info['amt'])
    status = None
    print(f"{datetime.now()} - STOP LOSS {info['amt']}")


# ---------- EMA / MACD / SuperTrend ----------
def add_ema(df, fast=ema_fast, slow=ema_slow):
    df['ema_fast'] = df['close'].ewm(span=fast, adjust=False).mean()
    df['ema_slow'] = df['close'].ewm(span=slow, adjust=False).mean()
    return df


def check_ema_cross(df):
    if df is None or len(df) < 3:
        return False, False
    prev_fast, prev_slow = df['ema_fast'].iloc[-2], df['ema_slow'].iloc[-2]
    curr_fast, curr_slow = df['ema_fast'].iloc[-1], df['ema_slow'].iloc[-1]
    if any(pd.isna([prev_fast, prev_slow, curr_fast, curr_slow])):
        return False, False
    cross_up = prev_fast <= prev_slow and curr_fast > curr_slow
    cross_down = prev_fast >= prev_slow and curr_fast < curr_slow
    return cross_up, cross_down


def calculate_macd(df, fast=macd_fast, slow=macd_slow, signal=macd_signal):
    df['EMA12'] = df['close'].ewm(span=fast, adjust=False).mean()
    df['EMA26'] = df['close'].ewm(span=slow, adjust=False).mean()
    df['MACD'] = df['EMA12'] - df['EMA26']
    df['Signal'] = df['MACD'].ewm(span=signal, adjust=False).mean()
    df['Hist'] = df['MACD'] - df['Signal']
    return df


def get_macd_state(df):
    if df is None or len(df) < 2:
        return None
    macd_val = df['MACD'].iloc[-1]
    sig_val = df['Signal'].iloc[-1]
    if pd.isna(macd_val) or pd.isna(sig_val):
        return None
    return 'BULL' if macd_val > sig_val else 'BEAR'


def check_macd_cross(df):
    if df is None or len(df) < 3:
        return False, False
    prev_macd, prev_signal = df['MACD'].iloc[-2], df['Signal'].iloc[-2]
    curr_macd, curr_signal = df['MACD'].iloc[-1], df['Signal'].iloc[-1]
    if any(pd.isna([prev_macd, prev_signal, curr_macd, curr_signal])):
        return False, False
    cross_up = prev_macd <= prev_signal and curr_macd > curr_signal
    cross_down = prev_macd >= prev_signal and curr_macd < curr_signal
    return cross_up, cross_down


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
            if pd.isna(upper_band.iloc[i]) or pd.isna(close.iloc[i-1]):
                final_upper.iloc[i] = final_upper.iloc[i-1]
                final_lower.iloc[i] = final_lower.iloc[i-1]
                continue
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
            prev = supertrend.iloc[i-1]
            if pd.isna(prev) or pd.isna(close.iloc[i]):
                supertrend.iloc[i] = prev
                continue
            if prev == final_upper.iloc[i-1] and close.iloc[i] < final_upper.iloc[i]:
                supertrend.iloc[i] = final_upper.iloc[i]
            elif prev == final_upper.iloc[i-1] and close.iloc[i] > final_upper.iloc[i]:
                supertrend.iloc[i] = final_lower.iloc[i]
            elif prev == final_lower.iloc[i-1] and close.iloc[i] > final_lower.iloc[i]:
                supertrend.iloc[i] = final_lower.iloc[i]
            elif prev == final_lower.iloc[i-1] and close.iloc[i] < final_lower.iloc[i]:
                supertrend.iloc[i] = final_upper.iloc[i]
            else:
                supertrend.iloc[i] = prev

    return supertrend


def get_supertrend_direction(df):
    st_val = df['supertrend'].iloc[-1]
    close_val = df['close'].iloc[-1]
    if pd.isna(st_val) or pd.isna(close_val):
        return None
    return 'GREEN' if close_val > st_val else 'RED'


# ---------- Telegram ----------
def send_telegram_alert(df_1h, df_4h, st_1h, macd_state):
    try:
        message = (
            f"📊 *Trade Signal*\n"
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
        bot.send_message(TELEGRAM_CHAT_ID, message, parse_mode='Markdown')
    except Exception as e:
        print(f"Ошибка отправки Telegram: {e}")


def send_telegram_alert_signal(cross):
    try:
        message = (
            f"📊 *Trade Signal*\n"
            f"Time: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"Symbol: *{symbol}*\n"
            f"4H MACD Cross: `{cross}`\n"
        )
        bot.send_message(TELEGRAM_CHAT_ID, message, parse_mode='Markdown')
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
    prev_long_signal  = False
    prev_short_signal = False
    first_iteration   = True

    # Если на старте уже есть позиция — запоминаем её сторону,
    # чтобы не открыть повторно ту же после закрытия.
    last_traded_side = position

    while True:
        try:
            df_1h = get_historical_data_1h()
            df_4h = get_historical_data_4h()

            if df_1h is None or df_4h is None:
                time.sleep(5)
                continue

            if len(df_1h) < 60 or len(df_4h) < 60:
                print(f"Недостаточно данных: 1H={len(df_1h)}, 4H={len(df_4h)}")
                time.sleep(5)
                continue

            # --- Индикаторы ---
            df_1h = add_ema(df_1h, ema_fast, ema_slow)
            cross_up_1h, cross_down_1h = check_ema_cross(df_1h)

            df_1h['supertrend'] = calculate_supertrend(
                df_1h['high'], df_1h['low'], df_1h['close'],
                st_lookback, st_multiplier
            )
            st_1h = get_supertrend_direction(df_1h)

            df_4h = calculate_macd(df_4h)
            macd_state = get_macd_state(df_4h)
            macd_cross_up_4h, macd_cross_down_4h = check_macd_cross(df_4h)

            if st_1h is None or macd_state is None:
                print("Индикаторы содержат NaN, пропуск итерации")
                time.sleep(5)
                continue

            if macd_cross_up_4h:
                send_telegram_alert_signal("MACD CROSS UP")
            elif macd_cross_down_4h:
                send_telegram_alert_signal("MACD CROSS DOWN")

            # EMA-тренд — с предыдущего бара
            ema_trend_up   = df_1h['ema_fast'].iloc[-2] > df_1h['ema_slow'].iloc[-2]
            ema_trend_down = df_1h['ema_fast'].iloc[-2] < df_1h['ema_slow'].iloc[-2]

            # --- Комбинированные сигналы ---
            long_signal  = bool(ema_trend_up   and st_1h == 'GREEN' and macd_state == 'BULL')
            short_signal = bool(ema_trend_down and st_1h == 'RED'   and macd_state == 'BEAR')

            # --- Baseline / fresh-signal ---
            if first_iteration:
                prev_long_signal  = long_signal
                prev_short_signal = short_signal
                new_long_transition  = False
                new_short_transition = False
                print(f"Startup sync: LONG={long_signal} SHORT={short_signal}. "
                      f"Waiting for a new signal (no entry).")
                first_iteration = False
            else:
                new_long_transition  = long_signal  and not prev_long_signal
                new_short_transition = short_signal and not prev_short_signal
                prev_long_signal  = long_signal
                prev_short_signal = short_signal

            # === ВСЕГДА синхронизируем состояние с биржей ===
            info = get_position_info()
            position = info['side'] if info else None
            pnl = info['pnl_pct'] if info else 0.0
            pos_amt = info['amt'] if info else 0.0

            # --- Память о направлении последней позиции ---
            # Пока позиция активна — запоминаем её сторону.
            # После закрытия (position == None) last_traded_side НЕ сбрасываем,
            # поэтому повторный вход в ту же сторону блокируется.
            if position is not None:
                last_traded_side = position

            # Разблокировка: когда на графике появился явный противоположный сигнал
            # (устойчивый — противоположный активен, а "наш" уже нет).
            if position is None and last_traded_side == 'LONG'  and short_signal and not long_signal:
                last_traded_side = None
                print(f"{datetime.now()} - Разблокировка LONG-стороны: получен устойчивый SHORT-сигнал")
            elif position is None and last_traded_side == 'SHORT' and long_signal  and not short_signal:
                last_traded_side = None
                print(f"{datetime.now()} - Разблокировка SHORT-стороны: получен устойчивый LONG-сигнал")

            # ---------- STOP LOSS ----------
            if position is not None and pnl <= stop_loss_pct:
                stop_loss()
                send_telegram_alert(df_1h, df_4h, st_1h, macd_state)

            # ---------- ВХОД В LONG (свежий переход + не заблокировано) ----------
            elif position != 'LONG' and new_long_transition and last_traded_side != 'LONG':
                if position == 'SHORT':
                    close_position('SHORT', amount=pos_amt)   # BUY reduceOnly
                execute_trade('BUY')
                status = None
                send_telegram_alert(df_1h, df_4h, st_1h, macd_state)

            # ---------- TAKE PROFIT для LONG ----------
            elif position == 'LONG' and status is None and pnl >= 4.0:
                take_profit(0.0005)
                status = 'FIRST_TAKE_PROFIT'
            elif position == 'LONG' and status == 'FIRST_TAKE_PROFIT' and pnl >= 8.0:
                take_profit(0.0003)
                status = 'SECOND_TAKE_PROFIT'
            elif position == 'LONG' and status == 'SECOND_TAKE_PROFIT' and pnl >= 12.0:
                take_profit(0.0002)
                position = "LONG"
                status = None

            # ---------- ВХОД В SHORT (свежий переход + не заблокировано) ----------
            elif position != 'SHORT' and new_short_transition and last_traded_side != 'SHORT':
                if position == 'LONG':
                    close_position('LONG', amount=pos_amt)    # SELL reduceOnly
                execute_trade('SELL')
                status = None
                send_telegram_alert(df_1h, df_4h, st_1h, macd_state)

            # ---------- TAKE PROFIT для SHORT ----------
            elif position == 'SHORT' and status is None and pnl >= 4.0:
                take_profit(0.0005)
                status = 'FIRST_TAKE_PROFIT'
            elif position == 'SHORT' and status == 'FIRST_TAKE_PROFIT' and pnl >= 8.0:
                take_profit(0.0003)
                status = 'SECOND_TAKE_PROFIT'
            elif position == 'SHORT' and status == 'SECOND_TAKE_PROFIT' and pnl >= 12.0:
                take_profit(0.0002)
                position = "SHORT"
                status = None

            print(f"\n{datetime.now()}")
            print(f"Symbol: {symbol} | Position: {position} | PnL%: {pnl:.2f}")
            print(f"1H SuperTrend: {st_1h} | 4H MACD: {macd_state}")
            print(f"Signal now: LONG={long_signal} SHORT={short_signal} "
                  f"| NEW: LONG={new_long_transition} SHORT={new_short_transition}")
            print(f"Last traded side (lock): {last_traded_side}")
            print(f"Last close: {df_1h['close'].iloc[-1]:.5f}")

            time.sleep(5)

        except KeyboardInterrupt:
            print("Стратегия остановлена пользователем")
            break
        except Exception as e:
            print(f"Ошибка основного цикла: {e}")
            time.sleep(1)


if __name__ == "__main__":
    try:
        balance = bingx_request('GET', '/openApi/swap/v2/user/balance')
        print("Проверка баланса OK:", balance)
        main_loop()
    except Exception as e:
        print(f"Ошибка инициализации: {e}")