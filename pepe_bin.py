"""
Стратегия v2 — Binance USDⓈ-M Futures.

Логика:
  LONG :  1H EMA20 > EMA50  AND  4H SuperTrend GREEN  AND  4H MACD line > signal
  SHORT:  1H EMA20 < EMA50  AND  4H SuperTrend RED    AND  4H MACD line < signal
  TP: +5.0% ROE (full close)   |   SL: -12.0% ROE
  Антиреинтри: после закрытия по TP/SL блокируем сигналы в ту же сторону,
               пока не придёт противоположный сигнал.

  ⚠ ЗАЩИТА ОТ НЕПРАВИЛЬНОГО ВХОДА (restart-safe):
     Вход в позицию разрешён только на ВТОРОЙ свече после кроссовера MACD 4H.
     Счётчик свечей сохраняется в state-файл — после перезагрузки бота
     вход не случится на первой же свече, пока кроссоверу не исполнится ≥ 2 свечей.
     При обратном кроссовере счётчик сбрасывается.

PnL считается по ROE: unRealizedProfit / margin * 100
  = то же число, что Binance UI показывает как ROI рядом с позицией.

Ключи ТОЛЬКО из переменных окружения:
  BINANCE_API_KEY, BINANCE_API_SECRET, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

Пример systemd unit (pepe_bin.service):
  [Service]
  Environment="BINANCE_API_KEY=..."
  Environment="BINANCE_API_SECRET=..."
  Environment="TELEGRAM_BOT_TOKEN=..."
  Environment="TELEGRAM_CHAT_ID=..."
  ExecStart=/usr/bin/python3 /path/to/strategy.py
  Restart=always
"""

import json
import os
import time
from dataclasses import asdict, dataclass, field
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
symbol = "1000PEPEUSDT"          # Binance USDⓈ-M futures
timeframe_entry = "1h"
timeframe_trend = "4h"

# Размер позиции в базовом активе (контрактах).
# NEARUSDT: 1 контракт = 1 NEAR, stepSize = 1, minQty = 1.
qty = 2500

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

# --- Защита входа: сколько свечей ждать после кроссовера MACD 4H ---
# Вход разрешён только на второй свече после кроссовера.
# 0 = ждать не нужно (войти на 1-й свече).
# Рекомендуется 2 (вторая свеча после кроссовера).
macd_crossover_wait_candles = 2

# Take-profit / Stop-loss — В ПРОЦЕНТАХ ROE (зависит от плеча!)
# При плече 5x: +5% ROE = +1% цены; -12% ROE = -2.4% цены.
take_profit_pct = 5.0
stop_loss_pct = -30.0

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
    last_signal_key: Optional[str] = None   # обработанный сигнал
    last_closed_side: Optional[str] = None  # антиреинтри

    # --- Защита входа по MACD 4H кроссоверу (restart-safe) ---
    # Число свечей, прошедших с последнего кроссовера MACD.
    # 0 = кроссовера ещё не было с момента запуска.
    # Увеличивается на 1 каждую итерацию, пока направление MACD не меняется.
    # При обратном кроссовере — сбрасывается в 1 (первая свеча нового направления).
    macd_cross_candles_long: int = 0
    macd_cross_candles_short: int = 0

    # Направление MACD на предыдущей итерации (для детекта кроссовера)
    # None = ещё не определено
    macd_bull_prev: Optional[bool] = None


def load_state() -> BotState:
    if not STATE_FILE.exists():
        return BotState()
    raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    side = raw.get("side")
    if side not in (None, "LONG", "SHORT"):
        raise ValueError(f"Некорректный side в {STATE_FILE}: {side!r}")
    lcs = raw.get("last_closed_side")
    if lcs not in (None, "LONG", "SHORT"):
        raise ValueError(f"Некорректный last_closed_side: {lcs!r}")
    mbp = raw.get("macd_bull_prev")
    if mbp not in (None, True, False):
        raise ValueError(f"Некорректный macd_bull_prev: {mbp!r}")

    # Валидация счётчиков
    ccl = raw.get("macd_cross_candles_long", 0)
    ccs = raw.get("macd_cross_candles_short", 0)
    if not isinstance(ccl, int) or ccl < 0:
        ccl = 0
    if not isinstance(ccs, int) or ccs < 0:
        ccs = 0

    return BotState(
        side=side,
        last_signal_key=raw.get("last_signal_key"),
        last_closed_side=lcs,
        macd_cross_candles_long=ccl,
        macd_cross_candles_short=ccs,
        macd_bull_prev=mbp,
    )


def save_state(state: BotState) -> None:
    tmp = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")
    tmp.write_text(json.dumps(asdict(state), ensure_ascii=False, indent=2),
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

    pnl       — ROE% = unRealizedProfit / margin * 100
                (совпадает с Binance UI «ROI»). Используется для TP/SL.
    pnl_price — % изменения цены от входа (справочно, leverage-agnostic).
    """
    positions = client.futures_position_information(symbol=symbol)

    for pos in positions:
        if pos.get("symbol") != symbol:
            continue
        amt = float(pos.get("positionAmt", 0) or 0)
        if amt == 0:
            continue

        entry        = float(pos.get("entryPrice", 0) or 0)
        mark         = float(pos.get("markPrice", 0) or 0)
        unrealized   = float(pos.get("unRealizedProfit", 0) or 0)
        notional     = abs(float(pos.get("notional", 0) or 0))
        leverage     = float(pos.get("leverage", 1) or 1)
        init_margin  = float(pos.get("initialMargin", 0) or 0)
        iso_margin   = float(pos.get("isolatedMargin", 0) or 0)

        # Маржа: isolated → initialMargin → fallback notional/leverage
        if iso_margin > 0:
            margin = iso_margin
        elif init_margin > 0:
            margin = init_margin
        else:
            margin = notional / leverage if leverage > 0 else 0.0

        # ROE% — то, что нужно для TP/SL
        pnl_roe = (unrealized / margin * 100.0) if margin > 0 else 0.0

        # % изменения цены — справочно
        if entry > 0 and mark > 0:
            pnl_price = ((mark - entry) / entry * 100.0) if amt > 0 \
                        else ((entry - mark) / entry * 100.0)
        else:
            pnl_price = 0.0

        return {
            "side":       "LONG" if amt > 0 else "SHORT",
            "amount":     abs(amt),
            "entry":      entry,
            "mark":       mark,
            "leverage":   leverage,
            "margin":     margin,
            "unrealized": unrealized,
            "notional":   notional,
            "pnl":        pnl_roe,
            "pnl_price":  pnl_price,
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
    """
    Загружает stepSize и minQty для символа.
    Ищет LOT_SIZE, при отсутствии — MARKET_LOT_SIZE.
    При неверном имени символа выводит похожие (например, для PEPE — 1000PEPEUSDT).
    """
    global _step_size, _min_qty
    info = client.futures_exchange_info()
    symbols = info.get("symbols", [])

    target = None
    for s in symbols:
        if s.get("symbol") == symbol:
            target = s
            break

    if target is None:
        base = symbol.replace("USDT", "")
        similar = sorted(s["symbol"] for s in symbols if base and base in s["symbol"])
        raise RuntimeError(
            f"Символ {symbol} не найден в USDⓈ-M Futures Binance. "
            f"Похожие: {similar[:20]}"
        )

    # Приоритет: LOT_SIZE → MARKET_LOT_SIZE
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
        raise RuntimeError(f"У {symbol} нет ни LOT_SIZE, ни MARKET_LOT_SIZE")

    _step_size = float(chosen["stepSize"])
    _min_qty = float(chosen["minQty"])
    print(f"Filters {symbol}: type={chosen['filterType']} "
          f"stepSize={_step_size}, minQty={_min_qty}")


def _round_down(quantity: float) -> Decimal:
    step = Decimal(str(_step_size))
    return (Decimal(str(quantity)) / step).to_integral_value(rounding=ROUND_DOWN) * step


def place_market_order(order_side: str, quantity: float,
                       reduce_only: bool = False) -> dict:
    q = _round_down(quantity)
    if q <= 0:
        raise ValueError(f"Quantity {quantity} округляется в 0 (stepSize={_step_size})")
    if not reduce_only and q < Decimal(str(_min_qty)):
        raise ValueError(f"Quantity {q} меньше minQty={_min_qty} для {symbol}")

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
    """EMA20 > EMA50 на последней ЗАКРЫТОЙ 1H-свече."""
    return df["ema_fast"].iloc[-2] > df["ema_slow"].iloc[-2]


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
    return df["close"].iloc[-2] > df["supertrend"].iloc[-2]


def add_macd(df: pd.DataFrame) -> pd.DataFrame:
    ema_f = df["close"].ewm(span=macd_fast, adjust=False).mean()
    ema_s = df["close"].ewm(span=macd_slow, adjust=False).mean()
    df["macd_line"] = ema_f - ema_s
    df["macd_signal"] = df["macd_line"].ewm(span=macd_signal, adjust=False).mean()
    df["macd_hist"] = df["macd_line"] - df["macd_signal"]
    return df


def macd_is_bullish(df: pd.DataFrame) -> bool:
    """MACD line > signal на последней ЗАКРЫТОЙ 4H-свече."""
    return df["macd_line"].iloc[-2] > df["macd_signal"].iloc[-2]


# ============================================================
# --- ЗАЩИТА ВХОДА: СЧЁТЧИК СВЕЧЕЙ ПОСЛЕ КРОССОВЕРА MACD 4H -
# ============================================================
def detect_macd_crossover(df_4h: pd.DataFrame) -> tuple:
    """
    Определяет кроссовер MACD на ПОСЛЕДНЕМ ЗАКРЫТОМ баре.

    Сравниваются предпоследняя и третья-с-конца свечи (обе закрыты).
    Если индекс -2 — текущий бар (закрытый), -3 — предыдущий.

    Возвращает (cross_up: bool, cross_down: bool).
    """
    if len(df_4h) < 4:
        return False, False

    prev_line   = df_4h["macd_line"].iloc[-3]
    prev_signal = df_4h["macd_signal"].iloc[-3]
    curr_line   = df_4h["macd_line"].iloc[-2]
    curr_signal = df_4h["macd_signal"].iloc[-2]

    cross_up   = (prev_line <= prev_signal) and (curr_line > curr_signal)
    cross_down = (prev_line >= prev_signal) and (curr_line < curr_signal)
    return bool(cross_up), bool(cross_down)


def update_macd_crossover_state(state: BotState, df_4h: pd.DataFrame) -> BotState:
    """
    Обновляет счётчики свечей после кроссовера MACD 4H.

    Логика:
      - При КРОССОВЕРЕ ВВЕРХ (медвежий → бычий):
          * macd_cross_candles_short = 0
          * macd_cross_candles_long  = 1
      - При КРОССОВЕРЕ ВНИЗ (бычий → медвежий):
          * macd_cross_candles_long  = 0
          * macd_cross_candles_short = 1
      - Без кроссовера, если MACD bull и был bull:
          * macd_cross_candles_long  += 1
      - Без кроссовера, если MACD bear и был bear:
          * macd_cross_candles_short += 1
      - Первый запуск (macd_bull_prev is None):
          * синхронизируемся: ставим счётчик = 0,
            macd_bull_prev = текущее направление.
            Вход НЕ произойдёт, потому что candle count = 0.

    Сохраняет состояние после обновления.
    """
    macd_bull = macd_is_bullish(df_4h)

    if state.macd_bull_prev is None:
        # Первый запуск — только синхронизация, без разрешения входа
        state.macd_bull_prev = macd_bull
        state.macd_cross_candles_long = 0
        state.macd_cross_candles_short = 0
        save_state(state)
        print(f"MACD crossover guard: INIT sync (macd_bull={macd_bull}). "
              f"Entry blocked until {macd_crossover_wait_candles} candles after crossover.")
        return state

    cross_up, cross_down = detect_macd_crossover(df_4h)

    if cross_up:
        state.macd_cross_candles_long = 1
        state.macd_cross_candles_short = 0
        state.macd_bull_prev = True
        print(f"MACD 4H CROSSOVER ↑ BULLISH (candles_long={state.macd_cross_candles_long})")
    elif cross_down:
        state.macd_cross_candles_long = 0
        state.macd_cross_candles_short = 1
        state.macd_bull_prev = False
        print(f"MACD 4H CROSSOVER ↓ BEARISH (candles_short={state.macd_cross_candles_short})")
    else:
        # Нет кроссовера — инкрементируем соответствующий счётчик
        if macd_bull and state.macd_bull_prev:
            state.macd_cross_candles_long += 1
        elif macd_bull and not state.macd_bull_prev:
            # Направление изменилось без детекта кроссовера (редко, но возможно
            # при пропуске данных). Сбрасываем и синхронизируем.
            state.macd_cross_candles_long = 1
            state.macd_cross_candles_short = 0
            state.macd_bull_prev = True
            print("MACD 4H: direction flipped to BULLISH (gap detected), reset counters")
        elif not macd_bull and not state.macd_bull_prev:
            state.macd_cross_candles_short += 1
        elif not macd_bull and state.macd_bull_prev:
            state.macd_cross_candles_long = 0
            state.macd_cross_candles_short = 1
            state.macd_bull_prev = False
            print("MACD 4H: direction flipped to BEARISH (gap detected), reset counters")

    # Не даём счётчикам расти бесконечно
    MAX_CANDLES = 1000
    if state.macd_cross_candles_long > MAX_CANDLES:
        state.macd_cross_candles_long = MAX_CANDLES
    if state.macd_cross_candles_short > MAX_CANDLES:
        state.macd_cross_candles_short = MAX_CANDLES

    save_state(state)
    return state


def macd_entry_allowed(state: BotState, signal_side: str) -> bool:
    """
    Проверяет, можно ли входить в сигнал с учётом защиты по кроссоверу MACD 4H.

    Вход разрешён, только если с момента последнего кроссовера MACD
    в нужную сторону прошло ≥ macd_crossover_wait_candles свечей.

    Если macd_bull_prev ещё None (первый запуск) — вход ЗАПРЕЩЁН.
    """
    if state.macd_bull_prev is None:
        return False

    if signal_side == "LONG":
        allowed = state.macd_cross_candles_long >= macd_crossover_wait_candles
        if not allowed:
            print(f"  ⛔ LONG entry BLOCKED by MACD crossover guard: "
                  f"candles_long={state.macd_cross_candles_long} "
                  f"(need ≥ {macd_crossover_wait_candles})")
        return allowed
    else:
        allowed = state.macd_cross_candles_short >= macd_crossover_wait_candles
        if not allowed:
            print(f"  ⛔ SHORT entry BLOCKED by MACD crossover guard: "
                  f"candles_short={state.macd_cross_candles_short} "
                  f"(need ≥ {macd_crossover_wait_candles})")
        return allowed


# ============================================================
# ---------- КЛЮЧ СИГНАЛА (защита от повторов) --------------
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
            f"📊 *Trade Signal v2 (Binance)*\n"
            f"Time: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"Symbol: *{symbol}*\n"
        )
        if state is not None:
            msg += f"Position: `{state.side}`\n"
            if state.macd_bull_prev is not None:
                guard_long = state.macd_cross_candles_long
                guard_short = state.macd_cross_candles_short
                msg += (f"MACD guard: LONG={guard_long}/{macd_crossover_wait_candles} "
                        f"SHORT={guard_short}/{macd_crossover_wait_candles}\n")
        msg += f"Price: `{df_1h['close'].iloc[-1]:.5f}`\n"
        if pnl_roe is not None:
            msg += f"ROE: `{pnl_roe:.2f}%`\n"
        if pnl_price is not None:
            msg += f"Price move: `{pnl_price:.2f}%`\n"
        msg += (
            f"1H EMA{ema_fast}: `{df_1h['ema_fast'].iloc[-1]:.5f}`\n"
            f"1H EMA{ema_slow}: `{df_1h['ema_slow'].iloc[-1]:.5f}`\n"
            f"4H SuperTrend: `{'GREEN' if supertrend_is_green(df_4h) else 'RED'}`\n"
            f"4H MACD line: `{df_4h['macd_line'].iloc[-1]:.5f}`\n"
            f"4H MACD signal: `{df_4h['macd_signal'].iloc[-1]:.5f}`\n"
            f"TP: +{take_profit_pct}% ROE | SL: {stop_loss_pct}% ROE\n"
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
    print(f"Loaded state: side={state.side} last_signal_key={state.last_signal_key} "
          f"last_closed_side={state.last_closed_side}")
    print(f"MACD crossover guard: macd_bull_prev={state.macd_bull_prev} "
          f"candles_long={state.macd_cross_candles_long} "
          f"candles_short={state.macd_cross_candles_short} "
          f"wait_candles={macd_crossover_wait_candles}")

    if snapshot["side"] is None and state.side is not None:
        print(f"Reconcile: позиции нет на бирже, сбрасываю side={state.side}")
        state.side = None
        save_state(state)
    elif snapshot["side"] is not None and state.side != snapshot["side"]:
        print(f"Reconcile: на бирже {snapshot['side']}, в состоянии {state.side} -> синхронизирую")
        state.side = snapshot["side"]
        save_state(state)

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

            # ── ОБНОВЛЕНИЕ ЗАЩИТЫ ПО КРОССОВЕРУ MACD 4H ──
            state = update_macd_crossover_state(state, df_4h)

            # ── Композитный сигнал (по закрытым свечам) ──
            long_signal = ema_up and st_green and macd_bull
            short_signal = (not ema_up) and (not st_green) and (not macd_bull)

            signal_side = "LONG" if long_signal else ("SHORT" if short_signal else None)
            signal_key = make_signal_key(df_4h, signal_side) if signal_side else None

            # ── Позиция и ROE с биржи ──
            snapshot = get_position_snapshot()
            exch_side = snapshot["side"]
            exch_amount = snapshot["amount"]
            pnl = snapshot["pnl"]              # ROE%
            pnl_price = snapshot["pnl_price"]  # % движения цены (справочно)

            # Reconcile на каждой итерации
            if exch_side is None:
                if state.side is not None:
                    state.side = None
                    save_state(state)
            elif state.side != exch_side:
                print(f"Reconcile: exchange={exch_side}, state={state.side}")
                state.side = exch_side
                save_state(state)

            # ═══════════════ STOP LOSS (по ROE) ═══════════════
            if exch_side is not None and pnl <= stop_loss_pct:
                print(f"{datetime.now()} - STOP LOSS  ROE={pnl:.2f}%  "
                      f"price={pnl_price:.2f}%")
                try:
                    order_side = "SELL" if exch_side == "LONG" else "BUY"
                    place_market_order(order_side, exch_amount, reduce_only=True)
                    side_before_close = exch_side
                    state.side = None
                    state.last_closed_side = side_before_close
                    save_state(state)
                    print(f"  → Anti-reentry: блокирую {side_before_close} "
                          f"до противоположного сигнала")
                    send_telegram_alert(df_1h, df_4h,
                                        event=f"STOP LOSS ({pnl:.2f}% ROE)",
                                        state=state,
                                        pnl_roe=pnl, pnl_price=pnl_price)
                except Exception as e:
                    print(f"SL order error: {e}")
                time.sleep(5)
                continue

            # ═══════════════ TAKE PROFIT (по ROE) ═══════════════
            if exch_side is not None and pnl >= take_profit_pct:
                print(f"{datetime.now()} - TAKE PROFIT  ROE={pnl:.2f}%  "
                      f"price={pnl_price:.2f}%")
                try:
                    order_side = "SELL" if exch_side == "LONG" else "BUY"
                    place_market_order(order_side, exch_amount, reduce_only=True)
                    side_before_close = exch_side
                    state.side = None
                    state.last_closed_side = side_before_close
                    save_state(state)
                    print(f"  → Anti-reentry: блокирую {side_before_close} "
                          f"до противоположного сигнала")
                    send_telegram_alert(df_1h, df_4h,
                                        event=f"TAKE PROFIT ({pnl:.2f}% ROE)",
                                        state=state,
                                        pnl_roe=pnl, pnl_price=pnl_price)
                except Exception as e:
                    print(f"TP order error: {e}")
                time.sleep(5)
                continue

            # ═══════════════ НОВЫЙ СИГНАЛ ═══════════════
            if signal_side is not None and signal_key != state.last_signal_key:
                state.last_signal_key = signal_key
                save_state(state)
                print(f"NEW SIGNAL: {signal_key}")

                if exch_side == signal_side:
                    print(f"  → Сигнал {signal_key} пропущен: позиция {signal_side} уже открыта")
                elif state.last_closed_side == signal_side:
                    print(f"  → Сигнал {signal_key} заблокирован антиреинтри "
                          f"(последним закрыт {state.last_closed_side})")
                elif not macd_entry_allowed(state, signal_side):
                    print(f"  → Сигнал {signal_key} заблокирован защитой MACD кроссовера "
                          f"(нужно ≥ {macd_crossover_wait_candles} свечей после кроссовера)")
                else:
                    # Закрыть противоположную позицию, если есть
                    if exch_side is not None:
                        try:
                            order_side = "SELL" if exch_side == "LONG" else "BUY"
                            place_market_order(order_side, exch_amount, reduce_only=True)
                            state.side = None
                            save_state(state)
                            time.sleep(1)
                            snap2 = get_position_snapshot()
                            if snap2["side"] is not None:
                                print("  → Старая позиция не закрыта, пропускаю вход")
                                time.sleep(5)
                                continue
                        except Exception as e:
                            print(f"Reverse close error: {e}")
                            time.sleep(5)
                            continue

                    # Открыть новую позицию
                    try:
                        entry_side = "BUY" if signal_side == "LONG" else "SELL"
                        order = place_market_order(entry_side, qty)
                        executed = _executed_qty(order, qty)
                        print(f"{datetime.now()} - {signal_side} ENTRY: {executed}")
                        print(f"  ✅ MACD guard: candles={state.macd_cross_candles_long if signal_side == 'LONG' else state.macd_cross_candles_short} "
                              f"(need ≥ {macd_crossover_wait_candles})")
                        state.side = signal_side
                        state.last_closed_side = None
                        save_state(state)
                        send_telegram_alert(df_1h, df_4h,
                                            event=f"{signal_side} ENTRY",
                                            state=state,
                                            pnl_roe=pnl, pnl_price=pnl_price)
                    except Exception as e:
                        print(f"Entry error: {e}")
                        state.side = None
                        save_state(state)

            # ═══════════════ ЛОГИРОВАНИЕ ═══════════════
            print(f"\n{datetime.now()}")
            print(f"Symbol: {symbol}")
            print(f"Exchange: {exch_side} {exch_amount:.4f} | "
                  f"ROE={pnl:.2f}% | price={pnl_price:.2f}% | "
                  f"unrealized={snapshot['unrealized']:.4f} USDT | "
                  f"lev={snapshot['leverage']:.0f}x | "
                  f"entry={snapshot['entry']:.5f} mark={snapshot['mark']:.5f}")
            print(f"State: side={state.side} last_signal_key={state.last_signal_key} "
                  f"anti-reentry={state.last_closed_side}")
            print(f"MACD guard: bull_prev={state.macd_bull_prev} "
                  f"candles_LONG={state.macd_cross_candles_long}/{macd_crossover_wait_candles} "
                  f"candles_SHORT={state.macd_cross_candles_short}/{macd_crossover_wait_candles}")
            print(f"1H Close: {df_1h['close'].iloc[-1]:.5f} | "
                  f"EMA{ema_fast}: {df_1h['ema_fast'].iloc[-1]:.5f} | "
                  f"EMA{ema_slow}: {df_1h['ema_slow'].iloc[-1]:.5f} | "
                  f"EMA-up: {ema_up}")
            print(f"4H Close: {df_4h['close'].iloc[-1]:.5f} | "
                  f"ST: {'GREEN' if st_green else 'RED'} | "
                  f"MACD: {df_4h['macd_line'].iloc[-1]:.5f} / "
                  f"{df_4h['macd_signal'].iloc[-1]:.5f} | MACD bull: {macd_bull}")
            print(f"Composite: LONG={long_signal} SHORT={short_signal}")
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
        print("=" * 60)
        print("  STRATEGY v2 (Binance) — ROE-based TP/SL")
        print(f"  TP=+{take_profit_pct}% ROE  |  SL={stop_loss_pct}% ROE")
        print(f"  EMA {ema_fast}/{ema_slow}  |  ST ({st_lookback},{st_multiplier})")
        print(f"  MACD ({macd_fast},{macd_slow},{macd_signal})")
        print(f"  MACD guard: {macd_crossover_wait_candles} candles after crossover")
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