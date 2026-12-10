"""
Spot Price Anchor & Real-Time Momentum Engine
Connects to Coinbase WebSocket stream (BTC-USD & ETH-USD) to provide live spot prices,
velocity/volatility detection, and toxicity shielding for crypto fair-value pricing.
"""
import time
import asyncio
import logging
from collections import deque
from typing import Dict, Any, Optional
import aiohttp

logger = logging.getLogger("polymarket_bot.spot_anchor")

COINBASE_WS_URL = "wss://ws-feed.exchange.coinbase.com"
COINBASE_REST_URLS = {
    "BTC": "https://api.coinbase.com/v2/prices/BTC-USD/spot",
    "ETH": "https://api.coinbase.com/v2/prices/ETH-USD/spot",
}


class AssetSpotFeed:
    def __init__(self, symbol: str, volatility_threshold_pct: float = 0.35):
        self.symbol = symbol
        self.volatility_threshold_pct = volatility_threshold_pct
        self.current_price: float = 0.0
        self.last_update_time: float = 0.0
        self.price_history_60s: deque = deque()
        self.velocity_1m_pct: float = 0.0
        self.is_volatile: bool = False

    def record_price(self, price: float):
        now = time.time()
        self.current_price = price
        self.last_update_time = now
        self.price_history_60s.append((now, price))

        while self.price_history_60s and (now - self.price_history_60s[0][0]) > 60.0:
            self.price_history_60s.popleft()

        if len(self.price_history_60s) > 1:
            oldest_price = self.price_history_60s[0][1]
            if oldest_price > 0:
                self.velocity_1m_pct = ((price - oldest_price) / oldest_price) * 100.0

        self.is_volatile = abs(self.velocity_1m_pct) >= self.volatility_threshold_pct


class SpotAnchor:
    def __init__(self, volatility_threshold_pct: float = 0.35):
        self.volatility_threshold_pct = volatility_threshold_pct
        self.feeds: Dict[str, AssetSpotFeed] = {
            "BTC": AssetSpotFeed("BTC", volatility_threshold_pct),
            "ETH": AssetSpotFeed("ETH", volatility_threshold_pct),
        }
        self.status: str = "Initializing"
        self._running: bool = False

    @property
    def current_price(self) -> float:
        return self.feeds["BTC"].current_price

    @property
    def velocity_1m_pct(self) -> float:
        return self.feeds["BTC"].velocity_1m_pct

    @property
    def is_volatile(self) -> bool:
        return any(f.is_volatile for f in self.feeds.values())

    def get_spot(self, asset: str) -> float:
        feed = self.feeds.get(asset.upper())
        return feed.current_price if feed else 0.0

    def is_asset_volatile(self, asset: str) -> bool:
        feed = self.feeds.get(asset.upper())
        return feed.is_volatile if feed else False

    async def start(self):
        """Continuously maintain WebSocket connection to Coinbase BTC-USD & ETH-USD tickers."""
        self._running = True
        logger.info("Starting Coinbase Spot Anchor WebSocket stream (BTC-USD, ETH-USD)...")

        sub_msg = {
            "type": "subscribe",
            "product_ids": ["BTC-USD", "ETH-USD"],
            "channels": ["ticker"],
        }

        while self._running:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.ws_connect(COINBASE_WS_URL, timeout=10) as ws:
                        await ws.send_json(sub_msg)
                        self.status = "Streaming Live (Coinbase)"
                        logger.info("Connected to Coinbase WebSocket stream (BTC & ETH).")

                        async for msg in ws:
                            if not self._running:
                                break
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                data = msg.json()
                                if data.get("type") == "ticker" and "price" in data:
                                    pid = data.get("product_id", "")
                                    if pid.startswith("BTC"):
                                        self.feeds["BTC"].record_price(float(data["price"]))
                                    elif pid.startswith("ETH"):
                                        self.feeds["ETH"].record_price(float(data["price"]))
                            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                logger.warning("Coinbase WS stream closed/errored. Reconnecting...")
                                break
            except Exception as e:
                logger.warning(f"Coinbase WebSocket error: {e}. Falling back to REST...")
                self.status = f"Reconnecting ({str(e)[:20]})"
                await self._fallback_rest_poll()
                await asyncio.sleep(5)

    async def _fallback_rest_poll(self):
        """Fallback polling via Coinbase REST API."""
        try:
            headers = {"User-Agent": "PolymarketPrecisionBot/1.0"}
            async with aiohttp.ClientSession() as session:
                for sym, url in COINBASE_REST_URLS.items():
                    async with session.get(url, headers=headers, timeout=5) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            price = float(data.get("data", {}).get("amount", 0))
                            if price > 0:
                                self.feeds[sym].record_price(price)
                                self.status = "Connected (REST Fallback)"
        except Exception as e:
            logger.error(f"Coinbase REST fallback failed: {e}")

    def get_market_risk_signal(self, question: str, side: str) -> Dict[str, Any]:
        """Evaluate if a Polymarket contract faces spot-momentum toxicity."""
        q_lower = question.lower()
        asset = None
        if "bitcoin" in q_lower or "btc" in q_lower:
            asset = "BTC"
        elif "ethereum" in q_lower or "eth" in q_lower:
            asset = "ETH"

        if not asset:
            return {"action": "PROCEED", "reason": "Non-crypto market"}

        feed = self.feeds[asset]
        if feed.current_price <= 0:
            return {"action": "PROCEED", "reason": "No spot data yet"}

        if feed.is_volatile:
            direction = "CRASHING" if feed.velocity_1m_pct < 0 else "SURGING"
            return {
                "action": "CANCEL_AND_WAIT",
                "reason": f"Toxicity Shield Active: {asset} {direction} ({feed.velocity_1m_pct:+.2f}% in 60s)",
                "spot_price": feed.current_price,
                "velocity": feed.velocity_1m_pct,
            }

        return {
            "action": "PROCEED",
            "spot_price": feed.current_price,
            "velocity": round(feed.velocity_1m_pct, 3),
        }

    def get_status_summary(self) -> Dict[str, Any]:
        btc = self.feeds["BTC"]
        eth = self.feeds["ETH"]
        return {
            "status": self.status,
            "btc_price": round(btc.current_price, 2),
            "eth_price": round(eth.current_price, 2),
            "velocity_1m_pct": round(btc.velocity_1m_pct, 3),
            "eth_velocity_1m_pct": round(eth.velocity_1m_pct, 3),
            "is_volatile": self.is_volatile,
            "last_seen_sec_ago": round(time.time() - btc.last_update_time, 1) if btc.last_update_time else None,
        }
