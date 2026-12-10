"""
Polymarket Trading Strategies
1. Binary Arbitrage Hunter (Yes + No < $1.00)
2. Long-Tail Market Maker (Spread Capture & Inventory Management)
"""
import logging
import time
from typing import Dict, List, Optional, Tuple, Any

from config import (
    ARBITRAGE_MIN_PROFIT_PCT,
    MIN_SPREAD_THRESHOLD_PCT,
    MAX_POSITION_SIZE_USDC,
    QUOTE_SIZE_USDC,
    MAX_ACTIVE_MARKETS,
    MIN_EQUITY_FLOOR_USDC,
    MAX_DAILY_LOSS_USDC,
    STOP_LOSS_PCT,
    MIN_SHARE_ORDER,
    MIN_EDGE_MAKER,
    MIN_EDGE_SNIPE,
)
from market_scanner import MarketSummary, MarketScanner
from orderbook import OrderBook, OrderBookFetcher
from paper_trader import PaperTrader
from crypto_pricer import CryptoContract, CryptoFairValueEngine, parse_crypto_contract, parse_iso_utc

logger = logging.getLogger("polymarket_bot.strategies")

SLOW_MM_EXCLUDE_KEYWORDS = (
    " vs ",
    " vs. ",
    "dota",
    "counter-strike",
    "cs2",
    "valorant",
    "league of legends",
    "lol:",
    "map 1",
    "map 2",
    "map 3",
    "game 1",
    "game 2",
    "game 3",
    "handicap",
    "set 1",
    "set 2",
    "(bo3)",
    "(bo5)",
    "big bash",
    "w15 ",
    "w25 ",
    "w35 ",
    "atp ",
    "wta ",
    "challenger",
    "o/u ",
    "over/under",
    "win on 2026-",
    "spread:",
)


class ArbitrageHunter:
    """
    Detects and executes risk-neutral binary arbitrage:
    If BestAsk(Yes) + BestAsk(No) < 1.00, buying 1 unit of each guarantees $1.00 payout at resolution.
    """
    def __init__(self, paper_trader: PaperTrader, book_fetcher: OrderBookFetcher):
        self.trader = paper_trader
        self.book_fetcher = book_fetcher

    def evaluate_market(self, market: MarketSummary) -> Optional[Dict[str, Any]]:
        """
        Check live order books of both YES and NO tokens for immediate execution arbitrage.
        """
        if not market.is_binary or len(market.clob_token_ids) != 2:
            return None

        yes_token = market.clob_token_ids[0]
        no_token = market.clob_token_ids[1]

        yes_book = self.book_fetcher.fetch_order_book(yes_token)
        no_book = self.book_fetcher.fetch_order_book(no_token)

        if not yes_book or not no_book:
            return None

        if not yes_book.best_ask or not no_book.best_ask:
            return None

        sum_asks = yes_book.best_ask + no_book.best_ask
        gross_margin = 1.0 - sum_asks

        if gross_margin >= ARBITRAGE_MIN_PROFIT_PCT:
            # Calculate maximum executable volume at top of book
            max_shares = min(yes_book.best_ask_size, no_book.best_ask_size)
            max_cost = max_shares * sum_asks

            return {
                "market": market,
                "yes_token": yes_token,
                "no_token": no_token,
                "yes_ask": yes_book.best_ask,
                "no_ask": no_book.best_ask,
                "sum_asks": sum_asks,
                "gross_margin": gross_margin,
                "margin_pct": (gross_margin / sum_asks) * 100,
                "max_shares": max_shares,
                "max_cost_usdc": max_cost,
                "yes_book": yes_book,
                "no_book": no_book,
            }
        return None

    def execute_arbitrage(self, arb_opp: Dict[str, Any], budget_usdc: float = 50.0) -> bool:
        """
        Simulate simultaneous buy on YES and NO tokens to lock in guaranteed profit.
        """
        market = arb_opp["market"]
        yes_book = arb_opp["yes_book"]
        no_book = arb_opp["no_book"]

        spend_per_leg = min(budget_usdc / 2.0, MAX_POSITION_SIZE_USDC / 2.0)

        # Check liquidity & simulate execution
        trade_yes = self.trader.execute_buy(
            token_id=arb_opp["yes_token"],
            condition_id=market.condition_id,
            question=market.question,
            outcome="Yes",
            target_amount_usdc=spend_per_leg,
            book=yes_book,
        )

        trade_no = self.trader.execute_buy(
            token_id=arb_opp["no_token"],
            condition_id=market.condition_id,
            question=market.question,
            outcome="No",
            target_amount_usdc=spend_per_leg,
            book=no_book,
        )

        if trade_yes and trade_no:
            total_invested = trade_yes.cost_usdc + trade_no.cost_usdc
            shares_paired = min(trade_yes.shares, trade_no.shares)
            guaranteed_payout = shares_paired * 1.0  # Exactly 1 of the 2 will resolve to $1.00
            expected_profit = guaranteed_payout - total_invested

            logger.info(
                f"[ARB EXECUTED] {market.question[:40]}... | Invested: ${total_invested:.2f} | "
                f"Guaranteed Payout: ${guaranteed_payout:.2f} | Net Lock: +${expected_profit:.2f}"
            )
            return True
        return False


from dataclasses import dataclass, field
import uuid


@dataclass
class MMQuote:
    quote_id: str
    token_id: str
    condition_id: str
    question: str
    outcome: str
    side: str  # "BUY" or "SELL"
    quote_price: float
    shares: float
    market_bid_at_quote: float
    market_ask_at_quote: float
    spread_at_quote: float
    created_at: float
    fair_value: float = 0.0
    strategy_tag: str = "CRYPTO_FV"  # "CRYPTO_FV" or "SLOW_MM"
    status: str = "OPEN"  # "OPEN", "FILLED", "CANCELLED", "REPRICED", "STOPPED_OUT"
    fill_time: Optional[float] = None
    realized_profit: float = 0.0


class ActiveMarketMaker:
    """
    Spot-Anchored Crypto Fair-Value Market Maker & Lead-Lag Sniper:
    - Trades ONLY price-strike BTC/ETH contracts anchored to live Coinbase spot feeds
    - Uses Black-Scholes digital & one-touch barrier math with slow-smoothed IV
    - Bids strictly below Fair Value (maker edge) or snipes lagging asks (taker edge)
    - Uses Fair-Value deterioration stops (avoiding spread-noise whip-saws) + Permanent Equity Floor
    """
    def __init__(
        self,
        paper_trader: PaperTrader,
        spot_anchor: Optional[Any] = None,
        min_spread_pct: float = 2.5,
        quote_size_usdc: float = QUOTE_SIZE_USDC,
        max_active_markets: int = MAX_ACTIVE_MARKETS,
        min_equity_floor_usdc: float = MIN_EQUITY_FLOOR_USDC,
        max_daily_loss_usdc: float = MAX_DAILY_LOSS_USDC,
        stop_loss_pct: float = STOP_LOSS_PCT,
        min_edge_maker: float = MIN_EDGE_MAKER,
        min_edge_snipe: float = MIN_EDGE_SNIPE,
    ):
        self.trader = paper_trader
        self.spot_anchor = spot_anchor
        self.min_spread_pct = min_spread_pct
        self.quote_size_usdc = quote_size_usdc
        self.max_active_markets = max_active_markets
        self.min_equity_floor_usdc = min_equity_floor_usdc
        self.max_daily_loss_usdc = max_daily_loss_usdc
        self.stop_loss_pct = stop_loss_pct
        self.min_edge_maker = min_edge_maker
        self.min_edge_snipe = min_edge_snipe

        self.fair_engine = CryptoFairValueEngine()
        self.contract_by_token: Dict[str, CryptoContract] = {}
        self.fair_prob_cache: Dict[str, float] = {}
        self.strategy_by_token: Dict[str, str] = {}

        self.active_quotes: Dict[str, MMQuote] = {}
        self.history: List[MMQuote] = []

        # Circuit breaker tracking (daily + permanent equity floor)
        self.day_key: str = time.strftime("%Y-%m-%d", time.gmtime())
        self.day_start_equity: float = self.trader.total_equity
        self.permanent_halt: bool = False
        self.kill_switch_triggered: bool = False
        self.kill_switch_reason: str = ""

    def _check_kill_switch(self) -> bool:
        """Enforce permanent equity floor and daily max drawdown."""
        if self.permanent_halt or self.trader.total_equity <= self.min_equity_floor_usdc:
            self.permanent_halt = True
            self.kill_switch_triggered = True
            self.kill_switch_reason = (
                f"Permanent Equity Floor hit: ${self.trader.total_equity:.2f} <= ${self.min_equity_floor_usdc:.2f}"
            )
            for q in self.active_quotes.values():
                if q.status == "OPEN" and q.side == "BUY":
                    q.status = "CANCELLED"
            return True

        today = time.strftime("%Y-%m-%d", time.gmtime())
        if today != self.day_key:
            self.day_key = today
            self.day_start_equity = self.trader.total_equity
            self.kill_switch_triggered = False
            self.kill_switch_reason = ""

        drawdown = self.day_start_equity - self.trader.total_equity
        if drawdown >= self.max_daily_loss_usdc and not self.kill_switch_triggered:
            self.kill_switch_triggered = True
            self.kill_switch_reason = f"Daily drawdown ${drawdown:.2f} hit max limit ${self.max_daily_loss_usdc:.2f}"
            logger.warning(f"🛑 [KILL SWITCH TRIGGERED] {self.kill_switch_reason}")
            for q in self.active_quotes.values():
                if q.status == "OPEN" and q.side == "BUY":
                    q.status = "CANCELLED"
        return self.kill_switch_triggered

    def _get_live_fair_prob(self, token_id: str, book: OrderBook) -> Optional[float]:
        """Compute updated fair probability for a tracked crypto token using live spot."""
        contract = self.contract_by_token.get(token_id)
        if not contract or not self.spot_anchor or not book.midpoint:
            return self.fair_prob_cache.get(token_id)
        spot = self.spot_anchor.get_spot(contract.asset)
        if spot <= 0:
            return self.fair_prob_cache.get(token_id)
        is_vol = self.spot_anchor.is_asset_volatile(contract.asset)
        fv = self.fair_engine.evaluate_fair_value(contract, spot, book.midpoint, is_vol)
        if fv:
            self.fair_prob_cache[token_id] = fv["fair_prob"]
            return fv["fair_prob"]
        return self.fair_prob_cache.get(token_id)

    def _is_safe_book(self, book: OrderBook) -> bool:
        """Require healthy two-sided liquidity and sensible price/spread bounds."""
        if not book.best_bid or not book.best_ask or not book.spread_pct:
            return False
        if book.best_bid < 0.10 or book.best_ask > 0.88:
            return False
        if not (self.min_spread_pct <= book.spread_pct <= 25.0):
            return False
        if book.total_bid_depth_usdc < 100.0 or book.best_bid_size < 15.0 or book.best_ask_size < 15.0:
            return False
        return True

    def _is_safe_slow_market(self, market: MarketSummary, book: OrderBook) -> bool:
        """
        Engine 2 filter: Allow Politics, Macro/Fed, Tech/AI, and Culture,
        while strictly blocking live head-to-head sports/esports and <72h breaking deadlines.
        """
        q_low = market.question.lower()
        if any(kw in q_low for kw in SLOW_MM_EXCLUDE_KEYWORDS):
            return False

        # Skip crypto here (handled exclusively by Engine 1 CryptoFairValue)
        if "bitcoin" in q_low or "btc" in q_low or "ethereum" in q_low or "eth" in q_low:
            return False

        if market.liquidity < 5000.0 or market.volume_24h < 2000.0:
            return False

        # Require at least 72 hours remaining before expiry to avoid last-minute headline dumps
        expiry_ts = parse_iso_utc(market.end_date)
        if not expiry_ts or (expiry_ts - time.time()) < (72.0 * 3600.0):
            return False

        if not book.best_bid or not book.best_ask or not book.spread_pct:
            return False
        if book.best_bid < 0.15 or book.best_ask > 0.85:
            return False
        if not (6.0 <= book.spread_pct <= 22.0):
            return False
        if book.total_bid_depth_usdc < 300.0 or book.best_bid_size < 25.0 or book.best_ask_size < 25.0:
            return False

        return True

    def _post_counter_sell(
        self,
        token_id: str,
        condition_id: str,
        question: str,
        outcome: str,
        shares: float,
        avg_entry_price: float,
        book: OrderBook,
        fair_prob: Optional[float] = None,
        force_aggressive: bool = False,
        strategy_tag: Optional[str] = None,
    ) -> MMQuote:
        """Create a counter-SELL quote anchored to Fair Value (Engine 1) or Wide Spread (Engine 2)."""
        now = time.time()
        inv_skew = min(shares / 150.0, 1.0) * 0.012
        tag = strategy_tag or self.strategy_by_token.get(token_id, "CRYPTO_FV")
        anchor_px = fair_prob if fair_prob is not None else avg_entry_price

        if force_aggressive and book.best_bid:
            sell_price = round(max(book.best_bid, (book.best_ask or book.best_bid) - 0.015), 3)
        elif tag == "SLOW_MM":
            ask_target = (book.best_ask or avg_entry_price + 0.02) - 0.01 - inv_skew
            sell_price = round(min(0.99, max(ask_target, avg_entry_price + 0.015)), 3)
        else:
            fair_target = anchor_px + 0.01 - inv_skew
            ask_target = (book.best_ask or avg_entry_price + 0.02) - 0.01 - inv_skew
            sell_price = round(min(0.99, max(fair_target, ask_target, avg_entry_price + 0.01)), 3)

        sell_qid = f"Q-SELL-{int(now*1000)}-{uuid.uuid4().hex[:4]}"
        quote = MMQuote(
            quote_id=sell_qid,
            token_id=token_id,
            condition_id=condition_id,
            question=question,
            outcome=outcome,
            side="SELL",
            quote_price=sell_price,
            shares=shares,
            market_bid_at_quote=book.best_bid or 0.0,
            market_ask_at_quote=book.best_ask or 0.0,
            spread_at_quote=round(book.spread or 0.0, 3),
            created_at=now,
            fair_value=round(fair_prob, 3) if fair_prob is not None else 0.0,
            strategy_tag=tag,
        )
        self.active_quotes[sell_qid] = quote
        return quote

    def _should_stop_loss(self, pos: Any, book: OrderBook, fair_prob: Optional[float], tag: str) -> bool:
        """
        Engine 1 (CRYPTO_FV): exit if Fair Value drops >3c below entry or -22% bid floor.
        Engine 2 (SLOW_MM): avoid bid-noise whip-saws; exit only on -18% true midpoint break or -22% bid floor.
        """
        if tag == "CRYPTO_FV" and fair_prob is not None and fair_prob <= (pos.avg_entry_price - 0.03):
            return True
        if tag == "SLOW_MM" and book.midpoint and book.midpoint <= pos.avg_entry_price * 0.82:
            return True
        if book.best_bid and book.best_bid <= pos.avg_entry_price * (1.0 - self.stop_loss_pct):
            return True
        return False

    def _trigger_stop_loss(self, q: MMQuote, pos_shares: float, book: OrderBook, reason: str = "") -> bool:
        """Exit held position at market bid."""
        trade = self.trader.execute_sell(q.token_id, pos_shares, book)
        if trade:
            q.status = "STOPPED_OUT"
            q.fill_time = time.time()
            q.realized_profit = trade.realized_pnl
            self.history.append(q)
            logger.warning(f"🛑 [STOP-LOSS EXIT] {q.question[:35]}... ({reason}) PnL: ${trade.realized_pnl:+.2f}")
            return True
        return False

    def update(self, markets: List[MarketSummary], fetcher: OrderBookFetcher) -> Dict[str, Any]:
        """Runs on each tick: enforces kill-switch, checks fills, manages risk/repricings, reconciles inventory, and quotes crypto edge."""
        self._check_kill_switch()
        fills = self._check_fills(fetcher)
        self._manage_open_quotes_and_risk(fetcher)
        self._reconcile_inventory(fetcher)
        new_quotes = 0 if self.kill_switch_triggered else self._quote_opportunities(markets, fetcher)

        open_quotes = [q for q in self.active_quotes.values() if q.status == "OPEN"]
        return {
            "open_count": len(open_quotes),
            "fills_this_tick": fills,
            "new_quotes": new_quotes,
            "total_fills": len(self.history),
            "kill_switch": self.kill_switch_triggered,
        }

    def _check_fills(self, fetcher: OrderBookFetcher) -> int:
        fills_count = 0
        now = time.time()

        for qid, q in list(self.active_quotes.items()):
            if q.status != "OPEN":
                continue

            book = fetcher.fetch_order_book(q.token_id)
            if not book or not book.best_bid or not book.best_ask:
                continue

            fair_prob = self._get_live_fair_prob(q.token_id, book)

            if q.side == "BUY":
                if self.trader.balance < (q.quote_price * q.shares):
                    q.status = "CANCELLED"
                    continue
                if book.best_ask <= q.quote_price:
                    q.status = "FILLED"
                    q.fill_time = now
                    trade = self.trader.execute_limit_fill(
                        token_id=q.token_id,
                        condition_id=q.condition_id,
                        question=q.question,
                        outcome=q.outcome,
                        side="BUY",
                        price=q.quote_price,
                        shares=q.shares,
                    )
                    if trade:
                        fills_count += 1
                        logger.info(f"🎯 [MM FILL - BUY] {q.question[:35]}... {q.shares}sh @ ${q.quote_price:.3f} (Fair: ${fair_prob or 0:.3f})")
                        pos = self.trader.positions.get(q.token_id)
                        held_shares = pos.shares if pos else q.shares
                        entry_px = pos.avg_entry_price if pos else q.quote_price
                        self._post_counter_sell(
                            token_id=q.token_id,
                            condition_id=q.condition_id,
                            question=q.question,
                            outcome=q.outcome,
                            shares=held_shares,
                            avg_entry_price=entry_px,
                            book=book,
                            fair_prob=fair_prob,
                            strategy_tag=q.strategy_tag,
                        )

            elif q.side == "SELL":
                if q.token_id not in self.trader.positions:
                    q.status = "CANCELLED"
                    continue
                if book.best_bid >= q.quote_price:
                    q.status = "FILLED"
                    q.fill_time = now
                    trade = self.trader.execute_limit_fill(
                        token_id=q.token_id,
                        condition_id=q.condition_id,
                        question=q.question,
                        outcome=q.outcome,
                        side="SELL",
                        price=q.quote_price,
                        shares=q.shares,
                    )
                    if trade:
                        fills_count += 1
                        q.realized_profit = trade.realized_pnl
                        self.history.append(q)
                        logger.info(f"💰 [MM FILL - SPREAD CAPTURED] {q.question[:35]}... PnL: ${trade.realized_pnl:+.2f}")

        return fills_count

    def _manage_open_quotes_and_risk(self, fetcher: OrderBookFetcher, max_buy_age: float = 300.0):
        """Cancel BUY quotes if fair-value edge disappears; manage SELL exits using Fair Value."""
        now = time.time()
        for qid, q in list(self.active_quotes.items()):
            if q.status != "OPEN":
                continue

            if q.side == "BUY":
                if self.kill_switch_triggered:
                    q.status = "CANCELLED"
                    continue
                if self.spot_anchor:
                    risk = self.spot_anchor.get_market_risk_signal(q.question, q.side)
                    if risk.get("action") == "CANCEL_AND_WAIT":
                        q.status = "CANCELLED"
                        logger.info(f"🛡️ [TOXICITY SHIELD] Cancelled BUY on '{q.question[:30]}...' | {risk.get('reason')}")
                        continue
                if now - q.created_at > max_buy_age:
                    q.status = "CANCELLED"
                    continue
                book = fetcher.fetch_order_book(q.token_id)
                if book and book.midpoint:
                    fair_prob = self._get_live_fair_prob(q.token_id, book)
                    if fair_prob is not None:
                        q.fair_value = round(fair_prob, 3)
                        if q.quote_price > (fair_prob - 0.015):
                            q.status = "CANCELLED"
                            logger.info(f"📉 [EDGE GONE] Cancelled BUY ${q.quote_price:.3f} > Fair ${fair_prob:.3f}")
                            continue
                    drift = abs(book.midpoint - q.quote_price) / q.quote_price
                    if drift > 0.05:
                        q.status = "CANCELLED"

            elif q.side == "SELL":
                pos = self.trader.positions.get(q.token_id)
                if not pos or pos.shares <= 0.0001:
                    q.status = "CANCELLED"
                    continue

                book = fetcher.fetch_order_book(q.token_id)
                if not book or not book.best_bid or not book.best_ask:
                    continue

                fair_prob = self._get_live_fair_prob(q.token_id, book)
                if fair_prob is not None:
                    q.fair_value = round(fair_prob, 3)

                if self._should_stop_loss(pos, book, fair_prob, q.strategy_tag):
                    reason = f"Fair ${fair_prob or 0:.3f} / Mid ${book.midpoint or 0:.3f} vs Entry ${pos.avg_entry_price:.3f}"
                    self._trigger_stop_loss(q, pos.shares, book, reason=reason)
                    continue

                reprice_age = 360.0 if q.strategy_tag == "SLOW_MM" else 180.0
                agg_age = 1200.0 if q.strategy_tag == "SLOW_MM" else 900.0
                drift = abs(book.midpoint - q.quote_price) / q.quote_price if book.midpoint else 0.0
                if (now - q.created_at > reprice_age) or ((now - q.created_at > 20.0) and drift > 0.04):
                    q.status = "REPRICED"
                    force_agg = (now - pos.created_at) > agg_age
                    self._post_counter_sell(
                        token_id=q.token_id,
                        condition_id=q.condition_id,
                        question=q.question,
                        outcome=q.outcome,
                        shares=pos.shares,
                        avg_entry_price=pos.avg_entry_price,
                        book=book,
                        fair_prob=fair_prob,
                        force_aggressive=force_agg,
                        strategy_tag=q.strategy_tag,
                    )

    def _reconcile_inventory(self, fetcher: OrderBookFetcher):
        """Ensure every open position always has an active SELL exit quote or hits stop-loss."""
        open_sell_tokens = {
            q.token_id for q in self.active_quotes.values() if q.status == "OPEN" and q.side == "SELL"
        }
        now = time.time()
        for token_id, pos in list(self.trader.positions.items()):
            if pos.shares <= 0.0001 or token_id in open_sell_tokens:
                continue

            book = fetcher.fetch_order_book(token_id)
            if not book or not book.best_bid or not book.best_ask:
                continue

            tag = self.strategy_by_token.get(token_id, "CRYPTO_FV")
            fair_prob = self._get_live_fair_prob(token_id, book)
            if self._should_stop_loss(pos, book, fair_prob, tag):
                trade = self.trader.execute_sell(token_id, pos.shares, book)
                if trade:
                    logger.warning(f"🛑 [STOP-LOSS SWEEP] {pos.question[:35]}... PnL: ${trade.realized_pnl:+.2f}")
                continue

            agg_age = 1200.0 if tag == "SLOW_MM" else 900.0
            force_agg = (now - pos.created_at) > agg_age
            self._post_counter_sell(
                token_id=token_id,
                condition_id=pos.condition_id,
                question=pos.question,
                outcome=pos.outcome,
                shares=pos.shares,
                avg_entry_price=pos.avg_entry_price,
                book=book,
                fair_prob=fair_prob,
                force_aggressive=force_agg,
                strategy_tag=tag,
            )

    def _quote_opportunities(self, markets: List[MarketSummary], fetcher: OrderBookFetcher) -> int:
        open_tokens = {q.token_id for q in self.active_quotes.values() if q.status == "OPEN"}
        held_tokens = {tid for tid, p in self.trader.positions.items() if p.shares > 0.0001}
        active_exposure = open_tokens | held_tokens
        if len(active_exposure) >= self.max_active_markets:
            return 0
        if self.trader.balance < self.quote_size_usdc:
            return 0

        quotes_created = 0
        now = time.time()

        # Engine 1: Spot-Anchored Crypto Fair-Value (Priority)
        for m in markets:
            if len(active_exposure) >= self.max_active_markets:
                break
            if self.trader.balance < self.quote_size_usdc:
                break
            if not m.clob_token_ids or m.liquidity < 3000.0 or m.total_volume < 1000.0:
                continue

            contract = parse_crypto_contract(m.id, m.question, m.end_date)
            if not contract:
                continue

            token_id = m.clob_token_ids[0]
            if token_id in active_exposure:
                continue

            spot = self.spot_anchor.get_spot(contract.asset) if self.spot_anchor else 0.0
            if spot <= 0:
                continue

            is_vol = self.spot_anchor.is_asset_volatile(contract.asset)
            if is_vol:
                continue

            book = fetcher.fetch_order_book(token_id)
            if not book or not self._is_safe_book(book):
                continue

            self.contract_by_token[token_id] = contract
            self.strategy_by_token[token_id] = "CRYPTO_FV"
            fv = self.fair_engine.evaluate_fair_value(contract, spot, book.midpoint, is_vol)
            if not fv:
                continue
            fair_prob = fv["fair_prob"]
            self.fair_prob_cache[token_id] = fair_prob

            # Mode 1: Lead-Lag Snipe if Polymarket best_ask lags spot by >= 4.5 cents
            if book.best_ask <= (fair_prob - self.min_edge_snipe):
                trade = self.trader.execute_buy(
                    token_id=token_id,
                    condition_id=m.condition_id,
                    question=m.question,
                    outcome=m.outcomes[0] if m.outcomes else "Yes",
                    target_amount_usdc=self.quote_size_usdc,
                    book=book,
                )
                if trade and trade.shares >= MIN_SHARE_ORDER:
                    snipe_qid = f"Q-SNIPE-{int(now*1000)}-{uuid.uuid4().hex[:4]}"
                    self.active_quotes[snipe_qid] = MMQuote(
                        quote_id=snipe_qid,
                        token_id=token_id,
                        condition_id=m.condition_id,
                        question=m.question,
                        outcome=m.outcomes[0] if m.outcomes else "Yes",
                        side="BUY",
                        quote_price=round(trade.avg_price, 3),
                        shares=round(trade.shares, 1),
                        market_bid_at_quote=book.best_bid,
                        market_ask_at_quote=book.best_ask,
                        spread_at_quote=book.spread or 0.0,
                        created_at=now,
                        fair_value=round(fair_prob, 3),
                        strategy_tag="CRYPTO_FV",
                        status="FILLED",
                        fill_time=now,
                    )
                    self._post_counter_sell(
                        token_id=token_id,
                        condition_id=m.condition_id,
                        question=m.question,
                        outcome=m.outcomes[0] if m.outcomes else "Yes",
                        shares=trade.shares,
                        avg_entry_price=trade.avg_price,
                        book=book,
                        fair_prob=fair_prob,
                        strategy_tag="CRYPTO_FV",
                    )
                    active_exposure.add(token_id)
                    quotes_created += 1
                    logger.info(f"⚡ [SPOT SNIPE] Bought {trade.shares:.1f}sh @ ${trade.avg_price:.3f} vs Fair ${fair_prob:.3f} on '{m.question[:35]}...'")
                    continue

            # Mode 2: Fair-Value Maker Bid (only bid at least 2.5 cents below Fair Value)
            fair_bid_cap = round(fair_prob - self.min_edge_maker, 3)
            my_bid = round(min(book.best_bid + 0.01, fair_bid_cap), 3)
            if my_bid >= book.best_bid and my_bid < book.best_ask and my_bid >= 0.10:
                shares = round(self.quote_size_usdc / my_bid, 1)
                if shares < MIN_SHARE_ORDER:
                    continue
                qid = f"Q-BUY-{int(now*1000)}-{uuid.uuid4().hex[:4]}"
                self.active_quotes[qid] = MMQuote(
                    quote_id=qid,
                    token_id=token_id,
                    condition_id=m.condition_id,
                    question=m.question,
                    outcome=m.outcomes[0] if m.outcomes else "Yes",
                    side="BUY",
                    quote_price=my_bid,
                    shares=shares,
                    market_bid_at_quote=book.best_bid,
                    market_ask_at_quote=book.best_ask,
                    spread_at_quote=book.spread or 0.0,
                    created_at=now,
                    fair_value=round(fair_prob, 3),
                    strategy_tag="CRYPTO_FV",
                )
                active_exposure.add(token_id)
                quotes_created += 1
                logger.info(
                    f"✨ [FV QUOTE] Bid ${my_bid:.3f} (Fair: ${fair_prob:.3f}, IV: {fv['implied_vol']:.2f}) on '{m.question[:35]}...'"
                )

        # Engine 2: Slow-Event Non-Crypto Market Making (Max 2 slots so 1 slot stays reserved for crypto)
        slow_exposure = sum(1 for tid in active_exposure if self.strategy_by_token.get(tid) == "SLOW_MM")
        max_slow_slots = max(1, self.max_active_markets - 1)
        for m in markets:
            if len(active_exposure) >= self.max_active_markets or slow_exposure >= max_slow_slots:
                break
            if self.trader.balance < self.quote_size_usdc:
                break
            if not m.clob_token_ids:
                continue

            token_id = m.clob_token_ids[0]
            if token_id in active_exposure:
                continue

            q_low = m.question.lower()
            if any(kw in q_low for kw in SLOW_MM_EXCLUDE_KEYWORDS):
                continue
            if "bitcoin" in q_low or "btc" in q_low or "ethereum" in q_low or "eth" in q_low:
                continue
            if m.liquidity < 5000.0 or m.volume_24h < 2000.0:
                continue
            expiry_ts = parse_iso_utc(m.end_date)
            if not expiry_ts or (expiry_ts - now) < (72.0 * 3600.0):
                continue

            book = fetcher.fetch_order_book(token_id)
            if not book or not self._is_safe_slow_market(m, book):
                continue

            my_bid = round(book.best_bid + 0.01, 3)
            if my_bid < book.best_ask:
                shares = round(self.quote_size_usdc / my_bid, 1)
                if shares < MIN_SHARE_ORDER:
                    continue
                self.strategy_by_token[token_id] = "SLOW_MM"
                qid = f"Q-SLOW-{int(now*1000)}-{uuid.uuid4().hex[:4]}"
                self.active_quotes[qid] = MMQuote(
                    quote_id=qid,
                    token_id=token_id,
                    condition_id=m.condition_id,
                    question=m.question,
                    outcome=m.outcomes[0] if m.outcomes else "Yes",
                    side="BUY",
                    quote_price=my_bid,
                    shares=shares,
                    market_bid_at_quote=book.best_bid,
                    market_ask_at_quote=book.best_ask,
                    spread_at_quote=book.spread or 0.0,
                    created_at=now,
                    fair_value=0.0,
                    strategy_tag="SLOW_MM",
                )
                active_exposure.add(token_id)
                slow_exposure += 1
                quotes_created += 1
                logger.info(
                    f"🌐 [SLOW MM QUOTE] Bid ${my_bid:.3f} ({shares}sh, Spread: {book.spread_pct:.1f}%) on '{m.question[:35]}...'"
                )

        return quotes_created

    def get_active_quotes_list(self) -> List[Dict[str, Any]]:
        """Return list of active and recent quotes for UI display."""
        all_quotes = list(self.active_quotes.values())
        all_quotes.sort(key=lambda x: x.created_at, reverse=True)
        results = []
        for q in all_quotes[:15]:
            results.append({
                "quote_id": q.quote_id,
                "question": q.question,
                "outcome": q.outcome,
                "side": q.side,
                "price": q.quote_price,
                "fair_value": q.fair_value,
                "engine": q.strategy_tag,
                "shares": q.shares,
                "market_bid": q.market_bid_at_quote,
                "market_ask": q.market_ask_at_quote,
                "spread_pct": round((q.spread_at_quote / ((q.market_bid_at_quote + q.market_ask_at_quote) / 2.0 or 1.0)) * 100, 1),
                "status": q.status,
                "profit": q.realized_profit,
                "age_sec": round(time.time() - q.created_at, 0),
            })
        return results
