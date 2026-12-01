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

Placeable slice: fairProb >= 0.55 AND bestEv >= 5.0 (same rule as the chat
watcher, run_watcher.py). Alert kinds mirror the watcher:
  - first-flag: lineKey in new flaggedToday but not in old flaggedToday,
    with in-slice values in the new snapshot.
  - crossed-into-slice: lineKey in old flaggedToday (flagged earlier today
    below the slice), in-slice in the new snapshot, and NOT in-slice in the
    previous snapshot's rows.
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
    return (r.get("fairProb") or 0) >= 0.55 and (r.get("bestEv") or 0) >= 5.0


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
    old_in_slice = {k for k, r in old_rows.items()
                    if qualifies(r, today) and in_slice(r)}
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

    # (ii) crossed-into-slice lines — in new-rows order (deterministic)
    for r in new.get("rows") or []:
        k = line_key(r)
        if k not in old_flagged:
            continue
        if k not in new_rows or not in_slice(new_rows[k]):
            continue
        if k in old_in_slice:
            continue  # was already in-slice last snapshot; already pushed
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


def save_board_with_pushes(new_path, new, batches, pushed):
    """Write recentPushes + pushedToday into the new board.json (compact,
    like build_board.py) so the board can show a tapped push's lines
    and the next run knows which lines already pushed today. Called on
    every run — even with no new alerts — so a refresh never wipes the
    batches / pushed keys carried forward from the prev board."""
    new["recentPushes"] = batches
    new["pushedToday"] = pushed
    with open(new_path, "w", encoding="utf-8") as f:
        json.dump(new, f, separators=(",", ":"))


def send_push(app_id, api_key, alerts, batch_id):
    n = len(alerts)
    body = {
        "app_id": app_id,
        "included_segments": ["Active Subscriptions"],
        "headings": {"en": f"Sharp Lines: {n} new placeable line"
                           f"{'s' if n != 1 else ''}"},
        "contents": {"en": "\n\n".join(alerts)},
        "url": BOARD_URL + "?push=" + batch_id,
        "data": {"kind": "slice-alert", "count": n, "batch": batch_id},
    }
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
    save_board_with_pushes(new_path, new, batches, pushed)
    with open(payload_path, "w", encoding="utf-8") as f:
        json.dump({"batch_id": batch_id if alerts else None,
                   "alerts": alerts}, f)
    if not alerts:
        print("NO_NEW_SLICE_LINES — nothing to push.")
    else:
        print(f"PREPARED: {len(alerts)} line(s) for batch {batch_id}.")
    return 0


def send_payload(payload_path):
    """Phase 2 — runs AFTER the board is deployed, so a tap opens the
    fresh board (with this push's batch already in it). Sends the
    payload written by prepare(). Returns 0 (sent or nothing to send)
    or 1 on failure."""
    try:
        with open(payload_path, encoding="utf-8") as f:
            payload = json.load(f)
    except (OSError, ValueError) as e:
        print(f"ERROR: cannot read push payload {payload_path}: {e}",
              file=sys.stderr)
        return 1
    alerts = payload.get("alerts") or []
    batch_id = payload.get("batch_id") or ""
    if not alerts:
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
        return 0

    try:
        result = send_push(app_id, api_key, alerts, batch_id)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        print(f"ERROR: OneSignal HTTP {e.code}: {detail}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        print(f"ERROR: OneSignal request failed: {e}", file=sys.stderr)
        return 1

    notif_id = result.get("id")
    if not notif_id:
        # HTTP 200 but no id = no valid subscriptions in the audience.
        print(f"WARN: OneSignal returned no notification id "
              f"(likely zero subscribers): {result}", file=sys.stderr)
        return 1
    print(f"PUSH_SENT: notification {notif_id}, {len(alerts)} line(s), "
          f"recipients={result.get('recipients')}")
    return 0


def main(argv):
    args = argv[1:]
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
