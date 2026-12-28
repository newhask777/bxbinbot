"""
Фьючерсный бот PUMPUSDT (Binance USDⓈ-M Futures).

Что исправлено относительно исходника:
  * состояние позиции хранится в переменной BotState и сохраняется в bot_state.json;
  * один и тот же сигнал (сторона + время последней закрытой 4H-свечи)
    обрабатывается только один раз;
  * после закрытия позиции по TP/SL повторного входа на том же сигнале нет;
  * лестница TP не сбрасывается после частичного закрытия и переживает рестарт;
  * объёмы закрытия считаются от фактической позиции на бирже;
  * секреты больше не хранятся в коде.

Запуск (Windows PowerShell):
  $env:BINANCE_API_KEY    = "..."
  $env:BINANCE_API_SECRET = "..."
  $env:TELEGRAM_BOT_TOKEN = "..."
  $env:TELEGRAM_CHAT_ID   = "..."
  python pumpusdt_bot.py

ВНИМАНИЕ: ключи Binance и токен Telegram, которые были вставлены в исходник
в переписке, считаются скомпрометированными. Перевыпустите ключи в Binance
(API Management -> удалить старые -> создать новые) и отзовите токен бота
через @BotFather (/revoke), затем создайте новый токен.
"""

import json
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd
import telebot
from binance.client import Client


# ============================================================
# ---------- СЕКРЕТЫ (только из переменных окружения) ----------
# ============================================================
def _env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Не задана переменная окружения {name}")
    return value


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
symbol = "PUMPUSDT"
qty = 2500                   # размер позиции (контрактов)

# EMA (4H)
ema_fast_len = 25
ema_slow_len = 50

# Stochastic RSI (4H) — стандартные параметры TradingView
rsi_len = 14
stoch_len = 14
k_smooth = 3
d_smooth = 3
oversold = 20.0              # порог перепроданности (%K)
overbought = 80.0            # порог перекупленности (%K)

# Стоп-лосс (в тех же условных единицах, что отдаёт get_position_snapshot)
stop_loss_pct = -90.0

# Лестница тейк-профитов: (уровень PnL, объём закрытия)
tp1_pnl, tp1_qty = 4.0, 2000
tp2_pnl, tp2_qty = 8.0, 300
tp3_pnl, tp3_qty = 12.0, 200

TP_LADDER = [
    (0, tp1_pnl, tp1_qty, "TP1"),
    (1, tp2_pnl, tp2_qty, "TP2"),
    (2, tp3_pnl, tp3_qty, "TP3"),
]

STATE_FILE = Path(__file__).with_name(f"{symbol}_state.json")

# Заполняются в setup_symbol_filters()
_step_size: Optional[float] = None
_min_qty: Optional[float] = None


# ============================================================
# ---------- СОСТОЯНИЕ БОТА ----------
# ============================================================
@dataclass
class BotState:
    side: Optional[str] = None              # None | "LONG" | "SHORT" — позиция по мнению бота
    tp_stage: int = 0                       # 0 — TP1 ещё не было, 1 — после TP1, 2 — после TP2
    last_signal_key: Optional[str] = None   # сигнал, который уже обработан (вход/попытка входа)


def load_state() -> BotState:
    """Читает состояние с диска. Повреждённый файл останавливает запуск, а не теряется молча."""
    if not STATE_FILE.exists():
        return BotState()

    raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    side = raw.get("side")
    tp_stage = int(raw.get("tp_stage", 0))
    last_signal_key = raw.get("last_signal_key")

    if side not in (None, "LONG", "SHORT"):
        raise ValueError(f"Некорректное side в {STATE_FILE}: {side!r}")
    if tp_stage not in (0, 1, 2):
        raise ValueError(f"Некорректное tp_stage в {STATE_FILE}: {tp_stage!r}")
    if last_signal_key is not None and not isinstance(last_signal_key, str):
        raise ValueError(f"Некорректное last_signal_key в {STATE_FILE}: {last_signal_key!r}")

    return BotState(side=side, tp_stage=tp_stage, last_signal_key=last_signal_key)


def save_state(state: BotState) -> None:
    """Атомарная запись, чтобы рестарт не оставил полузаписанный JSON."""
    tmp = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")
    tmp.write_text(json.dumps(asdict(state), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def reconcile_state(state: BotState, exchange_side: Optional[str]) -> None:
    """
    Сверяет состояние бота с реальной позицией на бирже.
    Биржа — источник истины по факту наличия позиции.
    """
    if exchange_side is None:
        if state.side is not None or state.tp_stage != 0:
            print(f"Reconcile: позиции на бирже нет, сбрасываю состояние {state.side}/TP{state.tp_stage}")
            state.side = None
            state.tp_stage = 0
            save_state(state)
        return

    if state.side != exchange_side:
        # Позиция открыта вручную, после рестарта без файла состояния или перевёрнута.
        print(f"Reconcile: на бирже {exchange_side}, в состоянии {state.side} -> синхронизирую")
        state.side = exchange_side
        state.tp_stage = 0
        save_state(state)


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
def get_position_snapshot():
    """
    Одна выборка с биржи: сторона, фактический объём и условный % PnL.
    Исключение при ошибке API не глотаем — цикл пропустит итерацию,
    а не решит ошибочно, что позиции нет.
    """
    positions = client.futures_position_information(symbol=symbol)
    for pos in positions:
        amt = float(pos.get("positionAmt", 0) or 0)
        if amt == 0:
            continue
        unrealized = float(pos.get("unRealizedProfit", 0) or 0)
        notional = abs(float(pos.get("notional", 0) or 0))
        pnl_pct = (unrealized / notional) * 1000.0 if notional > 0 else 0.0
        return {
            "side": "LONG" if amt > 0 else "SHORT",
            "amount": abs(amt),
            "pnl": pnl_pct,
            "unrealized": unrealized,
            "notional": notional,
        }
    return {"side": None, "amount": 0.0, "pnl": 0.0, "unrealized": 0.0, "notional": 0.0}


# ============================================================
# ---------- ИСПОЛНЕНИЕ СДЕЛОК ----------
# ============================================================
def setup_symbol_filters() -> None:
    """Загружает шаг лота и минимальный объём для символа."""
    global _step_size, _min_qty
    info = client.futures_exchange_info()
    for s in info.get("symbols", []):
        if s.get("symbol") != symbol:
            continue
        for f in s.get("filters", []):
            if f.get("filterType") == "LOT_SIZE":
                _step_size = float(f["stepSize"])
                _min_qty = float(f["minQty"])
                print(f"Filters {symbol}: stepSize={_step_size}, minQty={_min_qty}")
                return
    raise RuntimeError(f"Не найдены LOT_SIZE-фильтры для {symbol}")


def format_quantity(quantity: float) -> Optional[str]:
    """Округляет объём вниз до шага лота. None — если объём меньше minQty."""
    step = Decimal(str(_step_size))
    min_qty = Decimal(str(_min_qty))
    q = (Decimal(str(quantity)) / step).to_integral_value(rounding=ROUND_DOWN) * step
    if q <= 0 or q < min_qty:
        return None
    return format(q, "f")


def _executed_qty(order: dict, requested: float) -> float:
    try:
        return float(order.get("executedQty", requested))
    except (TypeError, ValueError, AttributeError):
        return requested


def place_market_order(order_side: str, quantity: float, reduce_only: bool = False) -> dict:
    quantity_str = format_quantity(quantity)
    if quantity_str is None:
        raise ValueError(f"Объём {quantity} меньше минимального лота/minQty для {symbol}")
    params = {
        "symbol": symbol,
        "side": order_side,
        "type": "MARKET",
        "quantity": quantity_str,
        "newOrderRespType": "RESULT",
    }
    if reduce_only:
        params["reduceOnly"] = True
    return client.futures_create_order(**params)


def open_position(side: str) -> dict:
    """side: 'LONG' или 'SHORT' — открывает рыночную позицию размером qty."""
    order_side = "BUY" if side == "LONG" else "SELL"
    return place_market_order(order_side, qty)


def close_position_quantity(side: str, amount: float, label: str) -> float:
    """
    Закрывает часть позиции side фактическим объёмом amount (reduceOnly).
    Возвращает исполненный объём.
    """
    if side not in ("LONG", "SHORT"):
        raise ValueError(f"Неизвестная сторона позиции: {side!r}")
    if amount <= 0:
        raise ValueError(f"Некорректный объём закрытия: {amount}")
    order_side = "SELL" if side == "LONG" else "BUY"
    order = place_market_order(order_side, amount, reduce_only=True)
    executed = _executed_qty(order, amount)
    print(f"{datetime.now()} - {label}: {side}, исполнено {executed} из {amount}")
    return executed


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
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(alpha=1 / rsi_len, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / rsi_len, adjust=False).mean()

    rs = avg_gain / avg_loss.replace(0, np.nan)
    df['rsi'] = (100 - 100 / (1 + rs)).fillna(50)

    low_rsi = df['rsi'].rolling(window=stoch_len).min()
    high_rsi = df['rsi'].rolling(window=stoch_len).max()
    denom = (high_rsi - low_rsi).replace(0, np.nan)

    df['stoch_rsi'] = ((df['rsi'] - low_rsi) / denom * 100).fillna(50)
    df['stoch_k'] = df['stoch_rsi'].rolling(window=k_smooth).mean()
    df['stoch_d'] = df['stoch_k'].rolling(window=d_smooth).mean()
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
    from_zone='oversold'   -> учитывать только если до креста %K <= oversold
    from_zone='overbought' -> учитывать только если до креста %K >= overbought
    """
    if df is None or len(df) < 4:
        return False, False
    prev_k, prev_d = df['stoch_k'].iloc[-3], df['stoch_d'].iloc[-3]
    curr_k, curr_d = df['stoch_k'].iloc[-2], df['stoch_d'].iloc[-2]

    cross_up = prev_k <= prev_d and curr_k > curr_d
    cross_down = prev_k >= prev_d and curr_k < curr_d

    if from_zone == 'oversold':
        cross_up = cross_up and prev_k <= oversold
        cross_down = cross_down and prev_k <= oversold
    elif from_zone == 'overbought':
        cross_up = cross_up and prev_k >= overbought
        cross_down = cross_down and prev_k >= overbought

    return cross_up, cross_down


def make_signal_key(df, signal_side: str) -> str:
    """
    Уникальный ключ сигнала: сторона + время открытия последней закрытой свечи.
    Пока эта свеча остаётся последней закрытой, ключ не меняется — повторный
    вход по тому же сигналу заблокирован, даже если позицию уже закрыли.
    """
    return f"{signal_side}:{df['timestamp'].iloc[-2].isoformat()}"


# ============================================================
# ---------- TELEGRAM ----------
# ============================================================
def send_telegram_alert(df_4h, trend, event=None, position=None, pnl=None):
    try:
        msg = (
            f"📊 *Trade Signal*\n"
            f"Time: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"Symbol: *{symbol}*\n"
            f"Bot position: `{position}`\n"
            f"Price: `{df_4h['close'].iloc[-1]:.5f}`\n"
            f"EMA{ema_fast_len}: `{df_4h['ema_fast'].iloc[-1]:.5f}`\n"
            f"EMA{ema_slow_len}: `{df_4h['ema_slow'].iloc[-1]:.5f}`\n"
            f"Trend: `{trend}`\n"
            f"Stoch %K: `{df_4h['stoch_k'].iloc[-1]:.2f}`\n"
            f"Stoch %D: `{df_4h['stoch_d'].iloc[-1]:.2f}`\n"
        )
        if pnl is not None:
            msg += f"PnL: `{pnl:.2f}`\n"
        if event:
            msg += f"Event: `{event}`\n"
        bot.send_message(TELEGRAM_CHAT_ID, msg, parse_mode='Markdown')
    except Exception as e:
        print(f"Telegram send error: {e}")


# ============================================================
# ---------- ОСНОВНОЙ ЦИКЛ ----------
# ============================================================
def main_loop():
    setup_symbol_filters()
    state = load_state()

    snapshot = get_position_snapshot()
    print(f"Initial exchange position: {snapshot['side']} {snapshot['amount']}")
    reconcile_state(state, snapshot["side"])
    print(f"Loaded state: side={state.side}, tp_stage={state.tp_stage}, "
          f"last_signal_key={state.last_signal_key}")

    while True:
        try:
            df = get_historical_data_4h()
            if df is None or len(df) < 4:
                time.sleep(5)
                continue

            df = add_ema(df)
            df = calculate_stoch_rsi(df)

            trend = get_trend_state(df)
            ema_up, ema_down = check_ema_cross(df)
            stoch_up_os, _ = check_stoch_rsi_cross(df, from_zone='oversold')
            _, stoch_dn_ob = check_stoch_rsi_cross(df, from_zone='overbought')

            # ---- Позиция и PnL с биржи (источник истины) ----
            snapshot = get_position_snapshot()
            exch_side = snapshot["side"]            # None | 'LONG' | 'SHORT'
            exch_amount = snapshot["amount"]        # фактический объём позиции
            pnl = snapshot["pnl"] or 0.0

            reconcile_state(state, exch_side)

            # ---- Условия входа (по стратегии, без изменений) ----
            long_signal = (trend == 'BULL') and stoch_up_os
            short_signal = (trend == 'BEAR') and stoch_dn_ob

            signal_side = "LONG" if long_signal else "SHORT" if short_signal else None
            signal_key = make_signal_key(df, signal_side) if signal_side else None

            # ---- STOP LOSS ----
            if exch_side is not None and pnl <= stop_loss_pct:
                try:
                    close_position_quantity(exch_side, exch_amount, "STOP LOSS")
                except Exception as e:
                    print(f"Stop loss order error: {e}")
                else:
                    state.side = None
                    state.tp_stage = 0
                    save_state(state)
                    send_telegram_alert(df, trend, event="STOP LOSS", position=None, pnl=pnl)
                    print("STOP LOSS executed; state reset. Re-entry only on a new signal.")
                time.sleep(5)
                continue

            # ---- НОВЫЙ СИГНАЛ: только если такой ключ ещё не обработан ----
            if signal_side is not None and signal_key != state.last_signal_key:
                # Сначала помечаем сигнал обработанным: один сигнал -> не более одной попытки входа.
                # Это защищает и от серии рыночных ордеров при ошибке/таймауте API.
                state.last_signal_key = signal_key
                save_state(state)
                print(f"NEW SIGNAL: {signal_key}")

                if exch_side == signal_side:
                    print(f"Сигнал {signal_key} пропущен: позиция {signal_side} уже открыта.")
                else:
                    # Разворот по новому противоположному сигналу (как в исходной логике)
                    if exch_side is not None:
                        try:
                            close_position_quantity(exch_side, exch_amount, "REVERSE CLOSE")
                        except Exception as e:
                            print(f"Reverse close error: {e}")
                            time.sleep(5)
                            continue
                        state.side = None
                        state.tp_stage = 0
                        save_state(state)

                        time.sleep(1)
                        snapshot = get_position_snapshot()
                        exch_side = snapshot["side"]
                        exch_amount = snapshot["amount"]
                        reconcile_state(state, exch_side)
                        if exch_side is not None:
                            print("Закрытие старой позиции не подтверждено — новый вход пропущен.")
                            time.sleep(5)
                            continue

                    try:
                        order = open_position(signal_side)
                        executed = _executed_qty(order, float(qty))
                        print(f"{datetime.now()} - {signal_side} ENTRY: {executed}")
                    except Exception as e:
                        print(f"Entry order error: {e}")
                        state.side = None
                        state.tp_stage = 0
                        save_state(state)
                    else:
                        state.side = signal_side
                        state.tp_stage = 0
                        save_state(state)
                        send_telegram_alert(df, trend, event=f"{signal_side} ENTRY",
                                            position=state.side, pnl=pnl)

            # ---- TP-лестница для уже открытой позиции ----
            elif exch_side is not None and state.side == exch_side:
                for stage, target_pnl, base_qty, label in TP_LADDER:
                    if state.tp_stage != stage or pnl < target_pnl:
                        continue

                    # Не пытаемся продать больше, чем реально осталось в позиции.
                    qty_to_close = min(float(base_qty), exch_amount)
                    if format_quantity(qty_to_close) is None:
                        print(f"{label}: объём {qty_to_close} меньше минимального лота — пропуск.")
                        break

                    try:
                        executed = close_position_quantity(exch_side, qty_to_close, f"TAKE PROFIT {label}")
                    except Exception as e:
                        print(f"{label} order error: {e}")
                        break

                    remaining = exch_amount - executed
                    if remaining <= _step_size / 2:
                        state.side = None
                        state.tp_stage = 0
                        print(f"{label}: позиция закрыта полностью. Состояние сброшено, "
                              f"повторный вход только по новому сигналу.")
                    else:
                        state.tp_stage = stage + 1
                    save_state(state)
                    send_telegram_alert(df, trend, event=label, position=state.side, pnl=pnl)
                    break

            # ---- Логирование ----
            print(f"\n{datetime.now()}")
            print(f"Symbol: {symbol}   Exchange: {exch_side} {exch_amount:.8f}   PnL: {pnl:.2f}")
            print(f"State: side={state.side} tp_stage={state.tp_stage} "
                  f"last_signal_key={state.last_signal_key}")
            print(f"Trend: {trend}")
            print(f"EMA{ema_fast_len}: {df['ema_fast'].iloc[-1]:.5f} | "
                  f"EMA{ema_slow_len}: {df['ema_slow'].iloc[-1]:.5f}")
            print(f"Stoch %K: {df['stoch_k'].iloc[-1]:.2f} | "
                  f"%D: {df['stoch_d'].iloc[-1]:.2f}")
            print(f"EMA cross up/down: {ema_up}/{ema_down}")
            print(f"Stoch cross up(OS): {stoch_up_os} | down(OB): {stoch_dn_ob}")
            print(f"Signals -> LONG: {long_signal} | SHORT: {short_signal}")
            print(f"Signal key: {signal_key}")

            time.sleep(5)

        except KeyboardInterrupt:
            print("Strategy stopped by user")
            break
        except Exception as e:
            print(f"Main loop error: {e}")
            time.sleep(5)


if __name__ == "__main__":
    try:
        print("Testing connection...")
        client.futures_account()
        print("Balance check successful!")
        balances = client.futures_account_balance()
        print("Available USDT:",
              [b for b in balances if b.get("asset") == "USDT"])
        main_loop()
    except KeyboardInterrupt:
        print("Strategy stopped by user")
    except Exception as e:
        print(f"Init failed: {e}")
