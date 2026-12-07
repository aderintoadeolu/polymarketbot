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
    MAX_DAILY_LOSS_USDC,
    STOP_LOSS_PCT,
    MIN_SHARE_ORDER,
)
from market_scanner import MarketSummary, MarketScanner
from orderbook import OrderBook, OrderBookFetcher
from paper_trader import PaperTrader

logger = logging.getLogger("polymarket_bot.strategies")

# Live in-play sports/esports keywords where sudden score changes create extreme toxic flow
LIVE_SPORTS_EXCLUDE_KEYWORDS = (
    "dota 2",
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
    "win on 2026-",
    "o/u ",
    "over/under",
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
    status: str = "OPEN"  # "OPEN", "FILLED", "CANCELLED"
    fill_time: Optional[float] = None
    realized_profit: float = 0.0


class ActiveMarketMaker:
    """
    Precision Market Maker:
    - Filters out live in-play sports/esports toxicity and ultra-thin books
    - Never orphans inventory: automatically reprices stale SELL orders
    - Enforces per-position hard stop-loss and daily portfolio drawdown kill-switch
    """
    def __init__(
        self,
        paper_trader: PaperTrader,
        spot_anchor: Optional[Any] = None,
        min_spread_pct: float = 4.0,
        quote_size_usdc: float = QUOTE_SIZE_USDC,
        max_active_markets: int = MAX_ACTIVE_MARKETS,
        max_daily_loss_usdc: float = MAX_DAILY_LOSS_USDC,
        stop_loss_pct: float = STOP_LOSS_PCT,
    ):
        self.trader = paper_trader
        self.spot_anchor = spot_anchor
        self.min_spread_pct = min_spread_pct
        self.quote_size_usdc = quote_size_usdc
        self.max_active_markets = max_active_markets
        self.max_daily_loss_usdc = max_daily_loss_usdc
        self.stop_loss_pct = stop_loss_pct
        self.active_quotes: Dict[str, MMQuote] = {}
        self.history: List[MMQuote] = []

        # Daily circuit breaker tracking
        self.day_key: str = time.strftime("%Y-%m-%d", time.gmtime())
        self.day_start_equity: float = self.trader.total_equity
        self.kill_switch_triggered: bool = False
        self.kill_switch_reason: str = ""

    def _check_kill_switch(self) -> bool:
        """Reset daily equity baseline at UTC midnight and enforce max daily drawdown."""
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

    def _is_safe_market(self, market: MarketSummary, book: OrderBook) -> bool:
        """Filter out in-play esports/sports toxicity, penny tails, and phantom depth."""
        q_low = market.question.lower()
        if any(kw in q_low for kw in LIVE_SPORTS_EXCLUDE_KEYWORDS):
            return False

        if not book.best_bid or not book.best_ask or not book.spread_pct:
            return False

        # Avoid penny tails (< $0.12) and capped outcomes (> $0.85)
        if not (0.12 <= book.best_bid <= 0.85):
            return False

        # Spread must be healthy Goldilocks width (not broken/empty > 25%)
        if not (self.min_spread_pct <= book.spread_pct <= 25.0):
            return False

        # Require real two-sided depth
        if book.total_bid_depth_usdc < 250.0 or book.best_bid_size < 20.0 or book.best_ask_size < 20.0:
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
        force_aggressive: bool = False,
    ) -> MMQuote:
        """Create a counter-SELL quote using inventory skew, or step down if held too long."""
        now = time.time()
        inv_skew = min(shares / 150.0, 1.0) * 0.015

        if force_aggressive and book.best_bid:
            # Step down toward best_bid to free capital instead of bagholding
            sell_price = round(max(book.best_bid, (book.best_ask or book.best_bid) - 0.02), 3)
        else:
            target_ask = (book.best_ask or avg_entry_price + 0.02) - 0.01 - inv_skew
            sell_price = round(min(0.99, max(target_ask, avg_entry_price + 0.01)), 3)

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
        )
        self.active_quotes[sell_qid] = quote
        return quote

    def _trigger_stop_loss(self, q: MMQuote, pos_shares: float, book: OrderBook) -> bool:
        """Exit held position at market bid when loss exceeds stop_loss_pct."""
        trade = self.trader.execute_sell(q.token_id, pos_shares, book)
        if trade:
            q.status = "STOPPED_OUT"
            q.fill_time = time.time()
            q.realized_profit = trade.realized_pnl
            self.history.append(q)
            logger.warning(f"🛑 [STOP-LOSS EXIT] {q.question[:35]}... PnL: ${trade.realized_pnl:+.2f}")
            return True
        return False

    def update(self, markets: List[MarketSummary], fetcher: OrderBookFetcher) -> Dict[str, Any]:
        """Runs on each tick: enforces kill-switch, checks fills, manages risk/repricings, reconciles inventory, and places new quotes."""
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

            if q.side == "BUY":
                if self.trader.balance < (q.quote_price * q.shares):
                    q.status = "CANCELLED"
                    continue
                # Passive BUY fills only when sellers push best_ask down to or below our bid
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
                        logger.info(f"🎯 [MM FILL - BUY] {q.question[:35]}... {q.shares} shares @ ${q.quote_price:.3f}")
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
                        )

            elif q.side == "SELL":
                if q.token_id not in self.trader.positions:
                    q.status = "CANCELLED"
                    continue
                # Passive SELL fills only when buyers push best_bid up to or above our ask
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
        """Cancel stale BUY quotes; stop-loss or reprice SELL quotes so inventory is never abandoned."""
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
                        logger.info(f"🛡️ [TOXICITY SHIELD] Cancelled BUY quote on '{q.question[:30]}...' | {risk.get('reason')}")
                        continue
                if now - q.created_at > max_buy_age:
                    q.status = "CANCELLED"
                    continue
                book = fetcher.fetch_order_book(q.token_id)
                if book and book.midpoint:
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

                # 1. Hard Stop-Loss check
                if book.best_bid <= pos.avg_entry_price * (1.0 - self.stop_loss_pct):
                    self._trigger_stop_loss(q, pos.shares, book)
                    continue

                # 2. Reprice stale or drifted SELL quote (never orphan inventory!)
                drift = abs(book.midpoint - q.quote_price) / q.quote_price if book.midpoint else 0.0
                if (now - q.created_at > 180.0) or (drift > 0.04):
                    q.status = "REPRICED"
                    force_agg = (now - pos.created_at) > 360.0
                    self._post_counter_sell(
                        token_id=q.token_id,
                        condition_id=q.condition_id,
                        question=q.question,
                        outcome=q.outcome,
                        shares=pos.shares,
                        avg_entry_price=pos.avg_entry_price,
                        book=book,
                        force_aggressive=force_agg,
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

            if book.best_bid <= pos.avg_entry_price * (1.0 - self.stop_loss_pct):
                trade = self.trader.execute_sell(token_id, pos.shares, book)
                if trade:
                    logger.warning(f"🛑 [STOP-LOSS SWEEP] {pos.question[:35]}... PnL: ${trade.realized_pnl:+.2f}")
                continue

            force_agg = (now - pos.created_at) > 360.0
            self._post_counter_sell(
                token_id=token_id,
                condition_id=pos.condition_id,
                question=pos.question,
                outcome=pos.outcome,
                shares=pos.shares,
                avg_entry_price=pos.avg_entry_price,
                book=book,
                force_aggressive=force_agg,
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

        for m in markets:
            if len(active_exposure) >= self.max_active_markets:
                break
            if self.trader.balance < self.quote_size_usdc:
                break
            if not m.clob_token_ids or m.liquidity < 3000.0 or m.total_volume < 1000.0:
                continue

            token_id = m.clob_token_ids[0]
            if token_id in active_exposure:
                continue

            # Spot Anchor Volatility Shield: Skip crypto contracts during BTC momentum spikes
            if self.spot_anchor and self.spot_anchor.is_volatile:
                q_low = m.question.lower()
                if "bitcoin" in q_low or "btc" in q_low:
                    continue

            book = fetcher.fetch_order_book(token_id)
            if not book or not self._is_safe_market(m, book):
                continue

            my_bid = round(book.best_bid + 0.01, 3)
            if my_bid < book.best_ask:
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
                )
                active_exposure.add(token_id)
                quotes_created += 1
                logger.info(f"✨ [MM QUOTE] Bidding ${my_bid:.3f} ({shares}sh) on '{m.question[:35]}...' (Spread: {book.spread_pct:.1f}%)")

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
                "shares": q.shares,
                "market_bid": q.market_bid_at_quote,
                "market_ask": q.market_ask_at_quote,
                "spread_pct": round((q.spread_at_quote / ((q.market_bid_at_quote + q.market_ask_at_quote) / 2.0 or 1.0)) * 100, 1),
                "status": q.status,
                "profit": q.realized_profit,
                "age_sec": round(time.time() - q.created_at, 0),
            })
        return results
