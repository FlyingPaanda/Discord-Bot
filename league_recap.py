Python
League recap
 · PY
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
 
 
def build_recap(week):
    names, rosters = load_teams()
    matchups = [m for m in get(f"/league/{LEAGUE_ID}/matchups/{week}") if m.get("points") is not None]
 
    if not any(m["points"] > 0 for m in matchups):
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
 
    def total_pts(r):
        s = r["settings"]
        return s.get("fpts", 0) + s.get("fpts_decimal", 0) / 100
 
    standings = sorted(
        rosters,
        key=lambda r: (r["settings"].get("wins", 0), total_pts(r)),
        reverse=True,
    )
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
