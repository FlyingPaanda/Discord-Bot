"""Weekly Sleeper fantasy football recap -> Discord webhook.

Env vars:
  SLEEPER_LEAGUE_ID    (required) your Sleeper league id
  DISCORD_WEBHOOK_URL  (required unless DRY_RUN=1)
  ANTHROPIC_API_KEY    (optional) enables a fresh AI-written blurb every week;
                       without it, a random pre-written blurb is used
  WEEK                 (optional) force a specific week, e.g. 7
  DRY_RUN              (optional) set to 1 to print instead of posting
"""
import os
import random
import sys
from collections import defaultdict

import requests

API = "https://api.sleeper.app/v1"
LEAGUE_ID = os.environ["SLEEPER_LEAGUE_ID"]
DRY_RUN = os.environ.get("DRY_RUN") == "1"
MODEL = "claude-haiku-5-5"
PLAYOFF_SPOTS = 8  # top 8 are "Seeking the Mikki"; everyone below is "Luedtke Bound"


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


# Used when no ANTHROPIC_API_KEY is set, or if the API call fails.
FALLBACK_BLURBS = [
    "{w} came out swinging and left everyone else feeling inadequate. {l}, meanwhile, "
    "put in the kind of performance that makes you wonder if the lineup was set blindfolded.",
    "{w} satisfied the league this week, and nobody was left wanting more. {l} "
    "couldn't get it up when it mattered. Maybe next week, champ.",
    "{w} was packing serious heat this week. {l} was packing nothing, and the scoreboard shows it.",
    "{w} went deep and finished strong. {l} finished early and left everyone disappointed.",
    "Hats off to {w} for a performance worth bragging about. {l}, please keep your "
    "lineup to yourself until it's ready for public viewing.",
]


def fallback_blurb(winner, weenie):
    return random.choice(FALLBACK_BLURBS).format(w=winner, l=weenie)


def generate_blurb(week, winner, w_pts, weenie, l_pts):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return fallback_blurb(winner, weenie)

    prompt = (
        f"You write the weekly trash-talk blurb for a group of friends' fantasy football "
        f"league Discord. Week {week}: the Winner (highest score) is {winner} with "
        f"{w_pts:.2f} points. The Weenie (lowest score) is {weenie} with {l_pts:.2f} points.\n\n"
        "Write 2-3 short sentences roasting the Weenie and hyping the Winner. Tone: cheeky, "
        "a little bit inappropriate, the kind of innuendo and crude humor friends use on each "
        "other (PG-13). No slurs, nothing explicit, nothing about anyone's real family, body, "
        "or personal life; only roast their fantasy performance. Use the team names given. "
        "No hashtags. Output only the blurb."
    )
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": MODEL,
                "max_tokens": 300,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=30,
        )
        r.raise_for_status()
        text = "".join(
            b.get("text", "") for b in r.json()["content"] if b.get("type") == "text"
        ).strip()
        return text or fallback_blurb(winner, weenie)
    except Exception as e:  # never let the blurb break the weekly post
        print(f"Blurb generation failed ({e}); using fallback.")
        return fallback_blurb(winner, weenie)


def total_pts(r):
    s = r["settings"]
    return s.get("fpts", 0) + s.get("fpts_decimal", 0) / 100


def head_to_head_games(last_week):
    """Every played regular-season game through last_week: (roster_a, roster_b, pts_a, pts_b)."""
    games = []
    for wk in range(1, last_week + 1):
        groups = defaultdict(list)
        for m in get(f"/league/{LEAGUE_ID}/matchups/{wk}"):
            if m.get("matchup_id") is not None:
                groups[m["matchup_id"]].append(m)
        for pair in groups.values():
            if len(pair) != 2:
                continue
            a, b = pair
            pa, pb = a.get("points") or 0, b.get("points") or 0
            if pa == 0 and pb == 0:
                continue  # game hasn't been played
            games.append((a["roster_id"], b["roster_id"], pa, pb))
    return games


def seed_teams(rosters, games, names=None):
    """Order teams by wins, then break ties:
      - 2-team tie: head-to-head record, then points in their head-to-head games, then total PF
      - 3+ team tie: record in games among the tied teams, then total PF
    Tie details are printed to the run log (not posted to Discord)."""
    names = names or {}
    by_wins = defaultdict(list)
    for r in rosters:
        s = r["settings"]
        by_wins[s.get("wins", 0) + 0.5 * s.get("ties", 0)].append(r)

    ordered = []
    for wins in sorted(by_wins, reverse=True):
        group = by_wins[wins]
        if len(group) > 1:
            ids = {r["roster_id"] for r in group}
            h2h_wins = defaultdict(float)
            h2h_games = defaultdict(int)
            h2h_pts = defaultdict(float)
            for a, b, pa, pb in games:
                if a in ids and b in ids:
                    h2h_games[a] += 1
                    h2h_games[b] += 1
                    h2h_pts[a] += pa
                    h2h_pts[b] += pb
                    if pa > pb:
                        h2h_wins[a] += 1
                    elif pb > pa:
                        h2h_wins[b] += 1
                    else:
                        h2h_wins[a] += 0.5
                        h2h_wins[b] += 0.5

            def pct(r):
                rid = r["roster_id"]
                return h2h_wins[rid] / h2h_games[rid] if h2h_games[rid] else 0

            if len(group) == 2:
                key = lambda r: (pct(r), h2h_pts[r["roster_id"]], total_pts(r))
            else:
                key = lambda r: (pct(r), total_pts(r))
            group.sort(key=key, reverse=True)

            print(f"Tie at {wins:g} wins ({len(group)} teams), in seed order:")
            for r in group:
                rid = r["roster_id"]
                print(
                    f"  {names.get(rid, rid)}: h2h {h2h_wins[rid]:g}-"
                    f"{h2h_games[rid] - h2h_wins[rid]:g}, "
                    f"h2h pts {h2h_pts[rid]:.2f}, PF {total_pts(r):.2f}"
                )
        ordered.extend(group)
    return ordered


def build_recap(week):
    names, rosters = load_teams()
    matchups = [
        m for m in get(f"/league/{LEAGUE_ID}/matchups/{week}")
        if m.get("matchup_id") is not None and (m.get("points") or 0) > 0
    ]

    if not matchups:
        return None  # nothing played yet (offseason / early week)

    ranked = sorted(matchups, key=lambda m: m["points"], reverse=True)
    top, low = ranked[0], ranked[-1]
    winner, weenie = names[top["roster_id"]], names[low["roster_id"]]

    paragraph = (
        f"This week's **Winner** is **{winner}**, who put up {top['points']:.2f} points. "
        f"At the other end of the spectrum, the **Weenie** is **{weenie}**, "
        f"who limped in with just {low['points']:.2f}."
    )
    blurb = generate_blurb(week, winner, top["points"], weenie, low["points"])

    league = get(f"/league/{LEAGUE_ID}")
    playoff_start = (league.get("settings") or {}).get("playoff_week_start") or 15
    last_reg_week = min(week, playoff_start - 1)  # regular-season games only
    standings = seed_teams(rosters, head_to_head_games(last_reg_week), names)

    def standing_line(seed, r):
        s = r["settings"]
        record = f"{s.get('wins', 0)}-{s.get('losses', 0)}"
        if s.get("ties"):
            record += f"-{s['ties']}"
        return f"{seed}. {names[r['roster_id']]} ({record}, {total_pts(r):.1f} PF)"

    lines = [paragraph, "", blurb, "", "**🏆 Seeking the Mikki**"]
    for i, r in enumerate(standings[:PLAYOFF_SPOTS], 1):
        lines.append(standing_line(i, r))

    lines += ["", "**📉 Luedtke Bound**"]
    for i, r in enumerate(standings[PLAYOFF_SPOTS:], PLAYOFF_SPOTS + 1):
        lines.append(standing_line(i, r))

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


def find_week():
    """Pick the week to recap: the WEEK override, else the most recent week with scores.

    Sleeper can roll its "current" week forward before Tuesday's run, so we walk
    backward from the reported week until we find one where games were played."""
    forced = os.environ.get("WEEK")
    if forced:
        return int(forced)

    state = get("/state/nfl")
    if state.get("season_type") in ("off", "pre"):
        print(f"NFL season_type is {state.get('season_type')!r}; nothing to recap.")
        return None

    for wk in range(state["week"], 0, -1):
        games = get(f"/league/{LEAGUE_ID}/matchups/{wk}")
        if any(m.get("matchup_id") is not None and (m.get("points") or 0) > 0 for m in games):
            return wk
    return None


def main():
    week = find_week()
    if week is None:
        print("No week with scores found; skipping.")
        return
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
