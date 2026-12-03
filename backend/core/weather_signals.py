"""Signal generator for weather temperature markets using ensemble forecasts."""
import logging
from dataclasses import dataclass, field
from datetime import datetime, date
from typing import List, Optional

from backend.config import settings
from backend.core.seasonal_physics import CLIMATOLOGICAL_NORMALS_F, get_season_name
from backend.core.signals import calculate_edge, calculate_kalshi_taker_fee_per_contract, calculate_kelly_size
from backend.data.weather import (
    CITY_CONFIG,
    EnsembleForecast,
    fetch_ensemble_forecast,
    fetch_nws_observed_temperature,
    get_station_local_date,
)
from backend.data.weather_markets import WeatherMarket, fetch_polymarket_weather_markets
from backend.models.database import SessionLocal, PaperSessionLocal, Signal

logger = logging.getLogger("trading_bot")


@dataclass
class WeatherTradingSignal:
    """A trading signal for a weather temperature market."""
    market: WeatherMarket

    # Core signal data
    model_probability: float = 0.5   # Ensemble probability of YES outcome
    market_probability: float = 0.5  # Market's implied YES probability
    edge: float = 0.0
    direction: str = "yes"           # "yes" or "no"

    # Confidence and sizing
    confidence: float = 0.5
    kelly_fraction: float = 0.0
    suggested_size: float = 0.0

    # Metadata
    sources: List[str] = field(default_factory=list)
    reasoning: str = ""
    timestamp: datetime = field(default_factory=datetime.utcnow)

    # Forecast context
    ensemble_mean: float = 0.0
    ensemble_std: float = 0.0
    ensemble_members: int = 0

    @property
    def passes_threshold(self) -> bool:
        """Check if signal passes minimum edge threshold (stricter 10% hurdle for LAX coastal & DEN mountain)."""
        min_hurdle = 0.10 if self.market.city_key in ("los_angeles", "denver") else settings.WEATHER_MIN_EDGE_THRESHOLD
        return self.edge >= min_hurdle and self.suggested_size > 0


async def generate_weather_signal(
    market: WeatherMarket,
    bankroll: Optional[float] = None,
) -> Optional[WeatherTradingSignal]:
    """
    Generate a trading signal for a weather temperature market.

    Uses ensemble forecast to estimate probability:
    - Count fraction of ensemble members above/below/between the threshold
    - Compare to actual market ask price (yes_price / no_price) to find edge
    - Size using Kelly criterion
    """
    forecast = await fetch_ensemble_forecast(market.city_key, market.target_date)
    if not forecast or not forecast.member_highs:
        return None

    # Calculate model probability based on market's question
    if market.metric == "high":
        if market.direction in ("above", "greater"):
            model_yes_prob = forecast.probability_high_above(market.threshold_f)
        elif market.direction in ("below", "less"):
            model_yes_prob = forecast.probability_high_below(market.threshold_f)
        elif market.direction == "between":
            cap = getattr(market, "cap_f", None) or (market.threshold_f + 1.0)
            model_yes_prob = forecast.probability_high_between(market.threshold_f, cap)
        else:
            model_yes_prob = 0.50
    else:  # "low"
        if market.direction in ("above", "greater"):
            model_yes_prob = forecast.probability_low_above(market.threshold_f)
        elif market.direction == "between":
            cap = getattr(market, "cap_f", None) or (market.threshold_f + 1.0)
            model_yes_prob = forecast.probability_low_between(market.threshold_f, cap)
        else:
            model_yes_prob = forecast.probability_low_below(market.threshold_f)

    # --- C-137 High-Water Mark Ratchet (Live ASOS surface observations) ---
    station_today = get_station_local_date(market.city_key)
    is_same_day = (market.target_date == station_today)
    ratchet_applied = False
    if is_same_day and market.metric == "high":
        ratchet_buf = getattr(settings, "WEATHER_RATCHET_BUFFER_F", 2.0)
        ratchet_cap = getattr(settings, "WEATHER_RATCHET_PROB_CAP", 0.95)
        ratchet_floor = round(1.0 - ratchet_cap, 4)
        below_buf = max(0.5, ratchet_buf - 1.0)
        try:
            obs = await fetch_nws_observed_temperature(market.city_key, station_today)
            if obs and obs.get("high") is not None:
                observed_high = obs["high"]
                if market.direction in ("above", "greater"):
                    if observed_high >= market.threshold_f + ratchet_buf:
                        ratchet_applied = True
                        model_yes_prob = ratchet_cap
                        logger.info(
                            f"[C-137 RATCHET WIN] {market.slug}: High so far {observed_high:.1f}F "
                            f">= {market.threshold_f + ratchet_buf:.1f}F -> YES LOCKED ({ratchet_cap:.0%})"
                        )
                elif market.direction in ("below", "less"):
                    if observed_high >= market.threshold_f + below_buf:
                        ratchet_applied = True
                        model_yes_prob = ratchet_floor
                        logger.info(
                            f"[C-137 RATCHET LOSS] {market.slug}: High so far {observed_high:.1f}F "
                            f">= {market.threshold_f + below_buf:.1f}F -> NO LOCKED ({ratchet_cap:.0%})"
                        )
                elif market.direction == "between":
                    cap = getattr(market, "cap_f", None) or (market.threshold_f + 1.0)
                    if observed_high >= cap + ratchet_buf:
                        ratchet_applied = True
                        model_yes_prob = ratchet_floor
                        logger.info(
                            f"[C-137 RATCHET LOSS] {market.slug}: High so far {observed_high:.1f}F "
                            f">= cap {cap + ratchet_buf:.1f}F -> NO LOCKED ({ratchet_cap:.0%})"
                        )
        except Exception as e:
            logger.debug(f"Failed to check ASOS ratchet for {market.city_key}: {e}")

    # Agreement on the contract's specific event (before shrinkage & probability clipping)
    agreement_frac = max(model_yes_prob, 1.0 - model_yes_prob)
    confidence = min(0.9, agreement_frac)

    raw_yes_prob = model_yes_prob
    market_yes_prob = market.yes_price
    market_no_prob = market.no_price if (market.no_price and market.no_price > 0) else (1.0 - market_yes_prob)

    # Clean reference market probability (handles Kalshi 1.0000 empty-book sentinel on one side)
    if 0.0 < market_yes_prob < 1.0 and 0.0 < market_no_prob < 1.0:
        market_ref_yes = 0.5 * (market_yes_prob + (1.0 - market_no_prob))
    elif market_yes_prob >= 1.0 and 0.0 < market_no_prob < 1.0:
        market_ref_yes = 1.0 - market_no_prob
    elif market_no_prob >= 1.0 and 0.0 < market_yes_prob < 1.0:
        market_ref_yes = market_yes_prob
    else:
        market_ref_yes = 0.5

    # Bayesian shrinkage toward market prior + 0.85 confidence cap when ratchet wasn't applied
    if not ratchet_applied:
        shrink_w = getattr(settings, "WEATHER_MARKET_SHRINKAGE_WEIGHT", 0.30)
        shrunk_yes_prob = (1.0 - shrink_w) * raw_yes_prob + shrink_w * market_ref_yes
        yes_win_prob = min(0.85, shrunk_yes_prob)
        no_win_prob = min(0.85, 1.0 - shrunk_yes_prob)
    else:
        yes_win_prob = raw_yes_prob
        no_win_prob = 1.0 - raw_yes_prob

    # Fee-adjusted directional edge against the actual ask price of each side
    yes_fee = calculate_kalshi_taker_fee_per_contract(market_yes_prob) if market.platform == "kalshi" else 0.0
    no_fee = calculate_kalshi_taker_fee_per_contract(market_no_prob) if market.platform == "kalshi" else 0.0
    yes_edge = yes_win_prob - market_yes_prob - yes_fee
    no_edge = no_win_prob - market_no_prob - no_fee

    if yes_edge >= no_edge:
        direction = "yes"
        direction_raw = "up"
        edge = max(0.0, yes_edge)
        entry_price = market_yes_prob
        entry_fee = yes_fee
        model_yes_prob = yes_win_prob
    else:
        direction = "no"
        direction_raw = "down"
        edge = max(0.0, no_edge)
        entry_price = market_no_prob
        entry_fee = no_fee
        model_yes_prob = 1.0 - no_win_prob

    # Pre-flight calibration check & orderbook spread / entry price filters
    from backend.analytics.calibration import calibration_harness
    is_permitted, lockout_reason = calibration_harness.is_category_permitted("weather")
    if market_yes_prob >= 1.0 or market_no_prob >= 1.0:
        # Kalshi empty-book convention: 1.0000 indicates no resting bid on the opposite side;
        # do not penalize the liquid side with a synthetic two-sided spread.
        spread = 0.0
    else:
        spread = max(0.0, (market_yes_prob + market_no_prob) - 1.0)
    max_spread = 0.10

    # Ensemble stats for filters & reasoning
    mean_val = forecast.mean_high if market.metric == "high" else forecast.mean_low
    std_val = forecast.std_high if market.metric == "high" else forecast.std_low

    filter_notes = []
    if not is_permitted:
        edge = 0.0
        filter_notes.append(lockout_reason or "category locked")

    min_entry_price = (
        getattr(settings, "WEATHER_BRACKET_YES_MIN_PRICE", 0.20)
        if (market.direction == "between" and direction == "yes")
        else getattr(settings, "WEATHER_MIN_ENTRY_PRICE", 0.20)
    )
    if entry_price < min_entry_price:
        edge = 0.0
        filter_notes.append(f"entry {entry_price:.0%} < {min_entry_price:.0%} floor")
    if entry_price > settings.WEATHER_MAX_ENTRY_PRICE:
        edge = 0.0  # Zero out but still return for UI visibility
        filter_notes.append(f"entry {entry_price:.0%} > {settings.WEATHER_MAX_ENTRY_PRICE:.0%}")
    if spread > max_spread:
        edge = 0.0
        filter_notes.append(f"spread {spread:.0%} > {max_spread:.0%}")

    # C-137 Phantom Edge Guard: measure unclipped raw model probability vs market_ref_yes,
    # including one-sided empty books (fixes Trade #61 and 0.15 clipping loopholes).
    max_divergence = getattr(settings, "WEATHER_MAX_DIVERGENCE", 0.35)
    divergence = abs(raw_yes_prob - market_ref_yes)
    if not ratchet_applied and spread <= max_spread:
        if divergence > max_divergence:
            edge = 0.0
            filter_notes.append(f"divergence {divergence:.0%} > {max_divergence:.0%} (phantom edge guard)")

    # Vetted Near-Bracket NO Over-Dispersion Guard:
    # Ensemble spread variance makes NO on 2F brackets near the forecast mean -EV (N=43, z=-2.35, -$52.77).
    if market.direction == "between" and direction == "no" and not ratchet_applied and edge > 0.0:
        cap = getattr(market, "cap_f", None) or (market.threshold_f + 1.0)
        min_dist = getattr(settings, "WEATHER_BRACKET_NO_MIN_MEAN_DISTANCE_F", 1.0)
        dist_to_brk = (
            0.0
            if (market.threshold_f <= mean_val <= cap)
            else min(abs(mean_val - market.threshold_f), abs(mean_val - cap))
        )
        if dist_to_brk <= min_dist:
            edge = 0.0
            filter_notes.append(
                f"near-bracket NO guard (mean {mean_val:.1f}F within {min_dist:.1f}F of {market.threshold_f:.0f}-{cap:.0f}F)"
            )

    # Kelly sizing using true entry price, fee deduction, and current live bankroll
    if bankroll is None:
        bankroll = settings.INITIAL_BANKROLL
        _db = None
        try:
            from backend.models.database import BotState
            _db = SessionLocal()
            _state = _db.query(BotState).first()
            if _state and _state.bankroll:
                bankroll = _state.bankroll
        except Exception:
            pass
        finally:
            if _db is not None:
                _db.close()

    # Clamp effective edge at 25% for Kelly sizing
    effective_edge = min(abs(edge), 0.25)
    suggested_size = calculate_kelly_size(
        edge=effective_edge,
        probability=model_yes_prob,
        market_price=market_yes_prob,
        direction=direction_raw,  # calculate_kelly_size expects "up"/"down"
        bankroll=bankroll,
        actual_entry_price=entry_price,
        fee_per_contract=entry_fee,
    ) if edge > 0 else 0.0
    suggested_size = min(suggested_size, settings.WEATHER_MAX_TRADE_SIZE)

    # Seasonal climatological context for display

    season = get_season_name(market.target_date.month, market.target_date.day)
    normals_table = CLIMATOLOGICAL_NORMALS_F.get(market.city_key, CLIMATOLOGICAL_NORMALS_F["nyc"])
    norm_high, norm_low = normals_table.get(market.target_date.month, (65.0, 48.0))
    clim_norm = norm_high if market.metric == "high" else norm_low
    clim_anomaly = mean_val - clim_norm

    # Build reasoning
    min_hurdle = 0.10 if market.city_key in ("los_angeles", "denver") else settings.WEATHER_MIN_EDGE_THRESHOLD
    filter_status = "ACTIONABLE" if (edge >= min_hurdle and suggested_size > 0) else "FILTERED"
    filter_note = f" [{', '.join(filter_notes)}]" if filter_notes else ""
    if market.direction == "between":
        cap_val = getattr(market, "cap_f", None) or (market.threshold_f + 1.0)
        strike_label = f"{market.threshold_f:.0f}-{cap_val:.0f}F"
    else:
        strike_label = f"{market.threshold_f:.0f}F"

    anchor_parts = []
    if getattr(forecast, "nbm_high", None) is not None:
        anchor_parts.append(f"NBM:{forecast.nbm_high:.1f}F")
    if getattr(forecast, "nws_high", None) is not None:
        anchor_parts.append(f"NWS:{forecast.nws_high:.0f}F")
    if getattr(forecast, "anchor_high", None) is not None:
        anchor_parts.append(f"shift:{forecast.bias_shift:+.1f}F")
    anchor_str = f", {' '.join(anchor_parts)}" if anchor_parts else ""

    reasoning = (
        f"[{filter_status}]{filter_note} "
        f"{market.city_name} {market.metric} {market.direction} {strike_label} on {market.target_date} ({season.upper()}) | "
        f"Ensemble: {mean_val:.1f}F +/- {std_val:.1f}F ({forecast.num_members}m, Clim: {clim_norm:.1f}F {clim_anomaly:+.1f}F{anchor_str}) | "
        f"Model YES: {model_yes_prob:.0%} vs Market: {market_yes_prob:.0%} | "
        f"Edge: {edge:+.1%} -> {direction.upper()} @ {entry_price:.0%} | "
        f"Agreement: {agreement_frac:.0%}"
    )

    return WeatherTradingSignal(
        market=market,
        model_probability=model_yes_prob,
        market_probability=market_yes_prob,
        edge=edge,
        direction=direction,
        confidence=confidence,
        kelly_fraction=suggested_size / bankroll if bankroll > 0 else 0,
        suggested_size=suggested_size,
        sources=[f"open_meteo_ensemble_{forecast.num_members}m", "noaa_30yr_normals"],
        reasoning=reasoning,
        ensemble_mean=mean_val,
        ensemble_std=std_val,
        ensemble_members=forecast.num_members,
    )


async def scan_for_weather_signals() -> List[WeatherTradingSignal]:
    """
    Scan weather markets and generate ensemble-based signals.
    """
    signals = []

    city_keys = [c.strip() for c in settings.WEATHER_CITIES.split(",") if c.strip()]

    logger.info("=" * 50)
    logger.info("WEATHER SCAN: Fetching temperature markets...")

    markets = []

    # Polymarket
    try:
        poly_markets = await fetch_polymarket_weather_markets(city_keys)
        markets.extend(poly_markets)
        logger.info(f"Polymarket: {len(poly_markets)} weather markets")
    except Exception as e:
        logger.error(f"Failed to fetch Polymarket weather markets: {e}")

    # Kalshi
    if settings.KALSHI_ENABLED:
        try:
            from backend.data.kalshi_markets import fetch_kalshi_weather_markets
            kalshi_markets = await fetch_kalshi_weather_markets(city_keys)
            markets.extend(kalshi_markets)
            logger.info(f"Kalshi: {len(kalshi_markets)} weather markets")
        except Exception as e:
            logger.error(f"Failed to fetch Kalshi weather markets: {e}")

    logger.info(f"Found {len(markets)} total weather temperature markets")

    # --- C-137 Monotonicity & No-Arbitrage Ladder Check ---
    try:
        from backend.analytics.monotonicity import monotonicity_scanner
        arbs = monotonicity_scanner.check_ladder_monotonicity(markets)
        if arbs:
            logger.info(f"[C-137 ARBITRAGE] Found {len(arbs)} cross-strike monotonicity opportunities!")
            for a in arbs[:3]:
                logger.info(f"  • {a.description} (Spread: +${a.profit_margin:.2f})")
    except Exception as e:
        logger.debug(f"Monotonicity scan skipped: {e}")

    # Query live bankroll once before the per-market loop to avoid opening/closing DB sessions repeatedly
    bankroll = settings.INITIAL_BANKROLL
    _db = None
    try:
        from backend.models.database import BotState
        _db = SessionLocal()
        _state = _db.query(BotState).first()
        if _state and _state.bankroll:
            bankroll = _state.bankroll
    except Exception:
        pass
    finally:
        if _db is not None:
            _db.close()

    for market in markets:
        try:
            signal = await generate_weather_signal(market, bankroll=bankroll)
            if signal:
                signals.append(signal)
        except Exception as e:
            logger.debug(f"Weather signal generation failed for {market.title}: {e}")

    # Sort by absolute edge
    signals.sort(key=lambda s: abs(s.edge), reverse=True)

    actionable = [s for s in signals if s.passes_threshold]
    logger.info(f"WEATHER SCAN COMPLETE: {len(signals)} signals, {len(actionable)} actionable")

    for signal in actionable[:5]:
        logger.info(f"  {signal.market.city_name}: {signal.market.metric} {signal.market.direction} "
                     f"{signal.market.threshold_f:.0f}F | Edge: {signal.edge:+.1%}")

    # Persist signals to DB
    _persist_weather_signals(signals)

    return signals


def _persist_weather_signals(signals: list):
    """Save weather signals to DB for calibration tracking (Paper Training DB when in simulation mode)."""
    to_save = [s for s in signals if abs(s.edge) > 0]
    if not to_save:
        return

    db = PaperSessionLocal() if settings.SIMULATION_MODE else SessionLocal()
    try:
        for signal in to_save:
            # Dedup: skip if already logged for this market
            existing = db.query(Signal).filter(
                Signal.market_ticker == signal.market.market_id,
                Signal.timestamp >= signal.timestamp.replace(second=0, microsecond=0),
            ).first()
            if existing:
                continue

            db_signal = Signal(
                market_ticker=signal.market.market_id,
                platform=signal.market.platform,
                market_type="weather",
                timestamp=signal.timestamp,
                direction=signal.direction,
                model_probability=signal.model_probability,
                market_price=signal.market_probability,
                edge=signal.edge,
                confidence=signal.confidence,
                kelly_fraction=signal.kelly_fraction,
                suggested_size=signal.suggested_size,
                sources=signal.sources,
                reasoning=signal.reasoning,
                executed=False,
            )
            db.add(db_signal)

        db.commit()
    except Exception as e:
        logger.warning(f"Failed to persist weather signals: {e}")
        db.rollback()
    finally:
        db.close()
