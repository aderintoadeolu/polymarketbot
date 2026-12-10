"""
Polymarket Bot Configuration
"""
import os
from pathlib import Path
from dotenv import load_dotenv

# Load .env if present
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# Polymarket API Endpoints
GAMMA_API_URL = os.getenv("GAMMA_API_URL", "https://gamma-api.polymarket.com")
CLOB_API_URL = os.getenv("CLOB_API_URL", "https://clob.polymarket.com")
CLOB_WS_URL = os.getenv("CLOB_WS_URL", "wss://ws-subscriptions-clob.polymarket.com/ws/market")

# Polygon Network
POLYGON_CHAIN_ID = int(os.getenv("POLYGON_CHAIN_ID", "137"))
POLYGON_RPC_URL = os.getenv("POLYGON_RPC_URL", "https://polygon-rpc.com")

# Request Headers (to prevent Cloudflare/User-Agent blocks)
DEFAULT_HEADERS = {
    "User-Agent": "PolymarketBot/1.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko)",
    "Accept": "application/json",
}

# Optional Credentials for Live Trading (Keep empty for paper trading)
PRIVATE_KEY = os.getenv("PRIVATE_KEY", "")
POLYMARKET_API_KEY = os.getenv("POLYMARKET_API_KEY", "")
POLYMARKET_API_SECRET = os.getenv("POLYMARKET_API_SECRET", "")
POLYMARKET_PASSPHRASE = os.getenv("POLYMARKET_PASSPHRASE", "")

# Paper Trading & Simulation Settings
PAPER_STARTING_BALANCE = float(os.getenv("PAPER_STARTING_BALANCE", "30.0"))  # in USDC
PORTFOLIO_FILE = BASE_DIR / "paper_portfolio.json"

# Risk & Strategy Defaults (Calibrated for $30 Crypto Fair-Value Pilot)
MIN_LIQUIDITY_USDC = float(os.getenv("MIN_LIQUIDITY_USDC", "3000.0"))
QUOTE_SIZE_USDC = float(os.getenv("QUOTE_SIZE_USDC", "5.0"))  # $5 per quote (~16.7% of $30)
MAX_ACTIVE_MARKETS = int(os.getenv("MAX_ACTIVE_MARKETS", "3"))  # Max $15 deployed at once
MAX_POSITION_SIZE_USDC = float(os.getenv("MAX_POSITION_SIZE_USDC", "6.0"))
MAX_PORTFOLIO_ALLOCATION_PCT = float(os.getenv("MAX_PORTFOLIO_ALLOCATION_PCT", "0.25"))  # Max 25% in one market
MIN_EQUITY_FLOOR_USDC = float(os.getenv("MIN_EQUITY_FLOOR_USDC", "24.0"))  # Permanent equity floor (-20% max total loss)
MAX_DAILY_LOSS_USDC = float(os.getenv("MAX_DAILY_LOSS_USDC", "4.50"))  # Daily circuit breaker (-15% of $30)
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "0.22"))  # 22% catastrophe stop (primary stop uses live fair value)
MIN_SHARE_ORDER = float(os.getenv("MIN_SHARE_ORDER", "5.0"))  # Polymarket CLOB min share size
MIN_EDGE_MAKER = float(os.getenv("MIN_EDGE_MAKER", "0.025"))  # Require 2.5 cents edge below fair value to bid
MIN_EDGE_SNIPE = float(os.getenv("MIN_EDGE_SNIPE", "0.045"))  # Require 4.5 cents edge to snipe best_ask
MIN_SPREAD_THRESHOLD_PCT = float(os.getenv("MIN_SPREAD_THRESHOLD_PCT", "0.025"))  # 2.5% spread minimum
ARBITRAGE_MIN_PROFIT_PCT = float(os.getenv("ARBITRAGE_MIN_PROFIT_PCT", "0.01"))  # 1% minimum profit margin
SIMULATED_LATENCY_MS = int(os.getenv("SIMULATED_LATENCY_MS", "150"))  # 150ms roundtrip delay
