"""Unit tests for model.py and props.py. Run: python3 tests.py"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from build_board import (_apply_flips, _apply_one_side,
                         _attach_bet_links, _game_book_link,
                         _game_link_key,
                         _is_sharp_anchored, _load_flagged_today,
                         _qualifies, line_key)
from model import (american_to_decimal, clv_pct, compare_row,
                   decimal_to_american, ev_pct, kelly_fraction,
                   kelly_stake, no_vig)
from poll import new_alerts
from props import compare_prop, consensus_fair_prob
from send_push_alerts import in_slice


class TestConversions(unittest.TestCase):
    def test_american_decimal_roundtrip(self):
        self.assertAlmostEqual(american_to_decimal(150), 2.5)
        self.assertAlmostEqual(american_to_decimal(-150), 1.6667, places=3)
        self.assertAlmostEqual(american_to_decimal(-110), 1.9091, places=3)
        self.assertAlmostEqual(decimal_to_american(2.5), 150.0)
        self.assertAlmostEqual(decimal_to_american(1.9091), -110.0, places=0)
        self.assertAlmostEqual(decimal_to_american(
            american_to_decimal(-216)), -216.0, places=0)

    def test_zero_american_raises(self):
        with self.assertRaises(ValueError):
            american_to_decimal(0)


class TestNoVig(unittest.TestCase):
    def test_multiplicative_sums_to_one(self):
        # Pinnacle ML -210 / +190: implied 0.6774 + 0.3448 = 1.0222 overround
        fair = no_vig([1 / 2.10, 1 / 2.90], method="multiplicative")
        self.assertAlmostEqual(sum(fair), 1.0, places=9)
        self.assertGreater(fair[0], fair[1])  # favourite stays favourite

    def test_power_sums_to_one(self):
        fair = no_vig([1 / 2.10, 1 / 2.90], method="power")
        self.assertAlmostEqual(sum(fair), 1.0, places=9)
        self.assertGreater(fair[0], fair[1])

    def test_both_methods_agree_closely_on_small_overround(self):
        m = no_vig([0.52, 0.51], method="multiplicative")
        p = no_vig([0.52, 0.51], method="power")
        for a, b in zip(m, p):
            self.assertAlmostEqual(a, b, delta=0.01)


class TestEVKellyCLV(unittest.TestCase):
    def test_fair_bet_ev_about_zero(self):
        # DK pays exactly the fair price: EV ~ 0
        self.assertAlmostEqual(ev_pct(100, 0.5), 0.0, places=6)
        self.assertAlmostEqual(ev_pct(-110, 0.5238), 0.0, delta=0.5)

    def test_ev_positive_when_dk_beats_fair(self):
        # Fair prob 50% (fair +100), DK pays +120 -> EV +10%
        self.assertAlmostEqual(ev_pct(120, 0.5), 10.0, places=6)
        self.assertLess(ev_pct(-150, 0.5), 0.0)

    def test_kelly_zero_when_ev_nonpositive(self):
        self.assertEqual(kelly_fraction(0.5, -150), 0.0)
        self.assertEqual(kelly_fraction(0.4, 100), 0.0)
        self.assertEqual(kelly_stake(1000, 0.5, -150), 0.0)

    def test_kelly_positive_when_ev_positive(self):
        f = kelly_fraction(0.6, 100)  # fair 60%, DK even money
        self.assertAlmostEqual(f, 0.2, places=6)
        # 1/4 Kelly on $1000, capped at 2% ($20): 1000*0.2*0.25 = $50 -> capped $20
        self.assertEqual(kelly_stake(1000, 0.6, 100, fraction=0.25), 20.0)

    def test_clv(self):
        # Bet at +120, close no-vig +100 -> CLV +10%
        self.assertAlmostEqual(clv_pct(120, 100), 10.0, places=6)
        self.assertAlmostEqual(clv_pct(100, 120), -9.09, places=2)


class TestCompareRow(unittest.TestCase):
    def test_spread_line_difference_flag(self):
        # Pinnacle total 224.5, DK total 225.5: different bet, EV must be None
        r = compare_row("G", "total", "Over 224.5", -106, -106, -110,
                        pinnacle_handicap=224.5, draftkings_handicap=225.5)
        self.assertEqual(r["flag"], "line-differs")
        self.assertIsNone(r["ev_pct"])
        self.assertIsNone(r["kelly_quarter_stake"])
        self.assertEqual(r["handicap_diff"], 1.0)

    def test_same_line_computes_ev(self):
        # Pinnacle ML -210/+190, DK MEM -216: fair MEM prob ~0.663, DK -216 = 0.684 implied
        r = compare_row("G", "moneyline", "MEM ML", -210, 190, -216)
        self.assertIsNotNone(r["ev_pct"])
        self.assertAlmostEqual(r["pinnacle_fair_prob"], 0.6627, places=3)
        self.assertLess(r["ev_pct"], 0)  # DK -216 is worse than fair -196ish

    def test_moneyline_no_handicap_flag(self):
        r = compare_row("G", "moneyline", "GSW ML", 190, -210, 179)
        self.assertIsNone(r["handicap_diff"])
        self.assertNotEqual(r["flag"], "line-differs")


class TestProps(unittest.TestCase):
    def test_consensus_excludes_draftkings_and_fanduel(self):
        # Both checked books are excluded from the anchor (circular
        # otherwise): DK + FD + BetMGM leaves BetMGM only — n=1,
        # single-book anchor, never alertable. Fair Over from
        # BetMGM -115/-105 ≈ 0.511.
        books = {"DraftKings": (-110, -110), "FanDuel": (-110, -110),
                 "BetMGM": (-115, -105)}
        fair, n, anchor_books, flag, display, _dropped = consensus_fair_prob(books)
        self.assertEqual(n, 1)
        self.assertEqual(anchor_books, ["BetMGM"])
        self.assertNotIn("DraftKings", anchor_books)
        self.assertNotIn("FanDuel", anchor_books)
        self.assertEqual(flag, "single-book anchor — do not alert")
        self.assertAlmostEqual(fair, 0.511, delta=0.05)

    def test_consensus_sharp_anchor_needs_sharp_book(self):
        # Two soft books only (BetMGM + Hard Rock) is a soft
        # consensus, not a sharp anchor — no alert, however
        # high the EV. Add Circa and it becomes a sharp anchor.
        # (Fallback rule, Nov 20 2026: the anchor is built from
        # the non-fallback core first — Hard Rock + Circa is
        # already 2 books, so BetMGM is not used as filler.)
        soft = {"BetMGM": (-115, -105), "Hard Rock Bet": (-110, -120)}
        _f, n, _b, flag, _display, _dropped = consensus_fair_prob(soft)
        self.assertEqual(n, 2)
        self.assertEqual(flag, "soft consensus — do not alert")
        sharp = dict(soft, Circa=(-112, -108))
        _f, n, anchor_books, flag, _display, _dropped = consensus_fair_prob(sharp)
        # Soft-anchor rule (Dec 18 2026): Hard Rock is weight 1,
        # so the Hard Rock + Circa anchor pads to 3 books with
        # BetMGM instead of standing as a 2-book anchor.
        self.assertEqual(n, 3)
        self.assertEqual(anchor_books, ["Hard Rock Bet", "Circa", "BetMGM"])
        self.assertEqual(flag, "sharp anchor")

    def test_soft_books_fallback_only_when_sharp_coverage(self):
        # Fallback rule (Nov 20 2026): BetMGM, BetRivers and
        # Fanatics are dropped from the anchor whenever 2+ sharp
        # books price the line, and kept only to reach the
        # 2-book minimum when sharp coverage is thin.
        books = {"BetMGM": (-115, -105), "BetRivers": (-112, -108),
                 "Fanatics": (-110, -110), "Kalshi": (-113, -107),
                 "Novig": (-114, -106)}
        _f, n, anchor_books, flag, _display, _dropped = consensus_fair_prob(books)
        self.assertEqual(n, 2)
        self.assertEqual(sorted(anchor_books), ["Kalshi", "Novig"])
        self.assertEqual(flag, "thin sharp anchor")
        # One sharp book + one soft book (Dec 18 2026 soft-anchor
        # rule): the soft book cannot complete a 2-book anchor —
        # with no third book available it is dropped and the
        # anchor is single-book. With a second soft book the
        # anchor reaches 3 and the soft books stay.
        thin = {"BetMGM": (-115, -105), "Kalshi": (-113, -107)}
        _f, n, anchor_books, flag, _display, _dropped = consensus_fair_prob(thin)
        self.assertEqual(n, 1)
        self.assertEqual(anchor_books, ["Kalshi"])
        self.assertEqual(flag, "single-book anchor — do not alert")
        thin3 = {"BetMGM": (-115, -105), "BetRivers": (-112, -108),
                 "Kalshi": (-113, -107)}
        _f, n, anchor_books, flag, _display, _dropped = consensus_fair_prob(thin3)
        self.assertEqual(n, 3)
        self.assertEqual(anchor_books, ["Kalshi", "BetMGM", "BetRivers"])
        self.assertEqual(flag, "sharp anchor")

    def test_dropped_soft_books_reported(self):
        # Shadow-recording marker (Dec 18 2026, George): when the
        # soft-anchor rule drops weight-1 books because a 3-book
        # anchor cannot be reached, consensus_fair_prob reports
        # them so the watcher can shadow-record the line.
        # 1 sharp + 1 fallback: fallback dropped, single-book.
        _f, n, anchor_books, flag, _d, dropped = consensus_fair_prob(
            {"Kalshi": (-113, -107), "BetMGM": (-115, -105)})
        self.assertEqual(n, 1)
        self.assertEqual(anchor_books, ["Kalshi"])
        self.assertEqual(flag, "single-book anchor — do not alert")
        self.assertEqual(dropped, ["BetMGM"])
        # 1 sharp + 2 fallbacks: anchor reaches 3, nothing dropped.
        _f, n, _b, flag, _d, dropped = consensus_fair_prob(
            {"Kalshi": (-113, -107), "BetMGM": (-115, -105),
             "BetRivers": (-112, -108)})
        self.assertEqual(n, 3)
        self.assertEqual(flag, "sharp anchor")
        self.assertEqual(dropped, [])
        # 2 sharps alone: thin sharp anchor, nothing dropped.
        _f, n, _b, flag, _d, dropped = consensus_fair_prob(
            {"Kalshi": (-110, -110), "Novig": (-110, -110)})
        self.assertEqual(n, 2)
        self.assertEqual(flag, "thin sharp anchor")
        self.assertEqual(dropped, [])
        # compare_prop threads the marker through its result.
        r = compare_prop(
            "G", "X", "Points", "Over", 11.5, -110,
            book_prices={"Kalshi": (-113, -107),
                         "BetMGM": (-115, -105)})
        self.assertEqual(r["dropped_soft_books"], ["BetMGM"])

    def test_fallback_fills_only_to_two_books(self):
        # Exact filler rule: the anchor is built from the
        # non-fallback core first; soft books fill ONLY up to
        # the 2-book minimum, in canonical anchor order.
        # Core already has 2 books (no sharp): no fallback used.
        # (ProphetX is sharp since the Nov 20 2026 fitted weights,
        # so the no-sharp core here is Hard Rock + Caesars.)
        books = {"Hard Rock Bet": (-110, -120),
                 "Caesars": (-112, -108),
                 "BetMGM": (-115, -105)}
        _f, n, anchor_books, flag, _display, _dropped = consensus_fair_prob(books)
        self.assertEqual(n, 2)
        self.assertNotIn("BetMGM", anchor_books)
        self.assertEqual(flag, "soft consensus — do not alert")
        # Core has 1 sharp book, 2 fallbacks available: both are
        # used (Dec 18 2026 soft-anchor rule — soft books need a
        # 3-book anchor), in canonical order after the core book.
        books = {"Kalshi": (-113, -107), "BetMGM": (-115, -105),
                 "BetRivers": (-112, -108)}
        _f, n, anchor_books, flag, _display, _dropped = consensus_fair_prob(books)
        self.assertEqual(n, 3)
        self.assertEqual(anchor_books, ["Kalshi", "BetMGM", "BetRivers"])
        self.assertEqual(flag, "sharp anchor")
        # Core empty: both fallbacks used (soft consensus).
        books = {"BetMGM": (-115, -105), "Fanatics": (-110, -110)}
        _f, n, anchor_books, flag, _display, _dropped = consensus_fair_prob(books)
        self.assertEqual(n, 2)
        self.assertEqual(anchor_books, ["BetMGM", "Fanatics"])

    def test_two_sharps_plus_soft_books_anchor_string(self):
        # 2+ sharps plus all three soft books: the soft books
        # must be absent from the anchor string entirely.
        r = compare_prop(
            "G", "X", "Points", "Over", 11.5, -110,
            book_prices={"Kalshi": (-110, -110),
                         "Novig": (-110, -110),
                         "BetMGM": (-110, -110),
                         "BetRivers": (-110, -110),
                         "Fanatics": (-110, -110)})
        self.assertNotIn("BetMGM", r["anchor"])
        self.assertNotIn("BetRivers", r["anchor"])
        self.assertNotIn("Fanatics", r["anchor"])
        self.assertIn("Kalshi", r["anchor"])
        self.assertIn("Novig", r["anchor"])
        self.assertEqual(r["flag"], "no edge")

    def test_soft_anchor_high_ev_never_alerts(self):
        # A soft-anchor prop can show a high EV and still never
        # alert: its flag carries the parenthetical, and the
        # alert gate rejects it.
        r = compare_prop(
            "G", "X", "Points", "Over", 11.5, 150,
            book_prices={"BetMGM": (-110, -110),
                         "Hard Rock Bet": (-110, -110)})
        self.assertGreater(r["ev_pct"], 2.0)
        self.assertEqual(r["flag"],
                         "+EV (soft consensus — do not alert)")
        self.assertFalse(new_alerts([r], {})[0])

    def test_single_sharp_book_is_not_a_sharp_anchor(self):
        # Regression (Nov 19 2026): one sharp book alone — Kalshi
        # or Novig by itself — was wrongly labelled "thin sharp
        # anchor" and flagged +EV. A single source is never an
        # anchor, sharp or not.
        for book in ("Novig", "Kalshi", "Circa"):
            _f, n, _b, flag, _display, _dropped = consensus_fair_prob({book: (-110, -110)})
            self.assertEqual(n, 1)
            self.assertEqual(flag, "single-book anchor — do not alert")

    def test_consensus_no_books(self):
        fair, n, _, flag, _display, _dropped = consensus_fair_prob({"DraftKings": (-110, -110)})
        self.assertIsNone(fair)
        self.assertEqual(n, 0)
        self.assertIn("no sharp anchor", flag)

    def test_display_anchor_hides_soft_filler(self):
        # Display anchor (Nov 20 2026, George): only the books
        # that actually set the fair price are shown. 1 sharp +
        # 2 soft fillers (Dec 18 2026 soft-anchor rule: soft
        # books need a 3-book anchor): the sharp book is
        # triplicated in the median, so the median IS the sharp
        # book's price and the fillers are not shown — but they
        # stay in anchor_books (the watcher still gates on the
        # full anchor).
        _f, n, anchor_books, flag, display, _dropped = consensus_fair_prob(
            {"Kalshi": (-113, -107), "BetMGM": (-115, -105),
             "BetRivers": (-112, -108)})
        self.assertEqual(n, 3)
        self.assertEqual(anchor_books, ["Kalshi", "BetMGM", "BetRivers"])
        self.assertEqual(flag, "sharp anchor")
        self.assertEqual(display, ["Kalshi"])
        r = compare_prop(
            "G", "X", "Threes", "Under", 2.5, -165,
            book_prices={"Kalshi": (-113, -107),
                         "BetMGM": (-115, -105),
                         "BetRivers": (-112, -108)})
        self.assertIn("BetMGM", r["anchor"])
        self.assertEqual(r["anchor_display"],
                         "consensus (1 book: Kalshi)")

    def test_display_anchor_shows_soft_book_at_median(self):
        # 1 sharp + 2 weight-1 books: when a soft book genuinely
        # sits at the median it DID move the price, so it IS shown.
        # Kalshi 0.5, Caesars ~0.457, Hard Rock ~0.438. With Kalshi
        # at weight 3 (Dec 6 2026) the expanded list is
        # [0.438, 0.457, 0.5, 0.5, 0.5] -> median 0.5, so Kalshi
        # alone sets it here (before the raise, weight 2 gave
        # [0.438, 0.457, 0.5, 0.5] -> median (0.457+0.5)/2 and
        # Caesars was shown). (Bovada would also sit at 0.457, but
        # it is excluded from the anchor outright — fitted weights,
        # Nov 20 2026.)
        _f, n, _b, flag, display, _dropped = consensus_fair_prob(
            {"Kalshi": (-110, -110), "Caesars": (110, -130),
             "Hard Rock Bet": (120, -140)})
        self.assertEqual(n, 3)
        self.assertEqual(flag, "sharp anchor")
        self.assertEqual(display, ["Kalshi"])
        # A soft book still shows when it genuinely sits at the
        # median: Kalshi 0.5 plus four weight-1 books all below it
        # (Caesars 0.457, Hard Rock 0.438, PointsBet 0.468,
        # Bet365 0.478) -> expanded
        # [0.438, 0.457, 0.468, 0.478, 0.5, 0.5, 0.5] -> median
        # 0.478, the highest soft book, which IS shown.
        _f, n, _b, flag, display, _dropped = consensus_fair_prob(
            {"Kalshi": (-110, -110), "Caesars": (110, -130),
             "Hard Rock Bet": (120, -140), "PointsBet": (105, -125),
             "Bet365": (100, -120)})
        self.assertEqual(n, 5)
        self.assertEqual(flag, "sharp anchor")
        self.assertEqual(display, ["Bet365"])

    def test_display_anchor_two_and_three_sharps(self):
        # Two sharp books at the same price: both set it.
        _f, _n, _b, _flag, display, _dropped = consensus_fair_prob(
            {"Kalshi": (-110, -110), "Novig": (-110, -110)})
        self.assertEqual(sorted(display), ["Kalshi", "Novig"])
        # Three sharp books, distinct prices: only the middle one.
        _f, _n, _b, _flag, display, _dropped = consensus_fair_prob(
            {"Kalshi": (-110, -110), "Novig": (-130, 110),
             "Circa": (110, -130)})
        self.assertEqual(display, ["Kalshi"])

    def test_fitted_weights_prophetx_and_betonline_are_sharp(self):
        # Fitted weights (Nov 20 2026): ProphetX (realized 0.40)
        # and BetOnline (0.23) are sharp — they were weight 1
        # before, which underweighted the two sharpest measured
        # books in the feed. Each plus two soft fillers is a
        # sharp anchor, not a soft consensus (Dec 18 2026
        # soft-anchor rule: one soft filler alone no longer
        # completes the anchor — that set is single-book).
        for book in ("ProphetX", "BetOnline"):
            _f, n, anchor_books, flag, _d, _dropped = consensus_fair_prob(
                {book: (-110, -110), "BetMGM": (-115, -105),
                 "BetRivers": (-112, -108)})
            self.assertEqual(n, 3)
            self.assertIn(book, anchor_books)
            self.assertEqual(flag, "sharp anchor")
            _f, n, anchor_books, flag, _d, _dropped = consensus_fair_prob(
                {book: (-110, -110), "BetMGM": (-115, -105)})
            self.assertEqual(n, 1)
            self.assertEqual(flag, "single-book anchor — do not alert")

    def test_fitted_weights_pinnacle_votes_at_weight_3(self):
        # Pinnacle (Nov 20 2026 correction: it DOES post props,
        # best calibrated at 50.1% predicted vs 49.5% actual)
        # votes at weight 3: its price outvotes two weight-1
        # books pulling the other way. Pinnacle 0.5 vs two books
        # at ~0.625: expanded [0.5, 0.5, 0.5, 0.625, 0.625] ->
        # median 0.5, display Pinnacle only.
        books = {"Pinnacle": (-110, -110),
                 "Caesars": (-200, 150), "Hard Rock Bet": (-200, 150)}
        fair, n, anchor_books, flag, display, _dropped = consensus_fair_prob(books)
        self.assertEqual(n, 3)
        self.assertEqual(flag, "sharp anchor")
        self.assertIn("Pinnacle", anchor_books)
        self.assertAlmostEqual(fair, 0.5, delta=0.01)
        self.assertEqual(display, ["Pinnacle"])

    def test_fitted_weights_kalshi_votes_at_weight_3(self):
        # Kalshi (Dec 6 2026, George, live): raised 2 -> 3 — it is
        # the best-calibrated anchor book on the graded set, and at
        # weight 2 its price could never set the median in a 2-book
        # anchor (the weight-3 partner's price always won). At
        # weight 3 a Novig+Kalshi anchor averages the two: Novig
        # 0.5, Kalshi ~0.543 -> expanded
        # [0.5, 0.5, 0.5, 0.543, 0.543, 0.543] -> median ~0.521,
        # display both books.
        for partner in ("Novig", "ProphetX"):
            fair, n, _b, flag, display, _dropped = consensus_fair_prob(
                {partner: (-110, -110), "Kalshi": (-130, 110)})
            self.assertEqual(n, 2)
            self.assertEqual(flag, "thin sharp anchor")
            self.assertAlmostEqual(fair, 0.5214, delta=0.005)
            self.assertEqual(sorted(display), ["Kalshi", partner])

    def test_fitted_weights_bovada_excluded_from_anchor(self):
        # Bovada is the softest book in the feed (realized 1.10,
        # highest avgClv) — it is out of the anchor entirely, not
        # even as filler. Bovada + a sharp book leaves a
        # single-book anchor; Bovada + a fallback leaves only
        # the fallback.
        _f, n, anchor_books, flag, _d, _dropped = consensus_fair_prob(
            {"Bovada": (-110, -110), "Kalshi": (-110, -110)})
        self.assertEqual(n, 1)
        self.assertEqual(anchor_books, ["Kalshi"])
        self.assertEqual(flag, "single-book anchor — do not alert")
        _f, n, anchor_books, flag, _d, _dropped = consensus_fair_prob(
            {"Bovada": (-110, -110), "BetMGM": (-115, -105)})
        self.assertEqual(n, 1)
        self.assertEqual(anchor_books, ["BetMGM"])

    def test_pinnacle_prop_column_parsed(self):
        # parse_props must keep Pinnacle's prop prices (pn_over /
        # pn_under) — the feed returns them and the anchor needs
        # them at weight 3.
        from fetch_propline import parse_props
        payload = {"bookmakers": [
            {"key": "draftkings", "markets": [
                {"key": "player_points", "line_type": "main",
                 "outcomes": [
                     {"name": "Over", "description": "Test Player",
                      "point": 21.5, "price": -110},
                     {"name": "Under", "description": "Test Player",
                      "point": 21.5, "price": -110}]}]},
            {"key": "pinnacle", "markets": [
                {"key": "player_points", "line_type": "main",
                 "outcomes": [
                     {"name": "Over", "description": "Test Player",
                      "point": 21.5, "price": -115},
                     {"name": "Under", "description": "Test Player",
                      "point": 21.5, "price": -105}]}]}]}
        rows = parse_props(payload, "Test Game")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pn_over"], -115)
        self.assertEqual(rows[0]["pn_under"], -105)

    def test_prop_line_difference_is_different_bet(self):
        # compare_prop with a fair-prob override is the sample path;
        # the line itself is carried through unchanged for audit.
        r = compare_prop("G", "X", "Rebounds", "Over", 13.5, -110,
                         fair_prob_override=0.55,
                         anchor_label="sample (illustrative)")
        self.assertEqual(r["line"], 13.5)
        self.assertEqual(r["fair_prob"], 0.55)
        self.assertIn("illustrative", r["anchor"])

    def test_prop_no_anchor_ev_is_none(self):
        r = compare_prop("G", "X", "Points", "Over", 20.5, -110)
        self.assertIsNone(r["ev_pct"])
        self.assertIn("no sharp anchor", r["flag"])

    def test_main_line_consensus_ev_is_small(self):
        # Ryan Rollins Points 11.5, Nov 19 (LineSmart 6:16 PM ET):
        # DK -109/-117, Hard Rock -110/-120, FanDuel -104/-122.
        # A straight main line priced near -110 must NOT produce
        # a huge EV — a big EV here would mean a line mismatch.
        r = compare_prop(
            "POR @ MIL", "Ryan Rollins", "Points", "Over", 11.5, -109,
            book_prices={"Hard Rock Bet": (-110, -120),
                         "FanDuel": (-104, -122)})
        self.assertLess(abs(r["ev_pct"]), 10.0)
        self.assertIn("single-book anchor", r["flag"])

    def test_main_board_has_no_alt_anchor(self):
        # Regression test for the Nov 19 fix: the props board
        # must be straight main O/U on a consensus anchor.
        import csv as _csv
        path = os.path.join(os.path.dirname(__file__),
                            "props_comparison.csv")
        with open(path, newline="", encoding="utf-8") as f:
            rows = list(_csv.DictReader(f))
        self.assertGreater(len(rows), 0)
        for r in rows:
            self.assertNotIn("illustrative", r["anchor"].lower())
            # main lines are .5 numbers near -110 pricing; alt
            # longshots (+234 to +670) must never appear here.
            self.assertLess(float(r["draftkings_american"]), 200)

    def test_compare_row_fanduel_ev(self):
        # Pinnacle -110/+110 has no overround, so fair_a = 0.5238.
        # DK -120 is -3.96% EV; FanDuel +120 is +15.24% EV. DK flag
        # must stay the DK outcome; fanduel_flag is FanDuel's own.
        r = compare_row("G", "moneyline", "X ML", -110, 110, -120,
                        fanduel_american=120)
        self.assertAlmostEqual(r["pinnacle_fair_prob"], 0.5238, places=3)
        self.assertAlmostEqual(r["fanduel_ev_pct"], 15.24, places=1)
        self.assertIn("+EV", r["fanduel_flag"])
        self.assertLess(r["ev_pct"], 0)
        self.assertNotIn("+EV", r["flag"])

    def test_compare_prop_fanduel_ev(self):
        # Hard Rock + BetMGM anchor, fair Over ~0.5: DK -110 is
        # about -4.5% EV, FanDuel +130 is about +15% EV.
        r = compare_prop(
            "G", "X", "Points", "Over", 11.5, -110,
            book_prices={"Hard Rock Bet": (-110, -110),
                         "BetMGM": (-110, -110)},
            fanduel_american=130)
        self.assertAlmostEqual(r["fanduel_ev_pct"], 15.0, delta=2.0)
        self.assertIn("+EV", r["fanduel_flag"])
        self.assertLess(r["ev_pct"], 0)

    def test_broken_quote_dropped_from_anchor(self):
        # Regression (Dec 2 2026): Isaiah Stewart Rebounds Over
        # 4.5 pushed a fake +41% EV because ProphetX posted Over
        # -10000 vs Under -140 — sides implying 157%, a dead
        # quote, not a market. ProphetX must be dropped from the
        # anchor entirely; only Fanatics (120/-165, no-vig
        # ~42.2%) remains, a single-book anchor that never
        # alerts.
        books = {"ProphetX": (-10000, -140),
                 "Fanatics": (120, -165)}
        fair, n, anchor_books, flag, _display, _dropped = consensus_fair_prob(books)
        self.assertNotIn("ProphetX", anchor_books)
        self.assertEqual(n, 1)
        self.assertEqual(anchor_books, ["Fanatics"])
        self.assertEqual(flag, "single-book anchor — do not alert")
        self.assertAlmostEqual(fair, 0.422, delta=0.01)

    def test_stewart_line_never_flags(self):
        # The full Stewart row, as flagged Dec 2: DK +112, FD
        # +124, anchor ProphetX-broken + Fanatics-sane. With the
        # guard the fair Over is ~42.2%, both books are negative
        # EV, and the row never alerts.
        r = compare_prop(
            "Memphis Grizzlies @ Detroit Pistons", "Isaiah Stewart",
            "Rebounds", "Over", 4.5, 112,
            book_prices={"ProphetX": (-10000, -140),
                         "Fanatics": (120, -165)},
            fanduel_american=124)
        self.assertAlmostEqual(r["fair_prob"], 0.422, delta=0.01)
        self.assertLess(r["ev_pct"], 0)
        self.assertLess(r["fanduel_ev_pct"], 0)
        self.assertEqual(r["flag"], "single-book anchor — do not alert")
        self.assertFalse(new_alerts([r], {})[0])

    def test_absurd_checked_book_price_never_evs(self):
        # A dead quote on a checked book must never produce an
        # EV: DK +10000 gives ev_pct None (flag "no edge"), FD
        # +10000 gives fanduel_ev_pct None. The other book's EV
        # still counts.
        anchor = {"Kalshi": (-110, -110), "Novig": (-110, -110)}
        r = compare_prop("G", "X", "Points", "Over", 11.5, 10000,
                         book_prices=anchor, fanduel_american=130)
        self.assertIsNone(r["ev_pct"])
        self.assertIsNone(r["draftkings_decimal"])
        self.assertEqual(r["flag"], "no edge")
        self.assertAlmostEqual(r["fanduel_ev_pct"], 15.0, delta=2.0)
        r = compare_prop("G", "X", "Points", "Over", 11.5, -110,
                         book_prices=anchor, fanduel_american=10000)
        self.assertIsNone(r["fanduel_ev_pct"])
        self.assertIsNone(r["fanduel_flag"])
        self.assertLess(r["ev_pct"], 0)

    def test_overround_bounds(self):
        # Normal vig (~1.04-1.10 total) stays in the anchor; a
        # 50% overround (-300/-300, total 1.50) is dropped, and a
        # sub-1.0 total (+10000/-110, total ~0.53) is dropped too
        # — a real book never offers both sides below 100%.
        # An absurd price with a normal-looking total (-10000 /
        # +10000, total exactly 1.0) is caught by the |odds| bound.
        sane = {"Kalshi": (-120, -120), "Novig": (-110, -110)}
        _f, n, anchor_books, _flag, _d, _dropped = consensus_fair_prob(sane)
        self.assertEqual(n, 2)
        self.assertIn("Kalshi", anchor_books)
        _f, n, anchor_books, _flag, _d, _dropped = consensus_fair_prob(
            {"Kalshi": (-300, -300), "Novig": (-110, -110)})
        self.assertEqual(n, 1)
        self.assertEqual(anchor_books, ["Novig"])
        _f, n, anchor_books, _flag, _d, _dropped = consensus_fair_prob(
            {"Kalshi": (10000, -110), "Novig": (-110, -110)})
        self.assertEqual(n, 1)
        self.assertEqual(anchor_books, ["Novig"])
        _f, n, anchor_books, _flag, _d, _dropped = consensus_fair_prob(
            {"Kalshi": (-10000, 10000), "Novig": (-110, -110)})
        self.assertEqual(n, 1)
        self.assertEqual(anchor_books, ["Novig"])


class TestSliceRule(unittest.TestCase):
    # Slice rule (Dec 18 2026, George): 60%+ keeps EV>=5; the
    # 55-60% band needs EV>=8. Calibration audit on 3,925 settled
    # NBA lines: the 55-60% tier hit 7.5pts below predicted
    # (-5.1% ROI, n=263) while 60%+ was calibrated (+11.0% ROI).
    def test_sixty_plus_keeps_five_ev_bar(self):
        self.assertTrue(in_slice({"fairProb": 0.60, "bestEv": 5.0}))
        self.assertTrue(in_slice({"fairProb": 0.72, "bestEv": 6.5}))
        self.assertFalse(in_slice({"fairProb": 0.65, "bestEv": 4.9}))

    def test_fiftyfive_to_sixty_needs_eight_ev(self):
        self.assertFalse(in_slice({"fairProb": 0.55, "bestEv": 5.0}))
        self.assertFalse(in_slice({"fairProb": 0.58, "bestEv": 7.9}))
        self.assertTrue(in_slice({"fairProb": 0.58, "bestEv": 8.0}))
        self.assertTrue(in_slice({"fairProb": 0.599, "bestEv": 12.0}))

    def test_below_fiftyfive_never_slice(self):
        self.assertFalse(in_slice({"fairProb": 0.54, "bestEv": 20.0}))
        self.assertFalse(in_slice({"fairProb": None, "bestEv": 20.0}))
        self.assertFalse(in_slice({"fairProb": 0.70, "bestEv": None}))


class TestTierRule(unittest.TestCase):
    """Tier system (Dec 19 2026, George): A $5 (60+/EV8),
    B $2 (60+/EV5 or 55-60/EV8), C $1 (EV>=5 outside the
    50-55% band); Points needs 60%+ for B/C; before noon ET
    only the A bar and dog lines tier (morning gate)."""

    def _at(self, hour):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime(2026, 12, 19, hour, 0,
                        tzinfo=ZoneInfo("America/New_York"))

    def _tier(self, fp, ev, hour=13, market="Rebounds"):
        import build_board as bb
        return bb.tier_for_row(
            {"fairProb": fp, "bestEv": ev, "market": market},
            self._at(hour))

    def test_tier_a_bar(self):
        self.assertEqual(self._tier(0.60, 8.0), "A")
        self.assertEqual(self._tier(0.72, 12.0), "A")
        self.assertEqual(self._tier(0.60, 7.9), "B")  # A needs EV8

    def test_tier_b_bars(self):
        self.assertEqual(self._tier(0.60, 5.0), "B")
        self.assertEqual(self._tier(0.65, 4.9), None)
        self.assertEqual(self._tier(0.55, 8.0), "B")
        self.assertEqual(self._tier(0.599, 8.0), "B")
        # 55-60 at EV 5-8 misses B (needs EV8) but meets C
        # (EV>=5, fp outside the 50-55 band).
        self.assertEqual(self._tier(0.57, 6.0), "C")

    def test_tier_c_bar_and_band_exclusion(self):
        self.assertEqual(self._tier(0.45, 5.0), "C")   # dog
        self.assertEqual(self._tier(0.499, 9.0), "C")
        self.assertEqual(self._tier(0.50, 9.0), None)  # 50-55 band
        self.assertEqual(self._tier(0.54, 9.0), None)
        self.assertEqual(self._tier(0.549, 20.0), None)
        self.assertEqual(self._tier(0.45, 4.9), None)  # EV floor

    def test_points_below_60_never_tiers(self):
        self.assertEqual(self._tier(0.57, 9.0, market="Points"), None)
        self.assertEqual(self._tier(0.45, 9.0, market="Points"), None)
        self.assertEqual(self._tier(0.62, 9.0, market="Points"), "A")
        self.assertEqual(self._tier(0.62, 5.5, market="Points"), "B")

    def test_precedence_a_over_b_over_c(self):
        self.assertEqual(self._tier(0.70, 20.0), "A")
        self.assertEqual(self._tier(0.58, 20.0), "B")

    def test_morning_gate(self):
        # Before noon: only the A bar and dogs tier.
        self.assertEqual(self._tier(0.62, 9.0, hour=9), "A")
        self.assertEqual(self._tier(0.45, 6.0, hour=9), "C")
        self.assertEqual(self._tier(0.62, 6.0, hour=9), None)
        self.assertEqual(self._tier(0.57, 9.0, hour=9), None)
        self.assertEqual(self._tier(0.52, 9.0, hour=9), None)
        # Morning Points dog is still excluded (Points<60).
        self.assertEqual(
            self._tier(0.45, 6.0, hour=9, market="Points"), None)
        # At noon the gate lifts.
        self.assertEqual(self._tier(0.62, 6.0, hour=12), "B")
        self.assertEqual(self._tier(0.57, 9.0, hour=12), "B")


class TestApplyTiers(unittest.TestCase):
    """_apply_tiers: tier once per lineKey, frozen values, no
    upgrades; a moved number re-tiers; suppressed rows never
    tier; pre-Dec 19 dates never tier."""

    def _row(self, line=10.5, fp=0.62, ev=9.0, suppressed=False,
             market="Rebounds", dk=-110):
        return {"gameDate": "2026-12-19", "game": "Team A @ Team B",
                "kind": "prop", "player": "P", "market": market,
                "side": "Over", "line": line, "dk": dk, "fd": None,
                "bestBook": "DraftKings", "bestEv": ev,
                "fairProb": fp,
                "anchor": ["Novig", "ProphetX"],
                "suppressed": suppressed,
                "dkLink": "https://sportsbook.draftkings.com/x",
                "fdLink": None}

    def _at(self, hour, minute=0):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime(2026, 12, 19, hour, minute,
                        tzinfo=ZoneInfo("America/New_York"))

    def test_tier_once_no_upgrade(self):
        import build_board as bb
        r1 = self._row(fp=0.62, ev=6.0)  # B at 1 PM
        tiers = bb._apply_tiers([r1], {}, "2026-12-19",
                                self._at(13))
        self.assertEqual(r1["tier"], "B")
        self.assertEqual(r1["stake"], 2)
        # EV rises to A territory: tier stays B, values frozen.
        r2 = self._row(fp=0.65, ev=12.0)
        tiers2 = bb._apply_tiers([r2], tiers, "2026-12-19",
                                 self._at(14))
        self.assertEqual(r2["tier"], "B")
        self.assertEqual(r2["tierFlagged"]["ev"], 6.0)
        self.assertEqual(len(tiers2), 1)

    def test_morning_held_line_tiers_at_noon(self):
        import build_board as bb
        r1 = self._row(fp=0.62, ev=6.0)
        tiers = bb._apply_tiers([r1], {}, "2026-12-19",
                                self._at(9))
        self.assertNotIn("tier", r1)  # held by the morning gate
        self.assertEqual(tiers, {})
        r2 = self._row(fp=0.62, ev=6.5)
        tiers = bb._apply_tiers([r2], tiers, "2026-12-19",
                                self._at(12, 5))
        self.assertEqual(r2["tier"], "B")
        self.assertEqual(r2["tierFlagged"]["ev"], 6.5)

    def test_moved_number_retiers_fresh(self):
        import build_board as bb
        r1 = self._row(line=10.5)
        tiers = bb._apply_tiers([r1], {}, "2026-12-19",
                                self._at(13))
        r2 = self._row(line=11.5)  # number moved: new lineKey
        tiers = bb._apply_tiers([r2], tiers, "2026-12-19",
                                self._at(15))
        self.assertEqual(r2["tier"], "A")
        self.assertEqual(len(tiers), 2)

    def test_suppressed_and_unqualified_never_tier(self):
        import build_board as bb
        r1 = self._row(suppressed=True)
        tiers = bb._apply_tiers([r1], {}, "2026-12-19",
                                self._at(13))
        self.assertNotIn("tier", r1)
        self.assertEqual(tiers, {})
        r2 = self._row(ev=1.5)  # below the +2% recording bar
        tiers = bb._apply_tiers([r2], {}, "2026-12-19",
                                self._at(13))
        self.assertNotIn("tier", r2)

    def test_tiered_row_keeps_badge_after_fade(self):
        import build_board as bb
        r1 = self._row(fp=0.62, ev=9.0)
        tiers = bb._apply_tiers([r1], {}, "2026-12-19",
                                self._at(13))
        r2 = self._row(fp=0.55, ev=1.0)  # faded below every bar
        bb._apply_tiers([r2], tiers, "2026-12-19", self._at(16))
        self.assertEqual(r2["tier"], "A")  # frozen tier stands

    def test_pre_effective_date_never_tiers(self):
        import build_board as bb
        r = self._row()
        r["gameDate"] = "2026-12-18"
        tiers = bb._apply_tiers([r], {}, "2026-12-18",
                                self._at(13))
        self.assertNotIn("tier", r)
        self.assertEqual(tiers, {})


class TestNhlLiveRule(unittest.TestCase):
    """NHL live subset (Dec 19 2026): Shots on Goal,
    fairProb >= 0.52, >= 2 sharp anchor books (weight >= 2),
    $2 flat, no morning gate."""

    def _row(self, fp=0.55, market="Shots on Goal",
             anchor=("Novig", "Circa"), line=2.5):
        return {"gameDate": "2026-12-19",
                "game": "Team A @ Team B", "kind": "prop",
                "player": "S", "market": market, "side": "Over",
                "line": line, "dk": -120, "fd": None,
                "bestBook": "DraftKings", "bestEv": 4.0,
                "fairProb": fp, "anchor": list(anchor),
                "suppressed": False, "dkLink": None,
                "fdLink": None}

    def test_fp_boundary(self):
        import build_board as bb
        self.assertTrue(bb.nhl_live_for_row(self._row(fp=0.52)))
        self.assertFalse(bb.nhl_live_for_row(self._row(fp=0.519)))

    def test_sharp_count_boundary(self):
        import build_board as bb
        self.assertTrue(bb.nhl_live_for_row(
            self._row(anchor=("Novig", "BetMGM", "Kalshi"))))
        self.assertFalse(bb.nhl_live_for_row(
            self._row(anchor=("Novig", "BetMGM", "Caesars"))))
        self.assertFalse(bb.nhl_live_for_row(
            self._row(anchor=("BetMGM", "Caesars"))))

    def test_non_sog_market_excluded(self):
        import build_board as bb
        self.assertFalse(bb.nhl_live_for_row(
            self._row(market="Points", fp=0.70)))
        self.assertFalse(bb.nhl_live_for_row(
            self._row(market="Assists", fp=0.70)))

    def test_morning_line_goes_live_immediately(self):
        import build_board as bb
        from datetime import datetime
        from zoneinfo import ZoneInfo
        morning = datetime(2026, 12, 19, 9, 0,
                           tzinfo=ZoneInfo("America/New_York"))
        r = self._row()
        live = bb._apply_nhl_live([r], {}, "2026-12-19", morning)
        self.assertTrue(r["live"])
        self.assertEqual(r["stake"], 2)
        self.assertEqual(len(live), 1)

    def test_live_once_and_pre_effective(self):
        import build_board as bb
        from datetime import datetime
        from zoneinfo import ZoneInfo
        at = datetime(2026, 12, 19, 13, 0,
                      tzinfo=ZoneInfo("America/New_York"))
        r1 = self._row(fp=0.55)
        live = bb._apply_nhl_live([r1], {}, "2026-12-19", at)
        r2 = self._row(fp=0.60)  # values move; frozen flag stands
        live = bb._apply_nhl_live([r2], live, "2026-12-19", at)
        self.assertEqual(r2["liveFlagged"]["fp"], 0.55)
        r3 = self._row()
        r3["gameDate"] = "2026-12-18"
        live3 = bb._apply_nhl_live([r3], {}, "2026-12-18", at)
        self.assertNotIn("live", r3)
        self.assertEqual(live3, {})


class TestTierPushes(unittest.TestCase):
    """compute_tier_alerts: one push per newly tiered lineKey,
    title/body/URL format, per-lineKey dedupe."""

    def _row(self, line=10.5, tier="A", stake=5, ev=9.2, fp=0.64,
             odds=-115):
        r = {"gameDate": "2026-12-19", "game": "Team A @ Team B",
             "kind": "prop", "player": "P", "market": "Rebounds",
             "side": "Over", "line": line, "dk": odds, "fd": None,
             "bestBook": "DraftKings", "bestEv": ev,
             "fairProb": fp, "anchor": ["Novig", "ProphetX"],
             "suppressed": False, "flip": False, "flipSide": None,
             "dkLink": "https://sportsbook.draftkings.com/x",
             "fdLink": None}
        return r

    def _board(self, rows, tiers):
        return {"snapshotAt": "2026-12-19T17:45:16-05:00",
                "rows": rows, "flaggedToday": [],
                "tiersToday": tiers}

    def _rec(self, tier="A", stake=5, ev=9.2, fp=0.64, odds=-115):
        return {"tier": tier, "stake": stake, "odds": odds,
                "ev": ev, "fp": fp, "book": "DraftKings",
                "betLink": "https://sportsbook.draftkings.com/x",
                "ts": "2026-12-19T17:45:00-05:00"}

    def test_newly_tiered_pushes_once(self):
        import send_push_alerts as spa
        r = self._row()
        k = spa.line_key(r)
        prev = self._board([], {})
        new = self._board([r], {k: self._rec()})
        pushes, records, keys, stats = spa.compute_tier_alerts(
            prev, new, "2026-12-19")
        self.assertEqual(len(pushes), 1)
        self.assertEqual(keys, [k])
        self.assertEqual(stats["byTier"], {"A": 1, "B": 0, "C": 0})
        p = pushes[0]
        self.assertEqual(p["title"], "A \u00b7 $5")
        self.assertEqual(
            p["body"],
            "P Rebounds Over 10.5 @ -115 (DraftKings) \u00b7 64% "
            "\u00b7 +9.2% EV")
        # Push URL is the landing banner (its Load-slip button
        # is the user-tapped link iOS hands to the book app).
        import urllib.parse
        self.assertIn("?push=", p["url"])
        self.assertIn(urllib.parse.quote(k, safe=""), p["url"])
        self.assertEqual(records[0]["tier"], "A")
        self.assertEqual(records[0]["stake"], 5)
        self.assertEqual(records[0]["lineKey"], k)

    def test_no_betlink_falls_back_to_banner_url(self):
        import send_push_alerts as spa
        import urllib.parse
        r = self._row()
        k = spa.line_key(r)
        rec = self._rec()
        rec["betLink"] = None
        prev = self._board([], {})
        new = self._board([r], {k: rec})
        pushes, _records, _keys, _stats = spa.compute_tier_alerts(
            prev, new, "2026-12-19")
        self.assertEqual(len(pushes), 1)
        self.assertIn("?push=", pushes[0]["url"])
        self.assertIn(urllib.parse.quote(k, safe=""),
                      pushes[0]["url"])

    def test_already_tiered_never_repushes(self):
        import send_push_alerts as spa
        r = self._row()
        k = spa.line_key(r)
        prev = self._board([r], {k: self._rec()})
        new = self._board([r], {k: self._rec()})
        pushes, _records, keys, _stats = spa.compute_tier_alerts(
            prev, new, "2026-12-19")
        self.assertEqual(pushes, [])
        self.assertEqual(keys, [])

    def test_moved_number_pushes_fresh(self):
        import send_push_alerts as spa
        r_old = self._row(line=10.5)
        r_new = self._row(line=11.5)
        k_old = spa.line_key(r_old)
        k_new = spa.line_key(r_new)
        prev = self._board([r_old], {k_old: self._rec()})
        new = self._board([r_new], {k_old: self._rec(),
                                    k_new: self._rec()})
        pushes, _records, keys, _stats = spa.compute_tier_alerts(
            prev, new, "2026-12-19")
        self.assertEqual(keys, [k_new])
        self.assertEqual(len(pushes), 1)

    def test_tier_titles(self):
        import send_push_alerts as spa
        for tier, stake in (("A", 5), ("B", 2), ("C", 1)):
            r = self._row()
            k = spa.line_key(r)
            prev = self._board([], {})
            new = self._board([r], {k: self._rec(tier=tier,
                                                 stake=stake)})
            pushes, _r, _k, _s = spa.compute_tier_alerts(
                prev, new, "2026-12-19")
            self.assertEqual(pushes[0]["title"],
                             f"{tier} \u00b7 ${stake}")


class TestWatcherTierRecording(unittest.TestCase):
    """watcher_run tier recording + CLV trajectory helpers."""

    def _board(self, rows=None, tiers=None):
        return {"generatedAt": "2026-12-19T18:00:00Z",
                "rows": rows or [], "tiersToday": tiers or {}}

    def _row(self, dk=-110, ev=9.0, fp=0.62):
        return {"gameDate": "2026-12-19", "game": "Team A @ Team B",
                "kind": "prop", "player": "P", "market": "Rebounds",
                "side": "Over", "line": 10.5, "dk": dk, "fd": -105,
                "bestBook": "DraftKings", "bestEv": ev,
                "fairProb": fp, "anchor": ["Novig", "ProphetX"],
                "suppressed": False}

    def test_record_tiers_from_state_and_rows(self):
        import watcher_run as wr
        r = self._row()
        k = wr.line_key(r)
        tiers = {}
        n = wr.record_tiers(self._board(tiers={k: {
            "tier": "A", "stake": 5, "odds": -110, "ev": 9.0,
            "fp": 0.62, "book": "DraftKings",
            "ts": "2026-12-19T13:00:00-05:00"}}), tiers)
        self.assertEqual(n, 1)
        self.assertEqual(tiers[k]["tier"], "A")
        self.assertEqual(tiers[k]["tierOdds"], -110)
        # First-write-wins: a second board does not overwrite.
        n = wr.record_tiers(self._board(tiers={k: {
            "tier": "B", "stake": 2, "odds": -120, "ev": 6.0,
            "fp": 0.61, "book": "DraftKings", "ts": "x"}}), tiers)
        self.assertEqual(n, 0)
        self.assertEqual(tiers[k]["tier"], "A")

    def test_trajectory_appends_on_change_only(self):
        import watcher_run as wr
        traj = {}
        n = wr.append_trajectory(self._board(rows=[self._row()]),
                                 "2026-12-19", traj)
        self.assertEqual(n, 1)
        # Same values again: no append.
        n = wr.append_trajectory(self._board(rows=[self._row()]),
                                 "2026-12-19", traj)
        self.assertEqual(n, 0)
        # Odds move: append.
        n = wr.append_trajectory(
            self._board(rows=[self._row(dk=-125, ev=6.0)]),
            "2026-12-19", traj)
        self.assertEqual(n, 1)
        k = wr.line_key(self._row())
        self.assertEqual(len(traj[k]), 2)
        self.assertEqual(traj[k][-1]["dk"], -125)

    def test_trajectory_prunes_to_two_days(self):
        import watcher_run as wr
        import tempfile
        traj = {
            "2026-12-17|G|P|Rebounds|Over|10.5": [{"ts": "x"}],
            "2026-12-18|G|P|Rebounds|Over|10.5": [{"ts": "y"}],
            "2026-12-19|G|P|Rebounds|Over|10.5": [{"ts": "z"}],
        }
        with tempfile.TemporaryDirectory() as d:
            out = wr.prune_trajectory(traj, "2026-12-19",
                                      archive_dir=d)
            self.assertEqual(len(out), 2)
            import json as _json
            archived = _json.load(open(
                os.path.join(d, "2026-12-17.json")))
            self.assertIn("2026-12-17|G|P|Rebounds|Over|10.5",
                          archived)


class TestTierGrading(unittest.TestCase):
    """results_tracker tier_stats + CLV math (Dec 19 2026)."""

    def _rec(self, key, tier, stake, odds, fp, status,
             book="DraftKings"):
        return {"lineKey": key, "gameDate": "2026-12-19",
                "tier": tier, "stake": stake, "tierOdds": odds,
                "tierFp": fp, "tierBook": book, "status": status}

    def test_tier_stats_math(self):
        import results_tracker as rt
        recs = {
            "k1": self._rec("k1", "A", 5, -110, 0.64, "won"),
            "k2": self._rec("k2", "A", 5, -110, 0.62, "lost"),
            "k3": self._rec("k3", "C", 1, 150, 0.45, "won"),
            "k4": {"lineKey": "k4", "gameDate": "2026-12-19",
                   "status": "won"},  # untiered: ignored
        }
        tiers, clv = rt.tier_stats(recs)
        self.assertEqual(tiers["A"]["wins"], 1)
        self.assertEqual(tiers["A"]["losses"], 1)
        # A: +5*100/110 - 5 = -0.4545 -> -0.45
        self.assertAlmostEqual(tiers["A"]["pnl_dollars"], -0.45,
                               places=2)
        self.assertAlmostEqual(tiers["A"]["staked_dollars"], 10.0)
        # C: +1.5 on $1
        self.assertAlmostEqual(tiers["C"]["pnl_dollars"], 1.5)
        self.assertAlmostEqual(tiers["C"]["roi"], 1.5)
        self.assertEqual(tiers["ALL"]["lines"], 3)
        self.assertIsNotNone(clv)

    def test_clv_math_and_coverage(self):
        import results_tracker as rt
        recs = {
            "k1": self._rec("k1", "B", 2, -110, 0.60, "won"),
            "k2": self._rec("k2", "B", 2, -110, 0.60, "lost"),
        }
        # k1 closed -130 at DK (beat the close); k2 has no
        # trajectory (coverage 1/2).
        rt._traj_cache["2026-12-19"] = {
            "k1": [{"ts": "t1", "dk": -110, "fd": -105,
                    "bestOdds": -110, "bestBook": "DraftKings",
                    "ev": 6.0, "fp": 0.60},
                   {"ts": "t2", "dk": -130, "fd": -120,
                    "bestOdds": -130, "bestBook": "DraftKings",
                    "ev": 3.0, "fp": 0.60}],
        }
        try:
            _tiers, clv = rt.tier_stats(recs)
        finally:
            rt._traj_cache.pop("2026-12-19", None)
        # CLV = dec(-110)/dec(-130) - 1 = 1.9091/1.7692 - 1
        self.assertAlmostEqual(clv["B"]["mean_clv"],
                               1.9090909 / 1.7692307 - 1, places=4)
        self.assertEqual(clv["B"]["with_closing"], 1)
        self.assertAlmostEqual(clv["B"]["coverage"], 0.5)


class TestPoller(unittest.TestCase):
    def test_window_8am_to_11pm_et_only(self):
        from poll import in_window
        from datetime import datetime
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        for hh, expected in ((7, False), (8, True), (12, True),
                             (22, True), (23, False), (2, False)):
            dt = datetime(2026, 11, 19, hh, 0, tzinfo=et)
            self.assertEqual(in_window(dt), expected, f"hour {hh}")

    def test_budget_cap_stops_before_4950(self):
        import json as _json
        import tempfile
        from poll import today_total, budget_ok, BUDGET_CAP, BUDGET_ESTIMATE_CALLS
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl",
                                        delete=False) as f:
            f.write(_json.dumps({"date": "2026-11-19", "calls": 4940}) + "\n")
            path = f.name
        try:
            self.assertEqual(today_total("2026-11-19", path), 4940)
            # 4940 + 33 estimated (NBA + NHL) = 4973 > 4950 -> must stop
            self.assertFalse(budget_ok("2026-11-19", 33, path))
            # 4940 + 10 = 4950 -> exactly at cap, allowed
            self.assertTrue(budget_ok("2026-11-19", 10, path))
            self.assertEqual(BUDGET_CAP, 4950)
            # Bulk odds (Dec 18 2026): 3 bulk calls (NBA/NHL/NFL)
            # + link allowance
            self.assertEqual(BUDGET_ESTIMATE_CALLS, 40)
        finally:
            os.unlink(path)

    def test_budget_ok_allows_small_estimate_on_empty_day(self):
        from poll import budget_ok
        self.assertTrue(budget_ok("2099-01-01", 16,
                                  path="/tmp/definitely-not-a-log-xyz.jsonl"))

    def test_seen_alerts_dedup(self):
        from poll import new_alerts
        row = {"game": "G", "player": "X", "market": "Points",
               "side": "Over", "line": 11.5, "ev_pct": 3.5,
               "draftkings_american": -110, "fair_prob": 0.55,
               "anchor_books": "Circa, BetMGM"}
        seen = {}
        new1, seen = new_alerts([row], seen)
        self.assertEqual(len(new1), 1)
        new2, seen = new_alerts([row], seen)
        self.assertEqual(len(new2), 0)  # same line does not re-alert
        row2 = dict(row, line=12.5)
        new3, _ = new_alerts([row2], seen)
        self.assertEqual(len(new3), 1)  # a different line is new

    def test_new_alerts_soft_anchor_never_alerts(self):
        # Sharp-anchor rule (Nov 19 2026): a prop whose anchor
        # is soft books only — BetMGM alone, or BetMGM + Hard
        # Rock — never alerts, however high its EV.
        from poll import new_alerts
        soft = {"game": "G", "player": "X", "market": "Points",
                "side": "Over", "line": 11.5, "ev_pct": 9.0,
                "draftkings_american": -110, "fair_prob": 0.55,
                "anchor_books": "BetMGM"}
        new, _ = new_alerts([soft], {})
        self.assertEqual(len(new), 0)
        soft2 = dict(soft, anchor_books="BetMGM, Hard Rock Bet")
        new, _ = new_alerts([soft2], {})
        self.assertEqual(len(new), 0)

    def test_new_alerts_dual_book_one_alert(self):
        # Both books qualify on the same line: exactly ONE alert,
        # naming both books, best_book = the higher EV.
        from poll import new_alerts
        row = {"game": "G", "player": "X", "market": "Points",
               "side": "Over", "line": 11.5, "ev_pct": 3.0,
               "fanduel_ev_pct": 4.5,
               "draftkings_american": -110, "fanduel_american": -104,
               "fair_prob": 0.55, "anchor_books": "Circa, BetMGM"}
        seen = {}
        new, seen = new_alerts([row], seen)
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]["books"], ["DraftKings", "FanDuel"])
        self.assertEqual(new[0]["best_book"], "FanDuel")
        self.assertEqual(new[0]["ev_pct"], 4.5)
        self.assertEqual(new[0]["link"], "")
        self.assertEqual(new[0]["link_kind"], "")
        # Re-run: same line does not re-alert.
        new2, _ = new_alerts([row], seen)
        self.assertEqual(len(new2), 0)

    def test_new_alerts_fanduel_only(self):
        # Only FanDuel qualifies: label names FanDuel, best_book
        # is FanDuel, and there is no link at all (George, Nov 19
        # 2026: FanDuel page link removed — it did not connect
        # to the bet).
        from poll import new_alerts
        row = {"game": "G", "player": "X", "market": "Points",
               "side": "Over", "line": 11.5, "ev_pct": -4.5,
               "fanduel_ev_pct": 3.1,
               "draftkings_american": -110, "fanduel_american": -104,
               "fair_prob": 0.55, "anchor_books": "Circa, BetMGM"}
        new, _ = new_alerts([row], {})
        self.assertEqual(len(new), 1)
        self.assertTrue(new[0]["label"].startswith("FanDuel:"))
        self.assertEqual(new[0]["best_book"], "FanDuel")
        self.assertEqual(new[0]["link"], "")
        self.assertEqual(new[0]["link_kind"], "")

    def test_dashboard_csv_fits_one_import(self):
        # Slim dashboard CSV (George, Nov 19 2026): the props
        # dashboard copy must fit ONE importcsv call (< 100,000
        # chars) on a 4-game slate, so the board loads in minutes
        # instead of ~10. The full props_comparison.csv keeps
        # every column; only the dashboard copy is slimmed.
        import csv as _csv
        from poll import DASHBOARD_PROP_FIELDS, write_dashboard_csv
        base = os.path.join(os.path.dirname(__file__),
                            "props_comparison.csv")
        with open(base, newline="", encoding="utf-8") as f:
            rows = list(_csv.DictReader(f))
        out = "/tmp/test-dashboard-props.csv"
        write_dashboard_csv(out, rows, DASHBOARD_PROP_FIELDS)
        with open(out, encoding="utf-8") as f:
            text = f.read()
        self.assertLess(len(text), 100000)
        with open(out, newline="", encoding="utf-8") as f:
            slim = list(_csv.DictReader(f))
        self.assertEqual(len(slim), len(rows))
        for col in ("game", "player", "market", "side", "line",
                    "draftkings_american", "anchor", "fair_prob",
                    "ev_pct", "flag", "timestamp"):
            self.assertIn(col, slim[0])
        for col in ("clv_pct", "method", "anchor_books",
                    "kelly_full_stake", "source"):
            self.assertNotIn(col, slim[0])

    def test_book_page_links_no_links(self):
        # No bet links for either book (George, Nov 19 2026):
        # PropLine supplies no exact bet link, and the FanDuel
        # NBA page link was removed because it did not connect
        # to the bet.
        from poll import BOOK_PAGE_LINKS
        self.assertEqual(BOOK_PAGE_LINKS["DraftKings"], "")
        self.assertEqual(BOOK_PAGE_LINKS["FanDuel"], "")

    def test_game_lines_keep_main_total_only(self):
        # Regression: first live run treated every totals line
        # (alt totals, team totals) as the game total and produced
        # absurd EVs (+171%). Only line_type main + team None is
        # the game total. Second bug in the same run: DraftKings
        # uses short team names ("MIL Bucks") vs Pinnacle full
        # names, so the join must use side (home/away), not name.
        from fetch_propline import parse_game_lines
        mk = lambda key, lt, team, outcomes: {
            "key": key, "line_type": lt, "team": team, "outcomes": outcomes}
        oc = lambda name, price, point=None, side=None: {
            "name": name, "price": price, "point": point, "side": side}
        payload = {"bookmakers": [
            {"key": "pinnacle", "title": "Pinnacle", "markets": [
                mk("totals", "main", None, [
                    oc("Over", -110, 230.5), oc("Under", -104, 230.5)]),
                mk("totals", "alt", None, [
                    oc("Over", 386, 119.5), oc("Under", -500, 119.5)]),
                mk("totals", "main", "Portland Trail Blazers", [
                    oc("Over", -110, 119.5), oc("Under", -110, 119.5)]),
                mk("h2h", "main", None, [
                    oc("Milwaukee Bucks", -514, None, "home"),
                    oc("Portland Trail Blazers", 396, None, "away")]),
                mk("spreads", "main", None, [
                    oc("Milwaukee Bucks", -104, 11.5, "home"),
                    oc("Portland Trail Blazers", -108, -11.5, "away")]),
            ]},
            {"key": "draftkings", "title": "DraftKings", "markets": [
                mk("totals", "main", None, [
                    oc("Over", -112, 230.5), oc("Under", -108, 230.5)]),
                mk("totals", "alt", None, [
                    oc("Over", 386, 119.5), oc("Under", -500, 119.5)]),
                mk("h2h", "main", None, [
                    oc("MIL Bucks", -518, None, "home"),
                    oc("POR Trail Blazers", 394, None, "away")]),
                mk("spreads", "main", None, [
                    oc("MIL Bucks", -112, 11.5, "home"),
                    oc("POR Trail Blazers", -108, -11.5, "away")]),
            ]},
        ]}
        rows = parse_game_lines(payload, "POR @ MIL")
        totals = [r for r in rows if r["market"] == "total"]
        self.assertEqual(len(totals), 2)  # Over + Under 230.5 only
        self.assertTrue(all(r["side"].endswith("230.5")
                            for r in totals))
        self.assertEqual(len([r for r in rows
                              if r["market"] == "moneyline"]), 2)
        self.assertEqual(len([r for r in rows
                              if r["market"] == "spread"]), 2)
        # Labels use the full Pinnacle name, DK short name joined.
        self.assertTrue(any("Milwaukee Bucks ML" in r["side"]
                            for r in rows))

    def test_propline_parser_keeps_main_only(self):
        # Fixture shaped like a real PropLine odds payload.
        from fetch_propline import parse_props
        payload = {"bookmakers": [
            {"key": "draftkings", "title": "DraftKings", "markets": [
                {"key": "player_points", "line_type": "main", "outcomes": [
                    {"name": "Over", "description": "Ryan Rollins",
                     "price": -110, "point": 11.5},
                    {"name": "Under", "description": "Ryan Rollins",
                     "price": -110, "point": 11.5}]},
                {"key": "player_points", "line_type": "alt", "outcomes": [
                    {"name": "Over", "description": "Ryan Rollins",
                     "price": 660, "point": 20.0},
                    {"name": "Under", "description": "Ryan Rollins",
                     "price": -900, "point": 20.0}]}]},
            {"key": "fanduel", "title": "FanDuel", "markets": [
                {"key": "player_points", "line_type": "main", "outcomes": [
                    {"name": "Over", "description": "Ryan Rollins",
                     "price": -104, "point": 11.5},
                    {"name": "Under", "description": "Ryan Rollins",
                     "price": -122, "point": 11.5}]}]},
        ]}
        rows = parse_props(payload, "POR @ MIL")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["line"], 11.5)
        self.assertEqual(rows[0]["dk_over"], -110.0)


class TestFlipMarker(unittest.TestCase):
    def _row(self, **kw):
        r = {"game": "Boston Celtics @ Sacramento Kings",
             "gameDate": "2026-11-21", "kind": "prop",
             "player": "Zach LaVine", "market": "Rebounds",
             "side": "Under", "line": 2.5, "bestEv": 4.69,
             "anchor": ["Novig", "BetRivers"]}
        r.update(kw)
        return r

    def test_line_key_format(self):
        # Watcher format: whole numbers without a decimal,
        # .5 lines as-is, null line as ''.
        self.assertEqual(
            line_key(self._row(line=3)),
            "2026-11-21|Boston Celtics @ Sacramento Kings|"
            "Zach LaVine|Rebounds|Under|3")
        self.assertEqual(
            line_key(self._row(line=2.5)),
            "2026-11-21|Boston Celtics @ Sacramento Kings|"
            "Zach LaVine|Rebounds|Under|2.5")
        self.assertEqual(
            line_key(self._row(kind="game", player=None,
                               market="moneyline",
                               side="Boston Celtics ML", line=None,
                               anchor=["Pinnacle (no-vig)"])),
            "2026-11-21|Boston Celtics @ Sacramento Kings||"
            "moneyline|Boston Celtics ML|")

    def test_same_snapshot_opposite_side_is_not_a_flip(self):
        # Old-list-only rule: both sides qualifying in the SAME
        # snapshot is not a flip — the flip needs an earlier
        # snapshot. Both sides still qualify and both enter
        # flaggedToday (no one-side suppression).
        rows = [self._row(side="Over", bestEv=3.0),
                self._row(side="Under", bestEv=4.0)]
        new = _apply_flips(rows, [], "2026-11-21")
        self.assertFalse(any(r.get("flip") for r in rows))
        self.assertEqual(len(new), 2)

    def test_opposite_side_in_old_list_marks_flip(self):
        old = ["2026-11-21|Boston Celtics @ Sacramento Kings|"
               "Zach LaVine|Rebounds|Under|2.5"]
        rows = [self._row(side="Over", bestEv=3.0)]
        new = _apply_flips(rows, old, "2026-11-21")
        self.assertTrue(rows[0].get("flip"))
        self.assertEqual(rows[0].get("flipSide"), "Under")
        self.assertIn("2026-11-21|Boston Celtics @ Sacramento Kings|"
                      "Zach LaVine|Rebounds|Over|2.5", new)
        self.assertIn(old[0], new)  # old keys carried forward

    def test_same_side_in_old_list_is_not_a_flip(self):
        old = ["2026-11-21|Boston Celtics @ Sacramento Kings|"
               "Zach LaVine|Rebounds|Over|2.5"]
        rows = [self._row(side="Over", bestEv=3.0)]
        _apply_flips(rows, old, "2026-11-21")
        self.assertFalse(rows[0].get("flip"))

    def test_game_row_flip_uses_other_team(self):
        old = ["2026-11-21|Boston Celtics @ Sacramento Kings||"
               "moneyline|Sacramento Kings ML|"]
        rows = [self._row(kind="game", player=None,
                          market="moneyline",
                          side="Boston Celtics ML", line=None,
                          bestEv=3.4, anchor=["Pinnacle (no-vig)"])]
        _apply_flips(rows, old, "2026-11-21")
        self.assertTrue(rows[0].get("flip"))
        self.assertEqual(rows[0].get("flipSide"),
                         "Sacramento Kings ML")

    def test_non_qualifying_row_never_flips_or_records(self):
        # Single-book anchor: high EV but not sharp-anchored.
        # Below-threshold EV on a sharp anchor: also out.
        old = ["2026-11-21|Boston Celtics @ Sacramento Kings|"
               "Zach LaVine|Rebounds|Under|2.5"]
        rows = [self._row(side="Over", bestEv=9.0,
                          anchor=["BetMGM"]),
                self._row(side="Over", bestEv=1.5, line=3.5)]
        new = _apply_flips(rows, old, "2026-11-21")
        self.assertFalse(any(r.get("flip") for r in rows))
        self.assertEqual(new, old)  # nothing new recorded

    def test_qualifies_needs_today_and_sharp_anchor(self):
        self.assertTrue(_qualifies(self._row(), "2026-11-21"))
        self.assertFalse(_qualifies(self._row(), "2026-11-20"))
        self.assertFalse(_qualifies(self._row(bestEv=1.9),
                                   "2026-11-21"))
        self.assertFalse(_qualifies(self._row(anchor=["BetMGM"]),
                                   "2026-11-21"))
        self.assertFalse(_qualifies(self._row(anchor=["Novig"]),
                                   "2026-11-21"))  # single book
        self.assertTrue(_qualifies(
            self._row(anchor=["Pinnacle", "Novig"]), "2026-11-21"))
        self.assertTrue(_is_sharp_anchored(
            self._row(kind="game", anchor=["Pinnacle (no-vig)"])))

    def test_load_flagged_today_date_reset(self):
        import json as _json
        import tempfile
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import build_board
        et = ZoneInfo("America/New_York")
        now = datetime(2026, 11, 21, 10, 0, tzinfo=et)
        old = ["2026-11-20|G|P|Points|Over|11.5"]
        cases = [
            # Yesterday's snapshot: reset to [].
            ({"snapshotAt": "2026-11-20T22:00:00-05:00",
              "flaggedToday": old}, []),
            # Today's snapshot: keep the list.
            ({"snapshotAt": "2026-11-21T09:45:00-05:00",
              "flaggedToday": old}, old),
            # Missing flaggedToday field: [].
            ({"snapshotAt": "2026-11-21T09:45:00-05:00"}, []),
            # flaggedToday not a list: [].
            ({"snapshotAt": "2026-11-21T09:45:00-05:00",
              "flaggedToday": "nope"}, []),
        ]
        orig = build_board._board_path
        try:
            for board, expected in cases:
                with tempfile.NamedTemporaryFile(
                        "w", suffix=".json", delete=False) as f:
                    _json.dump(board, f)
                    path = f.name
                build_board._board_path = lambda p=path: p
                self.assertEqual(_load_flagged_today(now), expected)
                os.unlink(path)
            # Missing file -> [].
            build_board._board_path = lambda: \
                "/tmp/definitely-not-a-board-xyz.json"
            self.assertEqual(_load_flagged_today(now), [])
            # Corrupt JSON -> [].
            with tempfile.NamedTemporaryFile(
                    "w", suffix=".json", delete=False) as f:
                f.write("{not json")
                path = f.name
            build_board._board_path = lambda p=path: p
            self.assertEqual(_load_flagged_today(now), [])
            os.unlink(path)
        finally:
            build_board._board_path = orig

    def test_skipped_tick_leaves_board_untouched(self):
        # Adaptive skip: a fresh snapshot means skip_if_not_due
        # is True and build() never runs, so board.json bytes
        # (including flaggedToday) are untouched.
        import json as _json
        import tempfile
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        import build_board
        et = ZoneInfo("America/New_York")
        now = datetime(2026, 11, 21, 10, 0, tzinfo=et)
        board = {"snapshotAt": (now - timedelta(minutes=3)).isoformat(),
                 "rows": [{"game": "A @ B",
                           "gameDate": "2026-11-21"}],
                 "flaggedToday": ["2026-11-21|A @ B|P|Points|Over|11.5"]}
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as f:
            _json.dump(board, f)
            path = f.name
        orig = build_board._board_path
        try:
            build_board._board_path = lambda: path
            with open(path, "rb") as f:
                before = f.read()
            self.assertTrue(build_board.skip_if_not_due(now))
            with open(path, "rb") as f:
                after = f.read()
            self.assertEqual(before, after)
        finally:
            build_board._board_path = orig
            os.unlink(path)


class TestLastTipoff(unittest.TestCase):
    def _write_board(self, board):
        import json as _json
        import tempfile
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as f:
            _json.dump(board, f)
            return f.name

    def test_tier_interval(self):
        # 5 min always (Dec 2 2026, George — Hobby upgrade removed
        # the free-tier reason for the old 10-min busy-slate cadence).
        from build_board import _tier_interval
        self.assertEqual(_tier_interval(12), 5)
        self.assertEqual(_tier_interval(9), 5)
        self.assertEqual(_tier_interval(5), 5)
        self.assertEqual(_tier_interval(4), 5)
        self.assertEqual(_tier_interval(0), 5)

    def test_last_tipoff_today(self):
        import os
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import build_board
        et = ZoneInfo("America/New_York")
        now = datetime(2026, 11, 27, 12, 0, tzinfo=et)
        tip = datetime(2026, 11, 27, 21, 30, tzinfo=et)
        cases = [
            # Today's tip-off: returned.
            ({"lastTipoff": tip.isoformat()}, tip),
            # Yesterday's tip-off: ignored.
            ({"lastTipoff": "2026-11-26T21:30:00-05:00"}, None),
            # Missing field: None.
            ({}, None),
            # Unparseable value: None.
            ({"lastTipoff": "not a time"}, None),
        ]
        orig = build_board._board_path
        try:
            for board, expected in cases:
                path = self._write_board(board)
                build_board._board_path = lambda p=path: p
                self.assertEqual(
                    build_board._last_tipoff_today(now), expected)
                os.unlink(path)
            # Corrupt JSON -> None.
            import tempfile
            with tempfile.NamedTemporaryFile(
                    "w", suffix=".json", delete=False) as f:
                f.write("{not json")
                path = f.name
            build_board._board_path = lambda: path
            self.assertIsNone(build_board._last_tipoff_today(now))
            os.unlink(path)
        finally:
            build_board._board_path = orig

    def test_skip_slack(self):
        # 1-min slack (Nov 28, 2026): the trigger grid + write
        # latency otherwise stretches the cadence. 5-min tier always
        # (Dec 2 2026): a snapshot 4.5 min old is due, 3 min old is
        # still skipped; older snapshots are always due.
        import os
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        import build_board
        et = ZoneInfo("America/New_York")
        now = datetime(2026, 11, 28, 12, 0, tzinfo=et)

        def board(n_games, age_min):
            rows = [{"game": f"Team{i} @ Team{i+1}",
                     "gameDate": "2026-11-28"} for i in range(n_games)]
            return {"snapshotAt":
                    (now - timedelta(minutes=age_min)).isoformat(),
                    "rows": rows}

        orig = build_board._board_path
        try:
            for n_games, age_min, expected in [
                    (5, 9.5, False), (5, 8, False),
                    (4, 4.5, False), (4, 3, True)]:
                path = self._write_board(board(n_games, age_min))
                build_board._board_path = lambda p=path: p
                self.assertEqual(
                    build_board.skip_if_not_due(now), expected,
                    f"{n_games} games, {age_min} min old")
                os.unlink(path)
        finally:
            build_board._board_path = orig

    def test_past_last_tipoff(self):
        import os
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import build_board
        et = ZoneInfo("America/New_York")
        tip = datetime(2026, 11, 27, 21, 30, tzinfo=et)
        path = self._write_board({"lastTipoff": tip.isoformat()})
        orig = build_board._board_path
        try:
            build_board._board_path = lambda: path
            # Before the tip: still due.
            self.assertFalse(build_board._past_last_tipoff(
                datetime(2026, 11, 27, 21, 0, tzinfo=et)))
            # At/after the tip: past it.
            self.assertTrue(build_board._past_last_tipoff(tip))
            self.assertTrue(build_board._past_last_tipoff(
                datetime(2026, 11, 27, 22, 0, tzinfo=et)))
        finally:
            build_board._board_path = orig
            os.unlink(path)
        # No tip-off stored: never past it.
        build_board._board_path = lambda: \
            "/tmp/definitely-not-a-board-xyz.json"
        try:
            self.assertFalse(build_board._past_last_tipoff(
                datetime(2026, 11, 27, 22, 0, tzinfo=et)))
        finally:
            build_board._board_path = orig


class TestFinalClear(unittest.TestCase):
    def _write_board(self, board):
        import json as _json
        import tempfile
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as f:
            _json.dump(board, f)
            return f.name

    def _read_board(self, path):
        import json as _json
        with open(path, encoding="utf-8") as f:
            return _json.load(f)

    def test_clear_writes_empty_board_keeping_flagged(self):
        import os
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import build_board
        et = ZoneInfo("America/New_York")
        now = datetime(2026, 11, 27, 21, 50, tzinfo=et)
        tip = datetime(2026, 11, 27, 21, 45, tzinfo=et)
        board = {
            "snapshotAt": datetime(
                2026, 11, 27, 21, 35, tzinfo=et).isoformat(),
            "lastTipoff": tip.isoformat(),
            "flaggedToday": ["2026-11-27|G|P|Points|Over|10.5"],
            "rows": [{"game": "G", "bestEv": 3.0}],
            "rowCount": 1,
        }
        path = self._write_board(board)
        orig = build_board._board_path
        try:
            build_board._board_path = lambda: path
            self.assertTrue(build_board._past_last_tipoff(now))
            self.assertTrue(build_board._write_final_clear(now))
            cleared = self._read_board(path)
            self.assertEqual(cleared["rows"], [])
            self.assertEqual(cleared["rowCount"], 0)
            self.assertEqual(cleared["flaggedToday"],
                             ["2026-11-27|G|P|Points|Over|10.5"])
            self.assertEqual(cleared["lastTipoff"], tip.isoformat())
            self.assertEqual(cleared["snapshotAt"], now.isoformat())
            # Second run: already empty, nothing written.
            self.assertFalse(build_board._write_final_clear(now))
            self.assertEqual(self._read_board(path), cleared)
        finally:
            build_board._board_path = orig
            os.unlink(path)

    def test_clear_noop_when_board_missing_or_corrupt(self):
        import os
        import tempfile
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import build_board
        et = ZoneInfo("America/New_York")
        now = datetime(2026, 11, 27, 21, 50, tzinfo=et)
        orig = build_board._board_path
        try:
            build_board._board_path = lambda: \
                "/tmp/definitely-not-a-board-xyz.json"
            self.assertFalse(build_board._write_final_clear(now))
            with tempfile.NamedTemporaryFile(
                    "w", suffix=".json", delete=False) as f:
                f.write("{not json")
                path = f.name
            build_board._board_path = lambda: path
            self.assertFalse(build_board._write_final_clear(now))
            os.unlink(path)
        finally:
            build_board._board_path = orig

    def test_clear_drops_yesterdays_flagged_and_tipoff(self):
        import os
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import build_board
        et = ZoneInfo("America/New_York")
        now = datetime(2026, 11, 27, 21, 50, tzinfo=et)
        board = {
            "snapshotAt": datetime(
                2026, 11, 26, 21, 35, tzinfo=et).isoformat(),
            "lastTipoff": "2026-11-26T21:30:00-05:00",
            "flaggedToday": ["2026-11-26|G|P|Points|Over|10.5"],
            "rows": [{"game": "G", "bestEv": 3.0}],
            "rowCount": 1,
        }
        path = self._write_board(board)
        orig = build_board._board_path
        try:
            build_board._board_path = lambda: path
            self.assertTrue(build_board._write_final_clear(now))
            cleared = self._read_board(path)
            self.assertEqual(cleared["rows"], [])
            self.assertEqual(cleared["flaggedToday"], [])
            self.assertNotIn("lastTipoff", cleared)
        finally:
            build_board._board_path = orig
            os.unlink(path)


class TestOneSide(unittest.TestCase):
    def _row(self, **kw):
        r = {"game": "Boston Celtics @ Sacramento Kings",
             "gameDate": "2026-11-21", "kind": "prop",
             "player": "Zach LaVine", "market": "Rebounds",
             "side": "Under", "line": 2.5, "bestEv": 4.69,
             "anchor": ["Novig", "BetRivers"]}
        r.update(kw)
        return r

    def _pipeline(self, rows, old):
        # The build() order: suppress within this snapshot,
        # then flips for the kept rows vs the OLD list.
        _apply_one_side(rows, old, "2026-11-21")
        return _apply_flips(rows, old, "2026-11-21")

    def test_both_sides_keep_higher_suppress_lower(self):
        rows = [self._row(side="Over", bestEv=5.0),
                self._row(side="Under", bestEv=3.0)]
        new = self._pipeline(rows, [])
        over, under = rows
        self.assertFalse(over.get("suppressed"))
        self.assertTrue(under.get("suppressed"))
        # Suppressed side is not recorded; kept side is.
        self.assertEqual(new, [line_key(over)])
        # Suppressed row is still emitted with its EV intact.
        self.assertEqual(under["bestEv"], 3.0)
        self.assertEqual(len(rows), 2)

    def test_tie_prefers_side_already_flagged(self):
        # Both sides at +4.0%; the Under flagged this morning,
        # so the Under stays kept and the Over is suppressed.
        old = [line_key(self._row(side="Under", bestEv=4.0))]
        rows = [self._row(side="Over", bestEv=4.0),
                self._row(side="Under", bestEv=4.0)]
        new = self._pipeline(rows, old)
        over, under = rows
        self.assertTrue(over.get("suppressed"))
        self.assertFalse(under.get("suppressed"))
        self.assertEqual(new, [old[0]])

    def test_tie_neither_flagged_keeps_first_in_order(self):
        rows = [self._row(side="Over", bestEv=4.0),
                self._row(side="Under", bestEv=4.0)]
        new = self._pipeline(rows, [])
        over, under = rows
        self.assertFalse(over.get("suppressed"))
        self.assertTrue(under.get("suppressed"))
        self.assertEqual(new, [line_key(over)])
        # Reversed input order: the Under (now first) is kept.
        rows = [self._row(side="Under", bestEv=4.0),
                self._row(side="Over", bestEv=4.0)]
        new = self._pipeline(rows, [])
        under, over = rows
        self.assertFalse(under.get("suppressed"))
        self.assertTrue(over.get("suppressed"))
        self.assertEqual(new, [line_key(under)])

    def test_only_one_side_qualifies_no_suppression(self):
        rows = [self._row(side="Over", bestEv=5.0),
                self._row(side="Under", bestEv=1.0)]
        new = self._pipeline(rows, [])
        self.assertFalse(any(r.get("suppressed") for r in rows))
        self.assertEqual(new, [line_key(rows[0])])

    def test_neither_qualifies_nothing_happens(self):
        rows = [self._row(side="Over", bestEv=1.0),
                self._row(side="Under", bestEv=1.5)]
        new = self._pipeline(rows, [])
        self.assertFalse(any(r.get("suppressed") for r in rows))
        self.assertFalse(any(r.get("flip") for r in rows))
        self.assertEqual(new, [])

    def test_game_rows_unaffected(self):
        # Two moneyline sides of the same game both qualify —
        # game rows are out of scope and never suppressed.
        rows = [self._row(kind="game", player=None,
                          market="moneyline",
                          side="Boston Celtics ML", line=None,
                          bestEv=3.4, anchor=["Pinnacle (no-vig)"]),
                self._row(kind="game", player=None,
                          market="moneyline",
                          side="Sacramento Kings ML", line=None,
                          bestEv=2.8, anchor=["Pinnacle (no-vig)"])]
        new = self._pipeline(rows, [])
        self.assertFalse(any(r.get("suppressed") for r in rows))
        self.assertEqual(len(new), 2)

    def test_flip_still_fires_for_kept_side(self):
        # Under flagged in the morning; in the evening both
        # sides qualify and Over is higher, so Over is kept and
        # gets flip=true (Under is in old flaggedToday).
        old = [line_key(self._row(side="Under", bestEv=3.0))]
        rows = [self._row(side="Over", bestEv=5.0),
                self._row(side="Under", bestEv=3.0)]
        new = self._pipeline(rows, old)
        over, under = rows
        self.assertTrue(under.get("suppressed"))
        self.assertFalse(under.get("flip"))
        self.assertTrue(over.get("flip"))
        self.assertEqual(over.get("flipSide"), "Under")
        self.assertEqual(sorted(new), sorted([old[0], line_key(over)]))

    def test_old_side_still_higher_no_flip_no_flag(self):
        # Under flagged in the morning and is still higher in
        # the evening: Under stays kept, Over is suppressed,
        # and nothing flips.
        old = [line_key(self._row(side="Under", bestEv=5.0))]
        rows = [self._row(side="Over", bestEv=3.0),
                self._row(side="Under", bestEv=5.0)]
        new = self._pipeline(rows, old)
        over, under = rows
        self.assertTrue(over.get("suppressed"))
        self.assertFalse(under.get("suppressed"))
        self.assertFalse(under.get("flip"))
        self.assertFalse(over.get("flip"))
        self.assertEqual(new, [old[0]])


class TestNHL(unittest.TestCase):
    """NHL board (Dec 2 2026, George): standard O/U props + game
    lines, same model as NBA, no alt lines. The fetcher is
    parameterised by sport key; the NBA defaults are unchanged."""

    def _book(self, key, markets):
        return {"key": key, "markets": markets}

    def _prop_market(self, key, player, line, over, under,
                     line_type="main"):
        return {"key": key, "line_type": line_type, "outcomes": [
            {"name": "Over", "description": player,
             "point": line, "price": over},
            {"name": "Under", "description": player,
             "point": line, "price": under}]}

    def test_nhl_sport_config(self):
        from fetch_propline import SPORT_CONFIG, PROP_MARKETS
        nhl = SPORT_CONFIG["hockey_nhl"]
        self.assertEqual(nhl["prop_markets"],
                         ("player_points", "player_assists",
                          "player_goals", "player_shots_on_goal",
                          "goalie_saves"))
        self.assertEqual(nhl["prop_display"]["player_goals"], "Goals")
        self.assertEqual(nhl["prop_display"]["player_shots_on_goal"],
                         "Shots on Goal")
        self.assertEqual(nhl["prop_display"]["goalie_saves"],
                         "Goalie Saves")
        # NBA defaults are unchanged.
        self.assertEqual(PROP_MARKETS,
                         ("player_points", "player_rebounds",
                          "player_assists", "player_threes"))
        self.assertEqual(
            SPORT_CONFIG["basketball_nba"]["prop_display"]["player_threes"],
            "Threes")

    def test_nhl_parse_props(self):
        from fetch_propline import parse_props
        payload = {"bookmakers": [
            self._book("draftkings", [
                self._prop_market("player_goals", "Auston Matthews",
                                  0.5, -150, 120),
                self._prop_market("player_shots_on_goal",
                                  "Auston Matthews", 3.5, -110, -110),
                self._prop_market("goalie_saves", "Ilya Samsonov",
                                  24.5, -115, -105)]),
            self._book("novig", [
                self._prop_market("player_goals", "Auston Matthews",
                                  0.5, -145, 125),
                self._prop_market("player_shots_on_goal",
                                  "Auston Matthews", 3.5, -105, -115),
                self._prop_market("goalie_saves", "Ilya Samsonov",
                                  24.5, -110, -110)]),
            self._book("pinnacle", [
                self._prop_market("player_goals", "Auston Matthews",
                                  0.5, -155, 125)])]}
        rows = parse_props(payload, "Toronto @ Montreal",
                           sport="hockey_nhl")
        self.assertEqual(len(rows), 3)
        by_market = {r["market"]: r for r in rows}
        self.assertEqual(by_market["Goals"]["line"], 0.5)
        self.assertEqual(by_market["Goals"]["dk_over"], -150)
        self.assertEqual(by_market["Goals"]["nv_over"], -145)
        self.assertEqual(by_market["Goals"]["pn_under"], 125)
        self.assertEqual(by_market["Shots on Goal"]["line"], 3.5)
        self.assertEqual(by_market["Goalie Saves"]["line"], 24.5)
        # NBA markets are not NHL markets: the same payload parsed
        # as NBA yields no rows (no NBA prop market keys present).
        self.assertEqual(
            parse_props(payload, "Toronto @ Montreal"), [])

    def test_nhl_alt_markets_excluded(self):
        # Alt/milestone markets (2+ goals, 1+ points) are never
        # main-board props, even though the feed carries them.
        # The alt rows below carry a point and Over/Under sides,
        # so the market-key filter is the only thing excluding them.
        from fetch_propline import parse_props
        payload = {"bookmakers": [
            self._book("draftkings", [
                self._prop_market("player_goals_2plus",
                                  "Auston Matthews", 2, -110, -110),
                self._prop_market("player_points_1plus",
                                  "Auston Matthews", 1, -110, -110),
                self._prop_market("player_goals", "Auston Matthews",
                                  0.5, -150, 120)])]}
        rows = parse_props(payload, "Toronto @ Montreal",
                           sport="hockey_nhl")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["market"], "Goals")

    def test_nhl_parse_game_lines(self):
        # Puck line is +/-1.5; alternate spreads/totals and team
        # totals are excluded, same as NBA.
        from fetch_propline import parse_game_lines

        def ou(name, point, price):
            return {"name": name, "side": None,
                    "point": point, "price": price}

        def side(name, side, point, price):
            return {"name": name, "side": side,
                    "point": point, "price": price}

        payload = {"bookmakers": [
            {"key": "pinnacle", "markets": [
                {"key": "h2h", "line_type": "main", "outcomes": [
                    side("Toronto Maple Leafs", "away", None, 105),
                    side("Montreal Canadiens", "home", None, -125)]},
                {"key": "spreads", "line_type": "main", "outcomes": [
                    side("Toronto Maple Leafs", "away", 1.5, -200),
                    side("Montreal Canadiens", "home", -1.5, 170)]},
                {"key": "spreads", "line_type": "alternate",
                 "outcomes": [
                    side("Toronto Maple Leafs", "away", 2.5, -350),
                    side("Montreal Canadiens", "home", -2.5, 280)]},
                {"key": "totals", "line_type": "main", "team": None,
                 "outcomes": [ou("Over", 6.5, -110),
                              ou("Under", 6.5, -110)]},
                {"key": "totals", "line_type": "main",
                 "team": "Toronto Maple Leafs", "outcomes": [
                    ou("Over", 3.5, 130), ou("Under", 3.5, -160)]}]},
            {"key": "draftkings", "markets": [
                {"key": "h2h", "line_type": "main", "outcomes": [
                    side("Toronto Maple Leafs", "away", None, 100),
                    side("Montreal Canadiens", "home", None, -120)]},
                {"key": "spreads", "line_type": "main", "outcomes": [
                    side("Toronto Maple Leafs", "away", 1.5, -195),
                    side("Montreal Canadiens", "home", -1.5, 165)]},
                {"key": "totals", "line_type": "main", "team": None,
                 "outcomes": [ou("Over", 6.5, -105),
                              ou("Under", 6.5, -115)]}]}]}
        rows = parse_game_lines(payload, "Toronto @ Montreal")
        self.assertEqual(len(rows), 6)
        by_key = {(r["market"], r["side"]): r for r in rows}
        self.assertEqual(
            by_key[("spread", "Montreal Canadiens -1.5")][
                "pinnacle_american"], 170)
        self.assertEqual(
            by_key[("spread", "Toronto Maple Leafs +1.5")][
                "draftkings_american"], -195)
        self.assertEqual(
            by_key[("total", "Over 6.5")]["pinnacle_handicap"], 6.5)
        # No alternate-spread or team-total rows.
        self.assertFalse(any("2.5" in r["side"] and r["market"] == "spread"
                             for r in rows))
        self.assertFalse(any(r["market"] == "total"
                             and r["side"] in ("Over 3.5", "Under 3.5")
                             for r in rows))

    def test_nhl_flagged_today_section(self):
        # _load_flagged_today reads the nhl section when asked,
        # and the NBA top level is unaffected.
        import json as _json
        import os
        import tempfile
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import build_board
        et = ZoneInfo("America/New_York")
        now = datetime(2026, 12, 2, 18, 0, tzinfo=et)
        board = {
            "snapshotAt": "2026-12-02T18:00:00-05:00",
            "flaggedToday": ["2026-12-02|NBA Game|X|Points|Over|10.5"],
            "nhl": {
                "snapshotAt": "2026-12-02T18:00:00-05:00",
                "flaggedToday":
                    ["2026-12-02|NHL Game|Y|Goals|Over|0.5"],
            },
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                        delete=False) as f:
            _json.dump(board, f)
            path = f.name
        orig = build_board._board_path
        try:
            build_board._board_path = lambda: path
            self.assertEqual(build_board._load_flagged_today(now),
                             ["2026-12-02|NBA Game|X|Points|Over|10.5"])
            self.assertEqual(
                build_board._load_flagged_today(now, section="nhl"),
                ["2026-12-02|NHL Game|Y|Goals|Over|0.5"])
        finally:
            build_board._board_path = orig
            os.unlink(path)

    def test_last_tipoff_uses_later_sport(self):
        # The run's last-tip-off gate is the later of the two
        # sports' tip-offs, so a late NHL game keeps the refresh
        # alive past the NBA cutoff.
        import json as _json
        import os
        import tempfile
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import build_board
        et = ZoneInfo("America/New_York")
        now = datetime(2026, 12, 2, 18, 0, tzinfo=et)
        nba_tip = datetime(2026, 12, 2, 21, 30, tzinfo=et)
        nhl_tip = datetime(2026, 12, 2, 22, 30, tzinfo=et)
        board = {
            "lastTipoff": nba_tip.isoformat(),
            "nhl": {"lastTipoff": nhl_tip.isoformat()},
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                        delete=False) as f:
            _json.dump(board, f)
            path = f.name
        orig = build_board._board_path
        try:
            build_board._board_path = lambda: path
            self.assertEqual(build_board._last_tipoff_today(now),
                             nhl_tip)
            # NBA-only board: the NBA tip-off governs.
            with tempfile.NamedTemporaryFile(
                    "w", suffix=".json", delete=False) as f2:
                _json.dump({"lastTipoff": nba_tip.isoformat()}, f2)
                path2 = f2.name
            build_board._board_path = lambda: path2
            self.assertEqual(build_board._last_tipoff_today(now),
                             nba_tip)
            os.unlink(path2)
        finally:
            build_board._board_path = orig
            os.unlink(path)


def _tag_matches(filters, tags):
    """Evaluate a OneSignal tag-filter list against one subscriber's
    tags (a dict; missing key = untagged). Supports the operators
    this module generates (=, OR). Used to pin the default-NONE
    audience: only the sport's own tag set to "true" matches."""
    result = None
    pending_op = "AND"
    for f in filters:
        if "operator" in f:
            pending_op = f["operator"]
            continue
        if f.get("field") == "tag" and f.get("relation") == "=":
            val = (tags.get(f.get("key")) == f.get("value"))
        elif f.get("field") == "tag" and f.get("relation") == "not_exists":
            val = (f.get("key") not in tags)
        elif f.get("field") == "tag" and f.get("relation") == "exists":
            val = (f.get("key") in tags)
        else:
            val = False
        if result is None:
            result = val
        elif pending_op == "OR":
            result = result or val
        else:
            result = result and val
        pending_op = "AND"
    return bool(result)


class TestPerSportPushAudience(unittest.TestCase):
    """Per-sport push preferences (Dec 2 2026, George): two
    independent Settings toggles (NBA, NHL), one boolean OneSignal
    tag each ("notify_nba" / "notify_nhl" = "true"/"false").
    Default = NONE: both toggles off (no tag, or "false") means no
    push for either sport."""

    def test_nba_filter_matches_only_notify_nba_true(self):
        import send_push_alerts as spa
        filters = spa.sport_filters("nba")
        self.assertFalse(_tag_matches(filters, {}))  # default NONE
        self.assertTrue(_tag_matches(filters, {"notify_nba": "true"}))
        self.assertFalse(_tag_matches(filters, {"notify_nba": "false"}))
        self.assertFalse(_tag_matches(filters, {"notify_nhl": "true"}))
        self.assertTrue(_tag_matches(
            filters, {"notify_nba": "true", "notify_nhl": "true"}))
        self.assertTrue(_tag_matches(
            filters, {"notify_nba": "true", "notify_nhl": "false"}))

    def test_nhl_filter_matches_only_notify_nhl_true(self):
        import send_push_alerts as spa
        filters = spa.sport_filters("nhl")
        self.assertFalse(_tag_matches(filters, {}))  # default NONE
        self.assertFalse(_tag_matches(filters, {"notify_nba": "true"}))
        self.assertTrue(_tag_matches(filters, {"notify_nhl": "true"}))
        self.assertFalse(_tag_matches(filters, {"notify_nhl": "false"}))
        self.assertTrue(_tag_matches(
            filters, {"notify_nba": "true", "notify_nhl": "true"}))
        self.assertFalse(_tag_matches(
            filters, {"notify_nba": "true", "notify_nhl": "false"}))

    def test_audience_filter_off_is_todays_behavior(self):
        import send_push_alerts as spa
        self.assertEqual(spa.audience_for("nba", filter_enabled=False),
                         (["Active Subscriptions"], None))
        self.assertEqual(spa.audience_for("nhl", filter_enabled=False),
                         (["Active Subscriptions"], None))

    def test_audience_filter_on_uses_tag_filters(self):
        import send_push_alerts as spa
        self.assertEqual(spa.audience_for("nba", filter_enabled=True),
                         (["Active Subscriptions"], spa.sport_filters("nba")))
        self.assertEqual(spa.audience_for("nhl", filter_enabled=True),
                         (["Active Subscriptions"], spa.sport_filters("nhl")))

    def test_send_push_body_has_no_filters_when_flag_off(self):
        # Flag flipped ON Dec 3 2026 (George confirmed his NBA toggle):
        # the default body now carries the tag filters. Temporarily
        # setting it False still produces the old no-filter body.
        import send_push_alerts as spa
        import json as _json
        captured = {}
        real_urlopen = spa.urllib.request.urlopen

        class _FakeResp:
            def __init__(self, payload):
                self._payload = payload

            def read(self):
                return _json.dumps(self._payload).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=None):
            captured["body"] = _json.loads(req.data.decode("utf-8"))
            return _FakeResp({"id": "notif-1", "recipients": 2})

        try:
            self.assertTrue(spa.SPORT_FILTER_ENABLED)
            spa.urllib.request.urlopen = fake_urlopen
            result = spa.send_push("app", "key", ["line"], "20261202-1800",
                                   sport="nba")
            self.assertEqual(result["id"], "notif-1")
            # OneSignal ignores included_segments when filters are
            # set (and will error on it) — filters only, no segments.
            self.assertNotIn("included_segments", captured["body"])
            self.assertEqual(captured["body"]["filters"],
                             spa.sport_filters("nba"))
            # Flag off: the same call carries segments, no filters.
            spa.SPORT_FILTER_ENABLED = False
            try:
                spa.send_push("app", "key", ["line"], "20261202-1800",
                              sport="nba")
            finally:
                spa.SPORT_FILTER_ENABLED = True
            self.assertNotIn("filters", captured["body"])
            self.assertEqual(captured["body"]["included_segments"],
                             ["Active Subscriptions"])
        finally:
            spa.urllib.request.urlopen = real_urlopen
            spa.SPORT_FILTER_ENABLED = True


class TestNhlPushGate(unittest.TestCase):
    """NHL pushes (Dec 2 2026): built, same slice rules as NBA,
    but gated OFF while the paper trial runs. prepare() must never
    write nhl push state or put NHL alerts in the payload while
    the gate is off."""

    def _row(self, game="Tampa Bay Lightning @ Montreal Canadiens",
             player="Alex Newhook", market="Shots on Goal", side="Under",
             line=1.5, dk=-130, fd=None, best_ev=2.8, fair=0.5813):
        return {"gameDate": "2026-12-02", "game": game, "kind": "prop",
                "player": player, "market": market, "side": side,
                "line": line, "dk": dk, "fd": fd, "bestBook": "DraftKings",
                "bestEv": best_ev, "fairProb": fair,
                "anchor": ["Novig", "ProphetX"], "suppressed": False,
                "flip": False, "flipSide": None,
                "dkLink": None, "fdLink": None}

    def _board(self, rows, flagged, pushed=None, nhl_rows=None,
               nhl_flagged=None, nhl_pushed=None):
        b = {"snapshotAt": "2026-12-02T17:45:16-05:00",
             "rows": rows, "flaggedToday": flagged,
             "pushedToday": pushed or []}
        nhl = {"snapshotAt": "2026-12-02T17:45:16-05:00",
               "rows": nhl_rows if nhl_rows is not None else [],
               "flaggedToday": nhl_flagged or []}
        if nhl_pushed is not None:
            nhl["pushedToday"] = nhl_pushed
        b["nhl"] = nhl
        return b

    def _key(self, r):
        import send_push_alerts as spa
        return spa.line_key(r)

    def test_nhl_diff_first_flag(self):
        import send_push_alerts as spa
        r = self._row(best_ev=6.0, fair=0.60)
        k = self._key(r)
        prev = self._board([], [], nhl_rows=[], nhl_flagged=[])
        new = self._board([], [], nhl_rows=[r], nhl_flagged=[k])
        alerts, _records, keys, stats = spa.compute_alerts(
            prev["nhl"], new["nhl"], "2026-12-02")
        self.assertEqual(len(alerts), 1)
        self.assertEqual(keys, [k])
        self.assertEqual(stats["firstFlagAlerts"], 1)

    def test_nhl_diff_crossed(self):
        import send_push_alerts as spa
        old = self._row(best_ev=3.0, fair=0.53)
        new_r = self._row(best_ev=11.0, fair=0.62)
        k = self._key(new_r)
        prev = self._board([], [], nhl_rows=[old], nhl_flagged=[k])
        new = self._board([], [], nhl_rows=[new_r], nhl_flagged=[k])
        alerts, _records, keys, stats = spa.compute_alerts(
            prev["nhl"], new["nhl"], "2026-12-02")
        self.assertEqual(len(alerts), 1)
        self.assertEqual(stats["crossedAlerts"], 1)

    def test_nhl_diff_crossed_below_strict_bar_never_alerts(self):
        # Dec 6 2026: crossed lines need fairProb >= 0.60 AND bestEv >=
        # 10.0. A line that crosses into the normal slice (0.60 / +6%)
        # but not the strict bar must not alert.
        import send_push_alerts as spa
        old = self._row(best_ev=3.0, fair=0.53)
        new_r = self._row(best_ev=6.0, fair=0.60)
        k = self._key(new_r)
        prev = self._board([], [], nhl_rows=[old], nhl_flagged=[k])
        new = self._board([], [], nhl_rows=[new_r], nhl_flagged=[k])
        alerts, _records, _keys, stats = spa.compute_alerts(
            prev["nhl"], new["nhl"], "2026-12-02")
        self.assertEqual(alerts, [])
        self.assertEqual(stats["crossedAlerts"], 0)

    def test_nhl_diff_below_slice_never_alerts(self):
        import send_push_alerts as spa
        r = self._row(best_ev=2.8, fair=0.58)
        k = self._key(r)
        prev = self._board([], [], nhl_rows=[], nhl_flagged=[])
        new = self._board([], [], nhl_rows=[r], nhl_flagged=[k])
        alerts, _records, _keys, stats = spa.compute_alerts(
            prev["nhl"], new["nhl"], "2026-12-02")
        self.assertEqual(alerts, [])
        self.assertEqual(stats["totalAlerts"], 0)

    def _live_board(self, nhl_live_keys, nhl_rows=None):
        # Dec 19 2026 board carrying nhl.liveToday (build_board
        # stamps it); rows carry the live fields too.
        rows = []
        live = {}
        for r in (nhl_rows or []):
            k = self._key(r)
            r = dict(r)
            r["gameDate"] = "2026-12-19"
            k = self._key(r)
            if k in nhl_live_keys:
                rec = {"stake": 2, "odds": r["dk"], "ev": r["bestEv"],
                       "fp": r["fairProb"], "book": "DraftKings",
                       "betLink": None,
                       "ts": "2026-12-19T17:45:00-05:00"}
                live[k] = rec
                r["live"] = True
                r["stake"] = 2
                r["liveFlagged"] = dict(rec)
            rows.append(r)
        b = {"snapshotAt": "2026-12-19T17:45:16-05:00",
             "rows": [], "flaggedToday": [], "tiersToday": {}}
        b["nhl"] = {"snapshotAt": "2026-12-19T17:45:16-05:00",
                    "rows": rows,
                    "flaggedToday": [self._key(r) for r in rows],
                    "liveToday": live}
        return b

    def test_prepare_nhl_live_pushes_only_live_lines(self):
        # NHL live (Dec 19 2026): prepare pushes newly live
        # lineKeys only; a non-live NHL line never pushes.
        import send_push_alerts as spa
        import json as _json
        import tempfile
        live_r = self._row(best_ev=6.0, fair=0.60)
        paper_r = self._row(player="Other Skater", best_ev=6.0,
                            fair=0.60)
        live_r["gameDate"] = "2026-12-19"
        lk = self._key(live_r)
        prev = self._live_board(set(), nhl_rows=[])
        new = self._live_board({lk}, nhl_rows=[live_r, paper_r])
        self.assertTrue(spa.NHL_PUSH_ENABLED)
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                        delete=False) as f:
            _json.dump(prev, f)
            prev_path = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                        delete=False) as f:
            _json.dump(new, f)
            new_path = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                        delete=False) as f:
            payload_path = f.name
        try:
            rc = spa.prepare(prev_path, new_path, payload_path)
            self.assertEqual(rc, 0)
            with open(payload_path, encoding="utf-8") as f:
                payload = _json.load(f)
            self.assertEqual(len(payload["nhl_live_pushes"]), 1)
            p = payload["nhl_live_pushes"][0]
            self.assertEqual(p["title"], "NHL \u00b7 $2")
            self.assertEqual(p["lineKey"], lk)
            self.assertIn("sport=nhl", p["url"])
            self.assertTrue(payload["nhl_batch_id"].endswith("-nhl"))
            with open(new_path, encoding="utf-8") as f:
                written = _json.load(f)
            self.assertIn(lk, written["nhl"]["pushedToday"])
            self.assertEqual(len(written["nhl"]["recentPushes"]), 1)
            rec = written["nhl"]["recentPushes"][0]["alerts"][0]
            self.assertEqual(rec["tier"], "NHL")
            self.assertEqual(rec["stake"], 2)
        finally:
            os.unlink(prev_path)
            os.unlink(new_path)
            os.unlink(payload_path)

    def test_prepare_nhl_gate_off_writes_no_nhl_push_state(self):
        import send_push_alerts as spa
        import json as _json
        import tempfile
        live_r = self._row(best_ev=6.0, fair=0.60)
        live_r["gameDate"] = "2026-12-19"
        lk = self._key(live_r)
        prev = self._live_board(set(), nhl_rows=[])
        new = self._live_board({lk}, nhl_rows=[live_r])
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                        delete=False) as f:
            _json.dump(prev, f)
            prev_path = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                        delete=False) as f:
            _json.dump(new, f)
            new_path = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                        delete=False) as f:
            payload_path = f.name
        try:
            spa.NHL_PUSH_ENABLED = False
            try:
                rc = spa.prepare(prev_path, new_path, payload_path)
            finally:
                spa.NHL_PUSH_ENABLED = True
            self.assertEqual(rc, 0)
            with open(payload_path, encoding="utf-8") as f:
                payload = _json.load(f)
            self.assertEqual(payload["nhl_live_pushes"], [])
            self.assertIsNone(payload["nhl_batch_id"])
            with open(new_path, encoding="utf-8") as f:
                written = _json.load(f)
            self.assertNotIn("pushedToday", written["nhl"])
            self.assertNotIn("recentPushes", written["nhl"])
        finally:
            os.unlink(prev_path)
            os.unlink(new_path)
            os.unlink(payload_path)

    def test_dry_run_reports_audience_and_sends_nothing(self):
        import send_push_alerts as spa
        import json as _json
        import tempfile
        import io
        from contextlib import redirect_stdout
        nba_r = self._row(game="Team A @ Team B", player="P",
                          market="Rebounds", side="Under", line=10.5,
                          dk=-110, best_ev=9.0, fair=0.62)
        nba_r["gameDate"] = "2026-12-19"
        nk = self._key(nba_r)
        nba_r["tier"] = "A"
        nba_r["stake"] = 5
        nba_r["tierFlagged"] = {"odds": -110, "ev": 9.0, "fp": 0.62,
                                "book": "DraftKings",
                                "betLink": None,
                                "ts": "2026-12-19T13:00:00-05:00"}
        nhl_r = self._row(best_ev=6.0, fair=0.60)
        nhl_r["gameDate"] = "2026-12-19"
        hk = self._key(nhl_r)
        prev = {"snapshotAt": "2026-12-19T17:40:16-05:00",
                "rows": [], "flaggedToday": [], "tiersToday": {},
                "nhl": {"snapshotAt": "2026-12-19T17:40:16-05:00",
                        "rows": [], "flaggedToday": [],
                        "liveToday": {}}}
        new = {"snapshotAt": "2026-12-19T17:45:16-05:00",
               "rows": [nba_r], "flaggedToday": [nk],
               "tiersToday": {nk: {"tier": "A", "stake": 5,
                                   "odds": -110, "ev": 9.0,
                                   "fp": 0.62,
                                   "book": "DraftKings",
                                   "betLink": None,
                                   "ts": "2026-12-19T13:00:00-05:00"}},
               "nhl": self._live_board({hk},
                                       nhl_rows=[nhl_r])["nhl"]}
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                        delete=False) as f:
            _json.dump(prev, f)
            prev_path = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                        delete=False) as f:
            _json.dump(new, f)
            new_path = f.name
        try:
            before_prev = open(prev_path, encoding="utf-8").read()
            before_new = open(new_path, encoding="utf-8").read()
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = spa.dry_run(prev_path, new_path)
            self.assertEqual(rc, 0)
            out = _json.loads(buf.getvalue())
            # Flag flipped ON Dec 3 2026 (George confirmed his NBA
            # toggle): dry run now reports the filter as enabled and
            # the NBA audience carries the tag filter. NHL pushes
            # went live Dec 19 2026 (live subset only).
            self.assertTrue(out["sport_filter_enabled"])
            self.assertTrue(out["nhl_push_enabled"])
            self.assertEqual(out["nba"]["push_count"], 1)
            self.assertEqual(out["nba"]["pushes"][0]["title"],
                             "A \u00b7 $5")
            self.assertTrue(out["nba"]["would_send"])
            self.assertEqual(out["nba"]["filters"],
                             spa.sport_filters("nba"))
            self.assertEqual(out["nhl"]["push_count"], 1)
            self.assertTrue(out["nhl"]["would_send"])
            # The filter the flag WOULD apply is the default-none one.
            self.assertFalse(_tag_matches(
                out["nba"]["filters_if_enabled"], {}))
            self.assertTrue(_tag_matches(
                out["nba"]["filters_if_enabled"], {"notify_nba": "true"}))
            self.assertFalse(_tag_matches(
                out["nhl"]["filters_if_enabled"], {"notify_nba": "true"}))
            # Dry run writes nothing.
            self.assertEqual(open(prev_path, encoding="utf-8").read(),
                             before_prev)
            self.assertEqual(open(new_path, encoding="utf-8").read(),
                             before_new)
        finally:
            os.unlink(prev_path)
            os.unlink(new_path)


class TestBetLinks(unittest.TestCase):
    """_attach_bet_links: links on every prop (any EV) + game row.

    Dec 2 2026 (George): "We have links anyway so why not use
    them" — links attach to all prop rows regardless of EV and to
    all game rows (moneyline/spread/total), not just +2% props.
    A prop row that dips below +2% keeps its link via carry-forward.
    """

    GAME = "New York Knicks @ Milwaukee Bucks"

    def setUp(self):
        import build_board as bb
        self.bb = bb
        self.orig_best = bb.best_line_links
        self.orig_prev = bb._load_prev_links
        self.orig_budget = bb.budget_ok
        self.orig_log = bb._log_calls
        self.fetched = []
        bb._load_prev_links = lambda now_et, section=None, upcoming=False: {}
        bb.budget_ok = lambda ds, n: True
        bb._log_calls = lambda ds, n, note="": None
        bb.best_line_links = self._stub_links

    def tearDown(self):
        bb = self.bb
        bb.best_line_links = self.orig_best
        bb._load_prev_links = self.orig_prev
        bb.budget_ok = self.orig_budget
        bb._log_calls = self.orig_log

    def _stub_links(self, eid, counter, sport="basketball_nba"):
        self.fetched.append(eid)
        prop_links = {
            ("Josh Hart", "player_assists", 4.5, "Under",
             "draftkings"): "https://dk/prop",
            ("Josh Hart", "player_assists", 4.5, "Under",
             "fanduel"): "https://fd/prop",
        }
        game_links = {
            ("moneyline", "New York Knicks", "draftkings"): {
                None: "https://dk/ml"},
            ("moneyline", "New York Knicks", "fanduel"): {
                None: "https://fd/ml"},
            ("spread", "Milwaukee Bucks", "draftkings"): {
                4.5: "https://dk/spr"},
            ("spread", "Milwaukee Bucks", "fanduel"): {
                4.5: "https://fd/spr"},
            ("total", "Over", "draftkings"): {
                221.5: "https://dk/tot"},
            ("total", "Over", "fanduel"): {
                221.5: "https://fd/tot"},
        }
        return prop_links, game_links

    def _events(self):
        return [{"away_team": "New York Knicks",
                 "home_team": "Milwaukee Bucks", "id": 99}]

    def _prop_row(self, best_ev=1.5):
        return {"game": self.GAME, "gameDate": "2026-12-02",
                "kind": "prop", "player": "Josh Hart",
                "market": "Assists", "side": "Under", "line": 4.5,
                "bestEv": best_ev, "suppressed": False}

    def _game_row(self, market, side, line):
        return {"game": self.GAME, "gameDate": "2026-12-02",
                "kind": "game", "player": None, "market": market,
                "side": side, "line": line, "bestEv": -2.7}

    def _attach(self, rows):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now_et = datetime.now(ZoneInfo("America/New_York"))
        return _attach_bet_links(rows, self._events(), [0],
                                 "2026-12-02", now_et)

    def test_prop_below_2pct_gets_link(self):
        row = self._prop_row(best_ev=1.5)
        calls, with_link = self._attach([row])
        self.assertEqual(calls, 1)
        self.assertEqual(row.get("dkLink"), "https://dk/prop")
        self.assertEqual(row.get("fdLink"), "https://fd/prop")
        self.assertEqual(with_link, 1)

    def test_game_rows_get_links(self):
        rows = [self._game_row("moneyline", "New York Knicks ML", None),
                self._game_row("spread", "Milwaukee Bucks +4.5", None),
                self._game_row("total", "Over 221.5", 221.5)]
        calls, with_link = self._attach(rows)
        # One /best-line call for the event covers props + games.
        self.assertEqual(calls, 1)
        self.assertEqual(rows[0].get("dkLink"), "https://dk/ml")
        self.assertEqual(rows[0].get("fdLink"), "https://fd/ml")
        self.assertEqual(rows[1].get("dkLink"), "https://dk/spr")
        self.assertEqual(rows[1].get("fdLink"), "https://fd/spr")
        self.assertEqual(rows[2].get("dkLink"), "https://dk/tot")
        self.assertEqual(rows[2].get("fdLink"), "https://fd/tot")
        self.assertEqual(with_link, 3)

    def test_game_book_link_closest_main_line(self):
        # Pinnacle's line often differs from the books' main line
        # by 0.5 (Pinnacle spread -6.0 vs the books' -6.5; Pinnacle
        # total 228.0 vs the books' 227.5). The link must be the
        # book's closest MAIN line — and for totals that must be
        # the game total, never a team total (110+ points away).
        game_links = {
            ("spread", "Atlanta Hawks", "draftkings"): {
                -6.5: "https://dk/spr-6.5"},
            ("spread", "Atlanta Hawks", "fanduel"): {
                -6.5: "https://fd/spr-6.5"},
            ("total", "Over", "draftkings"): {
                227.5: "https://dk/tot-227.5",
                116.5: "https://dk/team-116.5"},
            ("total", "Over", "fanduel"): {
                227.5: "https://fd/tot-227.5",
                116.5: "https://fd/team-116.5"},
        }
        spr = {"market": "spread", "side": "Atlanta Hawks -6.0"}
        self.assertEqual(
            _game_book_link(game_links, spr, "draftkings"),
            "https://dk/spr-6.5")
        self.assertEqual(
            _game_book_link(game_links, spr, "fanduel"),
            "https://fd/spr-6.5")
        tot = {"market": "total", "side": "Over 228.0", "line": 228.0}
        self.assertEqual(
            _game_book_link(game_links, tot, "draftkings"),
            "https://dk/tot-227.5")
        self.assertEqual(
            _game_book_link(game_links, tot, "fanduel"),
            "https://fd/tot-227.5")
        # Too far away matches nothing (not a team total).
        far = {"market": "total", "side": "Over 250.0", "line": 250.0}
        self.assertIsNone(_game_book_link(game_links, far, "draftkings"))

    def test_game_book_link_nhl_short_names(self):
        # NHL /best-line keys game sides by SHORT team names
        # ("Pittsburgh", "St. Louis") while the board uses full
        # names ("Pittsburgh Penguins", "St. Louis Blues").
        # A unique prefix match links them; an ambiguous one links
        # nothing.
        game_links = {
            ("moneyline", "Pittsburgh", "draftkings"): {
                None: "https://dk/nhl-ml-pit"},
            ("moneyline", "St. Louis", "draftkings"): {
                None: "https://dk/nhl-ml-stl"},
            ("spread", "St. Louis", "draftkings"): {
                -1.5: "https://dk/nhl-spr-stl"},
            ("spread", "Pittsburgh", "draftkings"): {
                1.5: "https://dk/nhl-spr-pit"},
        }
        ml = {"market": "moneyline", "side": "Pittsburgh Penguins ML"}
        self.assertEqual(
            _game_book_link(game_links, ml, "draftkings"),
            "https://dk/nhl-ml-pit")
        spr = {"market": "spread", "side": "St. Louis Blues -1.5"}
        self.assertEqual(
            _game_book_link(game_links, spr, "draftkings"),
            "https://dk/nhl-spr-stl")
        # Ambiguous prefix (both keys prefix-match) -> no link.
        amb = dict(game_links)
        amb[("moneyline", "Pittsbur", "draftkings")] = {
            None: "https://dk/ambiguous"}
        self.assertIsNone(_game_book_link(amb, ml, "draftkings"))

    def test_prop_dips_below_2pct_keeps_link(self):
        # Josh Hart at +8.9% got a link; now at +1.5% the link
        # must survive via carry-forward — no re-fetch needed.
        row = self._prop_row(best_ev=1.5)
        key = line_key(row)
        self.bb._load_prev_links = (
            lambda now_et, section=None, upcoming=False: {key: ("https://dk/prev",
                                                 "https://fd/prev")})
        calls, with_link = self._attach([row])
        self.assertEqual(calls, 0)
        self.assertEqual(self.fetched, [])
        self.assertEqual(row.get("dkLink"), "https://dk/prev")
        self.assertEqual(row.get("fdLink"), "https://fd/prev")
        self.assertEqual(with_link, 1)

    def test_one_sided_link_refills_missing_book(self):
        # Dec 17 2026: a row fetched before FanDuel posted its
        # price kept its DK link via carry-forward; a missing-BOTH
        # fetch gate then excluded it forever, so the FD link
        # never attached (Byfield/Vejmelka/Coronato legs rendered
        # unclickable in the Parlay Lab). A priced book missing
        # its link must trigger a refill.
        row = self._prop_row()
        row["dk"] = -110
        row["fd"] = -115
        key = line_key(row)
        self.bb._load_prev_links = (
            lambda now_et, section=None, upcoming=False: {key: ("https://dk/prev",
                                                 None)})
        calls, with_link = self._attach([row])
        self.assertEqual(calls, 1)
        self.assertEqual(row.get("fdLink"), "https://fd/prop")
        self.assertTrue(row.get("dkLink"))
        self.assertEqual(with_link, 1)

    def test_unpriced_book_needs_no_refill(self):
        # DK link carried forward, FD does not price the row:
        # no fetch is owed for the unpriced book.
        row = self._prop_row()
        row["dk"] = -110
        row["fd"] = None
        key = line_key(row)
        self.bb._load_prev_links = (
            lambda now_et, section=None, upcoming=False: {key: ("https://dk/prev",
                                                 None)})
        calls, with_link = self._attach([row])
        self.assertEqual(calls, 0)
        self.assertEqual(self.fetched, [])
        self.assertEqual(row.get("dkLink"), "https://dk/prev")
        self.assertIsNone(row.get("fdLink"))

    def test_suffixed_player_name_falls_back(self):
        # Board disambiguation suffix ("Sebastian Aho (CAR)") is
        # absent from /best-line descriptions; the per-event fetch
        # makes the bare name unambiguous.
        def nhl_stub(eid, counter, sport="hockey_nhl"):
            self.fetched.append(eid)
            return ({("Sebastian Aho", "player_shots_on_goal", 2.5,
                      "Over", "draftkings"): "https://dk/aho",
                     ("Sebastian Aho", "player_shots_on_goal", 2.5,
                      "Over", "fanduel"): "https://fd/aho"}, {})
        self.bb.best_line_links = nhl_stub
        row = {"game": "Carolina Hurricanes @ Utah Mammoth",
               "gameDate": "2026-12-17", "kind": "prop",
               "player": "Sebastian Aho (CAR)",
               "market": "Shots on Goal", "side": "Over",
               "line": 2.5, "dk": 120, "fd": 115,
               "suppressed": False}
        events = [{"away_team": "Carolina Hurricanes",
                   "home_team": "Utah Mammoth", "id": 7}]
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now_et = datetime.now(ZoneInfo("America/New_York"))
        calls, with_link = _attach_bet_links(
            [row], events, [0], "2026-12-17", now_et,
            sport="hockey_nhl")
        self.assertEqual(calls, 1)
        self.assertEqual(row.get("dkLink"), "https://dk/aho")
        self.assertEqual(row.get("fdLink"), "https://fd/aho")
        self.assertEqual(with_link, 1)

    def test_game_book_link_nickname_and_mirror(self):
        # NHL game links broke Dec 13-15 2026 with no local code
        # change; matching must tolerate nickname-only side keys
        # and a spread line whose signed point mirrors the
        # underdog's board point.
        game_links = {
            ("moneyline", "Penguins", "fanduel"): {
                None: "https://fd/nhl-ml-pit"},
            ("moneyline", "Kings", "fanduel"): {
                None: "https://fd/nhl-ml-la"},
            ("spread", "Maple Leafs", "draftkings"): {
                -1.5: "https://dk/nhl-spr-tor"},
        }
        ml = {"market": "moneyline",
              "side": "Pittsburgh Penguins ML"}
        self.assertEqual(
            _game_book_link(game_links, ml, "fanduel"),
            "https://fd/nhl-ml-pit")
        spr = {"market": "spread",
               "side": "Toronto Maple Leafs +1.5"}
        self.assertEqual(
            _game_book_link(game_links, spr, "draftkings"),
            "https://dk/nhl-spr-tor")

    def test_game_link_key(self):
        self.assertEqual(
            _game_link_key({"market": "moneyline",
                            "side": "New York Knicks ML"}),
            ("moneyline", "New York Knicks", None))
        # Team name containing a number parses correctly.
        self.assertEqual(
            _game_link_key({"market": "spread",
                            "side": "Philadelphia 76ers +11.5"}),
            ("spread", "Philadelphia 76ers", 11.5))
        self.assertEqual(
            _game_link_key({"market": "spread",
                            "side": "Los Angeles Clippers -3.5"}),
            ("spread", "Los Angeles Clippers", -3.5))
        self.assertEqual(
            _game_link_key({"market": "total", "side": "Over 221.5",
                            "line": 221.5}),
            ("total", "Over", 221.5))
        self.assertEqual(
            _game_link_key({"market": "total", "side": "Under 228.5",
                            "line": 228.5}),
            ("total", "Under", 228.5))
        self.assertIsNone(_game_link_key({"market": "moneyline",
                                          "side": "No ML here"}))
        self.assertIsNone(_game_link_key({"market": "other",
                                          "side": "Over 221.5",
                                          "line": 221.5}))


class TestBulkFetch(unittest.TestCase):
    """Bulk odds fetch (Dec 18 2026): one call per sport.

    Bulk returns every upcoming event; fetch_bulk filters to
    today's ET slate (future + live dropped) and keys payloads
    by event id. On bulk failure (after one retry) fetch_sport
    falls back to the per-event path.
    """

    def setUp(self):
        import fetch_propline as fp
        self.fp = fp
        self.orig_get = fp._get_json
        self.calls = []

    def tearDown(self):
        self.fp._get_json = self.orig_get

    def _event(self, eid, days_ahead=0, live=False):
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        tip = (datetime.now(et) + timedelta(days=days_ahead)).replace(
            hour=20, minute=0, second=0, microsecond=0)
        return {
            "id": eid, "live": live,
            "away_team": "New York Knicks",
            "home_team": "Milwaukee Bucks",
            "commence_time": tip.astimezone(
                ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "bookmakers": [{
                "key": "draftkings", "title": "DraftKings",
                "markets": [{
                    "key": "player_points", "line_type": "main",
                    "outcomes": [
                        {"name": "Over", "description": "Josh Hart",
                         "point": 11.5, "price": -110},
                        {"name": "Under", "description": "Josh Hart",
                         "point": 11.5, "price": -110}]}]}]}

    def _stub_bulk(self, payload):
        def fake_get(path, params, counter):
            self.calls.append(path)
            counter[0] += 1
            return payload
        self.fp._get_json = fake_get

    def test_bulk_filters_future_and_live(self):
        self._stub_bulk([self._event(1), self._event(2, days_ahead=1),
                         self._event(3, live=True)])
        counter = [0]
        events, payloads = self.fp.fetch_bulk(counter)
        self.assertEqual([ev["id"] for ev in events], [1])
        self.assertEqual(sorted(payloads), [1])
        self.assertEqual(counter[0], 1)  # one bulk call total

    def test_bulk_payload_parses_like_per_event(self):
        self._stub_bulk([self._event(1)])
        counter = [0]
        game_rows, prop_rows, n = self.fp.fetch_all(counter)
        self.assertEqual(n, 1)
        self.assertEqual(len(prop_rows), 1)
        self.assertEqual(prop_rows[0]["player"], "Josh Hart")
        self.assertEqual(counter[0], 1)

    def test_bulk_zero_game_day_is_usable(self):
        # Events exist but none today: a real 0-game day, no
        # fallback (per-event would confirm the same 0).
        self._stub_bulk([self._event(9, days_ahead=2)])
        counter = [0]
        events, payloads, used_bulk = self.fp.fetch_sport(counter)
        self.assertTrue(used_bulk)
        self.assertEqual(events, [])
        self.assertEqual(payloads, {})

    def test_bulk_failure_falls_back_to_per_event(self):
        ev = self._event(7)

        def fake_get(path, params, counter):
            self.calls.append(path)
            counter[0] += 1
            if path == "/sports/basketball_nba/odds":
                raise RuntimeError(f"PropLine request failed: "
                                   f"{path} -> HTTP 503")
            if path.endswith("/events"):
                return [ev]
            return ev  # per-event odds payload

        self.fp._get_json = fake_get
        counter = [0]
        game_rows, prop_rows, n = self.fp.fetch_all(counter)
        self.assertEqual(n, 1)
        self.assertEqual(len(prop_rows), 1)
        # bulk tried twice (one retry), then events + 1 odds call
        self.assertEqual(self.calls.count(
            "/sports/basketball_nba/odds"), 2)
        self.assertEqual(counter[0], 4)

    def test_bulk_empty_payload_falls_back(self):
        ev = self._event(8)

        def fake_get(path, params, counter):
            self.calls.append(path)
            counter[0] += 1
            if path.endswith("/odds") and "/events/" not in path:
                return []
            if path.endswith("/events"):
                return [ev]
            return ev

        self.fp._get_json = fake_get
        counter = [0]
        events, payloads, used_bulk = self.fp.fetch_sport(counter)
        self.assertFalse(used_bulk)
        self.assertIsNone(payloads)
        self.assertEqual([e["id"] for e in events], [8])


class TestNFL(unittest.TestCase):
    """NFL paper board (Dec 18 2026): config, upcoming-window
    flagging, section pruning, recorder rule, tracker grading.
    NFL is paper-only; NFL keys must never enter the NBA files.
    """

    def _row(self, game_date="2026-12-24", ev=6.0, anchor=("Pinnacle",
                                                          "Novig")):
        return {"kind": "prop", "gameDate": game_date,
                "game": "Denver Broncos @ Kansas City Chiefs",
                "player": "Patrick Mahomes",
                "market": "Passing Yards", "side": "Over",
                "line": 249.5, "bestEv": ev, "fairProb": 0.62,
                "bestBook": "DraftKings", "dk": -110, "fd": -115,
                "anchor": list(anchor)}

    def test_nfl_config_markets(self):
        import fetch_propline as fp
        cfg = fp.SPORT_CONFIG["football_nfl"]
        self.assertEqual(cfg["prop_display"], {
            "player_pass_yds": "Passing Yards",
            "player_rush_yds": "Rushing Yards",
            "player_reception_yds": "Receiving Yards",
            "player_receptions": "Receptions",
            "player_pass_tds": "Pass Touchdowns"})
        self.assertEqual(set(cfg["prop_markets"]),
                         set(cfg["prop_display"]))

    def test_bulk_window_keeps_upcoming_days(self):
        import fetch_propline as fp
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        now = datetime.now(et)

        def ev(eid, days, live=False):
            tip = (now + timedelta(days=days)).replace(
                hour=20, minute=0, second=0, microsecond=0)
            return {"id": eid, "live": live,
                    "commence_time": tip.astimezone(
                        ZoneInfo("UTC")).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"),
                    "bookmakers": []}

        events = [ev(1, 0), ev(2, 3), ev(3, 9), ev(4, 2, live=True),
                  ev(5, -1)]
        kept = [e["id"] for e in fp._filter_today(events, days_ahead=8)]
        self.assertEqual(kept, [1, 2])  # window + not live + not past
        kept0 = [e["id"] for e in fp._filter_today(events)]
        self.assertEqual(kept0, [1])

    def test_qualifies_upcoming_window(self):
        today = "2026-12-18"
        future = self._row(game_date="2026-12-24")
        self.assertTrue(_qualifies(future, today, upcoming=True))
        self.assertFalse(_qualifies(future, today))  # NBA rule: today only
        past = self._row(game_date="2026-12-17")
        self.assertFalse(_qualifies(past, today, upcoming=True))
        soft = self._row(anchor=("BetRivers",))
        self.assertFalse(_qualifies(soft, today, upcoming=True))

    def test_flagged_today_persists_across_days(self):
        import build_board as bb
        from datetime import datetime
        from zoneinfo import ZoneInfo
        orig = bb._read_board
        key_future = ("2026-12-24|Denver Broncos @ Kansas City Chiefs|"
                      "Patrick Mahomes|Passing Yards|Over|249.5")
        key_past = ("2026-12-17|Denver Broncos @ Kansas City Chiefs|"
                    "Patrick Mahomes|Passing Yards|Over|249.5")
        bb._read_board = lambda: {"nfl": {
            "snapshotAt": "2026-12-17T12:00:00-05:00",
            "flaggedToday": [key_future, key_past]}}
        try:
            now_et = datetime(2026, 12, 18, 12, 0,
                              tzinfo=ZoneInfo("America/New_York"))
            got = _load_flagged_today(now_et, section="nfl",
                                      upcoming=True)
            self.assertEqual(got, [key_future])
            # NBA rule would drop both (snapshot not dated today)
            self.assertEqual(
                _load_flagged_today(now_et, section="nfl"), [])
        finally:
            bb._read_board = orig

    def test_prune_upcoming_section(self):
        import build_board as bb
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now_et = datetime(2026, 12, 24, 21, 0,
                          tzinfo=ZoneInfo("America/New_York"))
        sec = {
            "kickoffs": {
                "Denver Broncos @ Kansas City Chiefs":
                    "2026-12-24T20:15:00-05:00",
                "Buffalo Bills @ New England Patriots":
                    "2026-12-27T13:00:00-05:00"},
            "rows": [
                self._row(),
                dict(self._row(game_date="2026-12-27"),
                     game="Buffalo Bills @ New England Patriots"),
                dict(self._row(game_date="2026-12-20"),
                     game="Old Game")],
            "flaggedToday": [
                "2026-12-27|Buffalo Bills @ New England Patriots|"
                "Josh Allen|Passing Yards|Over|249.5",
                "2026-12-20|Old Game|X|Passing Yards|Over|249.5"],
            "rowCount": 3}
        out = bb._prune_upcoming_section(sec, now_et)
        self.assertEqual([r["game"] for r in out["rows"]],
                         ["Buffalo Bills @ New England Patriots"])
        self.assertEqual(out["rowCount"], 1)
        self.assertEqual(len(out["flaggedToday"]), 1)

    def test_recorder_rule_and_key_separation(self):
        import run_nfl_recorder as rec
        today = "2026-12-18"
        self.assertTrue(rec.nfl_qualifies(self._row(), today))
        self.assertFalse(rec.nfl_qualifies(
            self._row(game_date="2026-12-17"), today))
        self.assertFalse(rec.nfl_qualifies(
            self._row(ev=1.5), today))
        suppressed = dict(self._row(), suppressed=True)
        self.assertFalse(rec.nfl_qualifies(suppressed, today))
        self.assertFalse(rec.nfl_qualifies(
            self._row(anchor=("BetRivers", "Fanatics")), today))
        game = {"kind": "game", "gameDate": "2026-12-24",
                "game": "Denver Broncos @ Kansas City Chiefs",
                "player": "", "market": "moneyline",
                "side": "Kansas City Chiefs ML", "line": None,
                "bestEv": 4.0, "anchor": ["Pinnacle (no-vig)"]}
        self.assertTrue(rec.nfl_qualifies(game, today))
        game_bad = dict(game, anchor=["Novig"])
        self.assertFalse(rec.nfl_qualifies(game_bad, today))

    def test_tracker_grading(self):
        import nfl_results_tracker as tr
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now_et = datetime(2026, 12, 28, 9, 0,
                          tzinfo=ZoneInfo("America/New_York"))
        score_ev = {
            "id": 123, "home_team": "Kansas City Chiefs",
            "away_team": "Denver Broncos",
            "home_score": 27, "away_score": 20,
            "commence_time": "2026-12-25T01:15:00Z"}
        results = {"bookmakers": [{"key": "draftkings", "markets": [{
            "key": "player_pass_yds", "outcomes": [
                {"name": "Over", "description": "Patrick Mahomes",
                 "point": 249.5, "actual_value": 275.0,
                 "resolution": "won"}]}]}]}
        parsed = {"gameDate": "2026-12-24",
                  "game": "Denver Broncos @ Kansas City Chiefs",
                  "player": "Patrick Mahomes",
                  "market": "Passing Yards", "side": "Over",
                  "line": 249.5}
        status, detail, actual = tr.grade_line(
            parsed, score_ev, results, now_et)
        self.assertEqual(status, "won")
        self.assertEqual(actual, 275.0)
        under = dict(parsed, side="Under")
        self.assertEqual(tr.grade_line(under, score_ev, results,
                                       now_et)[0], "lost")
        # integer line push
        tds = dict(parsed, market="Pass Touchdowns", line=2.0)
        results2 = {"bookmakers": [{"key": "draftkings", "markets": [{
            "key": "player_pass_tds", "outcomes": [
                {"name": "Over", "description": "Patrick Mahomes",
                 "point": 2.0, "actual_value": 2.0,
                 "resolution": "push"}]}]}]}
        self.assertEqual(tr.grade_line(tds, score_ev, results2,
                                       now_et)[0], "push")
        # no actual >24h after kickoff -> void; before -> pending
        dnp = dict(parsed, player="Nobody")
        self.assertEqual(tr.grade_line(dnp, score_ev, results,
                                       now_et)[0], "void")
        early = datetime(2026, 12, 25, 9, 0,
                         tzinfo=ZoneInfo("America/New_York"))
        self.assertEqual(tr.grade_line(dnp, score_ev, results,
                                       early)[0], "pending")
        # game line via scores
        ml = {"gameDate": "2026-12-24",
              "game": "Denver Broncos @ Kansas City Chiefs",
              "player": "", "market": "moneyline",
              "side": "Kansas City Chiefs ML", "line": None}
        self.assertEqual(tr.grade_line(ml, score_ev, None,
                                       now_et)[0], "won")
        # not final -> pending
        live = dict(score_ev, home_score=None)
        self.assertEqual(tr.grade_line(parsed, live, results,
                                       now_et)[0], "pending")

    def test_tracker_match_and_candidate_slice(self):
        import nfl_results_tracker as tr
        events = [{"id": 123, "home_team": "Kansas City Chiefs",
                   "away_team": "Denver Broncos",
                   "commence_time": "2026-12-25T01:15:00Z",
                   "home_score": 27, "away_score": 20}]
        # 01:15Z Dec 25 = 20:15 ET Dec 24
        ev = tr.match_score_event(
            "Denver Broncos @ Kansas City Chiefs", "2026-12-24",
            events)
        self.assertIsNotNone(ev)
        self.assertIsNone(tr.match_score_event(
            "Denver Broncos @ Kansas City Chiefs", "2026-12-25",
            events))
        records = {
            "k1": {"market": "Passing Yards", "status": "won",
                   "fairProb": 0.62, "bestEv": 6.0, "bestOdds": -110},
            "k2": {"market": "Passing Yards", "status": "lost",
                   "fairProb": 0.57, "bestEv": 6.0, "bestOdds": -110},
            "k3": {"market": "Receptions", "status": "won",
                   "fairProb": 0.57, "bestEv": 9.0, "bestOdds": 100}}
        cs = tr.candidate_slice(records)
        # tiered: k1 (60/5) + k3 (55-60/8); k2 fails EV>=8
        self.assertEqual(cs["tiered"]["lines"], 2)
        self.assertEqual(cs["tiered"]["wins"], 2)
        # old 55/5 keeps all three
        self.assertEqual(cs["old_55_5"]["lines"], 3)
        self.assertEqual(
            cs["tiered_by_market"]["Passing Yards"]["lines"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
