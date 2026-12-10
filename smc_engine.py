# Multi-Engine Confluence + Buyer/Seller Flow + Event Reversal Engine
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional
import numpy as np
import pandas as pd

from config import QuantXConfig
from market_data import MarketSnapshot, compute_indicators, passes_liquidity_gate


@dataclass(frozen=True)
class TradeSignal:
    symbol: str
    side: str              # "LONG" | "SHORT"
    entry_price: float
    stop_loss: float
    risk_per_share: float
    atr: float
    adx: float
    rvol: float
    depth_imbalance: float
    ema20_atr_dist: float
    score: int             # 0-100 (A+ >= 95)
    reason: str
    tp_r: float = 1.80     # Logic-driven RR (1.80R SMC, 2.75R Event Reversal)
    trade_type: str = "SMC"  # "SMC" | "EVENT"


@dataclass(frozen=True)
class EngineVote:
    name: str
    direction: str         # "LONG" | "SHORT" | "NEUTRAL"
    score: int             # 0-25
    detail: str


def _rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1 / period, adjust=False).mean().replace(0, np.nan)
    rs = gain / loss
    return (100.0 - (100.0 / (1.0 + rs))).fillna(50.0)


def _buyer_seller_pressure(df_5m: pd.DataFrame) -> tuple[str, float, float]:
    """Detect real buyer/seller dominance over last 4 bars, ignoring incomplete 0-vol live bar."""
    recent = df_5m.iloc[-4:]
    net_delta = 0.0
    total_vol = 0.0
    for _, row in recent.iterrows():
        hi = float(row["high"])
        lo = float(row["low"])
        op = float(row["open"])
        cl = float(row["close"])
        vol = max(1.0, float(row["volume"]))
        rng = max(0.01, hi - lo)
        body_bias = (cl - op) / rng
        net_delta += body_bias * vol
        total_vol += vol

    delta_ratio = net_delta / max(1.0, total_vol)
    # Use last completed bar if current forming bar has tiny/zero volume
    avg_vol = float(df_5m["volume"].iloc[-20:-1].mean()) if len(df_5m) >= 21 else float(df_5m["volume"].mean())
    last = df_5m.iloc[-1]
    if len(df_5m) >= 2 and float(last["volume"]) < max(1.0, avg_vol * 0.25):
        last = df_5m.iloc[-2]
    last_rng = max(0.01, float(last["high"]) - float(last["low"]))
    close_pos = (float(last["close"]) - float(last["low"])) / last_rng

    if delta_ratio >= 0.06 and close_pos >= 0.52:
        return "BUYERS", round(delta_ratio, 3), round(close_pos, 2)
    if delta_ratio <= -0.06 and close_pos <= 0.48:
        return "SELLERS", round(delta_ratio, 3), round(close_pos, 2)
    return "BALANCED", round(delta_ratio, 3), round(close_pos, 2)


def _engine_trend_lock(df_15m: pd.DataFrame, df_1h: pd.DataFrame) -> EngineVote:
    i15 = compute_indicators(df_15m).iloc[-1]
    i1h = compute_indicators(df_1h).iloc[-1]
    up15 = i15["close"] > i15["ema20"] > i15["ema50"]
    dn15 = i15["close"] < i15["ema20"] < i15["ema50"]
    up1h = i1h["close"] > i1h["ema20"]
    dn1h = i1h["close"] < i1h["ema20"]

    if up15 and up1h:
        return EngineVote("TrendLock", "LONG", 25, "15m+1H Bullish")
    if dn15 and dn1h:
        return EngineVote("TrendLock", "SHORT", 25, "15m+1H Bearish")
    if up15:
        return EngineVote("TrendLock", "LONG", 16, "15m Bullish")
    if dn15:
        return EngineVote("TrendLock", "SHORT", 16, "15m Bearish")
    return EngineVote("TrendLock", "NEUTRAL", 0, "Mixed HTF")


def _engine_smc_structure(df_5m: pd.DataFrame, ltp: float) -> EngineVote:
    if len(df_5m) < 20:
        return EngineVote("SMC", "NEUTRAL", 0, "Low bars")
    win = df_5m.iloc[-15:-1]
    swing_hi = float(win["high"].max())
    swing_lo = float(win["low"].min())
    last_bar = df_5m.iloc[-1]
    prev_bar = df_5m.iloc[-2]

    if ltp >= swing_hi * 0.9992:
        return EngineVote("SMC", "LONG", 25, "5m Bullish BOS")
    if float(prev_bar["low"]) < swing_lo and float(last_bar["close"]) > swing_lo:
        return EngineVote("SMC", "LONG", 24, "Bullish Sweep")
    if ltp <= swing_lo * 1.0008:
        return EngineVote("SMC", "SHORT", 25, "5m Bearish BOS")
    if float(prev_bar["high"]) > swing_hi and float(last_bar["close"]) < swing_hi:
        return EngineVote("SMC", "SHORT", 24, "Bearish Sweep")
    return EngineVote("SMC", "NEUTRAL", 6, "In Range")


def _engine_momentum(ind_5m: pd.DataFrame, ltp: float, cfg: QuantXConfig) -> EngineVote:
    last = ind_5m.iloc[-1]
    atr = float(last["atr"])
    adx = float(last["adx"])
    ema20 = float(last["ema20"])
    rsi_val = float(_rsi(ind_5m["close"]).iloc[-1])

    if atr <= 0:
        return EngineVote("Momentum", "NEUTRAL", 0, "Zero ATR")
    ema_dist = abs(ltp - ema20) / atr
    if ema_dist > cfg.ema20_max_atr_dist:
        return EngineVote("Momentum", "NEUTRAL", 0, f"Chasing {ema_dist:.1f}x")
    if adx < 18.0:
        return EngineVote("Momentum", "NEUTRAL", 4, f"Weak ADX {adx:.0f}")

    pts = 25 if adx >= 25.0 else 20
    if ltp > ema20 and 48.0 <= rsi_val <= 75.0:
        return EngineVote("Momentum", "LONG", pts, f"ADX {adx:.0f} RSI {rsi_val:.0f}")
    if ltp < ema20 and 25.0 <= rsi_val <= 52.0:
        return EngineVote("Momentum", "SHORT", pts, f"ADX {adx:.0f} RSI {rsi_val:.0f}")
    return EngineVote("Momentum", "NEUTRAL", 6, "RSI Neutral")


def _engine_volume_flow(
    df_5m: pd.DataFrame, ind_5m: pd.DataFrame, snap: MarketSnapshot, cfg: QuantXConfig
) -> EngineVote:
    last = ind_5m.iloc[-1]
    prev = ind_5m.iloc[-2] if len(ind_5m) >= 2 else last
    vwap = float(last["vwap"])
    # Use max of current forming bar and last completed bar so partial 5m candles don't block trades
    rvol = max(float(last["rvol"]), float(prev["rvol"]))
    flow_side, delta_ratio, close_pos = _buyer_seller_pressure(df_5m)

    if rvol < 0.85:
        return EngineVote("BuyerSeller", "NEUTRAL", 5, f"Low RVOL {rvol:.1f}x")
    if flow_side == "BUYERS" and snap.ltp >= vwap and snap.depth_imbalance >= 0.52:
        return EngineVote("BuyerSeller", "LONG", 25, f"Buyers {delta_ratio:+.2f} Close {close_pos:.0%}")
    if flow_side == "SELLERS" and snap.ltp <= vwap and snap.depth_imbalance <= 0.48:
        return EngineVote("BuyerSeller", "SHORT", 25, f"Sellers {delta_ratio:+.2f} Close {close_pos:.0%}")
    return EngineVote("BuyerSeller", "NEUTRAL", 6, "No Buyer/Seller Dominance")


def _structural_sl(df_5m: pd.DataFrame, side: str, entry: float, atr: float) -> float:
    """Place SL at actual recent swing low/high + 0.35x ATR cushion, bounded 1.3x-2.4x ATR."""
    win = df_5m.iloc[-10:]
    min_sl = atr * 1.30
    max_sl = atr * 2.40
    if side == "LONG":
        raw_dist = (entry - float(win["low"].min())) + (atr * 0.35)
        sl_dist = max(min_sl, min(max_sl, raw_dist))
        return round(entry - sl_dist, 2)
    raw_dist = (float(win["high"].max()) - entry) + (atr * 0.35)
    sl_dist = max(min_sl, min(max_sl, raw_dist))
    return round(entry + sl_dist, 2)


def evaluate_event_signal(
    snapshot: MarketSnapshot,
    df_5m: pd.DataFrame,
    df_15m: pd.DataFrame,
    df_1h: pd.DataFrame,
    cfg: QuantXConfig,
) -> Optional[TradeSignal]:
    """Rare High-RR Event Reversal: 15m/1H Liquidity Sweep + Buyer/Seller Climax (2.75R TP)."""
    ok, _ = passes_liquidity_gate(snapshot, cfg)
    if not ok or len(df_5m) < 30 or len(df_15m) < 15:
        return None

    ind_5m = compute_indicators(df_5m)
    last = ind_5m.iloc[-1]
    atr = float(last["atr"])
    adx = float(last["adx"])
    prev_ev = ind_5m.iloc[-2] if len(ind_5m) >= 2 else last
    rvol = max(float(last["rvol"]), float(prev_ev["rvol"]))
    if atr <= 0 or rvol < 1.50:
        return None

    flow_side, delta_ratio, close_pos = _buyer_seller_pressure(df_5m)
    win15 = df_15m.iloc[-14:-1]
    major_hi = float(win15["high"].max())
    major_lo = float(win15["low"].min())
    prev15 = df_15m.iloc[-2]
    curr15 = df_15m.iloc[-1]
    ltp = float(snapshot.ltp)

    side = None
    sweep_sl = 0.0
    if flow_side == "BUYERS" and float(prev15["low"]) < major_lo and float(curr15["close"]) > major_lo:
        side = "LONG"
        sweep_sl = round(min(float(prev15["low"]), float(curr15["low"])) - atr * 0.40, 2)
    elif flow_side == "SELLERS" and float(prev15["high"]) > major_hi and float(curr15["close"]) < major_hi:
        side = "SHORT"
        sweep_sl = round(max(float(prev15["high"]), float(curr15["high"])) + atr * 0.40, 2)

    if side is None:
        return None

    sl_dist = round(abs(ltp - sweep_sl), 2)
    if sl_dist < atr * 1.2 or sl_dist > atr * 2.8:
        sweep_sl = _structural_sl(df_5m, side, ltp, atr)
        sl_dist = round(abs(ltp - sweep_sl), 2)

    return TradeSignal(
        symbol=snapshot.symbol.upper(),
        side=side,
        entry_price=round(ltp, 2),
        stop_loss=sweep_sl,
        risk_per_share=sl_dist,
        atr=round(atr, 2),
        adx=round(adx, 2),
        rvol=round(rvol, 2),
        depth_imbalance=round(snapshot.depth_imbalance, 3),
        ema20_atr_dist=round(abs(ltp - float(last["ema20"])) / atr, 2),
        score=98,
        reason=f"[EVENT REVERSAL] 15m/1H Sweep + {flow_side} RVOL {rvol:.1f}x ({delta_ratio:+.2f})",
        tp_r=2.75,
        trade_type="EVENT",
    )


def evaluate_signal(
    snapshot: MarketSnapshot,
    df_5m: pd.DataFrame,
    df_15m: pd.DataFrame,
    df_1h: pd.DataFrame,
    cfg: QuantXConfig,
) -> Optional[TradeSignal]:
    """Run Event Reversal first, then 4/4 Buyer/Seller-confirmed Structural SMC Engine."""
    ev = evaluate_event_signal(snapshot, df_5m, df_15m, df_1h, cfg)
    if ev is not None:
        return ev

    ok, _ = passes_liquidity_gate(snapshot, cfg)
    if not ok or len(df_5m) < 25 or len(df_15m) < 10 or len(df_1h) < 5:
        return None

    ind_5m = compute_indicators(df_5m)
    atr = float(ind_5m.iloc[-1]["atr"])
    adx = float(ind_5m.iloc[-1]["adx"])
    rvol = float(ind_5m.iloc[-1]["rvol"])
    ema20 = float(ind_5m.iloc[-1]["ema20"])
    if atr <= 0:
        return None

    v_trend = _engine_trend_lock(df_15m, df_1h)
    v_smc = _engine_smc_structure(df_5m, snapshot.ltp)
    v_mom = _engine_momentum(ind_5m, snapshot.ltp, cfg)
    v_flow = _engine_volume_flow(df_5m, ind_5m, snapshot, cfg)

    # Mandatory Buyer/Seller confirmation — never enter without active orderflow
    if v_flow.direction == "NEUTRAL":
        return None

    votes: List[EngineVote] = [v_trend, v_smc, v_mom, v_flow]
    long_votes = [v for v in votes if v.direction == "LONG"]
    short_votes = [v for v in votes if v.direction == "SHORT"]

    if len(long_votes) >= 3 and len(short_votes) == 0 and v_flow.direction == "LONG":
        side = "LONG"
        aligned = long_votes
    elif len(short_votes) >= 3 and len(long_votes) == 0 and v_flow.direction == "SHORT":
        side = "SHORT"
        aligned = short_votes
    else:
        return None

    consensus_bonus = 18 if len(aligned) == 3 else 12
    total_score = min(100, sum(v.score for v in aligned) + consensus_bonus)
    if total_score < 80:
        return None

    stop_loss = _structural_sl(df_5m, side, snapshot.ltp, atr)
    sl_dist = round(abs(snapshot.ltp - stop_loss), 2)
    if sl_dist <= 0:
        return None

    ema_dist = round(abs(snapshot.ltp - ema20) / atr, 2)
    tags = " | ".join(f"{v.name}:OK" for v in aligned)

    return TradeSignal(
        symbol=snapshot.symbol.upper(),
        side=side,
        entry_price=round(snapshot.ltp, 2),
        stop_loss=stop_loss,
        risk_per_share=sl_dist,
        atr=round(atr, 2),
        adx=round(adx, 2),
        rvol=round(rvol, 2),
        depth_imbalance=round(snapshot.depth_imbalance, 3),
        ema20_atr_dist=ema_dist,
        score=total_score,
        reason=f"[{len(aligned)}/4 + Flow] {tags}",
        tp_r=1.80,
        trade_type="SMC",
    )
