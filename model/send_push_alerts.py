#!/usr/bin/env python3
"""Sharp Lines OneSignal push alerts — workflow step.

Runs AFTER model/build_board.py in the GitHub Actions workflow. Diffs the
PREVIOUS board.json (saved to /tmp/board_prev.json before the build ran)
against the NEW board.json, and sends one OneSignal push per newly
tiered NBA line and per newly live NHL line (or nothing when there
are none).

Two phases, because the push must go out AFTER the new board is
deployed — otherwise tapping it opens the stale board for ~30s:
  --prepare-only <prev> <new> <payload.json>
      Compute the alerts, write recentPushes + pushedToday into
      board.json, and write the push payload. No send. Runs right
      after build_board.py, before the commit/deploy steps.
  --send-only <payload.json>
      Send the payload written by --prepare-only. Runs after the
      deploy step, so the board (with this push's batch) is already
      live when the push arrives.
  <prev> <new> (no flags)
      Both phases back to back (handy for tests); the payload goes
      to /tmp/push_payload.json.

NBA tiers (Dec 19 2026, George — ROI/reliability analysis):
build_board.py tiers each qualifying line ONCE per day (A $5:
60+/EV8; B $2: 60+/EV5 or 55-60/EV8, Points needs 60+; C $1:
EV>=5 outside the 50-55% band, Points needs 60+; before noon
ET only the A bar and dog lines tier). This sender diffs
tiersToday: a lineKey newly present in the new board's
tiersToday pushes exactly once (per-lineKey dedupe — a moved
line number is a new lineKey and pushes fresh). Title
"A" / "B" / "C" (tier letter only, no dollar amount); body "<Player> <Market>
<Side> <Line> @ <odds> (<Book>) · <fp>% · +<EV>% EV"; click
URL opens the board's landing banner for that lineKey
(?push=<urlencoded lineKey>), which shows tier/stake, flagged
vs current values, and a Load-slip button.

NHL live (Dec 19 2026, George): the live subset — Shots on
Goal, fairProb >= 0.52, >= 2 sharp anchor books, $2 flat —
pushes the same way (title "NHL", click URL adds
&sport=nhl so the banner reads the NHL section). Non-live NHL
lines never push. NHL_PUSH_ENABLED is the kill switch for
NHL live pushes; SPORT_FILTER_ENABLED routes NHL pushes only
to subscribers whose notify_nhl tag is "true".

Env:
  ONESIGNAL_APP_ID   OneSignal Web Push app id (public; hardcoded in the
                     workflow YAML env — same value as in index.html).
  ONESIGNAL_API_KEY  OneSignal REST API key (repo secret ONESIGNAL_API_KEY).
  ONESIGNAL_API_URL  Optional override; default
                     https://api.onesignal.com/notifications

Usage:
  python3 model/send_push_alerts.py /tmp/board_prev.json board.json

  --dry-run <prev> <new>: compute what WOULD be sent (both sports)
  and print the audiences + payloads. Writes nothing, sends nothing,
  needs no API key. Use it to verify the per-sport audience logic
  before SPORT_FILTER_ENABLED is flipped on.

Per-sport preferences (Dec 2 2026): the board's Settings panel
has two independent toggles (NBA, NHL), one per sport. Each
toggle sets its own OneSignal boolean tag — "notify_nba" and
"notify_nhl" ("true"/"false"). When SPORT_FILTER_ENABLED is
True, each sport's push goes only to subscribers whose tag for
that sport is "true". Default = NONE: both toggles off (no tag,
or "false") means no push for either sport (opt-in per sport).
NHL pushes went live Dec 19, 2026 for the live subset only
(Shots on Goal 52%+ with 2+ sharp anchors, $2) — see
NHL_PUSH_ENABLED below.

Exit codes: 0 = push sent or nothing to send; 1 = new board unreadable or
the OneSignal call failed (workflow runs this step with continue-on-error,
so a push failure never blocks the board deploy); 2 = usage error.
If the env vars are missing, the step prints a SKIP line and exits 0 (so
the workflow stays green before the secrets are set up).

Stdlib only (urllib) — no extra pip installs in CI.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
SHARP = {"pinnacle", "novig", "prophetx", "betonline", "bookmaker",
         "circa", "kalshi", "polymarket", "sporttrade"}
BOARD_URL = "https://chaldo420-pixel.github.io/sharp-lines-board/"
API_URL = os.environ.get(
    "ONESIGNAL_API_URL", "https://api.onesignal.com/notifications")

# Per-sport push preferences (Dec 2 2026).
#
# The board's Settings panel has two independent toggles (NBA,
# NHL), one per sport. Each toggle sets its own OneSignal boolean
# tag — "notify_nba" and "notify_nhl" ("true"/"false"). The send
# side filters by that tag — but ONLY when SPORT_FILTER_ENABLED
# is True.
#
# Default = NONE (George, Dec 2 2026): both toggles off (no tag,
# or "false") means NO push for either sport. The user opts in
# per sport in Settings. The prompt banner on the main screen
# ("Pick which sports you want pushes for — Settings") stays
# visible until at least one toggle is on, so nobody silently
# loses pushes with no way to see or fix it (the flaw of the
# parked Nov 30 per-user thresholds, which had a config file and
# no UI).
#
# ROLLOUT: the flag starts OFF. While off, sending is exactly as
# before (segment "Active Subscriptions", no filtering), so George's
# live NBA pushes keep working while subscribers set their
# toggles. Flip it on only after George has set his toggles and
# his tags are confirmed (one-line change + push).
# FLIPPED ON Dec 3 2026 ~7:30 AM ET: George confirmed he turned NBA
# on in Settings (and re-did PIN + push subscription after the
# icon reinstall). Tag confirmation is his word — the OneSignal
# players API key is a repo secret, not verifiable locally; the
# next NBA push after 8 AM is the live proof. If he gets no pushes,
# flip this back off immediately.
SPORT_FILTER_ENABLED = True

# NHL live pushes (Dec 19 2026, George): NHL went LIVE on the
# subset Shots on Goal / fairProb >= 0.52 / >= 2 sharp anchor
# books at $2 flat (142 paper lines, +17.9% ROI). Pushes fire
# for newly live lineKeys only (diff of nhl.liveToday, written
# by build_board.py); non-live NHL lines never push. This flag
# is the kill switch: while False, no NHL push is prepared or
# sent and nhl.pushedToday is never written. SPORT_FILTER_
# ENABLED routes NHL pushes only to notify_nhl="true"
# subscribers (the board's NHL toggle).
NHL_PUSH_ENABLED = True

# NFL (Dec 18 2026) is paper-only with NO push path at all:
# this sender diffs only the top level (NBA) and the gated
# "nhl" section. The board's "nfl" section is never read here,
# so no NFL line can ever be prepared or sent. Do not add an
# NFL diff without George's go-live decision (Feb 16, 2027
# re-judgment).

SPORT_TAG_NBA = "notify_nba"
SPORT_TAG_NHL = "notify_nhl"


def sport_filters(sport):
    """OneSignal tag filters for one sport's audience (default NONE).

    Each sport has its own boolean tag, set by the board's
    Settings toggles: "notify_nba" / "notify_nhl" = "true" or
    "false". Only subscribers whose tag for this sport is "true"
    match. A subscriber with the tag "false" or no tag at all gets
    nothing for this sport. Used only when SPORT_FILTER_ENABLED
    is True; see audience_for()."""
    key = SPORT_TAG_NBA if sport == "nba" else SPORT_TAG_NHL
    return [{"field": "tag", "key": key, "relation": "=", "value": "true"}]


def audience_for(sport, filter_enabled=None):
    """Return (included_segments, filters) for one sport's push.

    Filter off: exactly today's behavior — segment "Active
    Subscriptions", no filters (every subscriber gets it).
    Filter on: the same segment, further restricted by the sport
    tag filters. OneSignal evaluates filters server-side at send
    time, so the audience is always current — no player-list fetch
    to go stale or miss a subscriber who joined between fetch and
    send (the include_player_ids alternative).
    filter_enabled defaults to the SPORT_FILTER_ENABLED module flag,
    read at call time (not bound at definition) so flipping the
    flag takes effect without re-importing."""
    if filter_enabled is None:
        filter_enabled = SPORT_FILTER_ENABLED
    if not filter_enabled:
        return ["Active Subscriptions"], None
    return ["Active Subscriptions"], sport_filters(sport)


def fmt_line(line):
    if line is None:
        return ""
    if isinstance(line, float) and line.is_integer():
        return str(int(line))
    return str(line)


def line_key(r):
    return (f"{r['gameDate']}|{r['game']}|{r.get('player') or ''}|"
            f"{r['market']}|{r['side']}|{fmt_line(r.get('line'))}")


def sharp_anchored(r):
    anchor = r.get("anchor") or []
    if r["kind"] == "game":
        return "Pinnacle (no-vig)" in anchor
    if len(anchor) < 2:
        return False
    return any(a.lower() in SHARP for a in anchor)


def qualifies(r, today):
    return (r.get("gameDate") == today
            and (r.get("bestEv") or 0) >= 2.0
            and not r.get("suppressed")
            and sharp_anchored(r))


def in_slice(r):
    # Placeable slice (Dec 18 2026, George): 60%+ hit keeps the
    # +5% EV bar; the 55-60% band needs +8% EV. Calibration audit
    # on 3,925 settled NBA lines: the 55-60% slice tier hit 7.5
    # points below predicted (n=263, -5.1% flat ROI) while 60%+
    # was calibrated at +11.0% ROI, and within 55%+ the EV 5-8%
    # cell ran -6.3% ROI vs +6.7% at EV>=8%.
    fp = r.get("fairProb") or 0
    ev = r.get("bestEv") or 0
    if fp >= 0.60:
        return ev >= 5.0
    return fp >= 0.55 and ev >= 8.0


# Crossed-into-slice bar (Dec 6 2026 review — George): a line that first
# flagged BELOW the slice only alerts when it crosses in at fairProb >=
# 0.60 AND bestEv >= 10.0. First-flag slice lines keep the 0.55 / 5.0 bar.
# Crossed lines were a losing pocket (58 graded, 24W-29L, -6.88u paper;
# placed 38 bets, -$17.90 on $75), so the higher bar applies to
# crossings only. A line that sits in the normal slice without meeting
# the strict bar stays eligible — it crosses the first time it reaches
# the strict bar (hence old_in_strict_slice below, not old_in_slice).
def in_slice_strict(r):
    return (r.get("fairProb") or 0) >= 0.60 and (r.get("bestEv") or 0) >= 10.0


def opposite_key(r):
    """lineKey for the opposite side of the same line, or None."""
    game = r["game"]
    player = r.get("player") or ""
    market = r["market"]
    line = fmt_line(r.get("line"))
    side = r["side"]
    opp = None
    if r["kind"] == "prop":
        if side == "Over":
            opp = "Under"
        elif side == "Under":
            opp = "Over"
    else:
        if market == "moneyline":
            team = side[:-3] if side.endswith(" ML") else side
            try:
                away, home = [t.strip() for t in game.split(" @ ", 1)]
            except ValueError:
                return None
            other = home if team == away else away
            opp = f"{other} ML"
        elif market == "total":
            if side.startswith("Over "):
                opp = "Under " + side[5:]
            elif side.startswith("Under "):
                opp = "Over " + side[6:]
        elif market == "spread":
            try:
                away, home = [t.strip() for t in game.split(" @ ", 1)]
                team_part, num_part = side.rsplit(" ", 1)
                num = float(num_part)
                other = home if team_part == away else away
                opp = f"{other} {'+' if num < 0 else '-'}{abs(num):g}"
            except ValueError:
                return None
    if opp is None:
        return None
    return f"{r['gameDate']}|{game}|{player}|{market}|{opp}|{line}"


def fmt_odds(book, r):
    odds = r["dk"] if book == "DraftKings" else r["fd"]
    label = "DK" if book == "DraftKings" else "FD"
    if odds is None:
        return f"{label} n/a"
    return f"{label} {'+' if odds > 0 else ''}{odds}"


def fmt_alert(r, crossed=False):
    game = r["game"]
    if r["kind"] == "prop":
        desc = (f"{r['player']} {r['market']} {r['side']} "
                f"{fmt_line(r.get('line'))}")
    else:
        desc = r["side"]
    text = (f"{game} \u2014 {desc}, {fmt_odds(r['bestBook'], r)}, "
            f"{r['bestEv']:+.1f}% EV, ~{round(r['fairProb'] * 100)}% hit")
    if crossed:
        text += " (crossed into slice)"
    return text


def alert_record(r, crossed=False, note=None, tier=None, stake=None,
                 sport="nba"):
    """Structured record for one alerted line, saved into board.json so
    tapping a push can show exactly that push's lines."""
    book = r.get("bestBook") or ""
    odds = r["dk"] if book == "DraftKings" else r["fd"]
    bet_link = (r.get("dkLink") if book == "DraftKings"
                else r.get("fdLink"))
    return {
        "lineKey": line_key(r),
        "sport": sport,
        "tier": tier,
        "stake": stake,
        "game": r["game"],
        "kind": r["kind"],
        "player": r.get("player") or "",
        "market": r["market"],
        "side": r["side"],
        "line": fmt_line(r.get("line")),
        "book": book,
        "odds": odds,
        "bestEv": r.get("bestEv"),
        "fairProb": r.get("fairProb"),
        "crossed": bool(crossed),
        "flip": note,
        "betLink": bet_link,
    }


def flip_note(r, old_flagged):
    """FLIP note if the opposite side was flagged earlier today."""
    if r.get("flip") and r.get("flipSide"):
        return (f"FLIP: the {r['flipSide']} on this line was flagged earlier "
                f"today \u2014 check if you placed it.")
    ok = opposite_key(r)
    if ok and ok in old_flagged:
        if r["kind"] == "prop":
            opp_side = "Under" if r["side"] == "Over" else "Over"
            return (f"FLIP: the {opp_side} on this line was flagged earlier "
                    f"today \u2014 check if you placed it.")
        return ("FLIP: the other side of this line was flagged earlier "
                "today \u2014 check if you placed it.")
    return None


def fmt_tier_body(r, rec):
    """Push body for one tiered/live line (Dec 19 2026):
    "<Player> <Market> <Side> <Line> @ <odds> (<Book>) ·
    <fp>% · +<EV>% EV" (game rows: the side string). Values
    come from the frozen tier record when present so the push
    matches the tier-flag price exactly."""
    if r["kind"] == "prop":
        desc = (f"{r['player']} {r['market']} {r['side']} "
                f"{fmt_line(r.get('line'))}")
    else:
        desc = r["side"]
    book = (rec or {}).get("book") or r.get("bestBook") or ""
    odds = (rec or {}).get("odds")
    if odds is None:
        odds = r["dk"] if book == "DraftKings" else r["fd"]
    odds_s = "n/a" if odds is None else f"{'+' if odds > 0 else ''}{odds}"
    fp = (rec or {}).get("fp")
    if fp is None:
        fp = r.get("fairProb") or 0
    ev = (rec or {}).get("ev")
    if ev is None:
        ev = r.get("bestEv") or 0
    return (f"{desc} @ {odds_s} ({book}) \u00b7 "
            f"{round(fp * 100)}% \u00b7 {ev:+.1f}% EV")


def _today_state(board, field, today):
    state = board.get(field) or {}
    if not isinstance(state, dict):
        return {}
    return {k: v for k, v in state.items()
            if isinstance(k, str) and k.startswith(today + "|")
            and isinstance(v, dict)}


def compute_tier_alerts(prev, new, today):
    """NBA tier pushes for the prev -> new board diff (Dec 19 2026).

    Returns (pushes, records, pushed_keys, stats). A push fires
    for every lineKey newly present in the new board's
    tiersToday (build_board.py tiers each line once per day) —
    per-lineKey dedupe: a key already tiered in the prev board
    never re-pushes, and a moved line number (new lineKey)
    pushes fresh. Each push carries its own title/body/click
    URL for the landing banner."""
    prev_tiers = _today_state(prev, "tiersToday", today)
    new_tiers = _today_state(new, "tiersToday", today)
    old_flagged = {k for k in (prev.get("flaggedToday") or [])
                   if k.startswith(today + "|")}
    rows = {}
    for r in new.get("rows") or []:
        if r.get("gameDate") == today:
            rows[line_key(r)] = r
    pushes = []
    records = []
    pushed_keys = []
    counts = {"A": 0, "B": 0, "C": 0}
    for k in sorted(new_tiers):
        if k in prev_tiers:
            continue
        rec = new_tiers[k]
        r = rows.get(k)
        if r is None:
            continue  # tiered this refresh implies the row is live
        tier = rec.get("tier")
        stake = rec.get("stake")
        title = f"{tier}"  # tier letter only (George, Dec 19 2026): stakes may change; push text must not hardcode dollars
        body = fmt_tier_body(r, rec)
        note = flip_note(r, old_flagged)
        if note:
            body += f"\n{note}"
        # Push tap opens the landing banner; its Load-slip button
        # is a user-tapped link, which is what makes iOS hand off
        # to the book app (a notification-opened URL stays in the
        # browser — George's Dec 19 2026 test). Direct bet-link
        # URLs from notifications opened Safari, not the app.
        url = (BOARD_URL + "?push="
               + urllib.parse.quote(k, safe=""))
        record = alert_record(r, note=note, tier=tier,
                              stake=stake, sport="nba")
        pushes.append({"lineKey": k, "sport": "nba",
                       "tier": tier, "stake": stake,
                       "title": title, "body": body, "url": url,
                       "record": record})
        records.append(record)
        pushed_keys.append(k)
        if tier in counts:
            counts[tier] += 1
    stats = {"today": today, "tieredToday": len(new_tiers),
             "newTierPushes": len(pushes), "byTier": counts}
    return pushes, records, pushed_keys, stats


def compute_nhl_live_alerts(prev_nhl, new_nhl, today):
    """NHL live pushes for the prev -> new NHL section diff
    (Dec 19 2026). Same per-lineKey dedupe as NBA tiers, on
    nhl.liveToday. Non-live NHL lines never push."""
    prev_live = _today_state(prev_nhl, "liveToday", today)
    new_live = _today_state(new_nhl, "liveToday", today)
    old_flagged = {k for k in (prev_nhl.get("flaggedToday") or [])
                   if k.startswith(today + "|")}
    rows = {}
    for r in new_nhl.get("rows") or []:
        if r.get("gameDate") == today:
            rows[line_key(r)] = r
    pushes = []
    records = []
    pushed_keys = []
    for k in sorted(new_live):
        if k in prev_live:
            continue
        rec = new_live[k]
        r = rows.get(k)
        if r is None:
            continue
        stake = rec.get("stake") or 2
        title = "NHL"
        body = fmt_tier_body(r, rec)
        note = flip_note(r, old_flagged)
        if note:
            body += f"\n{note}"
        url = (BOARD_URL + "?push="
               + urllib.parse.quote(k, safe="") + "&sport=nhl")
        record = alert_record(r, note=note, tier="NHL",
                              stake=stake, sport="nhl")
        pushes.append({"lineKey": k, "sport": "nhl",
                       "tier": "NHL", "stake": stake,
                       "title": title, "body": body, "url": url,
                       "record": record})
        records.append(record)
        pushed_keys.append(k)
    stats = {"today": today, "liveToday": len(new_live),
             "newLivePushes": len(pushes)}
    return pushes, records, pushed_keys, stats


def compute_alerts(prev, new, today):
    """LEGACY slice diff (pre-Dec 19 2026). Kept for reference
    and the in_slice tests; prepare()/dry_run() use
    compute_tier_alerts / compute_nhl_live_alerts now.
    Returns (alert_texts, alert_records, pushed_keys, stats)
    for the prev -> new board diff. Records carry the same
    lines in structured form for the board's tapped-push view
    (see recentPushes). Push is once per day per line, like
    the chat watcher: a lineKey already in the prev board's
    pushedToday never alerts again today, even if it fades out
    of the slice and crosses back in."""
    old_flagged = {k for k in (prev.get("flaggedToday") or [])
                   if k.startswith(today + "|")}
    new_flagged = {k for k in (new.get("flaggedToday") or [])
                   if k.startswith(today + "|")}
    new_rows = {}
    for r in new.get("rows") or []:
        if qualifies(r, today):
            new_rows[line_key(r)] = r
    old_rows = {}
    for r in prev.get("rows") or []:
        if r.get("gameDate") == today:
            old_rows[line_key(r)] = r
    old_in_strict_slice = {k for k, r in old_rows.items()
                    if qualifies(r, today) and in_slice_strict(r)}
    pushed_today = {k for k in (prev.get("pushedToday") or [])
                    if k.startswith(today + "|")}

    alerts = []
    records = []
    pushed_keys = []
    kinds = {"first-flag": 0, "crossed": 0}

    # (i) first-flag slice lines — in flaggedToday order (deterministic)
    for k in new.get("flaggedToday") or []:
        if k in old_flagged:
            continue
        r = new_rows.get(k)
        if r is None or not in_slice(r):
            continue
        if k in pushed_today:
            continue  # already pushed today; push is once per day
        text = fmt_alert(r)
        note = flip_note(r, old_flagged)
        if note:
            text += f"\n{note}"
        alerts.append(text)
        records.append(alert_record(r, crossed=False, note=note))
        pushed_keys.append(k)
        kinds["first-flag"] += 1

    # (ii) crossed-into-slice lines — in new-rows order (deterministic).
    # Restricted bar (Dec 6 2026): only crosses at fairProb >= 0.60 AND
    # bestEv >= 10.0 alert. A line that sat in the normal slice last
    # snapshot without meeting the strict bar is NOT "already in" — it
    # stays eligible until it reaches the strict bar.
    for r in new.get("rows") or []:
        k = line_key(r)
        if k not in old_flagged:
            continue
        if k not in new_rows or not in_slice_strict(new_rows[k]):
            continue
        if k in old_in_strict_slice:
            continue  # was already in the strict slice last snapshot; already pushed
        if k in pushed_today:
            continue  # already pushed today; push is once per day
        text = fmt_alert(r, crossed=True)
        note = flip_note(r, old_flagged)
        if note:
            text += f"\n{note}"
        alerts.append(text)
        records.append(alert_record(r, crossed=True, note=note))
        pushed_keys.append(k)
        kinds["crossed"] += 1

    stats = {
        "today": today,
        "oldFlagged": len(old_flagged),
        "newFlagged": len(new_flagged),
        "firstFlagAlerts": kinds["first-flag"],
        "crossedAlerts": kinds["crossed"],
        "totalAlerts": len(alerts),
    }
    return alerts, records, pushed_keys, stats


def load_board(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_board_with_pushes(new_path, new, batches, pushed,
                           nhl_batches=None, nhl_pushed=None):
    """Write recentPushes + pushedToday into the new board.json (compact,
    like build_board.py) so the board can show a tapped push's lines
    and the next run knows which lines already pushed today. Called on
    every run — even with no new alerts — so a refresh never wipes the
    batches / pushed keys carried forward from the prev board.
    nhl_batches / nhl_pushed (when not None) are written into the
    "nhl" section the same way; pass None to leave the nhl section
    untouched (that is the gated-off state — the NHL paper trial
    never writes push state)."""
    new["recentPushes"] = batches
    new["pushedToday"] = pushed
    if nhl_batches is not None or nhl_pushed is not None:
        nhl = new.get("nhl") or {}
        if nhl_batches is not None:
            nhl["recentPushes"] = nhl_batches
        if nhl_pushed is not None:
            nhl["pushedToday"] = nhl_pushed
        new["nhl"] = nhl
    with open(new_path, "w", encoding="utf-8") as f:
        json.dump(new, f, separators=(",", ":"))


def send_push(app_id, api_key, alerts, batch_id, sport="nba"):
    n = len(alerts)
    segments, filters = audience_for(sport)
    heading = (f"Sharp Lines: {n} new placeable line"
               f"{'s' if n != 1 else ''}")
    if sport != "nba":
        heading = (f"Sharp Lines ({sport.upper()}): {n} new placeable "
                   f"line{'s' if n != 1 else ''}")
    body = {
        "app_id": app_id,
        "headings": {"en": heading},
        "contents": {"en": "\n\n".join(alerts)},
        "url": BOARD_URL + "?push=" + batch_id,
        "data": {"kind": "slice-alert", "count": n, "batch": batch_id},
    }
    if filters is not None:
        # OneSignal ignores included_segments when filters are set and
        # warns it will become an error — send filters only.
        body["filters"] = filters
    else:
        body["included_segments"] = segments
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Basic {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload


def prepare(prev_path, new_path, payload_path):
    """Phase 1 — runs BEFORE the board is committed/deployed. Computes
    the alerts for this refresh, writes recentPushes + pushedToday
    into board.json, and writes the push payload for the send step.
    Returns 0, or 1 if the new board is unreadable. Never sends.
    Note: pushedToday is recorded here, optimistically — if the later
    send fails, those lines will not re-push (the chat watcher is the
    safety net for them, and it alerts independently)."""
    try:
        new = load_board(new_path)
    except (OSError, ValueError) as e:
        print(f"ERROR: cannot read new board {new_path}: {e}", file=sys.stderr)
        return 1
    try:
        prev = load_board(prev_path)
    except (OSError, ValueError) as e:
        # First run / missing prev board: treat as empty, so every
        # in-slice line in the new board is a first-flag alert.
        print(f"WARN: cannot read prev board {prev_path}: {e} "
              f"(treating as empty)", file=sys.stderr)
        prev = {}

    snap_at = new.get("snapshotAt") or ""
    try:
        snap_dt = (datetime.fromisoformat(snap_at.replace("Z", "+00:00"))
                   .astimezone(ET))
    except ValueError:
        snap_dt = datetime.now(ET)
    today = snap_dt.strftime("%Y-%m-%d")
    # One batch per refresh: the push URL carries ?push=<batch id> so a
    # tap opens the board on exactly that push's lines.
    batch_id = snap_dt.strftime("%Y%m%d-%H%M")
    batch_time = snap_dt.strftime("%I:%M %p").lstrip("0")
    day_prefix = snap_dt.strftime("%Y%m%d")
    batches = [b for b in (prev.get("recentPushes") or [])
               if isinstance(b, dict)
               and str(b.get("id", "")).startswith(day_prefix)]
    batches = batches[-10:]
    pushed = [k for k in (prev.get("pushedToday") or [])
              if k.startswith(today + "|")]

    # NBA tiers (Dec 19 2026): one push per newly tiered
    # lineKey (tiersToday diff). recentPushes batches and
    # pushedToday keep their existing shape (records now carry
    # tier/stake/lineKey) so the board's tapped-push view and
    # morning_comparison's pushed_keys_for keep working.
    tier_pushes, records, pushed_keys, stats = compute_tier_alerts(
        prev, new, today)
    print(json.dumps(stats))
    if tier_pushes:
        batches = (batches + [{"id": batch_id, "time": batch_time,
                               "alerts": records}])[-10:]
        # A re-run of the same refresh must not duplicate the batch:
        # drop any earlier batch with this id (keep the newest).
        seen_ids = set()
        deduped = []
        for b in reversed(batches):
            if b["id"] in seen_ids:
                continue
            seen_ids.add(b["id"])
            deduped.append(b)
        batches = list(reversed(deduped))[-10:]
        pushed = pushed + pushed_keys

    # NHL live (Dec 19 2026): one push per newly live lineKey
    # (nhl.liveToday diff) — Shots on Goal 52%+ with 2+ sharp
    # anchors, $2. Non-live NHL lines never push. While
    # NHL_PUSH_ENABLED is off, nothing NHL is prepared or
    # written (lines stay pushable when the gate flips on).
    prev_nhl = prev.get("nhl") or {}
    new_nhl = new.get("nhl") or {}
    nhl_live_pushes, nhl_records, nhl_pushed_keys, nhl_stats = \
        compute_nhl_live_alerts(prev_nhl, new_nhl, today)
    print(json.dumps({"sport": "nhl", **nhl_stats}))
    nhl_batches = [b for b in (prev_nhl.get("recentPushes") or [])
                   if isinstance(b, dict)
                   and str(b.get("id", "")).startswith(day_prefix)]
    nhl_batches = nhl_batches[-10:]
    nhl_pushed = [k for k in (prev_nhl.get("pushedToday") or [])
                  if k.startswith(today + "|")]
    nhl_batch_id = None
    if nhl_live_pushes:
        if NHL_PUSH_ENABLED:
            nhl_batch_id = batch_id + "-nhl"
            nhl_batches = (nhl_batches + [{"id": nhl_batch_id,
                                            "time": batch_time,
                                            "alerts": nhl_records}])[-10:]
            seen_ids = set()
            deduped = []
            for b in reversed(nhl_batches):
                if b["id"] in seen_ids:
                    continue
                seen_ids.add(b["id"])
                deduped.append(b)
            nhl_batches = list(reversed(deduped))[-10:]
            nhl_pushed = nhl_pushed + nhl_pushed_keys
            print(f"PREPARED NHL: {len(nhl_live_pushes)} live "
                  f"line(s) for batch {nhl_batch_id}.")
        else:
            print(f"NHL_GATED_OFF: {len(nhl_live_pushes)} live "
                  f"line(s) would have pushed (gate off) — not "
                  f"prepared, not sent.")
            nhl_live_pushes = []

    if NHL_PUSH_ENABLED:
        save_board_with_pushes(new_path, new, batches, pushed,
                               nhl_batches, nhl_pushed)
    else:
        save_board_with_pushes(new_path, new, batches, pushed)

    def _push_payload(pushes):
        return [{k: p[k] for k in ("lineKey", "sport", "tier",
                                   "stake", "title", "body", "url")}
                for p in pushes]

    with open(payload_path, "w", encoding="utf-8") as f:
        json.dump({"batch_id": batch_id if tier_pushes else None,
                   "tier_pushes": _push_payload(tier_pushes),
                   "alerts": [p["body"] for p in tier_pushes],
                   "nhl_batch_id": nhl_batch_id,
                   "nhl_live_pushes": _push_payload(nhl_live_pushes),
                   "nhl_alerts": [p["body"] for p in nhl_live_pushes]},
                  f)
    if not tier_pushes:
        print("NO_NEW_TIER_LINES — nothing to push.")
    else:
        print(f"PREPARED: {len(tier_pushes)} tier line(s) for "
              f"batch {batch_id}.")
    return 0


def send_tier_push(app_id, api_key, push, sport="nba"):
    """Send ONE tier/live notification (Dec 19 2026): title
    "A" / "B" / "C" / "NHL" (tier letter only), body the
    line, click URL the board's landing banner for the
    lineKey. Audience = the sport's segment/tag filter."""
    segments, filters = audience_for(sport)
    body = {
        "app_id": app_id,
        "headings": {"en": push["title"]},
        "contents": {"en": push["body"]},
        "url": push["url"],
        "data": {"kind": "tier-alert", "sport": sport,
                 "tier": push.get("tier"),
                 "stake": push.get("stake"),
                 "lineKey": push.get("lineKey")},
    }
    if filters is not None:
        # OneSignal ignores included_segments when filters are set and
        # warns it will become an error — send filters only.
        body["filters"] = filters
    else:
        body["included_segments"] = segments
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Basic {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload


def _send_tier_one(app_id, api_key, push, sport="nba"):
    """Send one tier/live push. Returns 0 (sent) or 1 (failed)."""
    label = "" if sport == "nba" else f" [{sport}]"
    try:
        result = send_tier_push(app_id, api_key, push, sport=sport)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        print(f"ERROR{label}: OneSignal HTTP {e.code}: {detail}",
              file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        print(f"ERROR{label}: OneSignal request failed: {e}",
              file=sys.stderr)
        return 1
    notif_id = result.get("id")
    if not notif_id:
        print(f"WARN{label}: OneSignal returned no notification id "
              f"(likely zero subscribers): {result}", file=sys.stderr)
        return 1
    print(f"PUSH_SENT{label}: notification {notif_id}, "
          f"{push['title']} {push.get('lineKey')}, "
          f"recipients={result.get('recipients')}")
    return 0


def _send_one(app_id, api_key, alerts, batch_id, sport="nba"):
    """Send one sport's batch. Returns 0 (sent) or 1 (failed).
    The NBA log lines are byte-identical to the pre-sport version;
    other sports get a [sport] tag in their lines."""
    label = "" if sport == "nba" else f" [{sport}]"
    try:
        result = send_push(app_id, api_key, alerts, batch_id, sport=sport)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        print(f"ERROR{label}: OneSignal HTTP {e.code}: {detail}",
              file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        print(f"ERROR{label}: OneSignal request failed: {e}", file=sys.stderr)
        return 1

    notif_id = result.get("id")
    if not notif_id:
        # HTTP 200 but no id = no valid subscriptions in the audience.
        print(f"WARN{label}: OneSignal returned no notification id "
              f"(likely zero subscribers): {result}", file=sys.stderr)
        return 1
    print(f"PUSH_SENT{label}: notification {notif_id}, {len(alerts)} "
          f"line(s), recipients={result.get('recipients')}")
    return 0


def send_payload(payload_path):
    """Phase 2 — runs AFTER the board is deployed, so a tap opens the
    fresh board (with this push's batch already in it). Sends the
    payload written by prepare(). Returns 0 (sent or nothing to send)
    or 1 on failure. NBA and NHL are separate OneSignal sends (each
    sport has its own tag-filtered audience); NHL is skipped entirely
    while NHL_PUSH_ENABLED is False."""
    try:
        with open(payload_path, encoding="utf-8") as f:
            payload = json.load(f)
    except (OSError, ValueError) as e:
        print(f"ERROR: cannot read push payload {payload_path}: {e}",
              file=sys.stderr)
        return 1
    tier_pushes = payload.get("tier_pushes")
    nhl_live_pushes = payload.get("nhl_live_pushes")
    alerts = payload.get("alerts") or []
    batch_id = payload.get("batch_id") or ""
    nhl_alerts = payload.get("nhl_alerts") or []
    nhl_batch_id = payload.get("nhl_batch_id") or ""
    # Tier payloads (Dec 19 2026) send one notification per
    # line. A legacy payload without tier keys (stale file from
    # before the tier rollout) falls back to the batch send.
    legacy = tier_pushes is None and nhl_live_pushes is None
    tier_pushes = tier_pushes or []
    nhl_live_pushes = nhl_live_pushes or []
    if not tier_pushes and not nhl_live_pushes \
            and not (legacy and (alerts or nhl_alerts)):
        print("NO_NEW_TIER_LINES — nothing to push.")
        return 0

    app_id = os.environ.get("ONESIGNAL_APP_ID")
    api_key = os.environ.get("ONESIGNAL_API_KEY")
    if not app_id or not api_key:
        print("SKIP: ONESIGNAL_APP_ID / ONESIGNAL_API_KEY not set — "
              "push not configured yet. Lines that would have pushed:",
              file=sys.stderr)
        for p in tier_pushes:
            print(f"  {p['title']} "
                  + p["body"].replace("\n", " | "), file=sys.stderr)
        for p in nhl_live_pushes:
            print(f"  [nhl] {p['title']} "
                  + p["body"].replace("\n", " | "), file=sys.stderr)
        if legacy:
            for a in alerts:
                print("  " + a.replace("\n", " | "), file=sys.stderr)
            for a in nhl_alerts:
                print("  [nhl] " + a.replace("\n", " | "),
                      file=sys.stderr)
        return 0

    rc = 0
    for p in tier_pushes:
        rc = _send_tier_one(app_id, api_key, p, sport="nba") or rc
    if nhl_live_pushes:
        if not NHL_PUSH_ENABLED:
            # Belt and braces: prepare() never puts NHL pushes
            # in the payload while the gate is off, but never
            # send them if one slips through (stale payload).
            print("NHL_GATED_OFF: NHL pushes in payload but gate "
                  "is off — not sending.", file=sys.stderr)
        else:
            for p in nhl_live_pushes:
                rc = _send_tier_one(app_id, api_key, p,
                                    sport="nhl") or rc
    if legacy:
        if alerts:
            rc = _send_one(app_id, api_key, alerts, batch_id,
                           sport="nba") or rc
        if nhl_alerts and NHL_PUSH_ENABLED:
            rc = _send_one(app_id, api_key, nhl_alerts,
                           nhl_batch_id, sport="nhl") or rc
    return rc


def dry_run(prev_path, new_path):
    """--dry-run: compute what WOULD be sent (both sports) and print
    the audiences + payloads as JSON. Writes nothing, sends nothing,
    needs no API key. Use it to verify the per-sport audience logic
    before SPORT_FILTER_ENABLED is flipped on. "filters" is the
    audience under the current flag; "filters_if_enabled" is what the
    tag filter would be, so the filter logic can be checked while
    the flag is still off."""
    try:
        new = load_board(new_path)
    except (OSError, ValueError) as e:
        print(f"ERROR: cannot read new board {new_path}: {e}", file=sys.stderr)
        return 1
    try:
        prev = load_board(prev_path)
    except (OSError, ValueError):
        prev = {}
    snap_at = new.get("snapshotAt") or ""
    try:
        snap_dt = (datetime.fromisoformat(snap_at.replace("Z", "+00:00"))
                   .astimezone(ET))
    except ValueError:
        snap_dt = datetime.now(ET)
    today = snap_dt.strftime("%Y-%m-%d")
    batch_id = snap_dt.strftime("%Y%m%d-%H%M")
    out = {"sport_filter_enabled": SPORT_FILTER_ENABLED,
           "nhl_push_enabled": NHL_PUSH_ENABLED,
           "today": today}
    nba_pushes, _r, _k, nba_stats = compute_tier_alerts(
        prev, new, today)
    nhl_pushes, _r2, _k2, nhl_stats = compute_nhl_live_alerts(
        prev.get("nhl") or {}, new.get("nhl") or {}, today)
    for sport, pushes, stats in (("nba", nba_pushes, nba_stats),
                                 ("nhl", nhl_pushes, nhl_stats)):
        segments, filters = audience_for(sport)
        out[sport] = {
            "segments": segments,
            "filters": filters,
            "filters_if_enabled": sport_filters(sport),
            "batch_id": batch_id + ("-nhl" if sport == "nhl" else ""),
            "push_count": len(pushes),
            "pushes": [{k: p[k] for k in
                        ("lineKey", "tier", "stake", "title",
                         "body", "url")} for p in pushes],
            "stats": stats,
            "would_send": bool(pushes) and (
                sport == "nba" or NHL_PUSH_ENABLED),
        }
    print(json.dumps(out, indent=2))
    return 0


def main(argv):
    args = argv[1:]
    if args and args[0] == "--dry-run":
        if len(args) != 3:
            print("usage: send_push_alerts.py --dry-run "
                  "<prev_board.json> <new_board.json>", file=sys.stderr)
            return 2
        return dry_run(args[1], args[2])
    if args and args[0] == "--prepare-only":
        if len(args) != 4:
            print("usage: send_push_alerts.py --prepare-only "
                  "<prev_board.json> <new_board.json> <payload.json>",
                  file=sys.stderr)
            return 2
        return prepare(args[1], args[2], args[3])
    if args and args[0] == "--send-only":
        if len(args) != 2:
            print("usage: send_push_alerts.py --send-only <payload.json>",
                  file=sys.stderr)
            return 2
        return send_payload(args[1])
    if len(args) != 2:
        print("usage: send_push_alerts.py <prev_board.json> "
              "<new_board.json>",
              file=sys.stderr)
        return 2
    rc = prepare(args[0], args[1], "/tmp/push_payload.json")
    if rc != 0:
        return rc
    return send_payload("/tmp/push_payload.json")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
