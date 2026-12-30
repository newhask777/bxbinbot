"""
Стратегия v2 — адаптация под Binance USDⓈ-M Futures.

Логика (без изменений относительно Bybit-версии):
  LONG :  1H EMA20 > EMA50  AND  4H SuperTrend GREEN  AND  4H MACD line > signal
  SHORT:  1H EMA20 < EMA50  AND  4H SuperTrend RED    AND  4H MACD line < signal
  TP: +5% (full close)   |   SL: -12%
  Антиреинтри: после закрытия по TP/SL блокируем сигналы в ту же сторону,
               пока не придёт противоположный сигнал.

Запуск (PowerShell):
  $env:BINANCE_API_KEY    = "..."
  $env:BINANCE_API_SECRET = "..."
  $env:TELEGRAM_BOT_TOKEN = "..."
  $env:TELEGRAM_CHAT_ID   = "..."
  python pumpusdt_binance.py

ВНИМАНИЕ: ключи из переписки считаются скомпрометированными —
перевыпустите их в Binance и токен в @BotFather.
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
symbol = "1000PEPEUSDT"          # Binance-символ (у Bybit был PUMPFUNUSDT)
timeframe_entry = "1h"       # 1H — EMA + trend alignment
timeframe_trend = "4h"       # 4H — SuperTrend + MACD

# Размер позиции. Для linear-futures Binance quantity — в контрактах/базовом активе.
# 2500 — проверенное значение из вашего Binance-примера для этого символа.
qty = 2500

# EMA (1H)
ema_fast = 20
ema_slow = 50

# SuperTrend (4H)
st_lookback = 12
st_multiplier = 2.5

# MACD (4H)
macd_fast = 12
macd_slow = 26
macd_signal = 9

# Take-profit / Stop-loss (% PnL, от notional)
take_profit_pct = 5.0
stop_loss_pct = -12.0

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
    last_signal_key: Optional[str] = None   # обработанный сигнал (side + timestamp)
    last_closed_side: Optional[str] = None  # антиреинтри: 'LONG' | 'SHORT' | None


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
    return BotState(
        side=side,
        last_signal_key=raw.get("last_signal_key"),
        last_closed_side=lcs,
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
    """Загружает klines с Binance Futures. Возвращает df с колонками timestamp, ohlcv."""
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
# ---------- ПОЗИЦИЯ / PnL ----------------------------------
# ============================================================
def get_position_snapshot() -> dict:
    """
    Одна выборка с биржи: сторона, фактический объём, % PnL, entry price.
    Исключение не глотаем — пусть цикл пропустит итерацию,
    а не решит ошибочно, что позиции нет.
    """
    positions = client.futures_position_information(symbol=symbol)
    for pos in positions:
        amt = float(pos.get("positionAmt", 0) or 0)
        if amt == 0:
            continue
        unrealized = float(pos.get("unRealizedProfit", 0) or 0)
        notional = abs(float(pos.get("notional", 0) or 0))
        entry_price = float(pos.get("entryPrice", 0) or 0)
        pnl_pct = (unrealized / notional) * 100.0 if notional > 0 else 0.0
        return {
            "side": "LONG" if amt > 0 else "SHORT",
            "amount": abs(amt),
            "pnl": pnl_pct,
            "entry": entry_price,
        }
    return {"side": None, "amount": 0.0, "pnl": 0.0, "entry": 0.0}


# ============================================================
# ---------- ИСПОЛНЕНИЕ СДЕЛОК ------------------------------
# ============================================================
def setup_symbol_filters() -> None:
    """Загружает stepSize и minQty для символа."""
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


def _round_down(quantity: float) -> Decimal:
    step = Decimal(str(_step_size))
    return (Decimal(str(quantity)) / step).to_integral_value(rounding=ROUND_DOWN) * step


def place_market_order(order_side: str, quantity: float,
                       reduce_only: bool = False) -> dict:
    """
    Отправляет MARKET-ордер.
    Для reduceOnly разрешаем объём меньше minQty (Binance обычно принимает
    закрытие reduce-only даже для «пыльных» позиций), но > 0.
    """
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
    """Возвращает (supertrend, uptrend, downtrend). Логика та же, что была в Bybit-версии."""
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
# ---------- КЛЮЧ СИГНАЛА (защита от повторов) --------------
# ============================================================
def make_signal_key(df_4h: pd.DataFrame, side: str) -> str:
    """
    Уникальный ключ: сторона + время открытия последней ЗАКРЫТОЙ 4H-свечи.
    Пока эта свеча остаётся последней закрытой, ключ не меняется —
    повторный вход на том же сигнале невозможен, даже если позицию закрыли.
    """
    return f"{side}:{df_4h['timestamp'].iloc[-2].isoformat()}"


# ============================================================
# ---------- TELEGRAM --------------------------------------
# ============================================================
def send_telegram_alert(df_1h, df_4h, event=None, state=None, pnl=None):
    try:
        msg = (
            f"📊 *Trade Signal v2 (Binance)*\n"
            f"Time: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"Symbol: *{symbol}*\n"
        )
        if state is not None:
            msg += f"Position: `{state.side}`\n"
        msg += f"Price: `{df_1h['close'].iloc[-1]:.5f}`\n"
        if pnl is not None:
            msg += f"PnL: `{pnl:.2f}%`\n"
        msg += (
            f"1H EMA{ema_fast}: `{df_1h['ema_fast'].iloc[-1]:.5f}`\n"
            f"1H EMA{ema_slow}: `{df_1h['ema_slow'].iloc[-1]:.5f}`\n"
            f"4H SuperTrend: `{'GREEN' if supertrend_is_green(df_4h) else 'RED'}`\n"
            f"4H MACD line: `{df_4h['macd_line'].iloc[-1]:.5f}`\n"
            f"4H MACD signal: `{df_4h['macd_signal'].iloc[-1]:.5f}`\n"
            f"TP: +{take_profit_pct}% | SL: {stop_loss_pct}%\n"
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

    # Сверяем состояние бота с реальной позицией (биржа — источник истины)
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
            ema_up = ema_trend_is_up(df_1h)  # EMA20 > EMA50 на закрытой 1H

            # ── 4H: SuperTrend + MACD ──
            df_4h["supertrend"], _, _ = calculate_supertrend(
                df_4h["high"], df_4h["low"], df_4h["close"],
                st_lookback, st_multiplier,
            )
            st_green = supertrend_is_green(df_4h)

            df_4h = add_macd(df_4h)
            macd_bull = macd_is_bullish(df_4h)

            # ── Композитный сигнал (по последним ЗАКРЫТЫМ свечам) ──
            long_signal = ema_up and st_green and macd_bull
            short_signal = (not ema_up) and (not st_green) and (not macd_bull)

            signal_side = "LONG" if long_signal else ("SHORT" if short_signal else None)
            signal_key = make_signal_key(df_4h, signal_side) if signal_side else None

            # ── Позиция и PnL с биржи ──
            snapshot = get_position_snapshot()
            exch_side = snapshot["side"]
            exch_amount = snapshot["amount"]
            pnl = snapshot["pnl"]

            # Reconcile на каждой итерации
            if exch_side is None:
                if state.side is not None:
                    state.side = None
                    save_state(state)
            elif state.side != exch_side:
                print(f"Reconcile: exchange={exch_side}, state={state.side}")
                state.side = exch_side
                save_state(state)

            # ═══════════════ STOP LOSS ═══════════════
            if exch_side is not None and pnl <= stop_loss_pct:
                print(f"{datetime.now()} - STOP LOSS  PnL={pnl:.2f}%")
                try:
                    order_side = "SELL" if exch_side == "LONG" else "BUY"
                    place_market_order(order_side, exch_amount, reduce_only=True)
                    side_before_close = exch_side
                    state.side = None
                    state.last_closed_side = side_before_close
                    save_state(state)
                    print(f"  → Anti-reentry: блокирую {side_before_close} до противоположного сигнала")
                    send_telegram_alert(df_1h, df_4h,
                                        event=f"STOP LOSS ({pnl:.2f}%)",
                                        state=state, pnl=pnl)
                except Exception as e:
                    print(f"SL order error: {e}")
                time.sleep(5)
                continue

            # ═══════════════ TAKE PROFIT ═══════════════
            if exch_side is not None and pnl >= take_profit_pct:
                print(f"{datetime.now()} - TAKE PROFIT  PnL={pnl:.2f}%")
                try:
                    order_side = "SELL" if exch_side == "LONG" else "BUY"
                    place_market_order(order_side, exch_amount, reduce_only=True)
                    side_before_close = exch_side
                    state.side = None
                    state.last_closed_side = side_before_close
                    save_state(state)
                    print(f"  → Anti-reentry: блокирую {side_before_close} до противоположного сигнала")
                    send_telegram_alert(df_1h, df_4h,
                                        event=f"TAKE PROFIT ({pnl:.2f}%)",
                                        state=state, pnl=pnl)
                except Exception as e:
                    print(f"TP order error: {e}")
                time.sleep(5)
                continue

            # ═══════════════ НОВЫЙ СИГНАЛ ═══════════════
            if signal_side is not None and signal_key != state.last_signal_key:
                # Сначала помечаем сигнал обработанным — защита от серии ордеров
                # при ошибке/таймауте API.
                state.last_signal_key = signal_key
                save_state(state)
                print(f"NEW SIGNAL: {signal_key}")

                if exch_side == signal_side:
                    print(f"  → Сигнал {signal_key} пропущен: позиция {signal_side} уже открыта")
                elif state.last_closed_side == signal_side:
                    print(f"  → Сигнал {signal_key} заблокирован антиреинтри "
                          f"(последним закрыт {state.last_closed_side})")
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
                        state.side = signal_side
                        state.last_closed_side = None  # сброс антиреинтри
                        save_state(state)
                        send_telegram_alert(df_1h, df_4h,
                                            event=f"{signal_side} ENTRY",
                                            state=state, pnl=pnl)
                    except Exception as e:
                        print(f"Entry error: {e}")
                        state.side = None
                        save_state(state)

            # ═══════════════ ЛОГИРОВАНИЕ ═══════════════
            print(f"\n{datetime.now()}")
            print(f"Symbol: {symbol}")
            print(f"Exchange: {exch_side} {exch_amount:.4f} | PnL: {pnl:.2f}%")
            print(f"State: side={state.side} last_signal_key={state.last_signal_key} "
                  f"anti-reentry={state.last_closed_side}")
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
        print("  STRATEGY v2 (Binance) — Optimized Parameters")
        print(f"  TP=+{take_profit_pct}%  |  SL={stop_loss_pct}%")
        print(f"  EMA {ema_fast}/{ema_slow}  |  ST ({st_lookback},{st_multiplier})")
        print(f"  MACD ({macd_fast},{macd_slow},{macd_signal})")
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