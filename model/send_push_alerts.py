#!/usr/bin/env python3
"""Sharp Lines OneSignal push alerts — workflow step (DRAFT, not wired up).

Runs AFTER model/build_board.py in the GitHub Actions workflow. Diffs the
PREVIOUS board.json (saved to /tmp/board_prev.json before the build ran)
against the NEW board.json, and sends ONE OneSignal push notification with
the new placeable-slice lines, or sends nothing when there are none.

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

Placeable slice (Dec 18 2026, George): fairProb >= 0.60 AND bestEv >= 5.0,
or 0.55 <= fairProb < 0.60 AND bestEv >= 8.0 (same rule as the chat
watcher, run_watcher.py). Alert kinds mirror the watcher:
  - first-flag: lineKey in new flaggedToday but not in old flaggedToday,
    with in-slice values in the new snapshot.
  - crossed-into-slice: lineKey in old flaggedToday (flagged earlier today
    below the slice), in the STRICT slice in the new snapshot
    (fairProb >= 0.60 AND bestEv >= 10.0 — Dec 6 2026 review, George:
    crossed lines were a losing pocket, so crossings need both bars),
    and NOT in the strict slice in the previous snapshot's rows.
  - FLIP: opposite side of the same line was flagged earlier today
    (row flip/flipSide fields first, else the opposite lineKey in old
    flaggedToday).

Formatting of each alert line mirrors run_watcher.fmt_alert:
  "GAME — Player Market Side Line, Book odds, +X% EV, ~Y% hit"
  + " (crossed into slice)" when crossed, FLIP note on its own line.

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
The flag starts OFF; while off, sending is exactly as before
(segment "Active Subscriptions", no filtering). Flip it on only
after subscribers have set their toggles and their tags are
confirmed. NHL pushes are built but gated off behind
NHL_PUSH_ENABLED (paper trial) — no NHL push is ever prepared
or sent while it is False.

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

# NHL pushes are built but gated OFF (paper trial, Dec 2 2026).
# When True, the "nhl" section of board.json is diffed and sent
# like NBA (same slice rules, once-per-day dedup via
# nhl.pushedToday). While False, no NHL push is ever prepared or
# sent, and nhl.pushedToday is never written — so lines stay
# pushable when the gate flips on.
NHL_PUSH_ENABLED = False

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
            f"+{r['bestEv']:.1f}% EV, ~{round(r['fairProb'] * 100)}% hit")
    if crossed:
        text += " (crossed into slice)"
    return text


def alert_record(r, crossed=False, note=None):
    """Structured record for one alerted line, saved into board.json so
    tapping a push can show exactly that push's lines."""
    book = r.get("bestBook") or ""
    odds = r["dk"] if book == "DraftKings" else r["fd"]
    bet_link = (r.get("dkLink") if book == "DraftKings"
                else r.get("fdLink"))
    return {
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


def compute_alerts(prev, new, today):
    """Return (alert_texts, alert_records, pushed_keys, stats) for the
    prev -> new board diff. Records carry the same lines in structured
    form for the board's tapped-push view (see recentPushes).
    Push is once per day per line, like the chat watcher: a lineKey
    already in the prev board's pushedToday never alerts again today,
    even if it fades out of the slice and crosses back in."""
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
        "included_segments": segments,
        "headings": {"en": heading},
        "contents": {"en": "\n\n".join(alerts)},
        "url": BOARD_URL + "?push=" + batch_id,
        "data": {"kind": "slice-alert", "count": n, "batch": batch_id},
    }
    if filters is not None:
        body["filters"] = filters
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

    alerts, records, pushed_keys, stats = compute_alerts(prev, new, today)
    print(json.dumps(stats))
    if alerts:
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

    # NHL (Dec 2 2026, gated off — paper trial): the same diff on
    # the "nhl" section. Carried forward from the prev board's nhl
    # section, because build_board.py writes a fresh nhl section
    # each run (same as the NBA top level). While the gate is off,
    # nothing NHL is prepared, written, or put in the payload — the
    # would-be lines are only logged, so they stay pushable when
    # the gate flips on.
    prev_nhl = prev.get("nhl") or {}
    new_nhl = new.get("nhl") or {}
    nhl_alerts, nhl_records, nhl_pushed_keys, nhl_stats = compute_alerts(
        prev_nhl, new_nhl, today)
    print(json.dumps({"sport": "nhl", **nhl_stats}))
    nhl_batches = [b for b in (prev_nhl.get("recentPushes") or [])
                   if isinstance(b, dict)
                   and str(b.get("id", "")).startswith(day_prefix)]
    nhl_batches = nhl_batches[-10:]
    nhl_pushed = [k for k in (prev_nhl.get("pushedToday") or [])
                  if k.startswith(today + "|")]
    nhl_batch_id = None
    if nhl_alerts:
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
            print(f"PREPARED NHL: {len(nhl_alerts)} line(s) for batch "
                  f"{nhl_batch_id}.")
        else:
            print(f"NHL_GATED_OFF: {len(nhl_alerts)} line(s) would have "
                  f"pushed (gate off) — not prepared, not sent.")
            nhl_alerts = []

    if NHL_PUSH_ENABLED:
        save_board_with_pushes(new_path, new, batches, pushed,
                               nhl_batches, nhl_pushed)
    else:
        save_board_with_pushes(new_path, new, batches, pushed)
    with open(payload_path, "w", encoding="utf-8") as f:
        json.dump({"batch_id": batch_id if alerts else None,
                   "alerts": alerts,
                   "nhl_batch_id": nhl_batch_id,
                   "nhl_alerts": nhl_alerts}, f)
    if not alerts:
        print("NO_NEW_SLICE_LINES — nothing to push.")
    else:
        print(f"PREPARED: {len(alerts)} line(s) for batch {batch_id}.")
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
    alerts = payload.get("alerts") or []
    batch_id = payload.get("batch_id") or ""
    nhl_alerts = payload.get("nhl_alerts") or []
    nhl_batch_id = payload.get("nhl_batch_id") or ""
    if not alerts and not nhl_alerts:
        print("NO_NEW_SLICE_LINES — nothing to push.")
        return 0

    app_id = os.environ.get("ONESIGNAL_APP_ID")
    api_key = os.environ.get("ONESIGNAL_API_KEY")
    if not app_id or not api_key:
        print("SKIP: ONESIGNAL_APP_ID / ONESIGNAL_API_KEY not set — "
              "push not configured yet. Lines that would have pushed:",
              file=sys.stderr)
        for a in alerts:
            print("  " + a.replace("\n", " | "), file=sys.stderr)
        for a in nhl_alerts:
            print("  [nhl] " + a.replace("\n", " | "), file=sys.stderr)
        return 0

    rc = 0
    if alerts:
        rc = _send_one(app_id, api_key, alerts, batch_id, sport="nba") or rc
    if nhl_alerts:
        if not NHL_PUSH_ENABLED:
            # Belt and braces: prepare() never puts NHL alerts in the
            # payload while the gate is off, but never send them if
            # one ever slips through (e.g. a stale payload).
            print("NHL_GATED_OFF: NHL alerts in payload but gate is "
                  "off — not sending.", file=sys.stderr)
        else:
            rc = _send_one(app_id, api_key, nhl_alerts, nhl_batch_id,
                           sport="nhl") or rc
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
    for sport, p, n in (("nba", prev, new),
                        ("nhl", prev.get("nhl") or {}, new.get("nhl") or {})):
        alerts, _records, _keys, stats = compute_alerts(p, n, today)
        segments, filters = audience_for(sport)
        out[sport] = {
            "segments": segments,
            "filters": filters,
            "filters_if_enabled": sport_filters(sport),
            "batch_id": batch_id + ("-nhl" if sport == "nhl" else ""),
            "alert_count": len(alerts),
            "alerts": alerts,
            "stats": stats,
            "would_send": bool(alerts) and (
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
