"""Weekly Sleeper fantasy football recap -> Discord webhook.

Env vars:
  SLEEPER_LEAGUE_ID    (required) your Sleeper league id
  DISCORD_WEBHOOK_URL  (required unless DRY_RUN=1)
  WEEK                 (optional) force a specific week, e.g. 7
  DRY_RUN              (optional) set to 1 to print instead of posting
"""
import os
import sys
from collections import defaultdict

import requests

API = "https://api.sleeper.app/v1"
LEAGUE_ID = os.environ["SLEEPER_LEAGUE_ID"]
DRY_RUN = os.environ.get("DRY_RUN") == "1"


def get(path):
    r = requests.get(f"{API}{path}", timeout=20)
    r.raise_for_status()
    return r.json()


def load_teams():
    users = {u["user_id"]: u for u in get(f"/league/{LEAGUE_ID}/users")}
    rosters = get(f"/league/{LEAGUE_ID}/rosters")
    names = {}
    for r in rosters:
        u = users.get(r.get("owner_id"), {})
        team_name = (u.get("metadata") or {}).get("team_name")
        names[r["roster_id"]] = team_name or u.get("display_name") or f"Team {r['roster_id']}"
    return names, rosters


def bench_points(m):
    starters = set(m.get("starters") or [])
    pp = m.get("players_points") or {}
    return sum(v for p, v in pp.items() if p not in starters)


def build_recap(week):
    names, rosters = load_teams()
    matchups = get(f"/league/{LEAGUE_ID}/matchups/{week}")

    if not any((m.get("points") or 0) > 0 for m in matchups):
        return None  # nothing played yet (offseason / early week)

    # Group into head-to-head pairs
    groups = defaultdict(list)
    for m in matchups:
        if m.get("matchup_id") is not None:
            groups[m["matchup_id"]].append(m)

    results = []  # (winner_id, loser_id, winner_pts, loser_pts)
    for pair in groups.values():
        if len(pair) != 2:
            continue
        a, b = sorted(pair, key=lambda x: x["points"], reverse=True)
        results.append((a["roster_id"], b["roster_id"], a["points"], b["points"]))

    lines = [f"**Scoreboard**"]
    for w, l, wp, lp in sorted(results, key=lambda r: r[2], reverse=True):
        lines.append(f"🏆 **{names[w]}** {wp:.2f} def. {names[l]} {lp:.2f}")

    all_scores = sorted(matchups, key=lambda m: m["points"], reverse=True)
    top, low = all_scores[0], all_scores[-1]
    blowout = max(results, key=lambda r: r[2] - r[3])
    closest = min(results, key=lambda r: r[2] - r[3])
    bench = max(matchups, key=bench_points)

    lines += [
        "",
        "**Awards**",
        f"🔥 High score: {names[top['roster_id']]} ({top['points']:.2f})",
        f"🧊 Low score: {names[low['roster_id']]} ({low['points']:.2f})",
        f"💥 Biggest blowout: {names[blowout[0]]} over {names[blowout[1]]} by {blowout[2] - blowout[3]:.2f}",
        f"😰 Nail-biter: {names[closest[0]]} edged {names[closest[1]]} by {closest[2] - closest[3]:.2f}",
        f"🪑 Bench disaster: {names[bench['roster_id']]} left {bench_points(bench):.2f} pts on the bench",
    ]

    def total_pts(r):
        s = r["settings"]
        return s.get("fpts", 0) + s.get("fpts_decimal", 0) / 100

    standings = sorted(
        rosters,
        key=lambda r: (r["settings"].get("wins", 0), total_pts(r)),
        reverse=True,
    )
    lines += ["", "**Standings**"]
    for i, r in enumerate(standings, 1):
        s = r["settings"]
        record = f"{s.get('wins', 0)}-{s.get('losses', 0)}"
        if s.get("ties"):
            record += f"-{s['ties']}"
        lines.append(f"{i}. {names[r['roster_id']]} ({record}, {total_pts(r):.1f} PF)")

    return "\n".join(lines)


def post_to_discord(week, text):
    payload = {
        "embeds": [
            {
                "title": f"🏈 Week {week} League Recap",
                "description": text[:4000],  # embed description limit is 4096
                "color": 0x1F8B4C,
            }
        ]
    }
    r = requests.post(os.environ["DISCORD_WEBHOOK_URL"], json=payload, timeout=20)
    r.raise_for_status()


def main():
    week = int(os.environ.get("WEEK") or get("/state/nfl")["week"])
    recap = build_recap(week)
    if recap is None:
        print(f"No scores found for week {week}; skipping.")
        return
    if DRY_RUN:
        print(f"Week {week} League Recap\n\n{recap}")
    else:
        post_to_discord(week, recap)
        print(f"Posted week {week} recap.")


if __name__ == "__main__":
    sys.exit(main())
