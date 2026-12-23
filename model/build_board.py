#!/usr/bin/env python3
"""Build the public Sharp Lines board (board.json) from PropLine.

Runs in GitHub Actions (see .github/workflows/refresh.yml) every
15 minutes. Produces board.json in the exact slim format the
public page consumes (same as slim_board.py output), plus the
daily PropLine call counter in requests_log.jsonl.

Rules (same model as the Sharp Lines Dashboard):
  * Game lines: DraftKings + FanDuel vs the Pinnacle no-vig
    fair price, at the SAME line/handicap only. A >= 0.5
    handicap difference flags the book "line-differs", EV None.
  * Props: straight main over/under lines only (no alt lines,
    no GemFinder). Anchor = consensus no-vig fair price across
    the OTHER books at the same line, sharp books
    (BookMaker, Circa, Kalshi, Polymarket, Novig) double
    weighted. BetMGM, BetRivers and Fanatics are fallback-only:
    dropped from the anchor whenever 2+ sharp books price the
    line, kept only to reach the 2-book minimum when sharp
    coverage is thin (see props.py). A prop row's +EV flag
    comes from its BEST book; "+EV >=2%" only ever appears on
    a sharp anchor.
  * Alert threshold +2% EV. No bet links anywhere.
  * Window: 08:00 ET until the day's last tip-off (stored in
    board.json's lastTipoff by each full refresh, read back with
    zero API calls), and never past 23:00 ET. Outside the window
    the run exits quietly (status SKIPPED), no API calls. When
    there is no lastTipoff for today yet (first run of the day,
    a 0-row snapshot), the window ends at 23:00 ET. Once the
    last game has tipped there are no pre-game lines left to
    flag. Caveat: lastTipoff is the SCHEDULED tip from the feed,
    so a delayed game can leave its lines open past the cutoff.
    The first run past last tip-off writes one final empty board
    (rows=[], today's flaggedToday and lastTipoff kept) so the
    board clears completely instead of freezing on the last
    pre-tip snapshot; later runs exit quietly. Zero API calls.
  * Cadence: the trigger fires every 2 minutes (cron-job.org)
    and the model refreshes every 2 minutes, any slate size
    (Dec 23 2026, George: 2 min always — Tier A median life
    was 9.9 min at 5-min cadence with 25% capture; post-bulk
    usage Dec 19-22 was 1,210-1,597 calls/day vs the 5,000
    Hobby cap, so 2-min projects ~3,000-4,000/day. Earlier:
    5 min from Dec 2 2026 after the Hobby upgrade). The interval is read from the
    already-checked-out board.json (zero PropLine calls to
    decide). If the last snapshot
    is newer than the tier interval the run exits SKIPPED with
    no API calls and no board write. A missing snapshot, a
    snapshot from a previous day, or a 0-row snapshot is
    treated as unknown (never as "0 games") and runs a full
    refresh. The trigger may still be 15 minutes until the
    cron-job.org job is changed; until then every tick is due
    and the tier logic is harmless.
  * Flip marker: board.json carries flaggedToday, the lineKeys
    of every row that qualified (+EV >=2% on a sharp anchor)
    in any snapshot today (ET). A qualifying row whose
    OPPOSITE side already flagged earlier today (an earlier
    snapshot, never the same one) gets flip=true and flipSide
    naming that side, so the page can show a FLIPPED marker.
    Both sides can still flag — this only annotates.
  * One-side rule (props only, Nov 21 2026, George): in each
    snapshot, for each prop line (game, player, market, line),
    only the higher-bestEv side is a +EV play; the other side
    gets suppressed=true. The suppressed row still appears on
    the board with its EV intact — it is just not a +EV play,
    does not alert, and is not recorded in flaggedToday. Game
    rows are untouched. Tie on bestEv: prefer the side already
    in flaggedToday; otherwise the first row in snapshot order.
  * Budget: PropLine free tier, 1,000 requests/day. The run
    stops for the day once today's counted calls would pass
    850 (counter in requests_log.jsonl, committed each run).

  * NHL (Dec 2 2026, George): the board carries a second sport.
    board.json's top-level fields stay NBA (unchanged — the
    watcher, the push sender and the tracker all read the top
    level only), and an "nhl" key holds the same shape for
    hockey (rows, flaggedToday, lastTipoff, snapshotAt,
    snapshotLabel, rowCount, thresholdPct). NHL is standard
    over/under props (Points, Assists, Shots on Goal, Goalie
    Saves) + game lines, exactly like NBA — no alt lines. Goals
    is NOT on the board in v1: DraftKings/FanDuel post it as
    "Anytime Goalscorer" (one Yes price per player, no line, no
    Under), so the DK-governs rule drops it — an Over-only
    exception would be a v2 model change. The same anchor
    weights, gate, one-side rule, guard and +2% threshold apply.
    An NHL failure never kills the NBA board: the run keeps the
    previous NHL section and refreshes NBA normally. The run's
    last-tip-off gate uses the later of the two sports' last
    tip-offs, so a late west-coast NHL game keeps the refresh
    alive past the NBA cutoff.
  * Tiers + NHL live (Dec 19 2026, George): NBA rows tier
    A/B/C ($5/$2/$1) with a before-noon morning gate; the NHL
    live subset (Shots on Goal, fairProb >= 0.52, >= 2 sharp
    anchor books, $2) goes live with pushes. Tier/live state
    is computed once per lineKey per day and carried in
    board.json (tiersToday / nhl.liveToday) with flag values
    frozen at first tiering; rows carry tier/stake/tierFlagged
    (NBA) or live/stake/liveFlagged (NHL). See TIER_STAKES /
    _apply_tiers / _apply_nhl_live below.

The PropLine key comes ONLY from the PROPLINE_API_KEY
environment variable (the repo secret in CI). It is never
logged, never written to a file. If it is missing the run
fails loudly (exit 3) — a silent empty board is worse than
a failed run. No bets are placed anywhere in this file.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fetch_propline import (  # noqa: E402
    SPORT_CONFIG, _odds_for_event, best_line_links,
    fetch_sport, list_events, parse_game_lines, parse_props)
from poll import (  # noqa: E402
    ALERT_THRESHOLD_EV, BUDGET_CAP, BUDGET_ESTIMATE_CALLS,
    in_window, run_game_rows, run_prop_rows, today_total)
from slim_board import slim_row  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
ET = ZoneInfo("America/New_York")

# Sport -> board.json section key (None = top level, NBA).
# NFL (Dec 18 2026, George): paper-only section under "nfl",
# rolling 8-day window (props post days before kickoff);
# flagged keys and bet links persist across days until each
# game plays. NFL never pushes and never enters the NBA
# watcher's files (it reads the top level only).
SPORT_SECTION = {"basketball_nba": None, "hockey_nhl": "nhl",
                 "football_nfl": "nfl"}
NFL_WINDOW_DAYS = 8


def _board_path():
    return os.path.join(REPO_ROOT, "board.json")


def _read_board():
    """Parsed checked-out board.json, or {} when missing/corrupt."""
    try:
        with open(_board_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _section(board, section):
    """The board dict for a sport: top level for NBA (section None),
    board["nhl"] for NHL. Missing/corrupt section -> {}."""
    if section is None:
        return board if isinstance(board, dict) else {}
    sec = board.get(section) if isinstance(board, dict) else None
    return sec if isinstance(sec, dict) else {}


def _tier_interval(game_count):
    """Refresh interval (minutes) for today's game count.

    2 minutes always (Dec 23 2026, George: Tier A capture).
    The trigger fires every 2 minutes (cron-job.org); until it
    is flipped from 5, every tick is simply due.
    """
    return 2


def _last_snapshot(now_et):
    """(snapshotAt, distinct games today) from checked-out board.json.

    Returns (None, None) when there is no usable snapshot: file
    missing/unparseable, snapshotAt missing/unparseable, 0 rows,
    or no rows dated today. A 0-row snapshot is unknown, never
    "0 games" (PropLine returning zero games must not push the
    board onto the 5-minute tier).
    """
    try:
        with open(_board_path(), encoding="utf-8") as f:
            board = json.load(f)
    except (OSError, ValueError):
        return None, None
    rows = board.get("rows") or []
    if not rows:
        return None, None
    try:
        snap_at = datetime.fromisoformat(board["snapshotAt"])
    except (KeyError, ValueError, TypeError):
        return None, None
    if snap_at.tzinfo is None:
        snap_at = snap_at.replace(tzinfo=ET)
    today = now_et.strftime("%Y-%m-%d")
    games = {r.get("game") for r in rows if r.get("gameDate") == today}
    if not games:
        return None, None
    return snap_at, len(games)


def _section_tipoff(board, section, now_et):
    """One section's last tip-off (ET datetime) for today, or None.

    section None = top level (NBA); "nhl" = the NHL section.
    """
    raw = _section(board, section).get("lastTipoff")
    if not raw:
        return None
    try:
        tip = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if tip.tzinfo is None:
        tip = tip.replace(tzinfo=ET)
    tip_et = tip.astimezone(ET)
    if tip_et.date() != now_et.date():
        return None
    return tip_et


def _last_tipoff_today(now_et):
    """Last tip-off (ET datetime) from today's board snapshot.

    Stored by build() in board.json's lastTipoff field (NBA) and
    the nhl section's lastTipoff (NHL). Returns the LATER of the
    two — a late west-coast NHL game keeps the refresh alive past
    the NBA cutoff. Returns None when there is no usable value for
    today: first run of the day, a 0-row snapshot, or a missing/
    corrupt board.json. Zero API calls.
    """
    board = _read_board()
    tips = [t for t in (_section_tipoff(board, None, now_et),
                        _section_tipoff(board, "nhl", now_et))
            if t is not None]
    return max(tips) if tips else None


def _past_last_tipoff(now_et):
    """True when today's last game has already tipped off.

    Once the last game starts there are no pre-game lines left to
    flag, so the run exits after writing the final clear (see
    _write_final_clear) instead of refreshing.
    """
    tip = _last_tipoff_today(now_et)
    if tip is None:
        return False
    if now_et >= tip:
        print(f"SKIPPED: {now_et.strftime('%H:%M')} ET is past today's "
              f"last tip-off ({tip.strftime('%H:%M')} ET) — "
              f"no API calls, no refresh")
        return True
    return False


def _write_final_clear(now_et):
    """Write one final empty board once the last game has tipped.

    Past last tip-off the run exits without a refresh, which used
    to freeze the board on the last pre-tip snapshot — the last
    game's rows stayed visible all night even though the game had
    started (Nov 27, 2026: 112 Lakers @ Spurs rows stuck after
    the 21:35 ET snapshot). The clear writes rows=[] (rowCount 0)
    while keeping today's flaggedToday and lastTipoff, so the
    flagged-today count and the watcher's backfill still work.
    The NHL section is cleared the same way when present (its
    flaggedToday and lastTipoff are kept too). Zero API calls.
    Returns True when it wrote, False when there was nothing to
    clear (board already empty, or no usable board on disk) —
    later runs then exit quietly.
    """
    board = _read_board()
    if not isinstance(board.get("rows"), list) or not board["rows"]:
        return False
    flagged = _load_flagged_today(now_et)
    tip = _section_tipoff(board, None, now_et)
    out = {
        "generatedAt": datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"),
        "snapshotLabel": now_et.strftime(
            "PropLine live · %b %-d, %-I:%M %p ET"),
        "snapshotAt": now_et.isoformat(),
        "rowCount": 0,
        "thresholdPct": int(ALERT_THRESHOLD_EV),
        "flaggedToday": flagged,
        # Tier state survives the clear (Dec 19 2026): the
        # landing banner and the watcher's tier recording read
        # it after the rows are gone.
        "tiersToday": _load_today_state(now_et, None, "tiersToday"),
        "rows": [],
    }
    if tip is not None:
        out["lastTipoff"] = tip.isoformat()
    nhl = _section(board, "nhl")
    if nhl:
        nhl_flagged = _load_flagged_today(now_et, section="nhl")
        nhl_tip = _section_tipoff(board, "nhl", now_et)
        nhl_out = {
            "generatedAt": out["generatedAt"],
            "snapshotLabel": out["snapshotLabel"],
            "snapshotAt": out["snapshotAt"],
            "rowCount": 0,
            "thresholdPct": int(ALERT_THRESHOLD_EV),
            "flaggedToday": nhl_flagged,
            "liveToday": _load_today_state(now_et, "nhl",
                                           "liveToday"),
            "rows": [],
        }
        if nhl_tip is not None:
            nhl_out["lastTipoff"] = nhl_tip.isoformat()
        out["nhl"] = nhl_out
    nfl = _section(board, "nfl")
    if nfl:
        # NFL is a multi-day slate: the end-of-slate clear must
        # not blank upcoming games. Carry the section over,
        # pruned to games not yet kicked off.
        nfl_out = _prune_upcoming_section(nfl, now_et)
        nfl_out["generatedAt"] = out["generatedAt"]
        nfl_out["snapshotLabel"] = out["snapshotLabel"]
        nfl_out["snapshotAt"] = out["snapshotAt"]
        out["nfl"] = nfl_out
    with open(_board_path(), "w", encoding="utf-8") as f:
        json.dump(out, f, separators=(",", ":"))
    print(f"CLEARED: final empty board written at "
          f"{now_et.strftime('%H:%M')} ET — {len(flagged)} lines flagged "
          f"today kept, 0 rows live")
    return True


def skip_if_not_due(now_et):
    """True when this tick should be skipped (zero PropLine calls).

    The tier interval comes from the distinct games on today's
    snapshot. First run of the day, or an unknown snapshot, is
    always due.
    """
    snap_at, game_count = _last_snapshot(now_et)
    if snap_at is None:
        return False
    interval = _tier_interval(game_count)
    age_min = (now_et - snap_at).total_seconds() / 60.0
    # 1 minute of slack (Nov 28, 2026): the trigger fires on a 5-min
    # grid but the snapshot is written ~30-50s after its tick, so the
    # tick due at `interval` minutes is only ~interval - 0.8 min old
    # and would otherwise always be skipped, stretching the cadence
    # to the next grid tick (15 min on the 10-min tier).
    if age_min < interval - 1:
        print(f"SKIPPED: last snapshot "
              f"{snap_at.strftime('%H:%M')} ET is {age_min:.1f} min old; "
              f"{game_count} games today -> {interval}-min tier — "
              f"no API calls, no refresh")
        return True
    return False


def _log_path():
    return os.path.join(REPO_ROOT, "requests_log.jsonl")


def _log_calls(date_str, calls, note=""):
    with open(_log_path(), "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "date": date_str, "ts": datetime.now(ET).isoformat(),
            "calls": int(calls), "mode": "pages",
            "note": note,
        }) + "\n")


# 429 backoff (Dec 23 2026, George): PropLine rate-limited the
# board at ~1:46 PM ET on a 15-game slate at 2-min cadence
# (counted 1,189 calls vs the 4,950 stop — bulk likely debits
# per event). Every run then failed at the refresh step and
# retried 2 minutes later, hammering a limited key. On HTTP
# 429 the run now logs a backoff entry in requests_log.jsonl
# (committed each run, so it persists across runners), keeps
# the last good board, and exits 0; later runs skip with zero
# API calls until the backoff expires, then one probe run
# tries again. 30 minutes: if it is the daily cap, probes cost
# ~2 calls/hour until reset; if a rolling window, silence is
# what lets it clear.
BACKOFF_MINUTES = 30


def _backoff_until():
    """Latest 429 backoff expiry (aware datetime) or None."""
    try:
        with open(_log_path(), encoding="utf-8") as f:
            lines = f.readlines()[-200:]
    except OSError:
        return None
    until = None
    for line in lines:
        m = re.search(r"backoff_until=([0-9T:.+-]+)", line)
        if m:
            try:
                until = datetime.fromisoformat(m.group(1))
            except ValueError:
                pass
    return until


def _log_backoff(date_str):
    from datetime import timedelta
    until = (datetime.now(ET).replace(microsecond=0)
             + timedelta(minutes=BACKOFF_MINUTES))
    _log_calls(date_str, 0,
               note=f"429 rate limited; backoff_until={until.isoformat()}")
    return until


def _best_book(dk_ev, fd_ev):
    """(best_book, best_ev): better of the two EVs; DK wins ties."""
    dk = None if dk_ev in (None, "") else float(dk_ev)
    fd = None if fd_ev in (None, "") else float(fd_ev)
    if dk is None and fd is None:
        return None, None
    if fd is None or (dk is not None and dk >= fd):
        return "DraftKings", dk
    return "FanDuel", fd


def _round_american(value):
    """American odds as an int (PropLine prices are integral)."""
    if value in (None, ""):
        return None
    return int(round(float(value)))


def _game_dash_row(r, game_date):
    """One poll.py game row -> dashboard-shaped row.

    flag is the DraftKings flag (the dashboard's row flag);
    fdFlag is FanDuel's own. line is the Pinnacle handicap
    for totals only, else null (moneyline/spread carry the
    handicap in the side string).
    """
    best_book, best_ev = _best_book(r.get("ev_pct"),
                                    r.get("fanduel_ev_pct"))
    return {
        "game": r["game"],
        "gameDate": game_date,
        "kind": "game",
        "player": None,
        "market": r["market"],
        "side": r["side"],
        "line": (r.get("pinnacle_handicap")
                 if r.get("market") == "total" else None),
        "dkAmerican": _round_american(r.get("draftkings_american")),
        "fdAmerican": _round_american(r.get("fanduel_american")),
        "evPct": r.get("ev_pct"),
        "fdEvPct": r.get("fanduel_ev_pct"),
        "bestBook": best_book,
        "bestEvPct": best_ev,
        "fairProb": r.get("pinnacle_fair_prob"),
        "anchor": "pinnacle-novig",
        "droppedSoft": [],
        "flag": r.get("flag"),
    }


def _prop_dash_row(r, game_date):
    """One poll.py prop row -> dashboard-shaped row.

    flag is the DraftKings flag (sharp-gated '+EV >=2%',
    parenthetical '+EV (soft consensus — do not alert)' /
    '+EV (single-book anchor — do not alert)' on non-sharp
    anchors); fdFlag is FanDuel's own, without parenthetical.
    """
    best_book, best_ev = _best_book(r.get("ev_pct"),
                                    r.get("fanduel_ev_pct"))
    return {
        "game": r["game"],
        "gameDate": game_date,
        "kind": "prop",
        "player": r["player"],
        "market": r["market"],
        "side": r["side"],
        "line": r.get("line"),
        "dkAmerican": _round_american(r.get("draftkings_american")),
        "fdAmerican": _round_american(r.get("fanduel_american")),
        "evPct": r.get("ev_pct"),
        "fdEvPct": r.get("fanduel_ev_pct"),
        "bestBook": best_book,
        "bestEvPct": best_ev,
        "fairProb": r.get("fair_prob"),
        "anchor": r.get("anchor"),
        "anchorDisplay": r.get("anchor_display"),
        "droppedSoft": r.get("dropped_soft_books") or [],
        "flag": r.get("flag"),
    }


def _sort_key(row):
    """Best EV descending; rows with no EV go last."""
    ev = row.get("bestEvPct")
    return (ev is None, -(ev if ev is not None else 0.0))


# Sharp books for the flip / alert qualification rule (same
# 9-book set as the site's SHARP_BOOKS and the watcher).
SHARP_BOOKS = frozenset({
    "pinnacle", "novig", "prophetx", "betonline", "bookmaker",
    "circa", "kalshi", "polymarket", "sporttrade",
})


def _line_str(line):
    """Line as it appears in a watcher lineKey: whole numbers
    without a decimal (3, not 3.0), .5 lines as-is, null -> ''."""
    if line is None or line == "":
        return ""
    f = float(line)
    if f == int(f):
        return str(int(f))
    return str(f)


def line_key(row):
    """Watcher lineKey for a slim row:
    {gameDate}|{game}|{player}|{market}|{side}|{line}."""
    return "|".join([
        str(row.get("gameDate") or ""),
        str(row.get("game") or ""),
        str(row.get("player") or ""),
        str(row.get("market") or ""),
        str(row.get("side") or ""),
        _line_str(row.get("line")),
    ])


def _is_sharp_anchored(row):
    """Same sharp-anchor rule as the alerts and the site's +EV
    plays filter: game rows are Pinnacle-anchored; prop rows
    need 2+ anchor books with at least 1 sharp book."""
    anchor = row.get("anchor") or []
    if row.get("kind") == "game":
        return anchor == ["Pinnacle (no-vig)"]
    if len(anchor) < 2:
        return False
    return any(str(b).lower() in SHARP_BOOKS for b in anchor)


def _qualifies(row, date_str, upcoming=False):
    """A row counts as flagged when it clears the alert
    threshold on a sharp anchor. NBA/NHL: dated today (ET).
    NFL (upcoming=True): dated today or later — its slate is
    a rolling multi-day window, and a line flags the first
    snapshot it qualifies, days before kickoff."""
    gd = row.get("gameDate") or ""
    if upcoming:
        if gd < date_str:
            return False
    elif gd != date_str:
        return False
    ev = row.get("bestEv")
    if ev is None:
        return False
    try:
        ev = float(ev)
    except (TypeError, ValueError):
        return False
    return ev >= ALERT_THRESHOLD_EV and _is_sharp_anchored(row)


def _load_flagged_today(now_et, section=None, upcoming=False):
    """lineKeys flagged in earlier snapshots (ET).

    Read from the checked-out board.json's flaggedToday (top level
    for NBA, the "nhl"/"nfl" section otherwise), but only when
    that section's snapshot is dated today; a missing file,
    corrupt JSON, a previous-day snapshot, or a non-list
    flaggedToday all mean []. A 0-row snapshot keeps its
    flaggedToday — an empty board is no data, not a reset.
    NFL (upcoming=True): flagged keys persist across days until
    their game plays — return keys dated today or later from
    the previous section regardless of its snapshot date.
    """
    sec = _section(_read_board(), section)
    flagged = sec.get("flaggedToday") or []
    if not isinstance(flagged, list):
        return []
    keys = [k for k in flagged if isinstance(k, str)]
    today = now_et.strftime("%Y-%m-%d")
    if upcoming:
        return [k for k in keys if k.split("|", 1)[0] >= today]
    try:
        snap_at = datetime.fromisoformat(sec["snapshotAt"])
    except (KeyError, ValueError, TypeError):
        return []
    if snap_at.tzinfo is not None:
        snap_at = snap_at.astimezone(ET)
    else:
        snap_at = snap_at.replace(tzinfo=ET)
    if snap_at.strftime("%Y-%m-%d") != today:
        return []
    return keys


def _apply_flips(rows, old_flagged, date_str, upcoming=False):
    """Mark flip rows and return the new flaggedToday list.

    A qualifying row is a flip when the OPPOSITE side of the
    same line already flagged earlier today — i.e. a key in
    the OLD flaggedToday list (never this snapshot's own keys)
    with the same date|game|player|market|line and a different
    side. flipSide names the side that flagged earlier. Both
    sides can still flag; this only annotates. Suppressed rows
    (one-side rule) are skipped — they neither flip nor enter
    flaggedToday. Returns the new flaggedToday: old union this
    snapshot's qualifying (and kept) keys.
    """
    by_line = {}
    for key in old_flagged:
        parts = key.split("|")
        if len(parts) != 6:
            continue
        by_line.setdefault(tuple(parts[:4] + [parts[5]]), set()).add(parts[4])
    new_keys = set()
    for row in rows:
        if not _qualifies(row, date_str, upcoming=upcoming):
            continue
        if row.get("suppressed"):
            continue
        key = line_key(row)
        new_keys.add(key)
        parts = key.split("|")
        others = (by_line.get(tuple(parts[:4] + [parts[5]]), set())
                  - {parts[4]})
        if others:
            row["flip"] = True
            row["flipSide"] = sorted(others)[0]
    return sorted(set(old_flagged) | new_keys)


def _apply_one_side(rows, old_flagged, date_str, upcoming=False):
    """Per-snapshot one-side rule (props only, Nov 21 2026).

    Group qualifying prop rows by (game, player, market, line).
    When both Over and Under qualify in the same snapshot, keep
    only the higher-bestEv side and mark the other
    suppressed=True. The suppressed row still appears on the
    board with its EV intact — it is just not a +EV play, does
    not alert, and is not recorded in flaggedToday. Game rows
    are untouched. Tie on bestEv: prefer the side already in
    old flaggedToday (continuity); if neither is, keep the
    first row in snapshot order.
    """
    old_set = set(old_flagged)
    groups = {}
    order = []
    for i, row in enumerate(rows):
        if row.get("kind") != "prop":
            continue
        if not _qualifies(row, date_str, upcoming=upcoming):
            continue
        group_key = (row.get("gameDate"), row.get("game"),
                     row.get("player"), row.get("market"),
                     _line_str(row.get("line")))
        if group_key not in groups:
            groups[group_key] = []
            order.append(group_key)
        groups[group_key].append((i, row))
    for group_key in order:
        members = groups[group_key]
        if len(members) == 1:
            continue
        members.sort(key=lambda item: (
            -float(item[1].get("bestEv")),
            0 if line_key(item[1]) in old_set else 1,
            item[0]))
        for _i, row in members[1:]:
            row["suppressed"] = True


# ------------------------------------------------------------------
# Tier system (Dec 19 2026, George — ROI/reliability analysis on
# 3,925 settled lines). NBA live only. A line tiers ONCE, at the
# first refresh where it meets a tier bar AND the morning gate
# passes; tier + flag values are frozen in board.json's
# tiersToday (carried forward like flaggedToday) and stamped on
# the row (tier, stake, tierFlagged). No tier-upgrade re-pushes;
# a moved line number is a new lineKey and may tier fresh.
#
#   A ($5): fairProb >= 0.60 AND EV >= 8%
#   B ($2): (60+/EV5 or 55-60/EV8) AND NOT (Points AND fp < 0.60)
#   C ($1): EV >= 5% AND fp NOT in [0.50, 0.55)
#           AND NOT (Points AND fp < 0.60)
#   Precedence A > B > C.
#
# Morning gate (ET before 12:00): overnight sharp prices are
# stale at the 8 AM open (morning 55-60 slice ran -23.1% ROI;
# morning 60+/EV5-8 -29.8%), so before noon only the A bar
# tiers (as A) and dog lines (fp < 0.50, EV >= 5%, not
# Points<60; morning dogs ran +9.9%) tier as C. Everything else
# waits and tiers at/after noon on its then-current values.
# Points at 55-60% ran -12.3% ROI (Points 60+ was +14.5%), hence
# the market exclusion. Effective 2026-12-19.
TIER_STAKES = {"A": 5, "B": 2, "C": 1}
TIER_EFFECTIVE_DATE = "2026-12-19"

# NHL live subset (Dec 19 2026, George): Shots on Goal,
# fairProb >= 0.52, >= 2 sharp books in the anchor (sharp =
# pricing weight >= 2, props.py SHARP_BOOKS), $2 flat, pushes
# on. Evidence: 142 paper lines, +17.9% ROI, gap +7.9pt
# (z=+1.92); Dec 13-17 +14.0%. NO morning gate (morning NHL
# candidate ran +14.7% ROI — opposite of NBA). Non-live NHL
# lines stay paper. Effective 2026-12-19.
NHL_LIVE_STAKE = 2
NHL_LIVE_EFFECTIVE_DATE = "2026-12-19"
NHL_LIVE_MARKET = "Shots on Goal"
NHL_LIVE_FP_FLOOR = 0.52
NHL_LIVE_MIN_SHARP = 2


def _fp_ev(row):
    try:
        fp = float(row.get("fairProb"))
    except (TypeError, ValueError):
        return None, None
    try:
        ev = float(row.get("bestEv"))
    except (TypeError, ValueError):
        return None, None
    return fp, ev


def _points_below_60(row, fp):
    return row.get("market") == "Points" and fp < 0.60


def tier_for_row(row, now_et):
    """NBA tier ("A"/"B"/"C") for a qualifying row, or None.

    Applies the morning gate when now_et is before noon ET.
    Qualification (EV >= 2%, sharp anchor, not suppressed,
    dated today) is the caller's job — this only applies the
    tier bars."""
    fp, ev = _fp_ev(row)
    if fp is None or ev is None:
        return None
    if now_et.hour < 12:
        if fp >= 0.60 and ev >= 8.0:
            return "A"
        if fp < 0.50 and ev >= 5.0 and not _points_below_60(row, fp):
            return "C"
        return None
    if fp >= 0.60 and ev >= 8.0:
        return "A"
    if ((fp >= 0.60 and ev >= 5.0)
            or (0.55 <= fp < 0.60 and ev >= 8.0)) \
            and not _points_below_60(row, fp):
        return "B"
    if ev >= 5.0 and not (0.50 <= fp < 0.55) \
            and not _points_below_60(row, fp):
        return "C"
    return None


def _sharp_count(row):
    """Sharp books (pricing weight >= 2) in the row's anchor."""
    return sum(1 for b in (row.get("anchor") or [])
               if str(b).strip().lower() in SHARP_BOOKS)


def nhl_live_for_row(row):
    """True when an NHL row is in the live subset (Dec 19 2026):
    Shots on Goal, fairProb >= 0.52, >= 2 sharp anchor books.
    Qualification (EV >= 2%, sharp anchor, not suppressed,
    dated today) is the caller's job. No morning gate."""
    if row.get("market") != NHL_LIVE_MARKET:
        return False
    fp, _ev = _fp_ev(row)
    if fp is None or fp < NHL_LIVE_FP_FLOOR:
        return False
    return _sharp_count(row) >= NHL_LIVE_MIN_SHARP


def _load_today_state(now_et, section, field):
    """Carried-forward per-day state dict (tiersToday / liveToday)
    from the checked-out board.json's section, today-dated keys
    only. Mirrors _load_flagged_today: a previous-day snapshot
    means {} (a new day starts empty)."""
    sec = _section(_read_board(), section)
    state = sec.get(field)
    if not isinstance(state, dict):
        return {}
    try:
        snap_at = datetime.fromisoformat(sec["snapshotAt"])
    except (KeyError, ValueError, TypeError):
        return {}
    if snap_at.tzinfo is not None:
        snap_at = snap_at.astimezone(ET)
    else:
        snap_at = snap_at.replace(tzinfo=ET)
    today = now_et.strftime("%Y-%m-%d")
    if snap_at.strftime("%Y-%m-%d") != today:
        return {}
    return {k: v for k, v in state.items()
            if isinstance(k, str) and k.startswith(today + "|")
            and isinstance(v, dict)}


def _best_odds(row):
    book = row.get("bestBook")
    if book == "DraftKings":
        return row.get("dk")
    if book == "FanDuel":
        return row.get("fd")
    return None


def _best_link(row):
    book = row.get("bestBook")
    if book == "DraftKings":
        return row.get("dkLink")
    if book == "FanDuel":
        return row.get("fdLink")
    return None


def _apply_tiers(rows, prev_tiers, date_str, now_et):
    """Stamp NBA tier fields on rows; return the new tiersToday.

    A lineKey already in prev_tiers keeps its frozen tier and
    flag values (tier once, no upgrades). A newly qualifying
    line tiers on this refresh's values when tier_for_row
    passes (morning gate included). Suppressed and
    non-qualifying rows never tier. Rows that tiered earlier
    but no longer qualify keep their tier fields (the tier is
    the day's record for that lineKey) — stamping reads
    prev_tiers regardless of current qualification, so the
    board badge and banner survive an EV fade."""
    tiers = dict(prev_tiers)
    if date_str < TIER_EFFECTIVE_DATE:
        return tiers
    for row in rows:
        if row.get("gameDate") != date_str:
            continue
        key = line_key(row)
        rec = tiers.get(key)
        if rec is None:
            if row.get("suppressed") or not _qualifies(row, date_str):
                continue
            tier = tier_for_row(row, now_et)
            if tier is None:
                continue
            rec = {
                "tier": tier,
                "stake": TIER_STAKES[tier],
                "odds": _best_odds(row),
                "ev": row.get("bestEv"),
                "fp": row.get("fairProb"),
                "book": row.get("bestBook"),
                "betLink": _best_link(row),
                "ts": now_et.isoformat(),
            }
            tiers[key] = rec
        row["tier"] = rec["tier"]
        row["stake"] = rec["stake"]
        row["tierFlagged"] = {
            "odds": rec.get("odds"), "ev": rec.get("ev"),
            "fp": rec.get("fp"), "book": rec.get("book"),
            "betLink": rec.get("betLink"), "ts": rec.get("ts"),
        }
    return tiers


def _apply_nhl_live(rows, prev_live, date_str, now_et):
    """Stamp NHL live fields on rows; return the new liveToday.

    Same once-per-lineKey discipline as NBA tiers: a lineKey
    already live keeps its frozen flag values. No morning
    gate. Suppressed and non-qualifying rows never go live;
    rows that went live earlier keep their live fields even
    if they later fade below the live bar."""
    live = dict(prev_live)
    if date_str < NHL_LIVE_EFFECTIVE_DATE:
        return live
    for row in rows:
        if row.get("gameDate") != date_str:
            continue
        key = line_key(row)
        rec = live.get(key)
        if rec is None:
            if row.get("suppressed") or not _qualifies(row, date_str):
                continue
            if not nhl_live_for_row(row):
                continue
            rec = {
                "stake": NHL_LIVE_STAKE,
                "odds": _best_odds(row),
                "ev": row.get("bestEv"),
                "fp": row.get("fairProb"),
                "book": row.get("bestBook"),
                "betLink": _best_link(row),
                "ts": now_et.isoformat(),
            }
            live[key] = rec
        row["live"] = True
        row["stake"] = rec["stake"]
        row["liveFlagged"] = {
            "odds": rec.get("odds"), "ev": rec.get("ev"),
            "fp": rec.get("fp"), "book": rec.get("book"),
            "betLink": rec.get("betLink"), "ts": rec.get("ts"),
        }
    return live


def _load_prev_links(now_et, section=None, upcoming=False):
    """lineKey -> (dkLink, fdLink) from the previous board.

    The checked-out board.json is the cache: links attached on an
    earlier refresh carry forward, so /best-line is only
    fetched for events with a row still missing a link.
    A missing file, corrupt JSON, a previous-day snapshot, or rows
    without links all mean an empty map. Prop and game rows alike
    carry links. section None = top level (NBA); "nhl"/"nfl" =
    that sport's section. NFL (upcoming=True): links carry
    across days (its games sit on the board all week; a stale
    link for a played game simply never matches a live row).
    """
    sec = _section(_read_board(), section)
    if not upcoming:
        try:
            snap_at = datetime.fromisoformat(sec["snapshotAt"])
        except (KeyError, ValueError, TypeError):
            return {}
        if snap_at.tzinfo is not None:
            snap_at = snap_at.astimezone(ET)
        else:
            snap_at = snap_at.replace(tzinfo=ET)
        if snap_at.strftime("%Y-%m-%d") != now_et.strftime("%Y-%m-%d"):
            return {}
    links = {}
    for r in sec.get("rows") or []:
        if not isinstance(r, dict):
            continue
        dk = r.get("dkLink")
        fd = r.get("fdLink")
        if dk or fd:
            links[line_key(r)] = (dk, fd)
    return links


_GAME_SIDE_RE = re.compile(r"^(.*?)\s+([+-]?\d+(?:\.\d+)?)$")


def _game_link_key(row):
    """(board_market, side_key, point) for a game row, or None.

    Moneyline: side "{team} ML" -> ("moneyline", team, None).
    Spread: side "{team} {pt:+.1f}" -> ("spread", team, pt). The
    regex takes the LAST number, so a team name containing one
    ("Philadelphia 76ers +11.5") still parses correctly.
    Total: side "{Over|Under} {pt}", line is the Pinnacle total
    -> ("total", Over|Under, line).
    This is the key into the game_links dict from best_line_links.
    """
    market = row.get("market")
    side = row.get("side") or ""
    if market == "moneyline":
        if side.endswith(" ML"):
            return ("moneyline", side[:-3], None)
        return None
    if market == "spread":
        m = _GAME_SIDE_RE.match(side)
        if not m:
            return None
        try:
            return ("spread", m.group(1), float(m.group(2)))
        except ValueError:
            return None
    if market == "total":
        parts = side.split(None, 1)
        if len(parts) != 2 or parts[0] not in ("Over", "Under"):
            return None
        try:
            return ("total", parts[0], float(row.get("line")))
        except (TypeError, ValueError):
            return None
    return None


def _norm_team_name(name):
    """Lowercase, punctuation-free team name for link matching."""
    return re.sub(r"[^a-z0-9 ]", "", str(name).lower()).strip()


def _game_team_entries(game_links, market, team, book):
    """{point: bet_link} for one book + team on a game row.

    Match tiers, each requiring a UNIQUE candidate so a link never
    points at the wrong team (ambiguous -> None):
    1. Exact team-name match (NBA /best-line uses full names).
    2. Normalized exact match (punctuation/case-insensitive).
    3. Prefix match either way on normalized names (NHL
       /best-line short names: "Pittsburgh" for "Pittsburgh
       Penguins", "St. Louis" for "St. Louis Blues").
    4. Nickname match: same last token ("Penguins").
    5. Token-subset match either way.
    NHL moneyline/spread links stopped matching entirely between
    Dec 13 and Dec 15, 2026 (22/22 linked Dec 12, 0/22 Dec 15)
    with no local code change, so the feed's side-name form is
    matched broadly rather than assumed.
    """
    exact = game_links.get((market, team, book))
    if exact:
        return exact
    team_n = _norm_team_name(team)
    if not team_n:
        return None
    team_tokens = team_n.split()
    tiers = []
    for (mk, key, bk), entries in game_links.items():
        if mk != market or bk != book:
            continue
        key_n = _norm_team_name(key)
        if not key_n:
            continue
        key_tokens = key_n.split()
        if key_n == team_n:
            tier = 2
        elif team_n.startswith(key_n) or key_n.startswith(team_n):
            tier = 3
        elif key_tokens[-1] == team_tokens[-1]:
            tier = 4
        elif (set(key_tokens) <= set(team_tokens)
              or set(team_tokens) <= set(key_tokens)):
            tier = 5
        else:
            continue
        tiers.append((tier, entries))
    if not tiers:
        return None
    best_tier = min(t for t, _ in tiers)
    cands = [e for t, e in tiers if t == best_tier]
    if len(cands) == 1:
        return cands[0]
    return None


def _game_book_link(game_links, row, book):
    """bet_link for one book on a game row, or None.

    Moneyline: the book's entry for the team (no point).
    Spread/total: the book's MAIN entry for that team/side whose
    point is closest to the row's line, within 1.5. The row's line
    is Pinnacle's, and the books' main line often differs by 0.5
    (Pinnacle -6.0 vs the books' -6.5; Pinnacle total 228.0 vs the
    books' 227.5) — the closest main entry is the book's line,
    which is what that book's cell on the board shows. For totals
    the closest-point rule also picks the game total over team
    totals (110+ points away).
    """
    gk = _game_link_key(row)
    if not gk:
        return None
    market, side_key, point = gk
    if market == "total":
        entries = game_links.get((market, side_key, book))
    else:
        entries = _game_team_entries(game_links, market, side_key, book)
    if not entries:
        return None
    if market == "moneyline":
        return entries.get(None) or next(iter(entries.values()), None)
    if point is None:
        return None
    best = None
    best_diff = None
    for pt, bl in entries.items():
        if pt is None:
            continue
        diff = abs(pt - point)
        if best_diff is None or diff < best_diff:
            best_diff = diff
            best = bl
    if best is not None and best_diff is not None and best_diff <= 1.5:
        return best
    if market == "spread":
        # Mirrored point: a /best-line spread line can carry one
        # signed point (e.g. -1.5) for BOTH teams' selections, so
        # the underdog's +1.5 selection sits under point -1.5 in
        # its own team's entries. The entry is already this team's
        # selection; matching magnitude identifies the main line.
        for pt, bl in entries.items():
            if pt is not None and abs(abs(pt) - abs(point)) < 1e-9:
                return bl
    return None


def _attach_bet_links(rows, events, counter, date_str, now_et,
                      sport="basketball_nba"):
    """Attach dkLink/fdLink to every prop and game row.

    Carry forward from the previous same-day board, then fetch
    /best-line (1 PropLine call per event, game + prop markets
    together) for events with any row still missing a link: a row
    missing both links, or a row a book prices (dk/fd set) whose
    link for that book is missing. The one-sided case matters
    (Dec 17 2026): a row first fetched before FanDuel posted its
    price kept its DK link via carry-forward, and a missing-BOTH
    gate then excluded it from every later refill, so its FD
    link never attached and the Parlay Lab rendered the leg as
    plain text. A fetched event fills every such row of that
    event. Prop rows are attached regardless of EV (no
    _qualifies gate — a row that dips below +2% keeps its link);
    suppressed prop rows are skipped. Game rows
    (moneyline/spread/total) have no anchor or EV gate. Fetches
    are budget-guarded one call at a time and logged to the
    daily call counter, so the cap still holds. A failed fetch
    leaves the rows link-less and the next refresh retries.
    Returns (link_calls, rows_with_a_link). `sport` selects the
    prop market map and the /best-line sport key (NHL verified
    Dec 2 2026: /best-line returns bet links for hockey_nhl too).
    """
    section = SPORT_SECTION[sport]
    display = SPORT_CONFIG[sport]["prop_display"]
    market_key = {v: k for k, v in display.items()}
    game_event = {}
    for ev in events:
        game_event[f"{ev.get('away_team')} @ {ev.get('home_team')}"] = (
            ev.get("id"))
    prev_links = _load_prev_links(
        now_et, section=section,
        upcoming=(sport == "football_nfl"))
    missing = {}
    for r in rows:
        if r.get("kind") not in ("prop", "game"):
            continue
        if r.get("kind") == "prop" and r.get("suppressed"):
            continue
        prev = prev_links.get(line_key(r))
        if prev:
            if prev[0]:
                r["dkLink"] = prev[0]
            if prev[1]:
                r["fdLink"] = prev[1]
        needs_link = (
            (not r.get("dkLink") and not r.get("fdLink"))
            or (r.get("dk") is not None and not r.get("dkLink"))
            or (r.get("fd") is not None and not r.get("fdLink")))
        if needs_link:
            eid = game_event.get(r.get("game"))
            if eid:
                missing.setdefault(eid, []).append(r)
    calls = 0
    for eid, ev_rows in missing.items():
        if not budget_ok(date_str, 1):
            print(f"BET_LINKS: budget guard stopped fetch for event "
                  f"{eid}; {len(ev_rows)} row(s) stay link-less")
            break
        try:
            prop_links, game_links = best_line_links(
                eid, counter, sport=sport)
        except RuntimeError as exc:
            print(f"BET_LINKS: fetch failed for event {eid}: {exc}")
            continue
        calls += 1
        for r in ev_rows:
            if r.get("kind") == "prop":
                mk = market_key.get(r.get("market"))
                if not mk:
                    continue
                try:
                    pt = float(r.get("line"))
                except (TypeError, ValueError):
                    continue
                player = r.get("player")
                dk = prop_links.get((player, mk, pt,
                                     r.get("side"), "draftkings"))
                fd = prop_links.get((player, mk, pt,
                                     r.get("side"), "fanduel"))
                if (dk is None or fd is None) and player:
                    # Board disambiguation suffix ("Sebastian Aho
                    # (CAR)") is not in /best-line descriptions.
                    # The fetch is per-event, so the bare name can
                    # only be this event's player.
                    base = re.sub(r"\s*\([^)]*\)\s*$", "", player)
                    if base != player:
                        if dk is None:
                            dk = prop_links.get(
                                (base, mk, pt, r.get("side"),
                                 "draftkings"))
                        if fd is None:
                            fd = prop_links.get(
                                (base, mk, pt, r.get("side"),
                                 "fanduel"))
            else:  # game row
                dk = _game_book_link(game_links, r, "draftkings")
                fd = _game_book_link(game_links, r, "fanduel")
            if dk:
                r["dkLink"] = dk
            if fd:
                r["fdLink"] = fd
        unmatched = [
            r for r in ev_rows
            if (r.get("dk") is not None and not r.get("dkLink"))
            or (r.get("fd") is not None and not r.get("fdLink"))]
        if unmatched:
            # Diagnostic for the workflow log: which rows a priced
            # book still has no link for after a fetch, and the
            # game side names /best-line actually returned.
            desc = []
            for r in unmatched[:10]:
                if r.get("kind") == "game":
                    desc.append(f"game {r.get('market')} "
                                f"{r.get('side')}")
                else:
                    desc.append(f"{r.get('player')} "
                                f"{r.get('market')} "
                                f"{r.get('side')} {r.get('line')}")
            game_keys = sorted(
                f"{mk}/{key}/{bk}"
                for (mk, key, bk) in game_links)
            print(f"BET_LINKS: event {eid} still unmatched: "
                  f"{'; '.join(desc)}"
                  + (f" (+{len(unmatched) - 10} more)"
                     if len(unmatched) > 10 else "")
                  + f" | game side keys: {game_keys}")
    if calls:
        _log_calls(date_str, calls,
                   note=f"bet links: {calls} event(s)")
    with_link = sum(1 for r in rows
                    if r.get("dkLink") or r.get("fdLink"))
    return calls, with_link


def _fetch_sport_rows(sport, events, counter, payloads=None):
    """Fetch + parse one sport's events. Returns
    (raw_game, raw_props, game_dates, last_tipoff).

    game_dates maps "Away @ Home" -> ET date string; last_tipoff
    is the latest scheduled tip-off (ET) or None. `payloads`
    carries the bulk odds payloads keyed by event id (Dec 18
    2026); an event missing from it (or payloads=None on the
    per-event fallback path) is fetched per-event. Raises on a
    fetch failure — the caller decides what to do with it.
    """
    game_dates = {}
    tipoffs = []
    for ev in events:
        game_label = f"{ev.get('away_team')} @ {ev.get('home_team')}"
        ct = ev.get("commence_time")
        try:
            dt = datetime.fromisoformat(ct.replace("Z", "+00:00"))
            game_dates[game_label] = dt.astimezone(ET).date().isoformat()
            tipoffs.append(dt.astimezone(ET))
        except (ValueError, AttributeError):
            game_dates[game_label] = None  # filled in by the caller
    raw_game, raw_props = [], []
    for ev in events:
        game_label = f"{ev.get('away_team')} @ {ev.get('home_team')}"
        payload = (payloads or {}).get(ev.get("id"))
        if payload is None:
            payload = _odds_for_event(ev.get("id"), counter,
                                      sport=sport)
        raw_game.extend(parse_game_lines(payload, game_label))
        raw_props.extend(parse_props(payload, game_label, sport=sport))
    last_tipoff = max(tipoffs) if tipoffs else None
    return raw_game, raw_props, game_dates, last_tipoff


def _build_sport_section(sport, events, raw_game, raw_props, game_dates,
                         last_tipoff, counter, date_str, now_et,
                         label, generated_at, ts, source):
    """One sport's board section from fetched rows.

    Runs the model (game rows + prop rows), slims the rows,
    applies the one-side rule and the flip markers, attaches bet
    links, and returns (section, stats). section has the same
    shape as the NBA top level: snapshotLabel, snapshotAt,
    rowCount, thresholdPct, flaggedToday, rows, lastTipoff?
    (plus generatedAt). Raises on a model failure — the caller
    decides whether to keep the previous section (NHL) or fail
    the run (NBA).
    """
    section = SPORT_SECTION[sport]
    upcoming = (sport == "football_nfl")
    game_rows = run_game_rows(raw_game, ts, source)
    prop_rows = run_prop_rows(raw_props, ts, source)

    dash_rows = []
    for r in game_rows:
        dash_rows.append(_game_dash_row(
            r, game_dates.get(r["game"]) or date_str))
    for r in prop_rows:
        dash_rows.append(_prop_dash_row(
            r, game_dates.get(r["game"]) or date_str))
    dash_rows.sort(key=_sort_key)

    slim_rows = [slim_row(r) for r in dash_rows]
    old_flagged = _load_flagged_today(now_et, section=section,
                                      upcoming=upcoming)
    # Order per run: (1) old flaggedToday loaded above;
    # (2) qualification is computed inside the helpers;
    # (3) one-side suppression within this snapshot;
    # (4) flips for the KEPT qualifying rows vs OLD flaggedToday;
    # (5) new flaggedToday = old union kept qualifying keys.
    _apply_one_side(slim_rows, old_flagged, date_str,
                    upcoming=upcoming)
    new_flagged = _apply_flips(slim_rows, old_flagged, date_str,
                               upcoming=upcoming)
    link_calls, rows_with_link = _attach_bet_links(
        slim_rows, events, counter, date_str, now_et, sport=sport)

    # Tier / live stamping (Dec 19 2026): after links so the
    # frozen flag record carries the bet link. NBA tiers and
    # the NHL live subset are computed here, once per lineKey
    # per day, against the carried-forward board state.
    tier_counts = {}
    live_count = 0
    tiers_today = None
    live_today = None
    if sport == "basketball_nba":
        prev_tiers = _load_today_state(now_et, None, "tiersToday")
        tiers_today = _apply_tiers(slim_rows, prev_tiers,
                                   date_str, now_et)
        for rec in tiers_today.values():
            t = rec.get("tier")
            tier_counts[t] = tier_counts.get(t, 0) + 1
    elif sport == "hockey_nhl":
        prev_live = _load_today_state(now_et, "nhl", "liveToday")
        live_today = _apply_nhl_live(slim_rows, prev_live,
                                     date_str, now_et)
        live_count = len(live_today)

    out = {
        "generatedAt": generated_at,
        "snapshotLabel": label,
        "snapshotAt": now_et.isoformat(),
        "rowCount": len(dash_rows),
        "thresholdPct": int(ALERT_THRESHOLD_EV),
        "flaggedToday": new_flagged,
        "rows": slim_rows,
    }
    if tiers_today is not None:
        out["tiersToday"] = tiers_today
    if live_today is not None:
        out["liveToday"] = live_today
    if last_tipoff is not None:
        out["lastTipoff"] = last_tipoff.isoformat()
    if upcoming:
        # Per-game kickoffs let the final clear / previous-
        # section fallback prune games that have kicked off
        # without blanking the whole multi-day section.
        kickoffs = {}
        for ev in events:
            ct = ev.get("commence_time")
            try:
                dt = datetime.fromisoformat(
                    ct.replace("Z", "+00:00"))
                kickoffs[f"{ev.get('away_team')} @ "
                         f"{ev.get('home_team')}"] = \
                    dt.astimezone(ET).isoformat()
            except (ValueError, AttributeError):
                continue
        out["kickoffs"] = kickoffs
    stats = {
        "events": len(game_dates),
        "game_rows": len(game_rows),
        "prop_rows": len(prop_rows),
        "board_rows": len(dash_rows),
        "flips": sum(1 for r in slim_rows if r.get("flip")),
        "suppressed": sum(1 for r in slim_rows if r.get("suppressed")),
        "flagged_today": len(new_flagged),
        "link_calls": link_calls,
        "rows_with_link": rows_with_link,
        "tiers": tier_counts,
        "live": live_count,
    }
    return out, stats


def _empty_section(now_et):
    return {
        "generatedAt": datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"),
        "snapshotLabel": now_et.strftime(
            "PropLine live · %b %-d, %-I:%M %p ET"),
        "snapshotAt": now_et.isoformat(),
        "rowCount": 0,
        "thresholdPct": int(ALERT_THRESHOLD_EV),
        "flaggedToday": [],
        "rows": [],
    }


def _prune_upcoming_section(sec, now_et):
    """NFL section pruned to games not yet kicked off.

    Rows whose kickoff (section["kickoffs"]) has passed drop;
    rows with no kickoff entry drop when dated before today.
    flaggedToday keeps keys dated today or later (the tracker
    backfills from history, and a kicked-off game's keys stay
    harmless until their date passes).
    """
    today = now_et.strftime("%Y-%m-%d")
    kickoffs = sec.get("kickoffs") or {}
    rows = []
    for r in sec.get("rows") or []:
        if not isinstance(r, dict):
            continue
        ko = kickoffs.get(r.get("game"))
        if ko:
            try:
                dt = datetime.fromisoformat(ko)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=ET)
                if now_et >= dt.astimezone(ET):
                    continue
            except ValueError:
                pass
        elif (r.get("gameDate") or "") < today:
            continue
        rows.append(r)
    out = dict(sec)
    out["rows"] = rows
    out["rowCount"] = len(rows)
    out["flaggedToday"] = [
        k for k in (sec.get("flaggedToday") or [])
        if isinstance(k, str) and k.split("|", 1)[0] >= today]
    return out


def _prev_section(now_et, section, upcoming=False):
    """The previous section for a sport, else an empty section.

    Used when a sport's fetch/build fails mid-run so the board
    keeps the last good snapshot instead of losing the sport
    entirely (the NBA refresh still goes out). NHL: only when
    dated today. NFL (upcoming): the previous section pruned
    to games not yet kicked off.
    """
    board = _read_board()
    sec = _section(board, section)
    if sec:
        if upcoming:
            return _prune_upcoming_section(sec, now_et)
        try:
            snap_at = datetime.fromisoformat(sec["snapshotAt"])
        except (KeyError, ValueError, TypeError):
            snap_at = None
        if snap_at is not None:
            if snap_at.tzinfo is not None:
                snap_at = snap_at.astimezone(ET)
            else:
                snap_at = snap_at.replace(tzinfo=ET)
            if snap_at.strftime("%Y-%m-%d") == now_et.strftime("%Y-%m-%d"):
                return sec
    return _empty_section(now_et)


def build(now_et):
    """One refresh. Returns (status, calls).

    Builds BOTH sports in one run: the NBA section (top level,
    unchanged) and the NHL section (board.json "nhl" key). One
    combined PropLine call log line covers both sports' events
    lists + odds calls, so the daily counter stays exact. An NHL
    failure never kills the NBA board: the run keeps the previous
    NHL section and refreshes NBA normally.
    """
    date_str = now_et.strftime("%Y-%m-%d")
    ts = now_et.strftime("%Y-%m-%d %H:%M ET")
    label = now_et.strftime("PropLine live · %b %-d, %-I:%M %p ET")
    source = f"PropLine live {ts}"
    generated_at = datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    counter = [0]

    if not os.path.exists(_log_path()):
        open(_log_path(), "a", encoding="utf-8").close()

    if not budget_ok(date_str, BUDGET_ESTIMATE_CALLS):
        print(f"BUDGET_EXCEEDED: today {today_total(date_str, _log_path())} "
              f"calls + ~{BUDGET_ESTIMATE_CALLS} estimated > cap "
              f"{BUDGET_CAP}; no refresh, no API calls")
        return "BUDGET_EXCEEDED", 0

    # Bulk odds first (Dec 18 2026): 1 call per sport carrying
    # every game's odds. A sport whose bulk fetch fails falls
    # back to the per-event path (events list + one odds call
    # per game), budget-checked exactly below.
    # Parallel bulk fetches (Dec 23 2026 speedup): the three
    # sports' payloads are independent; sequential fetches were
    # ~10-20s of the run. Per-sport counters, summed after, so
    # the call log stays exact. NFL failure still degrades to
    # keeping the previous section; NBA/NHL failures propagate
    # exactly as the sequential version did.
    from concurrent.futures import ThreadPoolExecutor
    _counters = {"nba": [0], "nhl": [0], "nfl": [0]}
    with ThreadPoolExecutor(max_workers=3) as _pool:
        _fut_nba = _pool.submit(fetch_sport, _counters["nba"])
        _fut_nhl = _pool.submit(fetch_sport, _counters["nhl"],
                                "hockey_nhl")
        # NFL paper board (Dec 18 2026): rolling 8-day window so
        # midweek props for the weekend slate are on the board
        # (and recording) days before kickoff. 1 bulk call.
        _fut_nfl = _pool.submit(fetch_sport, _counters["nfl"],
                                "football_nfl",
                                days_ahead=NFL_WINDOW_DAYS)
        nba_events, nba_payloads, nba_bulk = _fut_nba.result()
        nhl_events, nhl_payloads, nhl_bulk = _fut_nhl.result()
        try:
            nfl_events, nfl_payloads, nfl_bulk = _fut_nfl.result()
            nfl_fetch_ok = True
        except Exception as exc:
            if "HTTP 429" in str(exc):
                raise
            print(f"NFL: events fetch failed ({exc}) — keeping "
                  f"previous NFL section; NBA/NHL refresh continues")
            nfl_events, nfl_payloads, nfl_bulk = [], None, True
            nfl_fetch_ok = False
    counter[0] += sum(c[0] for c in _counters.values())

    fallback_calls = ((0 if nba_bulk else len(nba_events))
                      + (0 if nhl_bulk else len(nhl_events))
                      + (0 if nfl_bulk else len(nfl_events)))
    if fallback_calls and not budget_ok(date_str, fallback_calls):
        print(f"BUDGET_EXCEEDED: today {today_total(date_str, _log_path())} "
              f"calls + {fallback_calls} fallback event "
              f"calls > cap {BUDGET_CAP}; stopped before odds calls")
        _log_calls(date_str, counter[0], note="bulk fallback stopped "
                   "on budget")
        return "BUDGET_EXCEEDED", counter[0]

    nba_raw = _fetch_sport_rows("basketball_nba", nba_events, counter,
                                payloads=nba_payloads)
    try:
        nhl_raw = _fetch_sport_rows("hockey_nhl", nhl_events, counter,
                                    payloads=nhl_payloads)
        nhl_fetch_ok = True
    except Exception as exc:
        if "HTTP 429" in str(exc):
            raise
        print(f"NHL: odds fetch failed ({exc}) — keeping previous "
              f"NHL section; NBA refresh continues")
        nhl_raw = None
        nhl_fetch_ok = False
    nfl_raw = None
    if nfl_fetch_ok:
        try:
            nfl_raw = _fetch_sport_rows(
                "football_nfl", nfl_events, counter,
                payloads=nfl_payloads)
        except Exception as exc:
            print(f"NFL: odds fetch failed ({exc}) — keeping "
                  f"previous NFL section; NBA/NHL refresh continues")
            nfl_fetch_ok = False

    _log_calls(date_str, counter[0],
               note=f"NBA {len(nba_events)} events"
                    f"{' (bulk)' if nba_bulk else ' (per-event)'}, "
                    f"{len(nba_raw[0])} game "
                    f"rows, {len(nba_raw[1])} prop groups; "
                    f"NHL {len(nhl_events)} events"
                    f"{' (bulk)' if nhl_bulk else ' (per-event)'}"
                    + (f", {len(nhl_raw[0])} game rows, "
                       f"{len(nhl_raw[1])} prop groups"
                       if nhl_fetch_ok else " (fetch failed)")
                    + f"; NFL {len(nfl_events)} events"
                    f"{' (bulk)' if nfl_bulk else ' (per-event)'}"
                    + (f", {len(nfl_raw[0])} game rows, "
                       f"{len(nfl_raw[1])} prop groups"
                       if nfl_fetch_ok else " (fetch failed)"))

    nba_section, nba_stats = _build_sport_section(
        "basketball_nba", nba_events, nba_raw[0], nba_raw[1],
        nba_raw[2], nba_raw[3], counter, date_str, now_et, label,
        generated_at, ts, source)

    def _fallback_stats(events, section):
        return {"events": len(events), "game_rows": 0,
                "prop_rows": 0, "board_rows": 0, "flips": 0,
                "suppressed": 0,
                "flagged_today": len(
                    section.get("flaggedToday") or []),
                "link_calls": 0, "rows_with_link": 0,
                "tiers": {}, "live": len(
                    section.get("liveToday") or {})}

    if nhl_fetch_ok:
        try:
            nhl_section, nhl_stats = _build_sport_section(
                "hockey_nhl", nhl_events, nhl_raw[0], nhl_raw[1],
                nhl_raw[2], nhl_raw[3], counter, date_str, now_et,
                label, generated_at, ts, source)
        except Exception as exc:
            print(f"NHL: section build failed ({exc}) — keeping "
                  f"previous NHL section")
            nhl_section = _prev_section(now_et, "nhl")
            nhl_stats = _fallback_stats(nhl_events, nhl_section)
    else:
        nhl_section = _prev_section(now_et, "nhl")
        nhl_stats = _fallback_stats(nhl_events, nhl_section)

    if nfl_fetch_ok:
        try:
            nfl_section, nfl_stats = _build_sport_section(
                "football_nfl", nfl_events, nfl_raw[0], nfl_raw[1],
                nfl_raw[2], nfl_raw[3], counter, date_str, now_et,
                label, generated_at, ts, source)
        except Exception as exc:
            print(f"NFL: section build failed ({exc}) — keeping "
                  f"previous NFL section")
            nfl_section = _prev_section(now_et, "nfl",
                                        upcoming=True)
            nfl_stats = _fallback_stats(nfl_events, nfl_section)
    else:
        nfl_section = _prev_section(now_et, "nfl", upcoming=True)
        nfl_stats = _fallback_stats(nfl_events, nfl_section)

    out = {
        "generatedAt": generated_at,
        "snapshotLabel": label,
        "snapshotAt": now_et.isoformat(),
        "rowCount": nba_section["rowCount"],
        "thresholdPct": int(ALERT_THRESHOLD_EV),
        "flaggedToday": nba_section["flaggedToday"],
        "tiersToday": nba_section.get("tiersToday") or {},
        "rows": nba_section["rows"],
        "nhl": nhl_section,
        "nfl": nfl_section,
    }
    if nba_section.get("lastTipoff") is not None:
        out["lastTipoff"] = nba_section["lastTipoff"]
    with open(_board_path(), "w", encoding="utf-8") as f:
        json.dump(out, f, separators=(",", ":"))

    print(f"LIVE calls={counter[0]} "
          f"today_total={today_total(date_str, _log_path())} "
          f"NBA events={nba_stats['events']} "
          f"game_rows={nba_stats['game_rows']} "
          f"prop_rows={nba_stats['prop_rows']} "
          f"board_rows={nba_stats['board_rows']} "
          f"flips={nba_stats['flips']} "
          f"suppressed={nba_stats['suppressed']} "
          f"flagged_today={nba_stats['flagged_today']} "
          f"link_calls={nba_stats['link_calls']} "
          f"rows_with_link={nba_stats['rows_with_link']} "
          f"tiers={nba_stats['tiers']} | "
          f"NHL events={nhl_stats['events']} "
          f"game_rows={nhl_stats['game_rows']} "
          f"prop_rows={nhl_stats['prop_rows']} "
          f"board_rows={nhl_stats['board_rows']} "
          f"flips={nhl_stats['flips']} "
          f"suppressed={nhl_stats['suppressed']} "
          f"flagged_today={nhl_stats['flagged_today']} "
          f"link_calls={nhl_stats['link_calls']} "
          f"rows_with_link={nhl_stats['rows_with_link']} "
          f"live={nhl_stats['live']} | "
          f"NFL events={nfl_stats['events']} "
          f"game_rows={nfl_stats['game_rows']} "
          f"prop_rows={nfl_stats['prop_rows']} "
          f"board_rows={nfl_stats['board_rows']} "
          f"flips={nfl_stats['flips']} "
          f"suppressed={nfl_stats['suppressed']} "
          f"flagged_today={nfl_stats['flagged_today']} "
          f"link_calls={nfl_stats['link_calls']} "
          f"rows_with_link={nfl_stats['rows_with_link']}")
    return "LIVE", counter[0]


def budget_ok(date_str, estimated_calls):
    return (today_total(date_str, _log_path()) + int(estimated_calls)
            <= BUDGET_CAP)


def main():
    if not os.environ.get("PROPLINE_API_KEY"):
        print("ERROR: PROPLINE_API_KEY is not set. Add it as a repo "
              "secret (Settings -> Secrets and variables -> Actions) "
              "and re-run. No API calls made.")
        return 3
    now_et = datetime.now(ET)
    if not in_window(now_et):
        print(f"SKIPPED: {now_et.strftime('%H:%M')} ET is outside the "
              f"08:00-23:00 ET window — no API calls, no refresh")
        return 0
    if _past_last_tipoff(now_et):
        _write_final_clear(now_et)
        return 0
    if skip_if_not_due(now_et):
        return 0
    until = _backoff_until()
    if until is not None and now_et < until:
        print(f"SKIPPED: PropLine 429 backoff until "
              f"{until.strftime('%H:%M')} ET — no API calls, "
              f"last good board kept")
        return 0
    try:
        status, _calls = build(now_et)
    except RuntimeError as exc:
        if "HTTP 429" not in str(exc):
            raise
        until = _log_backoff(now_et.strftime("%Y-%m-%d"))
        print(f"RATE_LIMITED: {exc} — backing off until "
              f"{until.strftime('%H:%M')} ET, last good board kept")
        return 0
    return 0 if status in ("LIVE", "BUDGET_EXCEEDED") else 3


if __name__ == "__main__":
    raise SystemExit(main())
