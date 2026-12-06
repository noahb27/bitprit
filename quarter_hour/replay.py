"""Replay public snapshots and summarize simulated execution."""

from bisect import bisect_right
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from math import log, sqrt
from random import Random
from statistics import mean, median

from .domain import Result, Side, Snapshot, Spot
from .execution import (
    BASELINE_HOLD_SECONDS, CHEAP_ASK_CEILING, Advice, Advisor, Identity, Intent, Position, State, Step, Trade,
    advance, attempt_fill, no_trade, scheduled_exit, settlement,
)
from .policy import FEE_MODEL, Policy, Quote, exit_quote, quote_conditions, sweep

MAX_FIXED_EXIT_GAP_SECONDS = 15
LONGER_HOLD_SECONDS = 120
BTC_REVERSAL_BPS = 5
BTC_REVERSAL_CONFIRMATIONS = 2


def utc_day(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).date().isoformat()


def quantile(values: list, q: float):
    ordered = sorted(values)
    if not ordered:
        return None
    index = (len(ordered) - 1) * q
    lower = int(index)
    weight = index - lower
    high = ordered[min(lower + 1, len(ordered) - 1)]
    if isinstance(high, Decimal):
        weight = Decimal(str(weight))
    return ordered[lower] + weight * (high - ordered[lower])


def day_interval(values: list) -> list | None:
    if len(values) < 2:
        return None
    rng = Random(2718)
    means = [mean(rng.choices(values, k=len(values))) for _ in range(1000)]
    return [quantile(means, .025), quantile(means, .975)]


def _fresh_spot(sample: Snapshot, max_age: float) -> Spot | None:
    spot = sample.spot
    if spot and spot.source_at <= spot.received <= sample.at and 0 <= sample.at - spot.source_at <= max_age:
        return spot
    return None


class SpotTrail:
    def __init__(self):
        self.points = deque()
        self.last_source = None

    def update(self, sample: Snapshot, *, max_age: float = 10):
        if sample.gap:
            self.points.clear()
            self.last_source = None
        while self.points and self.points[0][0] < sample.at - 125:
            self.points.popleft()
        s = _fresh_spot(sample, max_age)
        if s:
            if self.last_source is None or s.source_at > self.last_source:
                self.points.append((sample.at, float(s.price)))
                self.last_source = s.source_at

    def volatility(self, at: float) -> float | None:
        points = [(seen, price) for seen, price in self.points if seen >= at - 60]
        if len(points) < 3 or points[-1][0] - points[0][0] < 10:
            return None
        pairs = list(zip(points, points[1:]))
        if any(after[0] - before[0] > 15 for before, after in pairs):
            return None
        returns = sum(log(after[1] / before[1]) ** 2 for before, after in pairs)
        return sqrt(60 * returns / (points[-1][0] - points[0][0]))

    def trailing_return(self, at: float, seconds: int, price: float) -> float | None:
        for seen, past in reversed(self.points):
            if seen <= at - seconds:
                return log(price / past) if seen >= at - seconds - 8 else None
        return None


class BreakoutBaseline:
    """Strict cross of the trailing Bitcoin range using past observations."""

    lookback = 60
    horizon = BASELINE_HOLD_SECONDS
    max_gap = MAX_FIXED_EXIT_GAP_SECONDS

    def __init__(self):
        self.trail = SpotTrail()

    def observe(self, sample, policy):
        self.trail.update(sample, max_age=policy.max_spot_age)

    def __call__(self, sample, offers, policy, at):
        points = self.trail.points
        if not points or points[-1][0] != sample.at:
            return Advice(None, None, "BREAKOUT_SPOT_UNAVAILABLE")
        edge = sample.at - self.lookback
        earlier = list(points)[:-1]
        anchor = next((seen for seen, _ in reversed(earlier) if seen <= edge), None)
        if anchor is None or edge - anchor > self.max_gap:
            return Advice(None, None, "BREAKOUT_HISTORY_INSUFFICIENT")
        times = [seen for seen, _ in points if seen >= anchor]
        if any(right - left > self.max_gap for left, right in zip(times, times[1:])):
            return Advice(None, None, "BREAKOUT_HISTORY_INSUFFICIENT")
        prior = [price for seen, price in earlier if seen >= edge]
        if not prior:
            return Advice(None, None, "BREAKOUT_HISTORY_INSUFFICIENT")
        high, low = max(prior), min(prior)
        _, price = points[-1]
        side = Side.YES if price > high else Side.NO if price < low else None
        if side is None:
            return Advice(None, None, "NO_SPOT_BREAKOUT")

        detail = {"spot": price, "prior_spot_high": high, "prior_spot_low": low}
        offer = offers[side]
        if offer.buy is None:
            reason = "BREAKOUT_ENTRY_BLOCKED|" + "|".join(offer.failures)
            return Advice(None, None, reason, detail | {"breakout_side": side})
        detail |= {"ask_per_contract": offer.buy.average, "breakout_ask_ceiling": CHEAP_ASK_CEILING}
        if offer.buy.average > CHEAP_ASK_CEILING:
            return Advice(None, None, "BREAKOUT_PRICE_LIMIT", detail)
        return Advice(side, self.horizon, "SPOT_BREAKOUT", detail)


class TargetApproachBreakout(BreakoutBaseline):
    """Compare BTC and the executable ask at two points before a breakout order."""

    reference_seconds = 15
    reference_tolerance = 5
    typical_move_history_seconds = 300

    def __init__(self, *, matching_only=False, require_typical_move=False):
        super().__init__()
        self.matching_only = matching_only
        self.require_typical_move = require_typical_move
        self.history = deque()
        self.groups: dict[int, str] = {}
        self.reasons = Counter()
        self.fills = Counter()

    def observe(self, sample, policy):
        super().observe(sample, policy)
        if sample.gap:
            self.history.clear()
        oldest = sample.at - self.reference_seconds - self.reference_tolerance
        if self.require_typical_move:
            oldest -= self.typical_move_history_seconds + self.max_gap
        while self.history and self.history[0].at < oldest:
            self.history.popleft()
        self.history.append(sample)

    def _typical_btc_move(self, before: float, policy: Policy) -> Decimal | None:
        start = before - self.typical_move_history_seconds
        points = []
        last_source = None
        for row in self.history:
            if row.at >= before:
                break
            spot = _fresh_spot(row, policy.max_spot_age)
            if spot is None or (last_source is not None and spot.source_at <= last_source):
                continue
            last_source = spot.source_at
            if row.at <= start:
                points.clear()
            points.append((row.at, spot.price))
        if not points or points[0][0] > start:
            return None
        times = [at for at, _ in points]
        if any(right - left > self.max_gap for left, right in zip(times, times[1:] + [before])):
            return None

        moves = []
        for at, price in points:
            cutoff = at - self.reference_seconds
            index = bisect_right(times, cutoff) - 1
            if index >= 0 and times[index] >= max(start, cutoff - self.reference_tolerance):
                moves.append(abs(price - points[index][1]))
        return median(moves) if moves else None

    def classify(self, sample: Snapshot, side: Side, buy: Quote, policy: Policy) -> tuple[str, str]:
        market, spot = sample.market, _fresh_spot(sample, policy.max_spot_age)
        cutoff = sample.at - self.reference_seconds
        past = next((row for row in reversed(self.history) if row.at <= cutoff), None)
        if (not market or market.strike is None or not past or not Identity.from_market(market).matches(past)
                or past.market.strike != market.strike):
            return "unavailable", "MISSING_SAME_MARKET_REFERENCE"
        old_spot = _fresh_spot(past, policy.max_spot_age)
        if not spot or not old_spot or spot.source_at <= old_spot.source_at:
            return "unavailable", "MISSING_FRESH_SPOT_PAIR"
        failures, _ = quote_conditions(past, policy, at=past.at, entry=True)
        old_buy = sweep(past.book, past.fees, side, buy.quantity, policy, buy=True) if not failures else None
        if old_buy is None:
            return "unavailable", "MISSING_EXECUTABLE_REFERENCE_ASK"
        strike = market.strike
        approaching = (old_spot.price < spot.price < strike if side is Side.YES
                       else strike < spot.price < old_spot.price)
        if not approaching:
            return "nonmatching", "BTC_NOT_APPROACHING_FROM_WRONG_SIDE"
        if buy.gross > old_buy.gross:
            return "nonmatching", "ASK_ROSE"
        if self.require_typical_move:
            typical = self._typical_btc_move(past.at, policy)
            if typical is None:
                return "unavailable", "BTC_MOVE_HISTORY_INSUFFICIENT"
            if abs(spot.price - old_spot.price) < typical:
                return "nonmatching", "BTC_MOVE_BELOW_TYPICAL"
        return "matching", "BTC_APPROACHING_ASK_FLAT_OR_DOWN"

    def __call__(self, sample, offers, policy, at):
        choice = super().__call__(sample, offers, policy, at)
        if choice.side is None:
            return choice
        group, reason = self.classify(sample, choice.side, offers[choice.side].buy, policy)
        detail = choice.detail | {"target_approach_group": group, "target_approach_reason": reason}
        if self.matching_only and group != "matching":
            return Advice(None, None, reason, detail)
        return replace(choice, detail=detail)

    def record(self, step: Step):
        if not step.decision.action.startswith("BUY"):
            return
        if step.decision.status == "SUBMITTED":
            group = step.decision.detail["target_approach_group"]
            self.groups[step.state.intent.signal_id] = group
            self.reasons[step.decision.detail["target_approach_reason"]] += 1
        elif step.decision.status == "FILLED":
            signal = step.state.position.order.signal_id
            self.fills[self.groups[signal]] += 1

    def group_report(self, trades, days, volatility):
        grouped = defaultdict(list)
        for trade in trades:
            grouped[self.groups[trade.position.order.signal_id]].append(trade)
        counts = Counter(self.groups.values())
        reports = {}
        for group in ("matching", "nonmatching", "unavailable"):
            orders, fills = counts[group], self.fills[group]
            closed = grouped[group]
            report = trade_report(closed, days, volatility)
            reports[group] = report | {
                "entry_orders": orders,
                "entry_fills": fills,
                "entry_fill_coverage": fills / orders if orders else None,
                "unresolved_entries": fills - len(closed),
                "net_pnl_per_closed_trade": report["net_pnl"] / len(closed) if closed else None,
            }
        return {
            "reference_seconds": self.reference_seconds,
            "reference_tolerance_seconds": self.reference_tolerance,
            "reasons": dict(self.reasons),
            "groups": reports,
        }


@dataclass
class Replay:
    trades: list[Trade]
    state: State
    metrics: dict
    decisions: list[dict]


@dataclass
class _BtcReversal:
    best_spot: Decimal | None = None
    last_source: float | None = None
    confirmations: int = 0
    triggered: bool = False

    def observe(self, sample: Snapshot, side: Side, max_age: float) -> bool:
        spot = _fresh_spot(sample, max_age)
        if spot is None:
            self.confirmations = 0
            return False
        if self.last_source is not None:
            if spot.source_at <= self.last_source:
                return False
            if spot.source_at - self.last_source > MAX_FIXED_EXIT_GAP_SECONDS:
                self.confirmations = 0
        self.last_source = spot.source_at
        if self.best_spot is None:
            self.best_spot = spot.price
        if side is Side.YES:
            self.best_spot = max(self.best_spot, spot.price)
            adverse_move = self.best_spot - spot.price
        else:
            self.best_spot = min(self.best_spot, spot.price)
            adverse_move = spot.price - self.best_spot
        if adverse_move * 10_000 >= self.best_spot * BTC_REVERSAL_BPS:
            self.confirmations += 1
        else:
            self.confirmations = 0
        return self.confirmations >= BTC_REVERSAL_CONFIRMATIONS


@dataclass
class _TakeProfitComparison:
    """Use the fixed-exit replay's actual entry fills and track earlier sales."""

    move: Decimal
    reversal: _BtcReversal | None = None
    trades: list[Trade] = field(default_factory=list, init=False)
    intent: Intent | None = field(default=None, init=False)
    early_trade: Trade | None = field(default=None, init=False)
    triggered: bool = field(default=False, init=False)
    triggered_entries: int = field(default=0, init=False)
    reversal_triggered_entries: int = field(default=0, init=False)

    def __post_init__(self):
        if not 0 < self.move < 1:
            raise ValueError("take-profit move must be greater than $0 and less than $1 per contract")

    def qualifies(self, quote: Quote, entry: Quote) -> bool:
        return quote.gross - entry.gross >= self.move * entry.quantity and quote.cash > entry.cash

    def observe(self, state: State, sample: Snapshot):
        position, scheduled = state.position, state.intent
        # The fixed replay drops its scheduled order on collection gaps and
        # closes the position when a matching settlement becomes known.
        if self.early_trade or not position or not scheduled or not position.entry.at <= sample.at < scheduled.at:
            return
        order, entry = position.order, position.entry
        if not order.market.matches(sample):
            return
        reversed_spot = self.reversal and self.reversal.observe(sample, order.side, order.policy.max_spot_age)
        if sample.at == entry.at:
            return
        if self.intent and sample.at > self.intent.deadline:
            self.intent = None
        if self.intent:
            fill, _, _ = attempt_fill(self.intent, sample, order.policy, at=sample.at)
            reason = self.intent.reason
            if fill and (reason == "BTC_REVERSAL" or self.qualifies(fill.quote, entry.quote)):
                self.early_trade = Trade(position, fill, "resale", reason)
            return
        quote, _, _ = exit_quote(sample, order.side, order.quantity, order.policy, at=sample.at)
        if quote is None:
            return
        if self.qualifies(quote, entry.quote):
            reason = "TAKE_PROFIT_MOVE"
            self.triggered_entries += int(not self.triggered)
            self.triggered = True
        elif reversed_spot:
            reason = "BTC_REVERSAL"
            self.reversal_triggered_entries += int(not self.reversal.triggered)
            self.reversal.triggered = True
        else:
            return
        self.intent = Intent.create(order.market, order.side, False, order.quantity, sample.at,
                                    reason, scheduled.horizon, order.policy, sample.id)

    def close(self, fixed_trade: Trade):
        self.trades.append(self.early_trade or fixed_trade)
        self.early_trade = self.intent = None
        self.triggered = False
        if self.reversal is not None:
            self.reversal = _BtcReversal()

    def resolved_trades(self) -> list[Trade]:
        return self.trades + ([self.early_trade] if self.early_trade else [])

    def report(self, fixed_report, entry_fills, days, volatility):
        trades = self.resolved_trades()
        target_fills = sum(trade.reason == "TAKE_PROFIT_MOVE" for trade in trades)
        paired_net = sum((trade.pnl for trade in self.trades), Decimal(0))
        fixed_net = fixed_report["net_pnl"]
        report = trade_report(trades, days, volatility)
        return report | {
            "matched_entry_fills": entry_fills,
            "target_triggered_entries": self.triggered_entries,
            "target_fills": target_fills,
            "target_fill_fraction": target_fills / entry_fills if entry_fills else None,
            "timed_fallback_resales": report["resale_trades"] - target_fills,
            "unresolved_entries": entry_fills - len(trades),
            "paired_closed_trades": len(self.trades),
            "paired_fixed_net_pnl": fixed_net,
            "paired_take_profit_net_pnl": paired_net,
            "paired_net_pnl_delta": paired_net - fixed_net,
            "assumptions": {
                "price_move_per_contract": self.move,
                "target": "The full-size bid must meet the price move and yield positive net P&L at signal and fill.",
                "exit": "Attempt the target after latency before the scheduled sale. Use the same timed sale "
                        "and official settlement fallback if the target does not fill.",
                "matched_entries": "Reuse the fixed-exit entry fills. Earlier sales do not free capacity for extra entries.",
            },
        }


def _reversal_report(baseline, challenger, entry_fills, days, volatility):
    baseline_by_entry = {trade.position.entry.sample_id: trade for trade in baseline.resolved_trades()}
    trades = challenger.resolved_trades()
    paired = [(baseline_by_entry[trade.position.entry.sample_id], trade)
              for trade in trades if trade.position.entry.sample_id in baseline_by_entry]
    baseline_net = sum((before.pnl for before, _ in paired), Decimal(0))
    reversal_net = sum((after.pnl for _, after in paired), Decimal(0))
    return trade_report(trades, days, volatility) | {
        "matched_entry_fills": entry_fills,
        "paired_closed_trades": len(paired),
        "unresolved_entries": entry_fills - len(trades),
        "btc_reversal_triggered_entries": challenger.reversal_triggered_entries,
        "btc_reversal_fills": sum(trade.reason == "BTC_REVERSAL" for trade in trades),
        "paired_baseline_net_pnl": baseline_net if paired else None,
        "paired_reversal_net_pnl": reversal_net if paired else None,
        "paired_net_pnl_delta": reversal_net - baseline_net if paired else None,
        "losing_trades_improved": sum(before.pnl < 0 and after.pnl > before.pnl for before, after in paired),
        "winning_trades_worsened": sum(before.pnl > 0 and after.pnl < before.pnl for before, after in paired),
        "baseline_target_fills_lost": sum(
            before.reason == "TAKE_PROFIT_MOVE" and after.reason != "TAKE_PROFIT_MOVE" for before, after in paired
        ),
        "assumptions": {
            "btc_reversal_bps": BTC_REVERSAL_BPS,
            "confirmations": BTC_REVERSAL_CONFIRMATIONS,
            "signal": "Fresh, distinct spot quotes must confirm a move against the position from the best spot price "
                      "observed from the entry fill onward.",
            "fill": "An existing order keeps its fill window. A new take-profit signal takes priority over a new "
                    "reversal signal. A reversal sale fills at the first eligible full-size bid after latency.",
        },
    }


@dataclass
class _LongerHoldComparison:
    """Extend the hold on eligible fills from the original 60-second replay."""

    target: _TakeProfitComparison
    state: State = field(default_factory=State, init=False)
    fixed_trades: list[Trade] = field(default_factory=list, init=False)
    entry_ids: set[int] = field(default_factory=set, init=False)
    skipped: Counter = field(default_factory=Counter, init=False)

    def enter(self, position: Position):
        order, entry = position.order, position.entry
        remaining = order.market.closes - entry.at
        if remaining <= order.policy.required(LONGER_HOLD_SECONDS, after_entry=True):
            self.skipped["insufficient_time"] += 1
        elif self.state.position:
            self.skipped["prior_position_open"] += 1
        else:
            self.state = State(position=position, intent=scheduled_exit(position, LONGER_HOLD_SECONDS))
            self.entry_ids.add(entry.sample_id)

    def observe(self, sample, results):
        if self.state.position is None:
            return
        policy = self.state.position.order.policy
        step = advance(self.state, sample, results, policy, no_trade, fixed_exit=True)
        self.state = step.state
        if step.trade:
            self.fixed_trades.append(step.trade)
            self.target.close(step.trade)
        else:
            self.target.observe(self.state, sample)

    def finish(self, results, end_at):
        position = self.state.position
        if position is not None and end_at is not None:
            terminal = settlement(position, results.get(position.order.market.ticker), end_at)
            if terminal:
                self.fixed_trades.append(terminal)
                self.target.close(terminal)
                self.state = State()

    def report(self, fixed_60, target_60, days, volatility):
        arms = {
            "fixed_60s": fixed_60,
            "take_profit_60s": target_60,
            "fixed_120s": self.fixed_trades,
            "take_profit_120s": self.target.resolved_trades(),
        }
        eligible = {
            name: {trade.position.entry.sample_id: trade for trade in trades
                   if trade.position.entry.sample_id in self.entry_ids}
            for name, trades in arms.items()
        }
        resolved = self.entry_ids.intersection(*eligible.values())
        policies = {}
        for name, trades in eligible.items():
            metrics = trade_report(trades.values(), days, volatility)
            policies[name] = metrics | {
                "target_fills": sum(trade.reason == "TAKE_PROFIT_MOVE" for trade in trades.values()),
                "unresolved_entries": len(self.entry_ids) - len(trades),
                "net_pnl_resolved_in_all_arms": sum((trade.pnl for key, trade in trades.items() if key in resolved),
                                                   Decimal(0)) if resolved else None,
            }
        late_targets = sum(
            trade.reason == "TAKE_PROFIT_MOVE" and trade.exit.at - trade.position.entry.at >= BASELINE_HOLD_SECONDS
            for trade in eligible["take_profit_120s"].values()
        )
        return {
            "matched_entry_fills": len(self.entry_ids),
            "skipped_insufficient_time": self.skipped["insufficient_time"],
            "skipped_prior_position_open": self.skipped["prior_position_open"],
            "resolved_in_all_arms": len(resolved),
            "target_fills_after_60s": late_targets,
            "price_move_per_contract": self.target.move,
            "arms": policies,
        }


def replay(
    snapshots, results: dict[str, Result], policy: Policy, advisor: Advisor,
    *, keep_decisions: bool = False, end_at: float | None = None, fixed_exit: bool = False,
    take_profit_move: Decimal | None = None, compare_120s: bool = False, compare_btc_reversal: bool = False,
) -> Replay:
    breakout = advisor if isinstance(advisor, BreakoutBaseline) else None
    fixed_exit = fixed_exit or breakout is not None
    if take_profit_move is not None and not fixed_exit:
        raise ValueError("take-profit comparison requires a fixed-exit replay")
    if compare_120s and take_profit_move is None:
        raise ValueError("120-second comparison requires a take-profit move")
    if compare_btc_reversal and take_profit_move is None:
        raise ValueError("BTC reversal comparison requires a take-profit move")
    comparison = _TakeProfitComparison(take_profit_move) if take_profit_move is not None else None
    reversal = _TakeProfitComparison(take_profit_move, _BtcReversal()) if compare_btc_reversal else None
    early_exit_checks = tuple(check for check in (comparison, reversal) if check is not None)
    longer = _LongerHoldComparison(_TakeProfitComparison(take_profit_move)) if compare_120s else None
    entry_study = advisor if isinstance(advisor, TargetApproachBreakout) and not advisor.matching_only else None
    state = State()
    stats = Counter()
    waits = Counter()
    days, markets = set(), set()
    trades, decisions = [], []
    trail = SpotTrail()
    volatility = {}
    first_at = last_at = None
    for sample in snapshots:
        if last_at is not None and sample.at <= last_at:
            raise ValueError("replay observations must be strictly chronological")
        if fixed_exit and last_at is not None and sample.at - last_at > MAX_FIXED_EXIT_GAP_SECONDS:
            sample = replace(sample, gap=True)
        first_at = sample.at if first_at is None else first_at
        last_at = sample.at
        days.add(utc_day(sample.at))
        if sample.ticker:
            markets.add(sample.ticker)
        trail.update(sample, max_age=policy.max_spot_age)
        if breakout:
            breakout.observe(sample, policy)
        step = advance(state, sample, results, policy, advisor, fixed_exit=fixed_exit)
        state = step.state
        if entry_study:
            entry_study.record(step)
        if longer:
            longer.observe(sample, results)
        action, status = step.decision.action, step.decision.status
        stats["observations"] += 1
        stats["collection_gaps"] += int(sample.gap)
        if status == "SUBMITTED":
            stats["entry_intents" if action.startswith("BUY") else "exit_intents"] += 1
        if step.decision.detail.get("timed_exit_started"):
            stats["exit_intents"] += 1
        if status == "FILLED":
            if action.startswith("BUY"):
                stats["entry_fills"] += 1
                if fixed_exit and state.intent:
                    stats["exit_intents"] += 1
                volatility[sample.id] = trail.volatility(sample.at)
                if longer:
                    longer.enter(state.position)
            else:
                stats["sale_fills"] += 1
        if action in ("WAIT", "HOLD"):
            waits[step.decision.reason] += 1
        if step.trade:
            trades.append(step.trade)
        for check in early_exit_checks:
            if step.trade:
                check.close(step.trade)
            else:
                check.observe(state, sample)
        if keep_decisions:
            decisions.append({"id": sample.id, "at": sample.at, "ticker": sample.ticker,
                              "decision": step.decision, "fill": step.fill})
    if end_at is not None and last_at is not None and end_at < last_at:
        raise ValueError("replay end precedes the last observation")
    if state.position and end_at is not None:
        terminal = settlement(state.position, results.get(state.position.order.market.ticker), end_at)
        if terminal:
            trades.append(terminal)
            state = replace(state, position=None, intent=None)
            for check in early_exit_checks:
                check.close(terminal)
        elif fixed_exit and state.intent and end_at > state.intent.deadline:
            state = replace(state, intent=None)
    report = trade_report(trades, days, volatility)
    if comparison:
        report["matched_take_profit"] = comparison.report(report, stats["entry_fills"], days, volatility)
        if entry_study:
            report["target_approach_groups"] = entry_study.group_report(
                comparison.resolved_trades(), days, volatility,
            )
        if reversal:
            report["matched_btc_reversal"] = _reversal_report(
                comparison, reversal, stats["entry_fills"], days, volatility,
            )
    if longer:
        longer.finish(results, end_at)
        report["matched_exit_horizons"] = longer.report(trades, comparison.resolved_trades(), days, volatility)
    open_seconds = 0
    if state.position and last_at is not None:
        open_seconds = max(0, min(last_at, state.position.order.market.closes) - state.position.entry.at)
    closed_seconds = sum(t.exposure_seconds for t in trades)
    duration = None if first_at is None else last_at - first_at
    assumptions = {"policy": policy, "fee_model": FEE_MODEL,
                   "fill": "First eligible recorded depth after latency. Full size only.",
                   "exit_policies": "Observed profit and stop triggers or fixed horizon, with official settlement fallback."}
    if fixed_exit:
        report["missed_exits"] = report["settlement_trades"] + int(
            state.position is not None and state.intent is None,
        )
        assumptions.update({
            "hold_seconds": BASELINE_HOLD_SECONDS,
            "max_gap_seconds": MAX_FIXED_EXIT_GAP_SECONDS, "ask_ceiling": CHEAP_ASK_CEILING,
            "exit_policies": "One scheduled sale after the horizon measured from the entry fill, with official settlement fallback.",
        })
    if breakout:
        assumptions["lookback_seconds"] = breakout.lookback
    if isinstance(advisor, TargetApproachBreakout) and advisor.require_typical_move:
        assumptions["typical_btc_move"] = {
            "history_seconds": advisor.typical_move_history_seconds,
            "move_seconds": advisor.reference_seconds,
            "move_tolerance_seconds": advisor.reference_tolerance,
            "max_history_gap_seconds": advisor.max_gap,
            "threshold": "Median absolute spot move before the entry signal's reference observation.",
        }
    return Replay(trades, state, report | {
        "sample_start": first_at, "sample_end": last_at, "observed_days": len(days),
        "observed_markets": len(markets), "counts": dict(stats), "wait_reasons": dict(waits),
        "open_position": state.position is not None, "pending_order": state.intent is not None,
        "entry_fill_coverage": stats["entry_fills"] / stats["entry_intents"] if stats["entry_intents"] else None,
        "pre_close_exit_fraction": report["resale_trades"] / len(trades) if trades else None,
        "exposure_seconds_before_close": closed_seconds + open_seconds,
        "exposure_fraction": (closed_seconds + open_seconds) / duration if duration else None,
        "assumptions": assumptions,
    }, decisions)


def trade_report(trades, days=None, volatility=None) -> dict:
    net = Decimal(0)
    peak = drawdown = Decimal(0)
    streak = worst_streak = 0
    wins, losses = [], []
    turnover = Decimal(0)
    subsets = {kind: defaultdict(list) for kind in ("day", "side", "entry_price", "volatility")}
    daily = {day: Decimal(0) for day in (days or ())}
    outcomes = {
        kind: {
            "trades": 0, "gross_pnl": Decimal(0), "fees": Decimal(0),
            "slippage": Decimal(0), "net_pnl": Decimal(0), "gross_winners": 0,
            "gross_winners_erased_by_costs": 0,
        }
        for kind in ("resale", "settlement")
    }
    for trade in trades:
        entry, order = trade.position.entry, trade.position.order
        pnl = trade.pnl
        net += pnl
        peak = max(peak, net)
        drawdown = max(drawdown, peak - net)
        streak = streak + 1 if pnl < 0 else 0
        worst_streak = max(streak, worst_streak)
        if pnl > 0:
            wins.append(pnl)
        elif pnl < 0:
            losses.append(pnl)
        turnover += entry.quote.gross
        if trade.outcome == "resale":
            turnover += trade.exit.quote.gross
        cost = outcomes[trade.outcome]
        exit_quote = trade.exit.quote
        gross_pnl = exit_quote.gross - entry.quote.gross
        cost["trades"] += 1
        cost["gross_pnl"] += gross_pnl
        cost["fees"] += entry.quote.fee + exit_quote.fee
        cost["slippage"] += entry.quote.slippage + exit_quote.slippage
        cost["net_pnl"] += pnl
        cost["gross_winners"] += int(gross_pnl > 0)
        cost["gross_winners_erased_by_costs"] += int(gross_pnl > 0 and pnl <= 0)
        day = utc_day(entry.at)
        daily[day] = daily.get(day, Decimal(0)) + pnl
        price = entry.quote.average
        band = "under_0.25" if price < Decimal(".25") else "0.25_to_0.49" if price < Decimal(".50") else "0.50_plus"
        vol = (volatility or {}).get(entry.sample_id)
        vol_band = "unknown" if vol is None else "under_10bp" if vol < .001 else "10bp_plus"
        for kind, value in (("day", day), ("side", order.side), ("entry_price", band), ("volatility", vol_band)):
            subsets[kind][value].append(pnl)
    return {
        "closed_trades": len(trades), "winning_trades": len(wins), "losing_trades": len(losses),
        "net_pnl": net, "average_gain": mean(wins) if wins else None, "average_loss": mean(losses) if losses else None,
        "realized_max_drawdown": drawdown, "longest_losing_streak": worst_streak, "gross_turnover": turnover,
        "top_three_share_of_gross_wins": sum(sorted(wins, reverse=True)[:3]) / sum(wins) if wins else None,
        "resale_trades": outcomes["resale"]["trades"], "resale_net_pnl": outcomes["resale"]["net_pnl"],
        "settlement_trades": outcomes["settlement"]["trades"],
        "settlement_net_pnl": outcomes["settlement"]["net_pnl"],
        "cost_breakdown": outcomes | {
            "total": {key: sum(group[key] for group in outcomes.values()) for key in outcomes["resale"]},
        },
        "mean_daily_pnl_interval_95": day_interval(list(daily.values())),
        "groups": {
            kind: {label: {"trades": len(pnls), "net_pnl": sum(pnls)} for label, pnls in values.items()}
            for kind, values in subsets.items()
        },
    }


def stress_cases(read, policy: Policy):
    """Stream deterministic perturbations from the identical replay selection."""
    def with_gaps():
        for index, sample in enumerate(read()):
            if index % 25 not in (6, 7, 8):
                yield replace(sample, gap=True) if index % 25 == 9 else sample

    def thin_books():
        for index, sample in enumerate(read()):
            if index % 5 == 0 and sample.book:
                book = replace(sample.book, yes=(), no=tuple((price, qty / 10) for price, qty in sample.book.no))
                sample = replace(sample, book=book)
            yield sample

    def stale_metadata():
        for index, sample in enumerate(read()):
            if index % 5 == 0 and sample.market:
                sample = replace(sample, market=replace(sample.market, received=sample.at - policy.max_metadata_age - 1))
            yield sample

    yield "higher_costs", read, replace(policy, fee_scale=min(10, policy.fee_scale * Decimal("1.5")),
                                        slippage=min(Decimal(".25"), policy.slippage + Decimal(".02")))
    yield "extra_latency", read, replace(policy, latency=min(60, policy.latency + 3))
    yield "missing_samples_and_restarts", with_gaps, policy
    yield "one_sided_thin_depth", thin_books, policy
    yield "stale_market_metadata", stale_metadata, policy
