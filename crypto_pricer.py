"""
Crypto Fair-Value Pricing Engine for Polymarket Binary & One-Touch Contracts
Computes Black-Scholes digital & barrier probabilities anchored to live Coinbase spot feeds
and calibrated with slow-moving implied volatility to detect order book lag.
"""
import math
import re
import time
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, Dict

logger = logging.getLogger("polymarket_bot.crypto_pricer")

STRIKE_RE = re.compile(r"\$([0-9,]+(?:\.[0-9]+)?)")

EXCLUDED_CRYPTO_KEYWORDS = (
    "satoshi",
    "up or down",
    "reserve",
    "etf",
    "dominance",
    "halving",
    "all time high",
    "ath",
    "flip",
)


def norm_cdf(x: float) -> float:
    """Standard normal cumulative distribution function."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def parse_iso_utc(date_str: str) -> Optional[float]:
    """Parse Polymarket ISO-8601 end_date string into a UTC Unix timestamp."""
    if not date_str:
        return None
    try:
        clean = date_str.strip()
        if clean.endswith("Z"):
            clean = clean[:-1] + "+00:00"
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


@dataclass
class CryptoContract:
    market_id: str
    asset: str          # "BTC" or "ETH"
    contract_type: str  # "ABOVE", "BELOW", "TOUCH_UP", "TOUCH_DOWN"
    strike: float
    expiry_ts: float
    question: str


def parse_crypto_contract(market_id: str, question: str, end_date: str) -> Optional[CryptoContract]:
    """Parse a Polymarket question + end_date into a structured CryptoContract if mathematically priceable."""
    q_low = question.lower()
    if any(kw in q_low for kw in EXCLUDED_CRYPTO_KEYWORDS):
        return None

    asset = None
    if "bitcoin" in q_low or "btc" in q_low:
        asset = "BTC"
    elif "ethereum" in q_low or "eth" in q_low:
        asset = "ETH"
    if not asset:
        return None

    m_strike = STRIKE_RE.search(question)
    if not m_strike:
        return None
    try:
        strike = float(m_strike.group(1).replace(",", ""))
    except ValueError:
        return None
    if strike <= 0:
        return None

    expiry_ts = parse_iso_utc(end_date)
    if not expiry_ts or (expiry_ts - time.time()) < 300.0:
        # Ignore already-expired or <5m to settlement
        return None

    contract_type = None
    if "be above" in q_low or "above $" in q_low:
        contract_type = "ABOVE"
    elif "be below" in q_low or "below $" in q_low:
        contract_type = "BELOW"
    elif "reach $" in q_low or "hit $" in q_low:
        contract_type = "TOUCH_UP"
    elif "dip to $" in q_low or "drop to $" in q_low:
        contract_type = "TOUCH_DOWN"

    if not contract_type:
        return None

    return CryptoContract(
        market_id=market_id,
        asset=asset,
        contract_type=contract_type,
        strike=strike,
        expiry_ts=expiry_ts,
        question=question,
    )


def model_probability(spot: float, strike: float, t_years: float, sigma: float, contract_type: str) -> Optional[float]:
    """
    Compute fair probability of YES outcome in [0.0, 1.0].
    Uses driftless log-normal Black-Scholes digital option & one-touch barrier reflection formulas.
    """
    if spot <= 0 or strike <= 0 or t_years <= 0 or sigma <= 0:
        return None

    vol_sqrt_t = sigma * math.sqrt(t_years)
    if vol_sqrt_t <= 1e-6:
        return None

    if contract_type == "ABOVE":
        d2 = (math.log(spot / strike) - 0.5 * (sigma ** 2) * t_years) / vol_sqrt_t
        return max(0.001, min(0.999, norm_cdf(d2)))

    if contract_type == "BELOW":
        d2 = (math.log(spot / strike) - 0.5 * (sigma ** 2) * t_years) / vol_sqrt_t
        return max(0.001, min(0.999, 1.0 - norm_cdf(d2)))

    if contract_type == "TOUCH_UP":
        if spot >= strike:
            return None  # Already at/past barrier; avoid settlement ambiguity
        dist = abs(math.log(strike / spot))
        prob = 2.0 * norm_cdf(-dist / vol_sqrt_t)
        return max(0.001, min(0.999, prob))

    if contract_type == "TOUCH_DOWN":
        if spot <= strike:
            return None  # Already at/below barrier; avoid settlement ambiguity
        dist = abs(math.log(strike / spot))
        prob = 2.0 * norm_cdf(-dist / vol_sqrt_t)
        return max(0.001, min(0.999, prob))

    return None


class CryptoFairValueEngine:
    """
    Maintains slow-smoothed implied volatility per market so live Coinbase spot moves
    immediately produce an objective Fair Value estimate ahead of Polymarket order book updates.
    """
    def __init__(
        self,
        default_iv: float = 0.65,
        min_iv: float = 0.25,
        max_iv: float = 1.40,
        ema_alpha: float = 0.04,
    ):
        self.default_iv = default_iv
        self.min_iv = min_iv
        self.max_iv = max_iv
        self.ema_alpha = ema_alpha
        self.iv_cache: Dict[str, float] = {}

    def solve_implied_vol(
        self, spot: float, strike: float, t_years: float, target_prob: float, contract_type: str
    ) -> float:
        """Bisection solver for implied annualized volatility (handles both increasing OTM and decreasing ITM sensitivity)."""
        lo, hi = self.min_iv, self.max_iv
        p_lo = model_probability(spot, strike, t_years, lo, contract_type)
        p_hi = model_probability(spot, strike, t_years, hi, contract_type)
        if p_lo is None or p_hi is None:
            return self.default_iv

        increasing = p_hi >= p_lo
        for _ in range(25):
            mid = 0.5 * (lo + hi)
            p = model_probability(spot, strike, t_years, mid, contract_type)
            if p is None:
                return self.default_iv
            if increasing:
                if p < target_prob:
                    lo = mid
                else:
                    hi = mid
            else:
                if p > target_prob:
                    lo = mid
                else:
                    hi = mid
        return 0.5 * (lo + hi)

    def evaluate_fair_value(
        self, contract: CryptoContract, spot: float, market_mid: float, is_volatile: bool = False
    ) -> Optional[Dict[str, float]]:
        """
        Compute live fair probability using cached slow EMA IV, then gently update IV if market is calm.
        """
        t_years = (contract.expiry_ts - time.time()) / (365.0 * 86400.0)
        if t_years <= 0:
            return None

        if contract.market_id not in self.iv_cache:
            init_iv = self.solve_implied_vol(spot, contract.strike, t_years, market_mid, contract.contract_type)
            self.iv_cache[contract.market_id] = init_iv

        iv = self.iv_cache[contract.market_id]
        fair_prob = model_probability(spot, contract.strike, t_years, iv, contract.contract_type)
        if fair_prob is None:
            return None

        # Only slowly adapt IV when spot is calm so sudden spot jumps remain detectable as lag!
        if not is_volatile and 0.05 < market_mid < 0.95:
            instant_iv = self.solve_implied_vol(spot, contract.strike, t_years, market_mid, contract.contract_type)
            self.iv_cache[contract.market_id] = (1.0 - self.ema_alpha) * iv + self.ema_alpha * instant_iv

        return {
            "fair_prob": round(fair_prob, 4),
            "implied_vol": round(iv, 3),
            "edge_vs_mid": round(fair_prob - market_mid, 4),
            "t_hours": round(t_years * 365.0 * 24.0, 2),
        }
