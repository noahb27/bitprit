import unittest
from dataclasses import replace
from decimal import Decimal

from quarter_hour.domain import Side
from quarter_hour.execution import Advice, State, advance, cheap_contract, no_trade
from quarter_hour.policy import HARD_CAP, Policy, entry_offer, exit_quote, sweep
from quarter_hour.replay import BreakoutBaseline, replay, stress_cases, trade_report
from quarter_hour.research import replay_many

from .fixtures import result_for, snapshot


class ExecutionTests(unittest.TestCase):
    def test_cost_breakdown_separates_a_resale_from_a_settlement(self):
        samples = [snapshot(at, id=at) for at in (10, 12, 22, 32, 42, 52, 62, 72)]
        samples.append(snapshot(74, yes=".28", no=".68", id=74))
        resale = replay(samples, {}, Policy(), cheap_contract, fixed_exit=True).trades[0]
        inputs = [snapshot(at, ordinal=1, id=at + 100) for at in (10, 12)]
        result = result_for(inputs[0], Side.NO)
        settled = replay(inputs, {result.ticker: result}, Policy(), cheap_contract,
                         fixed_exit=True, end_at=result.received).trades[0]

        report = trade_report([resale, settled])
        by_exit = report["cost_breakdown"]
        self.assertEqual(by_exit["resale"], {
            "trades": 1, "gross_pnl": Decimal(".06"), "fees": Decimal(".10"),
            "slippage": Decimal(".06"), "net_pnl": Decimal("-.10"),
            "gross_winners": 1, "gross_winners_erased_by_costs": 1,
        })
        self.assertEqual(by_exit["settlement"], {
            "trades": 1, "gross_pnl": Decimal("-.78"), "fees": Decimal(".05"),
            "slippage": Decimal(".03"), "net_pnl": Decimal("-.86"),
            "gross_winners": 0, "gross_winners_erased_by_costs": 0,
        })
        total = by_exit["total"]
        self.assertEqual(total["trades"], 2)
        self.assertEqual(total["net_pnl"], report["net_pnl"])
        self.assertEqual(total["net_pnl"], total["gross_pnl"] - total["fees"] - total["slippage"])

    def test_decimal_price_walk_rounding_and_whole_contract_budget(self):
        sample = snapshot()
        book = replace(sample.book, no=((Decimal(".75"), Decimal("1.5")), (Decimal(".70"), Decimal(5))))
        policy = Policy(slippage=".005", max_contracts=20)
        fill = sweep(book, sample.fees, Side.YES, 3, policy, buy=True)
        self.assertEqual(fill.gross, Decimal(".825"))
        self.assertEqual(fill.fee, Decimal(".05"))
        self.assertEqual(fill.cash, Decimal(".890"))
        self.assertIsNone(sweep(book, sample.fees, Side.YES, 7, policy, buy=True))
        self.assertIsNone(sweep(book, sample.fees, Side.YES, 2.5, policy, buy=True))
        offer = entry_offer(sample, Side.YES, policy, at=sample.at)
        self.assertLessEqual(offer.buy.cash, HARD_CAP)
        self.assertEqual(offer.buy.quantity, 17)
        blocked = entry_offer(sample, Side.YES, replace(policy, entry_cap=".10"), at=sample.at)
        self.assertEqual(blocked.failures, ("ENTRY_LIMIT_EXCEEDED",))
        self.assertGreater(blocked.details["over_budget_by"], 0)
        with self.assertRaises(ValueError):
            Policy(entry_cap="5.0001")

    def test_independent_policy_blocks_invalid_signals(self):
        sample = snapshot()
        cfg = Policy()
        for observation, issue in (
            (replace(sample, spot=replace(sample.spot, source_at=sample.at - 30)), "SPOT_STALE_OR_FUTURE"),
            (replace(sample, book=replace(sample.book, ticker="OTHER")), "MATCHING_BOOK_MISSING"),
            (replace(sample, book=replace(sample.book, requested=sample.at - 5)), "BOOK_STALE_OR_FUTURE"),
            (replace(sample, book=replace(sample.book, yes=())), "TWO_SIDED_DEPTH_REQUIRED"),
            (replace(sample, fees=replace(sample.fees, type="flat")), "UNSUPPORTED_FEE_SCHEDULE"),
            (replace(sample, market=replace(sample.market, strike_type="custom")), "TARGET_OR_RULES_UNSUPPORTED_OR_MISSING"),
            (snapshot(895), "OUTSIDE_TRADING_WINDOW"),
            (snapshot(840), "INSUFFICIENT_TIME"),
            (snapshot(size=".99"), "INSUFFICIENT_FULL_SIZE_DEPTH"),
            (snapshot(yes=".40", no=".74"), "CROSSED_OR_LOCKED_BOOK"),
        ):
            with self.subTest(issue=issue):
                output = advance(State(), observation, {}, cfg, lambda *args: Advice(Side.YES, 60, "model"))
                self.assertIn(issue, output.decision.reason)
                self.assertIsNone(output.state.intent)

    def test_early_close_requires_status_request_after_the_book_for_both_legs(self):
        sample = snapshot()
        cfg = Policy()
        market = replace(sample.market, can_close_early=True)
        for requested in (None, sample.book.received - .01):
            quote = replace(sample, market=replace(market, status_requested=requested))
            self.assertIn("EARLY_CLOSE_STATUS_UNCONFIRMED", entry_offer(quote, Side.YES, cfg, at=quote.at).failures)
            self.assertIn("EARLY_CLOSE_STATUS_UNCONFIRMED", exit_quote(quote, Side.YES, 1, cfg, at=quote.at)[1])
        confirmed = replace(sample, market=replace(market, status_requested=sample.book.received + .01))
        self.assertIsNotNone(entry_offer(confirmed, Side.YES, cfg, at=confirmed.at).buy)
        self.assertIsNotNone(exit_quote(confirmed, Side.YES, 1, cfg, at=confirmed.at)[0])

        last = snapshot(885)
        late = replace(last, market=replace(last.market, can_close_early=True, status_requested=last.book.received))
        self.assertIn("OUTSIDE_TRADING_WINDOW", exit_quote(late, Side.YES, 1, cfg, at=late.at)[1])

    def test_replay_uses_earlier_official_settlement_only_after_receipt(self):
        original = snapshot(10, id=1)
        buy = snapshot(12, id=2)
        result = replace(result_for(original), market_close=original.market.opens + 30,
                         settled=original.market.opens + 32, received=original.market.opens + 45)
        samples = [original, buy]
        pending = replay(samples, {original.ticker: result}, Policy(), cheap_contract, end_at=result.received - 1)
        self.assertTrue(pending.metrics["open_position"])
        graded = replay(samples, {original.ticker: result}, Policy(), cheap_contract, end_at=result.received)
        self.assertEqual(graded.metrics["settlement_trades"], 1)
        self.assertEqual(graded.trades[0].exposure_seconds, 18)

    def test_latency_no_fill_on_trigger_and_no_retrospective_peak(self):
        samples = [
            snapshot(10, id=1), snapshot(10.5, id=2), snapshot(12, id=3),
            snapshot(20, yes=".44", no=".50", id=4),   # Take profit signal.
            snapshot(20.5, yes=".83", no=".12", id=5), # Before latency.
            snapshot(22, yes=".16", no=".77", id=6),  # Executable after latency.
            snapshot(24, yes=".70", no=".25", id=7),
        ]
        run = replay(samples, {}, Policy(), cheap_contract, keep_decisions=True)
        self.assertEqual(len(run.trades), 1)
        trade = run.trades[0]
        self.assertEqual(trade.position.entry.sample_id, 3)
        self.assertEqual(trade.exit.sample_id, 6)
        self.assertEqual(trade.exit.quote.average, Decimal(".16"))
        self.assertEqual(trade.reason, "PROFIT_TARGET")
        self.assertLess(trade.pnl, 0)
        self.assertEqual(run.decisions[4]["decision"].reason, "WAIT_FRESH_BOOK_AFTER_LATENCY")
        self.assertEqual(replay(samples, {}, Policy(), no_trade).metrics["closed_trades"], 0)

    def test_gap_price_limit_and_lower_cap_cancel_or_block_entry(self):
        policy = Policy()
        first = snapshot(10, id=1)
        pending = advance(State(), first, {}, policy, cheap_contract).state
        bad = snapshot(12, no=".70", id=2)
        more_expensive = advance(pending, bad, {}, policy, cheap_contract)
        self.assertEqual(more_expensive.decision.reason, "WAIT_ENTRY_COST_ABOVE_SIGNAL_LIMIT")
        lower_cap = advance(pending, snapshot(12), {}, replace(policy, entry_cap=".10"), cheap_contract)
        self.assertIn("ENTRY_LIMIT_EXCEEDED", lower_cap.decision.reason)
        gap = advance(pending, replace(snapshot(13), gap=True), {}, policy, cheap_contract)
        self.assertEqual(gap.decision.status, "CANCELLED_COLLECTION_GAP")
        self.assertIsNone(gap.state.intent)

    def test_stop_uses_owned_bid_and_rejects_thin_or_late_quote(self):
        cfg = Policy()
        snapshots = [
            snapshot(10, id=1), snapshot(12, id=2),
            snapshot(20, yes=".08", no=".85", id=3),  # stop
            snapshot(22, yes=".04", no=".90", size=".5", id=4),  # too thin
            snapshot(24, yes=".025", no=".79", id=5),  # owned bid only
        ]
        result = replay(snapshots, {}, cfg, cheap_contract, keep_decisions=True)
        self.assertEqual(result.trades[0].reason, "STOP_LOSS")
        self.assertEqual(result.trades[0].exit.quote.average, Decimal(".025"))
        self.assertIn("INSUFFICIENT_FULL_SIZE_BIDS", result.decisions[3]["decision"].reason)

    def test_expiry_awaits_matching_official_result(self):
        start = snapshot(10, id=1)
        other = snapshot(920, ordinal=3, id=4)
        samples = [start, snapshot(12, id=2), snapshot(900, id=3), other]
        official = result_for(start, Side.NO, delay=60)
        wrong = replace(official, event=other.market.event)
        cfg = Policy()
        self.assertTrue(replay(samples, {start.ticker: wrong}, cfg, cheap_contract,
                               end_at=official.received).metrics["open_position"])
        report = replay(samples, {start.ticker: official}, cfg, cheap_contract, end_at=official.received)
        self.assertEqual(report.metrics["settlement_trades"], 1)
        self.assertEqual(report.metrics["resale_trades"], 0)
        self.assertEqual(report.trades[0].exit.quote.gross, 0)
        self.assertEqual(report.trades[0].exit.at, official.received)
        self.assertFalse(report.metrics["open_position"])
        self.assertEqual(len(list(stress_cases(lambda: iter(samples), cfg))), 5)


class BreakoutTests(unittest.TestCase):
    def samples(self, side, *, pricey=False, gap=False, through=145):
        rows = []
        offsets = list(range(10, through + 1, 5)) + [137]
        for at in sorted(offsets):
            price = Decimal(100001 if at < 70 else 100004 if side is Side.YES else 99998)
            yes, no = (".20", ".74") if side is Side.YES else (".74", ".20")
            if pricey and at == 70:
                yes, no = ".44", ".50"
            elif at >= 80:
                yes, no = (".60", ".35") if side is Side.YES else (".35", ".60")
            row = snapshot(at, yes=yes, no=no, id=at)
            rows.append(replace(row, spot=replace(row.spot, price=price), gap=gap and at == 130))
        return rows

    def bounce_samples(self, side, *, thin=False, gap=False, fades=False, bounce_at=80, through=145):
        for row in self.samples(side, through=through):
            if row.id <= 75:
                bid, ask = ".10", ".12"
            elif row.id == bounce_at or (row.id == bounce_at + 5 and not fades):
                bid, ask = ".30", ".32"
            else:
                bid, ask = ".15", ".17"
            opposite_bid = str(1 - Decimal(ask))
            yes, no = (bid, opposite_bid) if side == Side.YES else (opposite_bid, bid)
            size = ".5" if thin and row.id == 85 else "20"
            yield replace(row, book=snapshot(row.id, yes=yes, no=no, size=size).book,
                          gap=gap and row.id == 85)

    def target_approach_samples(self, side, *, scenario=None):
        strike = Decimal("100010") if side is Side.YES else Decimal("99990")
        for row in self.bounce_samples(side):
            row = replace(row, market=replace(row.market, strike=strike))
            if row.id == 55 and scenario == "wrong_market":
                other = snapshot(55, ordinal=1)
                row = replace(row, market=replace(other.market, strike=strike), book=other.book)
            if row.id == 55 and scenario == "stale_book":
                row = replace(row, book=replace(row.book, requested=row.at - 4))
            if (row.id == 55 and scenario == "ask_rose") or (row.id == 60 and scenario == "later_quote"):
                yes, no = (".10", ".89") if side is Side.YES else (".89", ".10")
                row = replace(row, book=snapshot(row.id, yes=yes, no=no).book)
            if row.id == 75 and scenario == "unfilled":
                yes, no = (".10", ".80") if side is Side.YES else (".80", ".10")
                row = replace(row, book=snapshot(row.id, yes=yes, no=no).book)
            yield row

    def target_approach_with_spot_history(self, side, *, typical_move=3, scenario=None):
        if scenario != "cold":
            for at in range(-260, 10, 5):
                row = snapshot(at, id=at)
                price = Decimal(100001 + typical_move * ((at // 15) % 2))
                spot = replace(row.spot, price=price)
                if scenario == "stale" and -80 <= at <= -65:
                    spot = replace(spot, source_at=row.at - 11)
                yield replace(row, market=None, book=None, fees=None, spot=spot, gap=scenario == "gap" and at == -30)
        yield from self.target_approach_samples(side)

    def test_typical_move_gate_accepts_equal_moves_and_keeps_the_execution_rules(self):
        for side in Side:
            with self.subTest(side=side):
                samples = list(self.target_approach_with_spot_history(side))
                runs = replay_many(lambda: iter(samples), {}, Policy(), include_breakout=True,
                                   take_profit_move=Decimal(".18"), compare_typical_btc_move=True)
                current = runs["spot_breakout_target_approach"]["matched_take_profit"]
                stronger = runs["spot_breakout_target_approach_typical_move"]["matched_take_profit"]
                self.assertEqual(stronger, current)
                self.assertEqual(stronger["matched_entry_fills"], 1)
                self.assertEqual(stronger["net_pnl"], Decimal(".40"))

    def test_typical_move_gate_rejects_a_below_median_move(self):
        samples = list(self.target_approach_with_spot_history(Side.YES, typical_move=6))
        runs = replay_many(lambda: iter(samples), {}, Policy(), include_breakout=True,
                           take_profit_move=Decimal(".18"), compare_typical_btc_move=True)
        current = runs["spot_breakout_target_approach"]
        stronger = runs["spot_breakout_target_approach_typical_move"]
        self.assertEqual(current["counts"]["entry_fills"], 1)
        self.assertEqual(stronger["wait_reasons"]["BTC_MOVE_BELOW_TYPICAL"], 1)
        self.assertEqual(stronger["matched_take_profit"]["matched_entry_fills"], 0)

    def test_typical_move_gate_distinguishes_missing_or_interrupted_history(self):
        for scenario in ("cold", "gap", "stale"):
            with self.subTest(scenario=scenario):
                samples = list(self.target_approach_with_spot_history(Side.NO, scenario=scenario))
                runs = replay_many(lambda: iter(samples), {}, Policy(), include_breakout=True,
                                   take_profit_move=Decimal(".18"), compare_typical_btc_move=True)
                self.assertEqual(runs["spot_breakout_target_approach"]["counts"]["entry_fills"], 1)
                stronger = runs["spot_breakout_target_approach_typical_move"]
                self.assertEqual(stronger["wait_reasons"]["BTC_MOVE_HISTORY_INSUFFICIENT"], 1)
                self.assertEqual(stronger["matched_take_profit"]["matched_entry_fills"], 0)

    def test_target_approach_tags_original_orders_and_replays_both_sides(self):
        for side in Side:
            with self.subTest(side=side):
                samples = list(self.target_approach_samples(side, scenario="later_quote"))
                runs = replay_many(lambda: iter(samples), {}, Policy(), include_breakout=True,
                                   take_profit_move=Decimal(".18"), compare_target_approach=True)
                breakout = runs["spot_breakout"]
                groups = breakout["target_approach_groups"]["groups"]
                matching = groups["matching"]
                self.assertEqual(matching["entry_orders"], 1)
                self.assertEqual(matching["entry_fills"], 1)
                self.assertEqual(matching["net_pnl"], Decimal(".40"))
                self.assertEqual(groups["nonmatching"]["entry_orders"], 0)
                self.assertEqual(groups["unavailable"]["entry_orders"], 0)
                filtered = runs["spot_breakout_target_approach"]["matched_take_profit"]
                self.assertEqual(filtered["matched_entry_fills"], 1)
                self.assertEqual(filtered["net_pnl"], matching["net_pnl"])

    def test_target_approach_separates_rising_asks_and_missing_references(self):
        for scenario in ("ask_rose", "wrong_market", "stale_book"):
            with self.subTest(scenario=scenario):
                samples = list(self.target_approach_samples(Side.NO, scenario=scenario))
                runs = replay_many(lambda: iter(samples), {}, Policy(), include_breakout=True,
                                   take_profit_move=Decimal(".18"), compare_target_approach=True)
                report = runs["spot_breakout"]["target_approach_groups"]
                group = "nonmatching" if scenario == "ask_rose" else "unavailable"
                self.assertEqual(report["groups"][group]["entry_orders"], 1)
                self.assertEqual(report["groups"][group]["entry_fills"], 1)
                self.assertEqual(report["groups"]["matching"]["entry_orders"], 0)
                self.assertEqual(runs["spot_breakout_target_approach"]["counts"].get("entry_intents", 0), 0)

    def test_target_approach_tags_signal_before_fill_price_is_known(self):
        samples = list(self.target_approach_samples(Side.YES, scenario="unfilled"))
        runs = replay_many(lambda: iter(samples), {}, Policy(), include_breakout=True,
                          take_profit_move=Decimal(".18"), compare_target_approach=True)
        group = runs["spot_breakout"]["target_approach_groups"]["groups"]["matching"]
        self.assertEqual(group["entry_orders"], 1)
        self.assertEqual(group["entry_fills"], 0)
        self.assertEqual(group["entry_fill_coverage"], 0)
        self.assertIsNone(group["net_pnl_per_closed_trade"])

    def test_target_approach_filtered_replay_can_enter_later_than_the_original(self):
        samples = list(self.target_approach_samples(Side.YES, scenario="ask_rose"))
        samples = [replace(row, spot=replace(row.spot, price=Decimal("100008")),
                           book=snapshot(row.id, yes=".10", no=".88").book)
                   if row.id in (90, 95) else row for row in samples]
        runs = replay_many(lambda: iter(samples), {}, Policy(), include_breakout=True,
                          take_profit_move=Decimal(".18"), compare_target_approach=True)
        groups = runs["spot_breakout"]["target_approach_groups"]["groups"]
        self.assertEqual(groups["nonmatching"]["entry_fills"], 1)
        self.assertEqual(groups["matching"]["entry_orders"], 0)
        filtered = runs["spot_breakout_target_approach"]["matched_take_profit"]
        self.assertEqual(filtered["matched_entry_fills"], 1)
        self.assertEqual(filtered["unresolved_entries"], 1)

    def reversal_samples(self, side, *, bounce_at=110, early_bid=".15", scenario=None):
        direction = 1 if side is Side.YES else -1
        for row in self.bounce_samples(side, bounce_at=bounce_at):
            if row.id > 75:
                move = 20 if row.id in (85, 90) else 100
                row = replace(row, spot=replace(row.spot, price=row.spot.price + direction * move))
            if row.id == 90 and scenario == "duplicate":
                row = replace(row, spot=replace(row.spot, source_at=row.spot.source_at - 5))
            elif row.id == 90 and scenario == "stale":
                row = replace(row, spot=replace(row.spot, source_at=row.at - 11))
            elif row.id == 90 and scenario == "future":
                row = replace(row, spot=replace(row.spot, received=row.at + 1))
            if row.id == 95:
                opposite_bid = str(1 - Decimal(early_bid) - Decimal(".02"))
                yes, no = (early_bid, opposite_bid) if side is Side.YES else (opposite_bid, early_bid)
                size = ".5" if scenario == "thin" else "20"
                row = replace(row, book=snapshot(row.id, yes=yes, no=no, size=size).book)
            yield row

    def test_btc_reversal_can_reduce_a_loss_using_the_bid_after_latency(self):
        for side in Side:
            with self.subTest(side=side):
                samples = list(self.reversal_samples(side, bounce_at=160, early_bid=".22"))
                runs = replay_many(lambda: iter(samples), {}, Policy(), include_breakout=True,
                                   take_profit_move=Decimal(".18"), compare_btc_reversal=True)
                report = runs["spot_breakout"]["matched_btc_reversal"]
                self.assertEqual(report["paired_closed_trades"], 1)
                self.assertEqual(report["btc_reversal_triggered_entries"], 1)
                self.assertEqual(report["btc_reversal_fills"], 1)
                self.assertEqual(report["losing_trades_improved"], 1)
                self.assertEqual(report["paired_baseline_net_pnl"], Decimal("-.03"))
                self.assertEqual(report["paired_reversal_net_pnl"], Decimal(".17"))

    def test_btc_reversal_report_counts_a_recovery_cut_short(self):
        samples = list(self.reversal_samples(Side.NO))
        replayed = replay(samples, {}, Policy(), BreakoutBaseline(),
                          take_profit_move=Decimal(".18"), compare_btc_reversal=True)
        report = replayed.metrics["matched_btc_reversal"]
        self.assertEqual(report["winning_trades_worsened"], 1)
        self.assertEqual(report["baseline_target_fills_lost"], 1)
        self.assertEqual(report["paired_net_pnl_delta"], Decimal("-.43"))

    def test_btc_reversal_requires_fresh_confirmation_and_full_size_fill(self):
        for scenario in ("duplicate", "stale", "future", "thin"):
            with self.subTest(scenario=scenario):
                samples = list(self.reversal_samples(Side.YES, scenario=scenario))
                replayed = replay(samples, {}, Policy(), BreakoutBaseline(),
                                  take_profit_move=Decimal(".18"), compare_btc_reversal=True)
                report = replayed.metrics["matched_btc_reversal"]
                self.assertEqual(report["btc_reversal_triggered_entries"], int(scenario == "thin"))
                self.assertEqual(report["btc_reversal_fills"], 0)
                self.assertEqual(report["baseline_target_fills_lost"], 0)
                self.assertEqual(report["paired_net_pnl_delta"], 0)

    def test_take_profit_replays_both_sides_on_the_same_entry_fills(self):
        for side in Side:
            with self.subTest(side=side):
                samples = list(self.bounce_samples(side))
                run = replay_many(lambda: iter(samples), {}, Policy(), include_breakout=True,
                                  take_profit_move=Decimal(".18"))
                fixed = run["spot_breakout"]
                comparison = fixed["matched_take_profit"]
                self.assertEqual(comparison["matched_entry_fills"], fixed["counts"]["entry_fills"])
                self.assertEqual(comparison["matched_entry_fills"], 1)
                self.assertEqual(comparison["target_fills"], 1)
                self.assertEqual(comparison["timed_fallback_resales"], 0)
                self.assertEqual(comparison["cost_breakdown"]["resale"]["gross_pnl"], Decimal(".54"))
                self.assertEqual(comparison["paired_fixed_net_pnl"], fixed["net_pnl"])
                self.assertGreater(comparison["paired_net_pnl_delta"], 0)
                self.assertNotIn("matched_take_profit", run["cheap_contract_fixed_60s"])

    def test_take_profit_requires_depth_after_latency_and_preserves_the_fallback(self):
        for scenario in ("thin", "gap", "fades"):
            with self.subTest(scenario=scenario):
                samples = list(self.bounce_samples(Side.NO, **{scenario: True}))
                result = result_for(samples[0], Side.YES)
                fixed = replay(samples, {result.ticker: result}, Policy(), BreakoutBaseline(),
                               end_at=result.received, take_profit_move=Decimal(".18")).metrics
                comparison = fixed["matched_take_profit"]
                self.assertEqual(comparison["target_triggered_entries"], 1)
                self.assertEqual(comparison["target_fills"], 0)
                self.assertEqual(comparison["timed_fallback_resales"], int(scenario != "gap"))
                self.assertEqual(comparison["settlement_trades"], int(scenario == "gap"))
                self.assertLess(comparison["net_pnl"], 0)
                self.assertEqual(comparison["paired_net_pnl_delta"], 0)

    def test_take_profit_only_compares_pnl_when_both_exits_are_resolved(self):
        samples = [row for row in self.bounce_samples(Side.YES) if row.id <= 85]
        fixed = replay(samples, {}, Policy(), BreakoutBaseline(), take_profit_move=Decimal(".18")).metrics
        comparison = fixed["matched_take_profit"]
        self.assertTrue(fixed["open_position"])
        self.assertEqual(comparison["target_fills"], 1)
        self.assertEqual(comparison["paired_closed_trades"], 0)
        self.assertEqual(comparison["paired_net_pnl_delta"], 0)
        self.assertGreater(comparison["net_pnl"], 0)

    def test_120_second_arms_use_the_same_fill_and_can_capture_a_late_bounce(self):
        samples = list(self.bounce_samples(Side.NO, bounce_at=160, through=205))
        runs = replay_many(lambda: iter(samples), {}, Policy(), include_breakout=True,
                          take_profit_move=Decimal(".18"), compare_120s=True)
        breakout = runs["spot_breakout"]
        self.assertEqual(breakout["counts"]["entry_fills"], 1)
        self.assertEqual(breakout["matched_take_profit"]["target_fills"], 0)
        comparison = breakout["matched_exit_horizons"]
        self.assertEqual(comparison["matched_entry_fills"], 1)
        self.assertEqual(comparison["resolved_in_all_arms"], 1)
        self.assertEqual(comparison["target_fills_after_60s"], 1)
        arms = comparison["arms"]
        for name in ("fixed_60s", "take_profit_60s", "fixed_120s"):
            self.assertEqual(arms[name]["net_pnl_resolved_in_all_arms"], Decimal("-.03"))
        self.assertEqual(arms["take_profit_120s"]["net_pnl_resolved_in_all_arms"], Decimal(".40"))

    def test_120_second_comparison_excludes_a_late_entry_from_all_arms(self):
        samples = [replace(row, market=replace(row.market, closes=row.market.opens + 219))
                   for row in self.bounce_samples(Side.YES, through=205)]
        breakout = replay(samples, {}, Policy(), BreakoutBaseline(),
                          take_profit_move=Decimal(".18"), compare_120s=True).metrics
        self.assertEqual(breakout["counts"]["entry_fills"], 1)
        comparison = breakout["matched_exit_horizons"]
        self.assertEqual(comparison["skipped_insufficient_time"], 1)
        self.assertEqual(comparison["matched_entry_fills"], 0)
        self.assertEqual(comparison["resolved_in_all_arms"], 0)
        for arm in comparison["arms"].values():
            self.assertEqual(arm["closed_trades"], 0)
            self.assertIsNone(arm["net_pnl_resolved_in_all_arms"])

    def test_120_second_comparison_keeps_one_position_open_until_settlement(self):
        samples = [snapshot(at, id=at, ordinal=int(at >= 85)) for at in range(10, 151, 5)]
        result = result_for(samples[0], Side.NO)
        args = dict(fixed_exit=True, take_profit_move=Decimal(".18"), compare_120s=True)
        incomplete = replay(samples, {}, Policy(), cheap_contract, **args).metrics
        graded = replay(samples, {result.ticker: result}, Policy(), cheap_contract,
                        end_at=result.received, **args).metrics
        self.assertEqual(graded["counts"]["entry_fills"], 2)
        comparison = graded["matched_exit_horizons"]
        self.assertEqual(comparison["matched_entry_fills"], 1)
        self.assertEqual(comparison["skipped_prior_position_open"], 1)
        self.assertEqual(comparison["resolved_in_all_arms"], 1)
        self.assertEqual(comparison["arms"]["take_profit_120s"]["settlement_trades"], 1)
        self.assertLess(comparison["arms"]["take_profit_120s"]["net_pnl_resolved_in_all_arms"], 0)
        incomplete = incomplete["matched_exit_horizons"]
        self.assertEqual(incomplete["resolved_in_all_arms"], 0)
        self.assertEqual(incomplete["arms"]["fixed_120s"]["unresolved_entries"], 1)

    def test_both_directions_use_only_the_prior_range_and_fill_after_scheduled_latency(self):
        for side in Side:
            with self.subTest(side=side):
                samples = self.samples(side)
                result = replay(samples, {}, Policy(), BreakoutBaseline(), keep_decisions=True)
                decisions = {row["id"]: row["decision"] for row in result.decisions}
                self.assertTrue(all(decisions[at].action == "WAIT" for at in range(10, 70, 5)))
                self.assertEqual(decisions[70].action, f"BUY {side.upper()}")
                self.assertEqual(decisions[70].detail["prior_spot_high"], 100001)
                self.assertEqual(decisions[70].detail["prior_spot_low"], 100001)
                self.assertEqual(decisions[80].reason, "WAIT_FIXED_HORIZON")
                self.assertEqual(len(result.trades), 1)
                fill = result.trades[0]
                self.assertEqual(fill.position.entry.sample_id, 75)
                self.assertEqual(fill.exit.sample_id, 137)
                self.assertEqual(fill.reason, "FIXED_HORIZON")
                self.assertLessEqual(fill.position.entry.quote.cash, HARD_CAP)
                self.assertEqual(result.metrics["missed_exits"], 0)

    def test_skips_repriced_book_and_requires_continuous_history(self):
        samples = self.samples(Side.YES, pricey=True)
        decisions = replay(samples, {}, Policy(), BreakoutBaseline(), keep_decisions=True).decisions
        self.assertEqual(decisions[12]["decision"].reason, "BREAKOUT_PRICE_LIMIT")
        sparse = [row for row in self.samples(Side.YES) if row.id not in (45, 50, 55)]
        decisions = replay(sparse, {}, Policy(), BreakoutBaseline(), keep_decisions=True).decisions
        signal = next(row["decision"] for row in decisions if row["id"] == 70)
        self.assertEqual(signal.reason, "BREAKOUT_HISTORY_INSUFFICIENT")

    def test_gap_or_missing_exit_bid_misses_once_and_uses_official_settlement(self):
        for gap in (False, True):
            with self.subTest(gap=gap):
                samples = self.samples(Side.YES, gap=gap)
                if not gap:
                    # Empty exit books up through the deadline. A later high bid
                    # must not retroactively count as a fixed-horizon sale.
                    samples = [
                        replace(row, book=replace(row.book, yes=())) if 136 <= row.id <= 144 else row
                        for row in samples
                    ]
                official = result_for(samples[0], Side.NO)
                result = replay(samples, {official.ticker: official}, Policy(), BreakoutBaseline(),
                                end_at=official.received)
                self.assertEqual(result.metrics["missed_exits"], 1)
                self.assertEqual(result.metrics["counts"]["exit_intents"], 1)
                self.assertEqual(result.metrics["resale_trades"], 0)
                self.assertEqual(result.metrics["settlement_trades"], 1)
                self.assertLess(result.trades[0].pnl, 0)

    def test_replay_reports_breakout_alongside_existing_baselines(self):
        samples = self.samples(Side.YES)
        runs = replay_many(lambda: iter(samples), {}, Policy(), with_stress=True, include_breakout=True)
        for run in (runs["base"], *runs["stress"].values()):
            self.assertEqual(set(run), {"no_trade", "cheap_contract", "spot_breakout", "cheap_contract_fixed_60s"})
        self.assertEqual(runs["base"]["spot_breakout"]["resale_trades"], 1)
        self.assertEqual(runs["base"]["no_trade"]["closed_trades"], 0)

    def test_matched_entry_fills_compare_under_the_same_exit_rules(self):
        # Keep both asks above the entry ceiling until the spot breakout.
        samples = [
            replace(row, book=snapshot(row.id, yes=".40", no=".56").book) if row.id < 70 else row
            for row in self.samples(Side.YES)
        ]
        runs = replay_many(lambda: iter(samples), {}, Policy(), include_breakout=True)
        matched = runs["cheap_contract_fixed_60s"]
        breakout = runs["spot_breakout"]
        self.assertEqual(matched["resale_trades"], 1)
        self.assertEqual(matched["missed_exits"], 0)
        for field in ("net_pnl", "exposure_seconds_before_close", "counts"):
            self.assertEqual(matched[field], breakout[field])
        self.assertEqual(matched["exposure_seconds_before_close"], 62)
        self.assertLess(runs["cheap_contract"]["exposure_seconds_before_close"], 62)
        self.assertGreater(runs["cheap_contract"]["net_pnl"], 0)


if __name__ == "__main__":
    unittest.main()
