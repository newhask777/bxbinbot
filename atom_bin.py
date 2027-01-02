"""
Бот ATOMUSDT — Binance USDⓈ-M Futures (вариант с ОДНИМ тейк-профитом).

Логика:
  LONG :  1H EMA7 > EMA20  AND  4H SuperTrend GREEN  AND  4H MACD line > signal
  SHORT:  1H EMA7 < EMA20  AND  4H SuperTrend RED    AND  4H MACD line < signal

  TP: +5% ROE  → закрыть 100% позиции
  SL: -12% ROE (фиксированный, без трейлинга)

  Антиреинтри: после закрытия по SL блокируем сигналы в ту же сторону,
               пока не откроется противоположная позиция.

  MACD guard: вход только на ≥2 свече после кроссовера MACD 4H
              (счётчики сохраняются в JSON — restart-safe).

  Управление позицией реализовано ЛОКАЛЬНО: бот сам отслеживает ROE
  и выставляет рыночный reduceOnly ордер при достижении TP/SL.

  Размер позиции: POSITION_COINS — количество монет (ATOM), задаётся вручную.
  Например POSITION_COINS = 10.0 → бот купит/продаст 10 ATOM
  (количество округляется вниз по stepSize биржи).
  Нотионал и маржа при этом считаются автоматически от текущей цены.
  Плечо бот не выставляет сам — задайте 5x для ATOMUSDT вручную в Binance.

PnL/ROE считается как в Binance: unRealizedProfit / margin * 100.

Ключи ТОЛЬКО из переменных окружения:
  BINANCE_API_KEY, BINANCE_API_SECRET, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

Запуск:
  BINANCE_API_KEY=... BINANCE_API_SECRET=... \
  TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=... python atom_bot_single_tp.py

Пример systemd unit (atom_bin_single.service):
  [Service]
  Environment="BINANCE_API_KEY=..."
  Environment="BINANCE_API_SECRET=..."
  Environment="TELEGRAM_BOT_TOKEN=..."
  Environment="TELEGRAM_CHAT_ID=..."
  ExecStart=/usr/bin/python3 /path/to/atom_bot_single_tp.py
  Restart=always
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
# ---------- СЕКРЕТЫ (только из переменных окружения) --------
# ============================================================
def _env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Не задана переменная окружения {name}")
    return value


API_KEY = 'gP40lZgixXTnm3dJu3MmFFykug0WdHqbMNxVsKdnQnICSiQFlJse0td2UDXY2Nx9'
API_SECRET = 'I5ilqdj2hRBDIQaDlNrbEeooAjm8xZMWAejexKpVL9MP0KIp2N4JacRrTWE0rTAU'

# Telegram api tokens
TELEGRAM_BOT_TOKEN = '8968569374:AAGW76iTBj-dcA6hmQ3EgkO5pwbExNAuijA'
TELEGRAM_CHAT_ID = '5650732610'

bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN)
client = Client(API_KEY, API_SECRET)


# ============================================================
# ---------- КОНФИГ СТРАТЕГИИ -------------------------------
# ============================================================
symbol = "ATOMUSDT"
timeframe_entry = "1h"
timeframe_trend = "4h"

# Размер позиции в МОНЕТАХ (ATOM), задаётся вручную.
# Бот купит/продаст ровно столько монет (с округлением вниз по stepSize).
POSITION_COINS = 15 # ATOM (монеты)

# EMA (1H)
ema_fast = 7
ema_slow = 20

# SuperTrend (4H)
st_lookback = 12
st_multiplier = 2.5

# MACD (4H)
macd_fast = 12
macd_slow = 26
macd_signal = 9

# --- TP / SL (в % ROE, зависит от плеча) ---
take_profit_roe = 5.0     # +5% ROE → закрыть всё
stop_loss_roe = -12.0     # -12% ROE → закрыть всё

# --- MACD crossover guard ---
macd_crossover_wait_candles = 2

# Файл состояния
STATE_FILE = Path(__file__).with_name(f"{symbol}_state.json")

# Заполняются в setup_symbol_filters()
_step_size: Optional[float] = None
_min_qty: Optional[float] = None


# ============================================================
# ---------- СОСТОЯНИЕ БОТА ---------------------------------
# ============================================================
@dataclass
class BotState:
    side: Optional[str] = None              # None | "LONG" | "SHORT"
    entry_price: float = 0.0
    qty: float = 0.0

    last_signal_key: Optional[str] = None
    last_closed_side: Optional[str] = None

    macd_cross_candles_long: int = 0
    macd_cross_candles_short: int = 0
    macd_bull_prev: Optional[bool] = None


def load_state() -> BotState:
    if not STATE_FILE.exists():
        return BotState()
    raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))

    side = raw.get("side")
    if side not in (None, "LONG", "SHORT"):
        raise ValueError(f"Некорректный side: {side!r}")

    lcs = raw.get("last_closed_side")
    if lcs not in (None, "LONG", "SHORT"):
        raise ValueError(f"Некорректный last_closed_side: {lcs!r}")

    mbp = raw.get("macd_bull_prev")
    if mbp not in (None, True, False):
        raise ValueError(f"Некорректный macd_bull_prev: {mbp!r}")

    # совместимость со state-файлом старой версии (там было current_qty)
    qty = raw.get("qty", raw.get("current_qty", 0))

    return BotState(
        side=side,
        entry_price=float(raw.get("entry_price", 0) or 0),
        qty=float(qty or 0),
        last_signal_key=raw.get("last_signal_key"),
        last_closed_side=lcs,
        macd_cross_candles_long=int(raw.get("macd_cross_candles_long", 0) or 0),
        macd_cross_candles_short=int(raw.get("macd_cross_candles_short", 0) or 0),
        macd_bull_prev=mbp,
    )


def _json_default(o):
    """Fallback для JSON: numpy-скаляры → нативные Python-типы."""
    if isinstance(o, np.bool_):
        return bool(o)
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.floating):
        return float(o)
    raise TypeError(f"Object of type {o.__class__.__name__} is not JSON serializable")


def save_state(state: BotState) -> None:
    tmp = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")
    d = asdict(state)
    if d.get("macd_bull_prev") is not None:
        d["macd_bull_prev"] = bool(d["macd_bull_prev"])
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2, default=_json_default),
                   encoding="utf-8")
    os.replace(tmp, STATE_FILE)


# ============================================================
# ---------- ДАННЫЕ -----------------------------------------
# ============================================================
def get_kline(interval: str, limit: int = 200) -> Optional[pd.DataFrame]:
    try:
        raw = client.futures_klines(symbol=symbol, interval=interval, limit=limit)
    except Exception as e:
        print(f"Kline fetch error ({interval}): {e}")
        return None
    if not raw:
        return None
    df = pd.DataFrame(raw, columns=[
        "timestamp", "open", "high", "low", "close", "volume",
        "close_time", "quote_volume", "trades",
        "taker_buy_base", "taker_buy_quote", "ignore",
    ])
    df["timestamp"] = pd.to_datetime(df["timestamp"].astype(int), unit="ms")
    for c in ["open", "high", "low", "close", "volume"]:
        df[c] = df[c].astype(float)
    return df[["timestamp", "open", "high", "low", "close", "volume"]]


# ============================================================
# ---------- ПОЗИЦИЯ / ROE ----------------------------------
# ============================================================
def get_position_snapshot() -> dict:
    """
    Возвращает данные позиции с биржи.
    pnl — ROE% = unRealizedProfit / margin * 100.
    """
    positions = client.futures_position_information(symbol=symbol)
    for pos in positions:
        if pos.get("symbol") != symbol:
            continue
        amt = float(pos.get("positionAmt", 0) or 0)
        if amt == 0:
            continue

        entry = float(pos.get("entryPrice", 0) or 0)
        mark = float(pos.get("markPrice", 0) or 0)
        unrealized = float(pos.get("unRealizedProfit", 0) or 0)
        notional = abs(float(pos.get("notional", 0) or 0))
        leverage = float(pos.get("leverage", 1) or 1)
        init_margin = float(pos.get("initialMargin", 0) or 0)
        iso_margin = float(pos.get("isolatedMargin", 0) or 0)

        if iso_margin > 0:
            margin = iso_margin
        elif init_margin > 0:
            margin = init_margin
        else:
            margin = notional / leverage if leverage > 0 else 0.0

        pnl_roe = (unrealized / margin * 100.0) if margin > 0 else 0.0

        if entry > 0 and mark > 0:
            pnl_price = ((mark - entry) / entry * 100.0) if amt > 0 \
                        else ((entry - mark) / entry * 100.0)
        else:
            pnl_price = 0.0

        return {
            "side": "LONG" if amt > 0 else "SHORT",
            "amount": abs(amt),
            "entry": entry,
            "mark": mark,
            "leverage": leverage,
            "margin": margin,
            "unrealized": unrealized,
            "notional": notional,
            "pnl": pnl_roe,
            "pnl_price": pnl_price,
        }

    return {
        "side": None, "amount": 0.0, "entry": 0.0, "mark": 0.0,
        "leverage": 0.0, "margin": 0.0, "unrealized": 0.0, "notional": 0.0,
        "pnl": 0.0, "pnl_price": 0.0,
    }


# ============================================================
# ---------- ИСПОЛНЕНИЕ СДЕЛОК ------------------------------
# ============================================================
def setup_symbol_filters() -> None:
    global _step_size, _min_qty
    info = client.futures_exchange_info()
    symbols = info.get("symbols", [])

    target = None
    for s in symbols:
        if s.get("symbol") == symbol:
            target = s
            break
    if target is None:
        raise RuntimeError(f"Символ {symbol} не найден в USDⓈ-M Futures Binance.")

    chosen = None
    for f in target.get("filters", []):
        if f.get("filterType") == "LOT_SIZE":
            chosen = f
            break
    if chosen is None:
        for f in target.get("filters", []):
            if f.get("filterType") == "MARKET_LOT_SIZE":
                chosen = f
                break
    if chosen is None:
        raise RuntimeError(f"У {symbol} нет LOT_SIZE/MARKET_LOT_SIZE")

    _step_size = float(chosen["stepSize"])
    _min_qty = float(chosen["minQty"])
    print(f"Filters {symbol}: stepSize={_step_size}, minQty={_min_qty}")


def _round_down(quantity: float) -> Decimal:
    step = Decimal(str(_step_size))
    return (Decimal(str(quantity)) / step).to_integral_value(rounding=ROUND_DOWN) * step


def place_market_order(order_side: str, quantity: float,
                       reduce_only: bool = False) -> dict:
    q = _round_down(quantity)
    if q <= 0:
        raise ValueError(f"Quantity {quantity} округляется в 0 (stepSize={_step_size})")
    if not reduce_only and q < Decimal(str(_min_qty)):
        raise ValueError(f"Quantity {q} < minQty={_min_qty}")

    params = {
        "symbol": symbol,
        "side": order_side,
        "type": "MARKET",
        "quantity": format(q, "f"),
        "newOrderRespType": "RESULT",
    }
    if reduce_only:
        params["reduceOnly"] = True
    return client.futures_create_order(**params)


def _executed_qty(order: dict, requested: float) -> float:
    try:
        return float(order.get("executedQty", requested))
    except (TypeError, ValueError, AttributeError):
        return requested


# ============================================================
# ---------- ИНДИКАТОРЫ ------------------------------------
# ============================================================
def add_ema(df: pd.DataFrame) -> pd.DataFrame:
    df["ema_fast"] = df["close"].ewm(span=ema_fast, adjust=False).mean()
    df["ema_slow"] = df["close"].ewm(span=ema_slow, adjust=False).mean()
    return df


def ema_trend_is_up(df: pd.DataFrame) -> bool:
    """EMA7 > EMA20 на последней ЗАКРЫТОЙ 1H-свече."""
    return bool(df["ema_fast"].iloc[-2] > df["ema_slow"].iloc[-2])


def calculate_supertrend(high, low, close,
                         lookback: int = st_lookback,
                         multiplier: float = st_multiplier):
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
            final_upper.iloc[i] = (
                upper_band.iloc[i]
                if (upper_band.iloc[i] < final_upper.iloc[i - 1])
                or (close.iloc[i - 1] > final_upper.iloc[i - 1])
                else final_upper.iloc[i - 1]
            )
            final_lower.iloc[i] = (
                lower_band.iloc[i]
                if (lower_band.iloc[i] > final_lower.iloc[i - 1])
                or (close.iloc[i - 1] < final_lower.iloc[i - 1])
                else final_lower.iloc[i - 1]
            )

    supertrend = pd.Series(index=close.index, dtype=float)
    for i in range(len(supertrend)):
        if i == 0:
            supertrend.iloc[i] = final_upper.iloc[i]
        elif supertrend.iloc[i - 1] == final_upper.iloc[i - 1]:
            supertrend.iloc[i] = (
                final_lower.iloc[i] if close.iloc[i] > final_upper.iloc[i]
                else final_upper.iloc[i]
            )
        elif supertrend.iloc[i - 1] == final_lower.iloc[i - 1]:
            supertrend.iloc[i] = (
                final_upper.iloc[i] if close.iloc[i] < final_lower.iloc[i]
                else final_lower.iloc[i]
            )
        else:
            supertrend.iloc[i] = supertrend.iloc[i - 1]

    uptrend = pd.Series(np.where(close > supertrend, supertrend, np.nan), index=close.index)
    downtrend = pd.Series(np.where(close < supertrend, supertrend, np.nan), index=close.index)
    return supertrend, uptrend, downtrend


def supertrend_is_green(df: pd.DataFrame) -> bool:
    """close > supertrend на последней ЗАКРЫТОЙ 4H-свече."""
    return bool(df["close"].iloc[-2] > df["supertrend"].iloc[-2])


def add_macd(df: pd.DataFrame) -> pd.DataFrame:
    ema_f = df["close"].ewm(span=macd_fast, adjust=False).mean()
    ema_s = df["close"].ewm(span=macd_slow, adjust=False).mean()
    df["macd_line"] = ema_f - ema_s
    df["macd_signal"] = df["macd_line"].ewm(span=macd_signal, adjust=False).mean()
    df["macd_hist"] = df["macd_line"] - df["macd_signal"]
    return df


def macd_is_bullish(df: pd.DataFrame) -> bool:
    """MACD line > signal на последней ЗАКРЫТОЙ 4H-свече."""
    return bool(df["macd_line"].iloc[-2] > df["macd_signal"].iloc[-2])


# ============================================================
# --- ЗАЩИТА ВХОДА: СЧЁТЧИК СВЕЧЕЙ ПОСЛЕ КРОССОВЕРА MACD 4H -
# ============================================================
def detect_macd_crossover(df_4h: pd.DataFrame) -> tuple:
    if len(df_4h) < 4:
        return False, False
    prev_line = df_4h["macd_line"].iloc[-3]
    prev_signal = df_4h["macd_signal"].iloc[-3]
    curr_line = df_4h["macd_line"].iloc[-2]
    curr_signal = df_4h["macd_signal"].iloc[-2]
    cross_up = (prev_line <= prev_signal) and (curr_line > curr_signal)
    cross_down = (prev_line >= prev_signal) and (curr_line < curr_signal)
    return bool(cross_up), bool(cross_down)


def update_macd_crossover_state(state: BotState, df_4h: pd.DataFrame) -> BotState:
    macd_bull = macd_is_bullish(df_4h)

    if state.macd_bull_prev is None:
        state.macd_bull_prev = bool(macd_bull)
        state.macd_cross_candles_long = 0
        state.macd_cross_candles_short = 0
        save_state(state)
        print(f"MACD guard: INIT sync (macd_bull={macd_bull}). "
              f"Entry blocked until {macd_crossover_wait_candles} candles after crossover.")
        return state

    cross_up, cross_down = detect_macd_crossover(df_4h)

    if cross_up:
        state.macd_cross_candles_long = 1
        state.macd_cross_candles_short = 0
        state.macd_bull_prev = True
        print("MACD 4H CROSSOVER ↑ BULLISH (candles_long=1)")
    elif cross_down:
        state.macd_cross_candles_long = 0
        state.macd_cross_candles_short = 1
        state.macd_bull_prev = False
        print("MACD 4H CROSSOVER ↓ BEARISH (candles_short=1)")
    else:
        if macd_bull and state.macd_bull_prev:
            state.macd_cross_candles_long += 1
        elif macd_bull and not state.macd_bull_prev:
            state.macd_cross_candles_long = 1
            state.macd_cross_candles_short = 0
            state.macd_bull_prev = True
        elif not macd_bull and not state.macd_bull_prev:
            state.macd_cross_candles_short += 1
        elif not macd_bull and state.macd_bull_prev:
            state.macd_cross_candles_long = 0
            state.macd_cross_candles_short = 1
            state.macd_bull_prev = False

    MAX_CANDLES = 1000
    state.macd_cross_candles_long = min(state.macd_cross_candles_long, MAX_CANDLES)
    state.macd_cross_candles_short = min(state.macd_cross_candles_short, MAX_CANDLES)

    save_state(state)
    return state


def macd_entry_allowed(state: BotState, signal_side: str) -> bool:
    if state.macd_bull_prev is None:
        return False
    if signal_side == "LONG":
        allowed = state.macd_cross_candles_long >= macd_crossover_wait_candles
        if not allowed:
            print(f"  ⛔ LONG BLOCKED: candles_long={state.macd_cross_candles_long} "
                  f"(need ≥ {macd_crossover_wait_candles})")
        return allowed
    else:
        allowed = state.macd_cross_candles_short >= macd_crossover_wait_candles
        if not allowed:
            print(f"  ⛔ SHORT BLOCKED: candles_short={state.macd_cross_candles_short} "
                  f"(need ≥ {macd_crossover_wait_candles})")
        return allowed


# ============================================================
# ---------- КЛЮЧ СИГНАЛА ----------------------------------
# ============================================================
def make_signal_key(df_4h: pd.DataFrame, side: str) -> str:
    return f"{side}:{df_4h['timestamp'].iloc[-2].isoformat()}"


# ============================================================
# ---------- TELEGRAM --------------------------------------
# ============================================================
def send_telegram_alert(df_1h, df_4h, event=None, state=None,
                        pnl_roe=None, pnl_price=None):
    try:
        msg = (
            f"🤖 *ATOM Bot (Single TP)*\n"
            f"Time: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"Symbol: *{symbol}*\n"
        )
        if state is not None and state.side is not None:
            msg += (f"Position: `{state.side}` qty `{state.qty:.4f}`\n"
                    f"Entry: `{state.entry_price:.5f}`\n")
        elif state is not None:
            msg += "Position: `FLAT`\n"

        if state is not None and state.macd_bull_prev is not None:
            msg += (f"MACD guard: L={state.macd_cross_candles_long}/"
                    f"{macd_crossover_wait_candles} "
                    f"S={state.macd_cross_candles_short}/"
                    f"{macd_crossover_wait_candles}\n")

        msg += f"Price: `{df_1h['close'].iloc[-1]:.5f}`\n"
        if pnl_roe is not None:
            msg += f"ROE: `{pnl_roe:.2f}%`\n"
        if pnl_price is not None:
            msg += f"Price move: `{pnl_price:.2f}%`\n"

        st_text = "GREEN" if supertrend_is_green(df_4h) else "RED"
        msg += (
            f"1H EMA{ema_fast}: `{df_1h['ema_fast'].iloc[-1]:.5f}`\n"
            f"1H EMA{ema_slow}: `{df_1h['ema_slow'].iloc[-1]:.5f}`\n"
            f"4H ST: `{st_text}`\n"
            f"4H MACD: `{df_4h['macd_line'].iloc[-1]:.5f}` / "
            f"`{df_4h['macd_signal'].iloc[-1]:.5f}`\n"
            f"TP: +{take_profit_roe}% ROE (100%) | SL: {stop_loss_roe}% ROE\n"
        )
        if event:
            msg += f"Event: `{event}`\n"
        bot.send_message(TELEGRAM_CHAT_ID, msg, parse_mode="Markdown")
    except Exception as e:
        print(f"Telegram send error: {e}")


# ============================================================
# ---------- ОСНОВНОЙ ЦИКЛ ---------------------------------
# ============================================================
def main_loop():
    setup_symbol_filters()
    state = load_state()

    snapshot = get_position_snapshot()
    print(f"Initial exchange position: {snapshot['side']} {snapshot['amount']}")
    print(f"Loaded state: side={state.side} qty={state.qty} "
          f"last_signal_key={state.last_signal_key} "
          f"last_closed_side={state.last_closed_side}")
    print(f"MACD guard: macd_bull_prev={state.macd_bull_prev} "
          f"L={state.macd_cross_candles_long} S={state.macd_cross_candles_short}")

    # Reconcile при старте
    if snapshot["side"] is None and state.side is not None:
        print("Reconcile: позиции нет на бирже, сбрасываю")
        state.side = None
        state.entry_price = 0.0
        state.qty = 0.0
        save_state(state)
    elif snapshot["side"] is not None:
        if state.side != snapshot["side"] or state.qty <= 0:
            print(f"Reconcile: биржа={snapshot['side']}, state={state.side} → синхронизирую")
            state.side = snapshot["side"]
            state.entry_price = snapshot["entry"]
            state.qty = snapshot["amount"]
            save_state(state)
        elif snapshot["amount"] > 0:
            # обновляем размер/цену по факту биржи
            state.qty = snapshot["amount"]
            if snapshot["entry"] > 0:
                state.entry_price = snapshot["entry"]

    while True:
        try:
            df_1h = get_kline(timeframe_entry, limit=200)
            df_4h = get_kline(timeframe_trend, limit=200)

            if df_1h is None or df_4h is None or len(df_1h) < 3 or len(df_4h) < 3:
                time.sleep(5)
                continue

            # ── 1H: EMA ──
            df_1h = add_ema(df_1h)
            ema_up = ema_trend_is_up(df_1h)

            # ── 4H: SuperTrend + MACD ──
            df_4h["supertrend"], _, _ = calculate_supertrend(
                df_4h["high"], df_4h["low"], df_4h["close"],
                st_lookback, st_multiplier,
            )
            st_green = supertrend_is_green(df_4h)
            df_4h = add_macd(df_4h)
            macd_bull = macd_is_bullish(df_4h)

            # ── MACD guard ──
            state = update_macd_crossover_state(state, df_4h)

            # ── Композитный сигнал ──
            long_signal = ema_up and st_green and macd_bull
            short_signal = (not ema_up) and (not st_green) and (not macd_bull)

            signal_side = "LONG" if long_signal else ("SHORT" if short_signal else None)
            signal_key = make_signal_key(df_4h, signal_side) if signal_side else None

            # ── Позиция и ROE с биржи ──
            snapshot = get_position_snapshot()
            exch_side = snapshot["side"]
            exch_amount = snapshot["amount"]
            pnl = snapshot["pnl"]
            pnl_price = snapshot["pnl_price"]

            # Reconcile каждый цикл
            if exch_side is None and state.side is not None:
                print("Reconcile: позиция исчезла с биржи")
                state.side = None
                state.entry_price = 0.0
                state.qty = 0.0
                save_state(state)

            # ══════════════════════════════════════════════════
            # УПРАВЛЕНИЕ ПОЗИЦИЕЙ (один TP + фиксированный SL)
            # ══════════════════════════════════════════════════
            if exch_side is not None and state.side == exch_side:
                # ── TAKE PROFIT (полное закрытие) ──
                if pnl >= take_profit_roe:
                    print(f"{datetime.now()} - TAKE PROFIT  ROE={pnl:.2f}%  "
                          f"price={pnl_price:.2f}%")
                    try:
                        order_side = "SELL" if exch_side == "LONG" else "BUY"
                        place_market_order(order_side, exch_amount, reduce_only=True)
                        time.sleep(0.5)
                        state.side = None
                        state.entry_price = 0.0
                        state.qty = 0.0
                        # TP не включаем антиреинтри (как в бэктесте)
                        save_state(state)
                        send_telegram_alert(df_1h, df_4h,
                                            event=f"TP ({pnl:.2f}% ROE, close 100%)",
                                            state=state, pnl_roe=pnl,
                                            pnl_price=pnl_price)
                    except Exception as e:
                        print(f"TP order error: {e}")
                    time.sleep(5)
                    continue

                # ── STOP LOSS (фиксированный, -12% ROE) ──
                if pnl <= stop_loss_roe:
                    print(f"{datetime.now()} - STOP LOSS  ROE={pnl:.2f}%  "
                          f"price={pnl_price:.2f}%")
                    try:
                        order_side = "SELL" if exch_side == "LONG" else "BUY"
                        place_market_order(order_side, exch_amount, reduce_only=True)
                        time.sleep(0.5)
                        sl_side = exch_side
                        state.side = None
                        state.entry_price = 0.0
                        state.qty = 0.0
                        state.last_closed_side = sl_side
                        save_state(state)
                        send_telegram_alert(df_1h, df_4h,
                                            event=f"SL ({pnl:.2f}% ROE)",
                                            state=state, pnl_roe=pnl,
                                            pnl_price=pnl_price)
                    except Exception as e:
                        print(f"SL order error: {e}")
                    time.sleep(5)
                    continue

                # ── РЕВЕРС (противоположный композитный сигнал) ──
                reverse_signal = ((exch_side == "LONG" and short_signal) or
                                  (exch_side == "SHORT" and long_signal))
                if reverse_signal:
                    print(f"{datetime.now()} - REVERSE signal, closing {exch_side}")
                    try:
                        order_side = "SELL" if exch_side == "LONG" else "BUY"
                        place_market_order(order_side, exch_amount, reduce_only=True)
                        time.sleep(0.5)
                        state.side = None
                        state.entry_price = 0.0
                        state.qty = 0.0
                        state.last_closed_side = None
                        save_state(state)
                        send_telegram_alert(df_1h, df_4h,
                                            event=f"REVERSE close ({pnl:.2f}% ROE)",
                                            state=state, pnl_roe=pnl,
                                            pnl_price=pnl_price)
                        time.sleep(1)
                        # fall-through — откроем новую позицию ниже
                    except Exception as e:
                        print(f"Reverse close error: {e}")
                        time.sleep(5)
                        continue

            # ══════════════════════════════════════════════════
            # ВХОД В НОВУЮ ПОЗИЦИЮ
            # ══════════════════════════════════════════════════
            exch_side = get_position_snapshot()["side"]

            if exch_side is None and signal_side is not None \
                    and signal_key != state.last_signal_key:
                state.last_signal_key = signal_key
                save_state(state)
                print(f"NEW SIGNAL: {signal_key}")

                if state.last_closed_side == signal_side:
                    print(f"  → Заблокирован антиреинтри "
                          f"(last_closed={state.last_closed_side})")
                elif not macd_entry_allowed(state, signal_side):
                    print("  → Заблокирован MACD guard")
                else:
                    try:
                        mark_price = snapshot["mark"]
                        if mark_price <= 0:
                            mark_price = df_1h["close"].iloc[-1]

                        if POSITION_COINS <= 0:
                            raise ValueError(
                                f"POSITION_COINS должно быть > 0, сейчас {POSITION_COINS}"
                            )
                        qty = POSITION_COINS
                        entry_side = "BUY" if signal_side == "LONG" else "SELL"
                        order = place_market_order(entry_side, qty)
                        executed = _executed_qty(order, qty)
                        print(f"{datetime.now()} - {signal_side} ENTRY: {executed}")

                        state.side = signal_side
                        state.entry_price = mark_price
                        state.qty = executed
                        state.last_closed_side = None
                        save_state(state)
                        send_telegram_alert(df_1h, df_4h,
                                            event=f"{signal_side} ENTRY "
                                                  f"({executed:.4f} @ {mark_price:.5f})",
                                            state=state, pnl_roe=0.0)
                    except Exception as e:
                        print(f"Entry error: {e}")
                        state.side = None
                        save_state(state)

            # ══════════════════════════════════════════════════
            # ЛОГИРОВАНИЕ
            # ══════════════════════════════════════════════════
            print(f"\n{datetime.now()}")
            print(f"Symbol: {symbol}")
            print(f"Exchange: {exch_side} {exch_amount:.4f} | "
                  f"ROE={pnl:.2f}% | price={pnl_price:.2f}% | "
                  f"unrealized={snapshot['unrealized']:.4f} USDT | "
                  f"lev={snapshot['leverage']:.0f}x | "
                  f"entry={snapshot['entry']:.5f} mark={snapshot['mark']:.5f}")
            print(f"State: side={state.side} qty={state.qty:.4f} "
                  f"entry={state.entry_price:.5f}")
            print(f"Anti-reentry: {state.last_closed_side}")
            print(f"MACD guard: bull={state.macd_bull_prev} "
                  f"L={state.macd_cross_candles_long}/{macd_crossover_wait_candles} "
                  f"S={state.macd_cross_candles_short}/{macd_crossover_wait_candles}")
            print(f"1H Close: {df_1h['close'].iloc[-1]:.5f} | "
                  f"EMA{ema_fast}: {df_1h['ema_fast'].iloc[-1]:.5f} | "
                  f"EMA{ema_slow}: {df_1h['ema_slow'].iloc[-1]:.5f} | "
                  f"EMA-up: {ema_up}")
            print(f"4H Close: {df_4h['close'].iloc[-1]:.5f} | "
                  f"ST: {'GREEN' if st_green else 'RED'} | "
                  f"MACD: {df_4h['macd_line'].iloc[-1]:.5f} / "
                  f"{df_4h['macd_signal'].iloc[-1]:.5f} | MACD bull: {macd_bull}")
            print(f"Composite: LONG={long_signal} SHORT={short_signal}")

            time.sleep(5)

        except KeyboardInterrupt:
            print("Strategy stopped by user")
            break
        except Exception as e:
            print(f"Main loop error: {e}")
            import traceback
            traceback.print_exc()
            time.sleep(5)


if __name__ == "__main__":
    try:
        print("=" * 60)
        print("  ATOM BOT — SINGLE TP")
        print(f"  TP=+{take_profit_roe}% ROE (close 100%) | SL={stop_loss_roe}% ROE")
        print(f"  EMA {ema_fast}/{ema_slow}  |  ST ({st_lookback},{st_multiplier})")
        print(f"  MACD ({macd_fast},{macd_slow},{macd_signal})")
        print(f"  MACD guard: {macd_crossover_wait_candles} candles")
        print(f"  Position size: {POSITION_COINS} coins (ATOM) — manual qty")
        print("=" * 60)
        print("Testing connection...")
        client.futures_account()
        print("Connection OK")
        balances = client.futures_account_balance()
        usdt = [b for b in balances if b.get("asset") == "USDT"]
        if usdt:
            print("Available USDT:", usdt[0].get("availableBalance", "N/A"))
        main_loop()
    except KeyboardInterrupt:
        print("Stopped by user")
    except Exception as e:
        print(f"Init failed: {e}")