"""Weekly Sleeper fantasy football recap -> Discord webhook.

Env vars:
  SLEEPER_LEAGUE_ID    (required) your Sleeper league id
  DISCORD_WEBHOOK_URL  (required unless DRY_RUN=1)
  ANTHROPIC_API_KEY    (optional) enables a fresh AI-written blurb every week;
                       without it, a random pre-written blurb is used
  WEEK                 (optional) force a specific week, e.g. 7
  MODE                 (optional) recap | bracket | champion | insight | offseason | auto (default auto)
  FEATURE              (optional) force one Wednesday insight, e.g. luck (see INSIGHTS below);
                       in offseason mode: countdown or flirt
  NFL_KICKOFF          (optional) NFL Week 1 kickoff date, YYYY-MM-DD; default is the Thursday after Labor Day
  OFFSEASON_DATE       (optional) pretend today is this date (YYYY-MM-DD), for testing offseason mode
  DRY_RUN              (optional) set to 1 to print instead of posting
"""
import calendar
import io
import json
import os
import random
import statistics
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import requests

API = "https://api.sleeper.app/v1"
LEAGUE_ID = os.environ["SLEEPER_LEAGUE_ID"]
DRY_RUN = os.environ.get("DRY_RUN") == "1"
# recap = Winner/Weenie recap, bracket = playoff brackets, auto = pick based on the calendar
MODE = (os.environ.get("MODE") or "auto").lower()
# True when GitHub started the run on its schedule (as opposed to a manual run)
SCHEDULED = (os.environ.get("SCHEDULED") or "").lower() == "true"
MODEL = "claude-haiku-5-5"
PLAYOFF_SPOTS = 8  # top 8 are "Seeking the Mikki"; everyone below is "Luedtke Bound"
# Luedtke (places 9-12) round 1 is played in the first playoff week by default;
# set LUEDTKE_WEEK_OFFSET=1 if your league plays it a week later.
LUEDTKE_WEEK_OFFSET = int(os.environ.get("LUEDTKE_WEEK_OFFSET") or 0)
HANDLES = {}  # roster_id -> Sleeper username, filled in by load_teams()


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
        handle = u.get("display_name") or u.get("username")
        if handle:
            HANDLES[r["roster_id"]] = handle
    return names, rosters


def abbreviate(name, limit=20):
    """Names of `limit`+ characters become the first letter of each word, keeping the name's punctuation:
    'Two Joes, One Crutch' -> 'TJ, OC'; a lone symbol such as '&' stays as is."""
    if len(name) < limit:
        return name
    out = ""
    for tok in name.split():
        alnum = [i for i, ch in enumerate(tok) if ch.isalnum()]
        if not alnum:
            out = out.rstrip() + " " + tok + " "
            continue
        first, last = alnum[0], alnum[-1]
        trail = tok[last + 1:]
        out += tok[:first] + tok[first].upper() + trail
        if trail:
            out += " "
    return " ".join(out.split()) or name


def abbreviate_names(names):
    """-> (short names by roster id, key line). A name whose abbreviation would clash keeps its full name."""
    taken = {n for n in names.values() if len(n) < 20}
    out, spelled = {}, []
    for r, n in names.items():
        ab = abbreviate(n)
        if ab != n and ab not in taken:
            taken.add(ab)
            out[r] = ab
            spelled.append(f"{ab} = {n}")
        else:
            out[r] = n
    return out, " \u00b7 ".join(spelled)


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

    short_names, key = abbreviate_names(names)

    def standing_line(seed, r):
        s = r["settings"]
        record = f"{s.get('wins', 0)}-{s.get('losses', 0)}"
        if s.get("ties"):
            record += f"-{s['ties']}"
        return f"{seed}. {short_names[r['roster_id']]} ({record}, {total_pts(r):.1f} PF)"

    lines = [paragraph, "", blurb, "", "**🏆 Seeking the Mikki**"]
    for i, r in enumerate(standings[:PLAYOFF_SPOTS], 1):
        lines.append(standing_line(i, r))

    lines += ["", "**📉 Luedtke Bound**"]
    for i, r in enumerate(standings[PLAYOFF_SPOTS:], PLAYOFF_SPOTS + 1):
        lines.append(standing_line(i, r))

    if key:
        lines += ["", f"*{key}*"]
    return "\n".join(lines)


def round_weeks(r, total_rounds, start, round_type):
    """Fantasy weeks that make up playoff round r.
    Sleeper round types: 0 = one week per round, 1 = two-week championship,
    2 = two weeks for every round."""
    if round_type == 2:
        first = start + 2 * (r - 1)
        return [first, first + 1]
    if round_type == 1 and r == total_rounds:
        first = start + r - 1
        return [first, first + 1]
    return [start + r - 1]


def round_title(r, last_round):
    return {0: "Finals", 1: "Semifinals", 2: "Quarterfinals"}.get(last_round - r, f"Round {r}")


def ordinal(n):
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def place_label(node, is_winners):
    place = node.get("place")
    if place == 1 and is_winners:
        return "Championship"
    if place:
        return f"{ordinal(place)} place game"
    return None


def check_seeding(winners, seeds, n_play):
    """Log a note if Sleeper's own round-1 pairings differ from the league's seeding.
    Our brackets always follow the league seeding, so this is only informational."""
    r1 = [m for m in winners if m["r"] == 1 and not m.get("p") and m.get("t1") and m.get("t2")]
    if len(r1) * 2 != n_play:
        return
    expected = {frozenset((i, n_play + 1 - i)) for i in range(1, n_play // 2 + 1)}
    actual = {frozenset((seeds.get(m["t1"]), seeds.get(m["t2"]))) for m in r1}
    if actual != expected:
        fmt = lambda s: sorted(tuple(sorted(p, key=lambda x: (x is None, x))) for p in s)
        print("NOTE: Sleeper's own bracket pairs teams differently from the league seeding.")
        print(f"  Sleeper's pairings (by league seed): {fmt(actual)}")
        print(f"  Posted bracket uses:                 {fmt(expected)}")


def standard_order(n):
    """Seed order for a bracket of n teams: 8 -> [1, 8, 4, 5, 2, 7, 3, 6] (1v8, 4v5, 2v7, 3v6)."""
    order = [1, 2]
    while len(order) < n:
        size = len(order) * 2
        order = [x for s in order for x in (s, size + 1 - s)]
    return order


def prepare_bracket(week, league, names, rosters):
    """Build both brackets from the league's own seeding (tiebreakers included).

    Sleeper's bracket is only consulted to log a note when it disagrees. Games are scored
    from each team's weekly points, so results never depend on Sleeper's pairings."""
    settings = league.get("settings") or {}
    start = settings.get("playoff_week_start") or 15
    round_type = settings.get("playoff_round_type") or 0

    standings = seed_teams(rosters, head_to_head_games(start - 1), names)
    ranked = [r["roster_id"] for r in standings]
    seeds = {rid: i for i, rid in enumerate(ranked, 1)}
    n_play = min(PLAYOFF_SPOTS, len(ranked))
    if n_play < 4 or n_play & (n_play - 1):
        print(f"Need 4 or 8 playoff teams to build a bracket (have {n_play}); skipping.")
        return None
    total_rounds = n_play.bit_length() - 1

    try:
        check_seeding(get(f"/league/{LEAGUE_ID}/winners_bracket") or [], seeds, n_play)
    except Exception as e:
        print(f"(Couldn't compare with Sleeper's bracket: {e})")

    points = {}
    for wk in range(start, week + 1):
        points[wk] = {
            m["roster_id"]: m.get("points") or 0
            for m in get(f"/league/{LEAGUE_ID}/matchups/{wk}")
        }

    def label(rid):
        return f"({seeds[rid]}) {names.get(rid, f'Team {rid}')}" if rid in seeds else names.get(rid, "TBD")

    def handle(rid):
        h = HANDLES.get(rid)
        return f"@{h}" if h and h.lower() != names.get(rid, "").lower() else ""

    def mikki_weeks(r):
        return round_weeks(r, total_rounds, start, round_type)

    def luedtke_weeks(r):
        if round_type == 2:
            first = start + LUEDTKE_WEEK_OFFSET + 2 * (r - 1)
            return [first, first + 1]
        return [start + LUEDTKE_WEEK_OFFSET + r - 1]

    def play(weeks, a, b):
        (la, ra), (lb, rb) = a, b
        winner, scores = None, [None, None]
        if ra is not None and rb is not None and weeks[-1] <= week:
            sa = sum(points.get(wk, {}).get(ra, 0) for wk in weeks)
            sb = sum(points.get(wk, {}).get(rb, 0) for wk in weeks)
            if sa or sb:  # both zero means nothing recorded, so don't guess
                scores = [sa, sb]
                if sa != sb:
                    winner = 0 if sa > sb else 1
                else:  # exact tie: the higher seed advances
                    winner = 0 if seeds.get(ra, 99) <= seeds.get(rb, 99) else 1
        return {
            "teams": [la, lb],
            "handles": [handle(ra) if ra is not None else "", handle(rb) if rb is not None else ""],
            "scores": scores, "winner": winner, "rids": [ra, rb],
        }

    TBD = ("TBD", None)

    def slot(g, which):
        """The team that advances (w) or drops (l) out of game g, or None if undecided."""
        if g["winner"] is None:
            return None
        rid = g["rids"][g["winner"] if which == "w" else 1 - g["winner"]]
        return (label(rid), rid)

    def make(g, **k):
        g.update({"p": None, "place": None, "feeds": [None, None], **k})
        return g

    # ---------- The Mikki ----------
    order = standard_order(n_play)
    seeded = [ranked[s - 1] for s in order]
    nodes, prev, mid = [], [], 0
    for r in range(1, total_rounds + 1):
        cur = []
        for k in range(n_play // 2 ** r):
            mid += 1
            if r == 1:
                a_rid, b_rid = seeded[2 * k], seeded[2 * k + 1]
                a, b, feeds = (label(a_rid), a_rid), (label(b_rid), b_rid), [None, None]
            else:
                pa, pb = prev[2 * k], prev[2 * k + 1]
                a, b = slot(pa, "w") or TBD, slot(pb, "w") or TBD
                feeds = [pa["m"], pb["m"]]
            last = r == total_rounds
            cur.append(make(play(mikki_weeks(r), a, b), r=r, m=mid, feeds=feeds,
                            p=1 if last else None, place=1 if last else None))
        nodes += cur
        prev = cur
    final = nodes[-1]
    semis = [n for n in nodes if n["r"] == total_rounds - 1]
    mid += 1
    third = make(play(mikki_weeks(total_rounds), slot(semis[0], "l") or TBD, slot(semis[1], "l") or TBD),
                 r=total_rounds, m=mid, p=3, place=3, feeds=[semis[0]["m"], semis[1]["m"]])
    nodes.append(third)

    # ---------- consolation for the quarterfinal losers (places 5-8) ----------
    consolation = None
    if total_rounds == 3:
        qf = [n for n in nodes if n["r"] == 1]  # 1v8, 4v5, 2v7, 3v6

        def loser_slot(g):
            s = slot(g, "l")
            if s:
                return s
            ra, rb = g["rids"]
            return (f"Loser of ({seeds[ra]}) v ({seeds[rb]})", None)

        def adv(g, which, text):
            return slot(g, which) or (text, None)

        c1 = make(play(mikki_weeks(2), loser_slot(qf[0]), loser_slot(qf[1])),
                  r=2, m="c1", title="Consolation 1", col=0, row=0)
        c2 = make(play(mikki_weeks(2), loser_slot(qf[2]), loser_slot(qf[3])),
                  r=2, m="c2", title="Consolation 2", col=0, row=1)
        g5 = make(play(mikki_weeks(3), adv(c1, "w", "Winner: Consolation 1"), adv(c2, "w", "Winner: Consolation 2")),
                  r=3, m="c5", title="5th place game", col=1, row=0)
        g7 = make(play(mikki_weeks(3), adv(c1, "l", "Loser: Consolation 1"), adv(c2, "l", "Loser: Consolation 2")),
                  r=3, m="c7", title="7th place game", col=1, row=1)
        consolation = {
            "nodes": [c1, c2, g5, g7],
            "links": [("c1", "c5"), ("c2", "c5"), ("c1", "c7"), ("c2", "c7")],
        }

    # ---------- The Luedtke (places 9-12) ----------
    luedtke = None
    low = ranked[n_play:]
    show_handles = any(handle(rid) for rid in ranked)
    if len(low) == 4:
        pairs = [(low[0], low[3]), (low[1], low[2])]  # 9v12, 10v11
        l1, l2 = [
            make(play(luedtke_weeks(1), (label(a), a), (label(b), b)), r=1, m=k)
            for k, (a, b) in enumerate(pairs, 1)
        ]
        g9 = make(play(luedtke_weeks(2), slot(l1, "w") or TBD, slot(l2, "w") or TBD),
                  r=2, m=3, p=1, place=n_play + 1, feeds=[1, 2])
        g11 = make(play(luedtke_weeks(2), slot(l1, "l") or TBD, slot(l2, "l") or TBD),
                   r=2, m=4, p=3, place=n_play + 3, feeds=[1, 2])
        luedtke = {
            "nodes": [l1, l2, g9, g11], "champion": None, "consolation": None,
            "subtitle": f"Places {n_play + 1}\u2013{n_play + 4}", "show_handles": show_handles,
        }

    champion_info = None
    if final["winner"] is not None:
        wi = final["winner"]
        champ_id, runner_id = final["rids"][wi], final["rids"][1 - wi]
        third_id = third["rids"][third["winner"]] if third["winner"] is not None else None
        champion_info = {
            "champion": names.get(champ_id, f"Team {champ_id}"),
            "champion_handle": handle(champ_id),
            "runner_up": names.get(runner_id, f"Team {runner_id}"),
            "champ_score": final["scores"][wi],
            "runner_score": final["scores"][1 - wi],
            "third": names.get(third_id, f"Team {third_id}") if third_id is not None else None,
            "season": league.get("season"),
        }

    return {
        "week": week,
        "final_week": mikki_weeks(total_rounds)[-1],
        "champion_info": champion_info,
        "mikki": {
            "nodes": nodes,
            "champion": champion_info["champion"] if champion_info else None,
            "champion_handle": champion_info["champion_handle"] if champion_info else "",
            "subtitle": None,
            "consolation": consolation,
            "show_handles": show_handles,
        },
        "luedtke": luedtke,
    }


# ---------- text fallback (used if image rendering fails) ----------

def _text_line(n, is_winners):
    lbl = n.get("title") or place_label(n, is_winners)
    a, b = n["teams"]
    if n["winner"] is None:
        body = f"{a} vs {b}"
    else:
        s1, s2 = n["scores"]
        body = (
            f"**{a}** {s1:.2f} def. {b} {s2:.2f}"
            if n["winner"] == 0
            else f"**{b}** {s2:.2f} def. {a} {s1:.2f}"
        )
    return (f"{lbl}: " if lbl else "") + body


def render_bracket_text(bracket, is_winners):
    by_round = defaultdict(list)
    for n in bracket["nodes"]:
        by_round[n["r"]].append(n)
    last = max(by_round)
    lines = []
    for r in sorted(by_round):
        lines.append(f"**{round_title(r, last) if is_winners else f'Round {r}'}**")
        for n in sorted(by_round[r], key=lambda n: (n["p"] or 99, n["m"])):
            lines.append(_text_line(n, is_winners))
        lines.append("")
    cons = bracket.get("consolation")
    if cons:
        lines.append("**Consolation bracket (places 5\u20138)**")
        for n in cons["nodes"]:
            lines.append(_text_line(n, is_winners))
        lines.append("")
    return lines


def build_text_embeds(data):
    footer = {"text": f"Through week {data['week']}"}
    mikki = render_bracket_text(data["mikki"], True)
    if data["mikki"]["champion"]:
        mikki.append(f"\U0001F451 **Champion: {data['mikki']['champion']}**")
    embeds = [{
        "title": "\U0001F3C6 The Mikki",
        "description": "\n".join(mikki).strip()[:4000],
        "color": 0xF1C40F,
        "footer": footer,
    }]
    if data["luedtke"]:
        title = "\U0001F6BD The Luedtke"
        if data["luedtke"]["subtitle"]:
            title += f" ({data['luedtke']['subtitle']})"
        embeds.append({
            "title": title,
            "description": "\n".join(render_bracket_text(data["luedtke"], False)).strip()[:4000],
            "color": 0x8B5A2B,
            "footer": footer,
        })
    return embeds


# ---------- bracket images ----------

def _font(size, bold=False):
    from PIL import ImageFont
    candidates = (
        ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "DejaVuSans-Bold.ttf", "arialbd.ttf"]
        if bold
        else ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "DejaVuSans.ttf", "arial.ttf"]
    )
    for c in candidates:
        try:
            return ImageFont.truetype(c, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size)
    except TypeError:
        return ImageFont.load_default()


def render_bracket_image(title, bracket, accent, is_winners, week):
    """Draw a left-to-right bracket and return PNG bytes."""
    from PIL import Image, ImageDraw

    S = 2  # draw at 2x so text and lines stay crisp
    BOX_W, COL_GAP = 368, 72
    ROW_H = 48 if bracket.get("show_handles") else 34  # taller rows leave room for the username
    BOX_H = ROW_H * 2
    SLOT_H = BOX_H + 40
    MARGIN, HEADER_H, LABEL_H, FOOTER_H, CH_W = 40, 124, 24, 44, 260
    BG, PANEL, BORDER = (43, 45, 49), (30, 31, 34), (86, 89, 97)
    TEXT, MUTED = (242, 243, 245), (128, 132, 140)
    WIN_BG = tuple(int(PANEL[i] * 0.72 + accent[i] * 0.28) for i in range(3))

    nodes = bracket["nodes"]
    cons = bracket.get("consolation")
    cons_nodes = cons["nodes"] if cons else []
    main = [n for n in nodes if not n["p"] or n["p"] == 1]
    extra = sorted([n for n in nodes if n["p"] and n["p"] != 1], key=lambda n: n["p"])
    rounds = sorted({n["r"] for n in main})
    col_of = {r: i for i, r in enumerate(rounds)}

    # ---- layout: each later-round game sits midway between the two games feeding it ----
    pos, links, prev = {}, [], []
    for r in rounds:
        col_nodes = sorted([n for n in main if n["r"] == r], key=lambda n: n["m"])
        for k, n in enumerate(col_nodes):
            if not prev:
                y = k * SLOT_H
            else:
                feeders = [f for f in n["feeds"] if f in pos]
                if not feeders:  # fall back to standard pairing: games 2k and 2k+1
                    feeders = [p["m"] for p in prev[2 * k: 2 * k + 2]]
                y = sum(pos[f][1] for f in feeders) / len(feeders) if feeders else k * SLOT_H
                links += [(f, n["m"]) for f in feeders]
            pos[n["m"]] = (col_of[r], y)
        prev = col_nodes

    final_col = len(rounds) - 1
    bottom = max(y for _, y in pos.values()) + BOX_H
    for i, n in enumerate(extra):  # placement games (e.g. 3rd place) stack under the final
        pos[n["m"]] = (final_col, bottom + 56 + LABEL_H + i * (BOX_H + 52 + LABEL_H))
    bottom = max(y for _, y in pos.values()) + BOX_H

    cons_head_y = None
    if cons_nodes:  # consolation section sits below the main bracket
        cons_head_y = bottom + 50
        cons_top = cons_head_y + 22 + LABEL_H
        cons_row = BOX_H + LABEL_H + 34
        for n in cons_nodes:  # same column as the main-bracket round played that week
            pos[n["m"]] = (col_of.get(n["r"], n["col"]), cons_top + n["row"] * cons_row)
        links += cons["links"]
        bottom = max(y for _, y in pos.values()) + BOX_H

    champ_name = bracket.get("champion") if is_winners else None
    cols = len(rounds)
    width = MARGIN * 2 + cols * BOX_W + (cols - 1) * COL_GAP + ((COL_GAP + CH_W) if champ_name else 0)
    width = max(width, 720)
    y0 = HEADER_H + LABEL_H
    height = y0 + bottom + FOOTER_H + 12

    sc = lambda v: int(round(v * S))
    img = Image.new("RGB", (sc(width), sc(height)), BG)
    d = ImageDraw.Draw(img)
    f_title, f_sub = _font(sc(34), True), _font(sc(17))
    f_head, f_label = _font(sc(16), True), _font(sc(15), True)
    f_row, f_bold = _font(sc(17)), _font(sc(17), True)
    f_handle = _font(sc(13))

    def put(x, y, text, font, fill, anchor="la"):
        try:
            d.text((sc(x), sc(y)), text, font=font, fill=fill, anchor=anchor)
        except ValueError:  # bitmap fonts can't anchor
            d.text((sc(x), sc(y)), text, font=font, fill=fill)

    def fit(text, font, max_w):
        if d.textlength(text, font=font) <= max_w:
            return text
        while len(text) > 1 and d.textlength(text + "\u2026", font=font) > max_w:
            text = text[:-1]
        return text.rstrip() + "\u2026"

    sizes = [17, 16, 15, 14]
    fonts = {(sz, b): _font(sc(sz), b) for sz in sizes for b in (False, True)}

    def shrink_fit(text, bold, max_w):
        """Prefer a slightly smaller font over cutting a long team name short."""
        for sz in sizes:
            f = fonts[(sz, bold)]
            if d.textlength(text, font=f) <= max_w:
                return f, text
        f = fonts[(sizes[-1], bold)]
        return f, fit(text, f, max_w)

    col_x = lambda c: MARGIN + c * (BOX_W + COL_GAP)

    # header
    put(MARGIN, 20, title, f_title, accent)
    sub = bracket.get("subtitle") or ""
    put(MARGIN, 64, (sub + "   " if sub else "") + f"through week {week}", f_sub, MUTED)
    last_round = rounds[-1]
    for i, r in enumerate(rounds):
        if is_winners:
            head = round_title(r, last_round)
        else:
            head = "Placement games" if i == cols - 1 else f"Round {i + 1}"
        put(col_x(i), HEADER_H - 4, head.upper(), f_head, MUTED, "ls")

    if cons_head_y is not None:
        put(MARGIN, y0 + cons_head_y, "CONSOLATION BRACKET  \u00b7  PLACES 5\u20138", f_head, MUTED, "ls")
        d.line([sc(MARGIN), sc(y0 + cons_head_y + 10), sc(width - MARGIN), sc(y0 + cons_head_y + 10)],
               fill=BORDER, width=sc(1))
        for r in sorted({n["r"] for n in cons_nodes}):  # repeat the week headers over these columns
            put(col_x(col_of.get(r, 0)), y0 + cons_head_y, round_title(r, last_round).upper(), f_head, MUTED, "ls")
        mid = cons_top + (cons_row + BOX_H) / 2
        put(MARGIN, y0 + mid - 11, "Quarterfinal losers move", f_sub, MUTED, "lm")
        put(MARGIN, y0 + mid + 13, "into the consolation bracket \u2192", f_sub, MUTED, "lm")

    # connectors (drawn first so boxes sit on top)
    for f, t in links:
        (fc, fy), (tc, ty) = pos[f], pos[t]
        x1, y1 = col_x(fc) + BOX_W, y0 + fy + BOX_H / 2
        x2, y2 = col_x(tc), y0 + ty + BOX_H / 2
        xm = x1 + COL_GAP / 2
        d.line([sc(x1), sc(y1), sc(xm), sc(y1), sc(xm), sc(y2), sc(x2), sc(y2)],
               fill=BORDER, width=sc(2), joint="curve")

    # match boxes
    for n in nodes + cons_nodes:
        c, y = pos[n["m"]]
        x, top = col_x(c), y0 + y
        lbl = n.get("title") or place_label(n, is_winners)
        if lbl:
            put(x, top - 6, lbl.upper(), f_label, accent, "ls")
        d.rounded_rectangle([sc(x), sc(top), sc(x + BOX_W), sc(top + BOX_H)],
                            radius=sc(7), fill=PANEL, outline=BORDER, width=sc(2))
        for i in range(2):
            ry = top + i * ROW_H
            won = n["winner"] == i
            lost = n["winner"] is not None and not won
            if won:
                d.rounded_rectangle([sc(x + 3), sc(ry + 3), sc(x + BOX_W - 3), sc(ry + ROW_H - 3)],
                                    radius=sc(5), fill=WIN_BG)
            name = n["teams"][i]
            placeholder = name == "TBD" or name.startswith(("Loser", "Winner"))
            color = MUTED if (lost or placeholder) else TEXT
            font = f_bold if won else f_row
            score = n["scores"][i]
            score_txt = f"{score:.2f}" if score is not None else ""
            score_w = d.textlength(score_txt, font=font) / S if score_txt else 0
            name_font, name = shrink_fit(name, won, sc(BOX_W - 28 - score_w - (8 if score_txt else 0)))
            hnd = (n.get("handles") or ["", ""])[i]
            ny = ry + ROW_H * (0.36 if hnd else 0.5)
            put(x + 12, ny, name, name_font, color, "lm")
            if score_txt:
                put(x + BOX_W - 12, ny, score_txt, font, color, "rm")
            if hnd:
                put(x + 12, ry + ROW_H * 0.74, fit(hnd, f_handle, sc(BOX_W - 28)), f_handle,
                    (176, 180, 188) if won else MUTED, "lm")
        d.line([sc(x + 2), sc(top + ROW_H), sc(x + BOX_W - 2), sc(top + ROW_H)], fill=BORDER, width=sc(1))

    # champion box
    if champ_name:
        final = next((n for n in main if n["p"] == 1), None)
        if final:
            c, y = pos[final["m"]]
            x1, y1 = col_x(c) + BOX_W, y0 + y + BOX_H / 2
            x2 = x1 + COL_GAP
            d.line([sc(x1), sc(y1), sc(x2), sc(y1)], fill=accent, width=sc(2))
            top = y0 + y
            d.rounded_rectangle([sc(x2), sc(top), sc(x2 + CH_W), sc(top + BOX_H)],
                                radius=sc(7), fill=WIN_BG, outline=accent, width=sc(3))
            champ_hnd = bracket.get("champion_handle") or ""
            ys = (0.22, 0.52, 0.80) if champ_hnd else (0.294, 0.69, 0)
            put(x2 + CH_W / 2, top + BOX_H * ys[0], "CHAMPION", f_label, accent, "mm")
            champ_font, champ_txt = shrink_fit(champ_name, True, sc(CH_W - 24))
            put(x2 + CH_W / 2, top + BOX_H * ys[1], champ_txt, champ_font, TEXT, "mm")
            if champ_hnd:
                put(x2 + CH_W / 2, top + BOX_H * ys[2], fit(champ_hnd, f_handle, sc(CH_W - 24)),
                    f_handle, (176, 180, 188), "mm")

    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def post_images(items):
    """items: [(filename, png_bytes, embed_dict)] -> one Discord post with image embeds."""
    files, embeds = {}, []
    for i, (fname, png, embed) in enumerate(items):
        files[f"files[{i}]"] = (fname, png, "image/png")
        embeds.append({**embed, "image": {"url": f"attachment://{fname}"}})
    r = requests.post(
        os.environ["DISCORD_WEBHOOK_URL"],
        data={"payload_json": json.dumps({"embeds": embeds})},
        files=files,
        timeout=60,
    )
    r.raise_for_status()


def post_embeds(embeds):
    r = requests.post(os.environ["DISCORD_WEBHOOK_URL"], json={"embeds": embeds}, timeout=20)
    r.raise_for_status()


def post_to_discord(week, text):
    post_embeds([{
        "title": f"\U0001F3C8 Week {week} League Recap",
        "description": text[:4000],  # embed description limit is 4096
        "color": 0x1F8B4C,
    }])


def post_brackets(week, league, names, rosters):
    data = prepare_bracket(week, league, names, rosters)
    if data is None:
        print("Couldn't build the playoff bracket; skipping.")
        return
    if SCHEDULED and week >= data["final_week"]:
        print("The playoffs are over; skipping the bracket (the champion post covers it).")
        return

    footer = {"text": f"Through week {week}"}
    try:
        items = [(
            "the_mikki.png",
            render_bracket_image("THE MIKKI", data["mikki"], (241, 196, 15), True, week),
            {"title": "\U0001F3C6 The Mikki", "color": 0xF1C40F, "footer": footer},
        )]
        if data["luedtke"]:
            items.append((
                "the_luedtke.png",
                render_bracket_image("THE LUEDTKE", data["luedtke"], (205, 133, 63), False, week),
                {"title": "\U0001F6BD The Luedtke", "color": 0x8B5A2B, "footer": footer},
            ))
        if DRY_RUN:
            for fname, png, _ in items:
                with open(fname, "wb") as f:
                    f.write(png)
                print(f"Saved {fname}")
            return
        post_images(items)
        print(f"Posted playoff bracket images through week {week}.")
        return
    except Exception as e:  # image trouble should never mean "no post"
        print(f"Bracket image failed ({e!r}); falling back to a text bracket.")

    embeds = build_text_embeds(data)
    if DRY_RUN:
        for e in embeds:
            print(f"{e['title']}\n\n{e['description']}\n")
    else:
        post_embeds(embeds)
        print(f"Posted text playoff bracket through week {week}.")


# ---------- championship message + trophy ----------

FALLBACK_CHAMPION_BLURBS = [
    "All hail {c}! After a season of grinding, {c} took down {r} in the final and now owns The Mikki. "
    "Everyone else gets to watch from the cheap seats.",
    "{c} just walked into The Mikki and took the keys. {r} gave it a fight, but the trophy has a new home. "
    "Bow down.",
    "It's official: {c} is the champion of The Mikki. {r}, you were close. Close only counts in horseshoes "
    "and hand grenades.",
    "{c} brought the heat all the way through the playoffs and left {r} with nothing but a participation "
    "memory. Enjoy the glory, champ.",
]


def generate_champion_blurb(info):
    c, r = info["champion"], info["runner_up"]
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return random.choice(FALLBACK_CHAMPION_BLURBS).format(c=c, r=r)
    prompt = (
        "You write the championship announcement for a group of friends' fantasy football "
        f"league Discord. {c} just won the league's trophy, called The Mikki, beating {r} in the "
        f"final {info['champ_score']:.2f} to {info['runner_score']:.2f}.\n\n"
        "Write 2-3 short sentences congratulating the champion with real enthusiasm, with a "
        "light, playful dig at the runner-up. Cheeky and a little bit inappropriate in the way "
        "friends joke with each other (PG-13), but no slurs, nothing explicit, nothing about "
        "anyone's real family, body, or personal life. Use the team names given. No hashtags. "
        "Output only the message."
    )
    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": MODEL, "max_tokens": 300, "messages": [{"role": "user", "content": prompt}]},
            timeout=30,
        )
        resp.raise_for_status()
        text = "".join(b.get("text", "") for b in resp.json()["content"] if b.get("type") == "text").strip()
        return text or random.choice(FALLBACK_CHAMPION_BLURBS).format(c=c, r=r)
    except Exception as e:
        print(f"Champion blurb failed ({e}); using fallback.")
        return random.choice(FALLBACK_CHAMPION_BLURBS).format(c=c, r=r)


def render_trophy_image(info):
    """A gold 'The Mikki' trophy card for the champion. Returns PNG bytes."""
    import math
    from PIL import Image, ImageChops, ImageDraw, ImageFilter

    S = 2
    W, H = 900, 1090
    sc = lambda v: int(round(v * S))
    cx = W / 2
    BG, GOLD, MUTED, WHITE = (24, 26, 31), (241, 196, 15), (140, 144, 150), (245, 245, 247)

    img = Image.new("RGBA", (sc(W), sc(H)), BG + (255,))

    # soft golden glow behind the trophy
    glow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse([sc(cx - 300), sc(170), sc(cx + 300), sc(780)], fill=(255, 196, 60, 120))
    img = Image.alpha_composite(img, glow.filter(ImageFilter.GaussianBlur(sc(70))))

    # confetti (fixed seed so the card is the same every time)
    rnd = random.Random(11)
    d = ImageDraw.Draw(img)
    palette = [GOLD, (255, 255, 255), (231, 76, 60), (52, 152, 219), (46, 204, 113), (155, 89, 182)]
    for _ in range(95):
        x, y = rnd.uniform(20, W - 20), rnd.uniform(20, 800)
        if 60 < y < 140:  # keep the heading readable
            continue
        w, h, a = rnd.uniform(6, 13), rnd.uniform(11, 22), rnd.uniform(0, math.pi)
        pts = []
        for dx, dy in ((-w, -h), (w, -h), (w, h), (-w, h)):
            pts.append((sc(x + (dx * math.cos(a) - dy * math.sin(a)) / 2),
                        sc(y + (dx * math.sin(a) + dy * math.cos(a)) / 2)))
        d.polygon(pts, fill=rnd.choice(palette) + (255,))

    # ----- trophy silhouette (mask) -----
    mask = Image.new("L", img.size, 0)
    m = ImageDraw.Draw(mask)
    top, bot = 250, 490

    def half_width(t):
        return 44 + 112 * (1 - t ** 1.8) ** 0.9

    left = [(sc(cx - half_width(i / 60)), sc(top + (i / 60) * (bot - top))) for i in range(61)]
    right = [(sc(cx + half_width(i / 60)), sc(top + (i / 60) * (bot - top))) for i in range(61)]
    m.polygon(left + right[::-1], fill=255)
    m.rounded_rectangle([sc(cx - 160), sc(236), sc(cx + 160), sc(264)], radius=sc(14), fill=255)  # rim
    m.arc([sc(cx - 188), sc(268), sc(cx - 48), sc(388)], 90, 270, fill=255, width=sc(18))        # handles
    m.arc([sc(cx + 48), sc(268), sc(cx + 188), sc(388)], -90, 90, fill=255, width=sc(18))
    m.rectangle([sc(cx - 17), sc(480), sc(cx + 17), sc(612)], fill=255)                          # stem
    m.ellipse([sc(cx - 38), sc(520), sc(cx + 38), sc(554)], fill=255)                            # knob
    m.ellipse([sc(cx - 54), sc(598), sc(cx + 54), sc(628)], fill=255)                            # collar
    m.rounded_rectangle([sc(cx - 140), sc(622), sc(cx + 140), sc(664)], radius=sc(10), fill=255)

    # horizontal gold gradient gives the metal a rounded look
    stops = [(0.0, (120, 76, 8)), (0.18, (214, 160, 28)), (0.34, (255, 236, 150)),
             (0.5, (246, 202, 62)), (0.75, (205, 146, 22)), (1.0, (110, 70, 6))]

    def gradient_colour(t):
        t = min(1.0, max(0.0, t))
        for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
            if t <= t1:
                k = (t - t0) / (t1 - t0)
                return tuple(int(c0[i] + (c1[i] - c0[i]) * k) for i in range(3))
        return stops[-1][1]

    grad = Image.new("RGB", img.size)
    gd = ImageDraw.Draw(grad)
    span_l, span_r = cx - 200, cx + 200
    for x in range(grad.width):
        gd.line([(x, 0), (x, grad.height)], fill=gradient_colour((x / S - span_l) / (span_r - span_l)))
    img = Image.composite(grad.convert("RGBA"), img, mask)

    # dark outline for definition
    edge = ImageChops.subtract(mask.filter(ImageFilter.MaxFilter(2 * S + 1)), mask)
    img.paste((92, 58, 6, 255), mask=edge)

    d = ImageDraw.Draw(img)
    d.ellipse([sc(cx - 150), sc(240), sc(cx + 150), sc(260)], fill=(104, 66, 8))   # inside of the cup

    # glossy highlight down the left side of the cup
    ov = Image.new("RGBA", img.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(ov)
    ts = [0.10 + 0.68 * i / 40 for i in range(41)]
    pts = [(sc(cx - half_width(t) * 0.80), sc(top + t * (bot - top))) for t in ts]
    pts += [(sc(cx - half_width(t) * 0.60), sc(top + t * (bot - top))) for t in reversed(ts)]
    od.polygon(pts, fill=(255, 255, 255, 80))
    img = Image.alpha_composite(img, ov)
    d = ImageDraw.Draw(img)

    # marble base with a gold nameplate
    d.rounded_rectangle([sc(cx - 190), sc(664), sc(cx + 190), sc(784)], radius=sc(10),
                        fill=(36, 31, 29), outline=(190, 140, 25), width=sc(3))
    d.rounded_rectangle([sc(cx - 140), sc(690), sc(cx + 140), sc(752)], radius=sc(6),
                        fill=(236, 190, 52), outline=(120, 80, 10), width=sc(3))
    d.rounded_rectangle([sc(cx - 210), sc(784), sc(cx + 210), sc(812)], radius=sc(8),
                        fill=(200, 150, 25), outline=(92, 58, 6), width=sc(3))

    def spaced(text, y, font, fill, spacing):
        gap = spacing * S
        total = sum(d.textlength(ch, font=font) for ch in text) + gap * (len(text) - 1)
        x = sc(cx) - total / 2
        for ch in text:
            d.text((x, sc(y)), ch, font=font, fill=fill, anchor="ls")
            x += d.textlength(ch, font=font) + gap

    spaced("THE MIKKI", 733, _font(sc(36), True), (70, 44, 4), 5)
    spaced("CONGRATULATIONS", 108, _font(sc(30), True), GOLD, 7)

    # champion name (shrinks to fit), then details
    size = 62
    name_font = _font(sc(size), True)
    while size > 28 and d.textlength(info["champion"], font=name_font) > sc(W - 90):
        size -= 2
        name_font = _font(sc(size), True)
    d.text((sc(cx), sc(900)), info["champion"], font=name_font, fill=WHITE, anchor="ms")

    shift = 0
    if info.get("champion_handle"):
        d.text((sc(cx), sc(938)), info["champion_handle"], font=_font(sc(26)), fill=MUTED, anchor="ms")
        shift = 34
    season = f"{info['season']} " if info.get("season") else ""
    spaced(f"{season}MIKKI CHAMPION".upper(), 952 + shift, _font(sc(26), True), GOLD, 4)

    detail = f"Defeated {info['runner_up']}, {info['champ_score']:.2f}\u2013{info['runner_score']:.2f}"
    dfont = _font(sc(24))
    while len(detail) > 12 and d.textlength(detail, font=dfont) > sc(W - 90):
        detail = detail[:-2]
    d.text((sc(cx), sc(1006 + shift)), detail, font=dfont, fill=MUTED, anchor="ms")

    buf = io.BytesIO()
    img.convert("RGB").save(buf, "PNG", optimize=True)
    return buf.getvalue()


def in_champion_window(final_week, today=None):
    """True only around the Tuesday after the final playoff week, so the scheduled
    Tuesday run doesn't repeat the champion post in later weeks."""
    start = get("/state/nfl").get("season_start_date")
    if not start:
        print("Sleeper didn't give a season start date; skipping the date check.")
        return True
    try:
        d0 = date.fromisoformat(start)
    except ValueError:
        return True
    tuesday = d0 + timedelta(days=7 * (final_week - 1) + 5)  # week 1 starts Thursday
    today = today or datetime.now(timezone.utc).date()
    return tuesday - timedelta(days=1) <= today <= tuesday + timedelta(days=5)


def post_champion(week, league, names, rosters):
    data = prepare_bracket(week, league, names, rosters)
    if data is None:
        print("Couldn't build the playoff bracket; skipping.")
        return
    info = data["champion_info"]
    if not info or week < data["final_week"]:
        print("The championship hasn't been decided yet; no champion post.")
        return
    if SCHEDULED and not in_champion_window(data["final_week"]):
        print("Not the Tuesday after the championship week; skipping the champion post.")
        return

    lines = [generate_champion_blurb(info), "", f"\U0001F948 Runner-up: **{info['runner_up']}**"]
    if info.get("third"):
        lines.append(f"\U0001F949 Third place: **{info['third']}**")
    embed = {
        "title": f"\U0001F451 {info['champion']} wins The Mikki!",
        "description": "\n".join(lines),
        "color": 0xF1C40F,
    }
    try:
        png = render_trophy_image(info)
        if DRY_RUN:
            with open("the_mikki_trophy.png", "wb") as f:
                f.write(png)
            print("Saved the_mikki_trophy.png")
            print(f"{embed['title']}\n\n{embed['description']}")
            return
        post_images([("the_mikki_trophy.png", png, embed)])
        print("Posted the champion message.")
        return
    except Exception as e:
        print(f"Trophy image failed ({e!r}); posting the message without it.")
    if DRY_RUN:
        print(f"{embed['title']}\n\n{embed['description']}")
    else:
        post_embeds([embed])
        print("Posted the champion message (no image).")


# ---------- Wednesday data drop ----------
# One themed message per regular-season week. Edit this table to change which week gets what.
INSIGHTS = {
    1: "power", 2: "projection", 3: "odds", 4: "luck", 5: "positions", 6: "busts",
    7: "tally", 8: "power", 9: "transactions", 10: "schedule", 11: "odds", 12: "records",
    13: "power", 14: "tally",
}
POWER_WEEKS = sorted(w for w, f in INSIGHTS.items() if f == "power")

_MATCHUPS = {}


def weekly(wk):
    if wk not in _MATCHUPS:
        _MATCHUPS[wk] = get(f"/league/{LEAGUE_ID}/matchups/{wk}") or []
    return _MATCHUPS[wk]


def pairings(wk):
    """(roster_a, roster_b) for every head-to-head game in a week, played or not."""
    groups = defaultdict(list)
    for m in weekly(wk):
        if m.get("matchup_id") is not None:
            groups[m["matchup_id"]].append(m["roster_id"])
    return [tuple(g) for g in groups.values() if len(g) == 2]


def played_games(through):
    """(week, a, b, pts_a, pts_b) for every game that has been played through a week."""
    out = []
    for wk in range(1, through + 1):
        groups = defaultdict(list)
        for m in weekly(wk):
            if m.get("matchup_id") is not None:
                groups[m["matchup_id"]].append(m)
        for pair in groups.values():
            if len(pair) != 2:
                continue
            a, b = pair
            pa, pb = a.get("points") or 0, b.get("points") or 0
            if pa == 0 and pb == 0:
                continue
            out.append((wk, a["roster_id"], b["roster_id"], pa, pb))
    return out


def records(games, rids):
    rec = {r: {"w": 0, "l": 0, "t": 0, "pf": 0.0, "pa": 0.0} for r in rids}
    for wk, a, b, pa, pb in games:
        for me, x, y in ((a, pa, pb), (b, pb, pa)):
            rec[me]["pf"] += x
            rec[me]["pa"] += y
            rec[me]["w" if x > y else "l" if x < y else "t"] += 1
    return rec


def all_play(games, weeks=None):
    """Each week, every team is compared with every other team's score that week."""
    by_week = defaultdict(dict)
    for wk, a, b, pa, pb in games:
        by_week[wk][a], by_week[wk][b] = pa, pb
    wins, n = defaultdict(float), defaultdict(int)
    for wk, sc in by_week.items():
        if weeks is not None and wk not in weeks:
            continue
        for r, p in sc.items():
            for o, q in sc.items():
                if o != r:
                    n[r] += 1
                    wins[r] += 1 if p > q else 0.5 if p == q else 0
    return wins, n, by_week


def short(name, n=22):
    return name if len(name) <= n else name[: n - 1] + "\u2026"


def fmt_rec(rc):
    return f"{rc['w']}-{rc['l']}" + (f"-{rc['t']}" if rc["t"] else "")


def cb(lines):
    return "```\n" + "\n".join(lines) + "\n```"


def plain(lines):
    """Lines as plain text (no markdown), for the AI commentary prompt."""
    return "\n".join(l.replace("**", "").replace("*", "") for l in lines)


def lst(legend, lines):
    """Phone-friendly list: wraps on narrow screens, unlike a monospace table that scrolls sideways."""
    return (f"*{legend}*\n" if legend else "") + "\n".join(lines)


def ask_claude(prompt, max_tokens=300):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return ""
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": MODEL, "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}]},
            timeout=30,
        )
        r.raise_for_status()
        return "".join(b.get("text", "") for b in r.json()["content"] if b.get("type") == "text").strip()
    except Exception as e:
        print(f"Commentary failed ({e}); posting without it.")
        return ""


def commentary(topic, facts):
    """Optional 2-sentence quip (only when ANTHROPIC_API_KEY is set)."""
    return ask_claude(
        f"You write short commentary for a group of friends' fantasy football league Discord. "
        f"Topic: {topic}. Here is the data that was just posted:\n\n{facts}\n\n"
        "Write 2 short sentences calling out the most notable teams, cheeky and a little bit "
        "inappropriate the way friends joke with each other (PG-13). No slurs, nothing explicit, "
        "nothing about anyone's real family, body, or personal life; only roast fantasy results. "
        "Use the team names exactly as given. No hashtags. Output only the commentary.",
        200,
    )


# ----- power rankings -----

def power_scores(through, rids):
    """50% season all-play win%, 30% last-3-weeks all-play win%, 20% actual win%."""
    games = played_games(through)
    rec = records(games, rids)
    sw, sn, _ = all_play(games)
    rw, rn, _ = all_play(games, set(range(max(1, through - 2), through + 1)))
    out = {}
    for r in rids:
        season = sw[r] / sn[r] if sn[r] else 0
        recent = rw[r] / rn[r] if rn[r] else season
        g = rec[r]["w"] + rec[r]["l"] + rec[r]["t"]
        actual = (rec[r]["w"] + 0.5 * rec[r]["t"]) / g if g else 0
        out[r] = 100 * (0.5 * season + 0.3 * recent + 0.2 * actual)
    return out, rec


def feat_power(week, names, rids, last_reg):
    now, rec = power_scores(week, rids)
    order = sorted(rids, key=lambda r: now[r], reverse=True)
    earlier = [w for w in POWER_WEEKS if w < week]
    prev_rank = {}
    if earlier:
        before, _ = power_scores(earlier[-1], rids)
        prev_rank = {r: i for i, r in enumerate(sorted(rids, key=lambda r: before[r], reverse=True), 1)}
    lines = []
    for i, r in enumerate(order, 1):
        d = prev_rank[r] - i if prev_rank else 0
        mv = f"\u25b2{d}" if d > 0 else f"\u25bc{-d}" if d < 0 else ("\u2013" if prev_rank else "")
        lines.append(f"{i}. {mv + ' ' if mv else ''}**{short(names[r], 26)}** \u00b7 {fmt_rec(rec[r])} \u00b7 {now[r]:.1f}")
    note = "Power score = 50% season all-play win%, 30% last-3-weeks all-play win%, 20% actual win%."
    if earlier:
        note += f" Movement is versus the week {earlier[-1]} rankings."
    head = f"\U0001F451 **{names[order[0]]}** sits on the throne."
    return "Power Rankings", f"{head}\n{lst('Rank \u00b7 move \u00b7 record \u00b7 power score', lines)}\n\n*{note}*", plain(lines)


# ----- winners and weenies tally -----

def feat_tally(week, names, rids, last_reg):
    games = played_games(week)
    by_week = defaultdict(dict)
    for wk, a, b, pa, pb in games:
        by_week[wk][a], by_week[wk][b] = pa, pb
    wins, weenies = defaultdict(int), defaultdict(int)
    for wk in sorted(by_week):
        sc = by_week[wk]
        wins[max(sc, key=sc.get)] += 1
        weenies[min(sc, key=sc.get)] += 1
    order = sorted(rids, key=lambda r: (-(wins[r] - weenies[r]), -wins[r], weenies[r], names[r]))
    lines = []
    for i, r in enumerate(order, 1):
        net = wins[r] - weenies[r]
        lines.append(f"{i}. **{short(names[r], 26)}** \u00b7 \U0001F3C6 {wins[r]} \u00b7 \U0001F32D {weenies[r]} \u00b7 net {('%+d' % net) if net else '0'}")
    def leaders(counts):
        top = max(counts[r] for r in rids)
        return " & ".join(f"**{names[r]}**" for r in rids if counts[r] == top), top

    lw, tw = leaders(wins)
    lwn, twn = leaders(weenies)
    head = (f"\U0001F3C6 Most Winners: {lw} ({tw})\n"
            f"\U0001F32D Most Weenies: {lwn} ({twn})")

    singles = [(pa, wk, a) for wk, a, b, pa, pb in games] + [(pb, wk, b) for wk, a, b, pa, pb in games]
    hi, lo = max(singles), min(singles)
    extremes = (f"\U0001F4C8 **Highest score:** {names[hi[2]]} \u00b7 {hi[0]:.1f} (wk {hi[1]})\n"
                f"\U0001F4C9 **Lowest score:** {names[lo[2]]} \u00b7 {lo[0]:.1f} (wk {lo[1]})")
    body = (f"{head}\n\n{lst('Winners \u00b7 Weenies \u00b7 net (Winners minus Weenies)', lines)}"
            f"\n\n{extremes}")
    return "Winners & Weenies Tally", body, plain(lines)


# ----- luck -----

def feat_luck(week, names, rids, last_reg):
    games = played_games(week)
    rec = records(games, rids)
    aw, an, _ = all_play(games)
    rows = []
    for r in rids:
        g = rec[r]["w"] + rec[r]["l"] + rec[r]["t"]
        exp = (aw[r] / an[r]) * g if an[r] else 0
        act = rec[r]["w"] + 0.5 * rec[r]["t"]
        rows.append((act - exp, r, exp, g))
    rows.sort(reverse=True)
    lines = []
    for i, (luck, r, exp, g) in enumerate(rows, 1):
        lines.append(f"{i}. **{short(names[r], 26)}** \u00b7 {fmt_rec(rec[r])} \u00b7 exp {exp:.1f} \u00b7 {luck:+.1f}")
    lucky, unlucky = rows[0], rows[-1]
    head = (f"\U0001F340 Luckiest: **{names[lucky[1]]}** ({lucky[0]:+.1f})  \u00b7  "
            f"\U0001F327 Unluckiest: **{names[unlucky[1]]}** ({unlucky[0]:+.1f})")
    note = "Expected wins = what your record would be if you played every team every week. Luck = actual wins minus expected."
    return "Luck Report", f"{head}\n{lst('Record \u00b7 expected wins \u00b7 luck', lines)}\n\n*{note}*", plain(lines)


# ----- streaks -----

def feat_streaks(week, names, rids, last_reg):
    res = defaultdict(list)
    for wk, a, b, pa, pb in sorted(played_games(week), key=lambda g: g[0]):
        res[a].append("W" if pa > pb else "L" if pa < pb else "T")
        res[b].append("W" if pb > pa else "L" if pb < pa else "T")

    def longest(seq, ch):
        best = cur = 0
        for x in seq:
            cur = cur + 1 if x == ch else 0
            best = max(best, cur)
        return best

    def current(seq):
        n = 0
        for x in reversed(seq):
            if x != seq[-1]:
                break
            n += 1
        return seq[-1], n

    rows = []
    for r in rids:
        c, n = current(res[r]) if res[r] else ("-", 0)
        rows.append((n if c == "W" else -n if c == "L" else 0, r, f"{c}{n}", longest(res[r], "W"), longest(res[r], "L")))
    rows.sort(reverse=True)
    lines = []
    for i, (_, r, cur, lw, ll) in enumerate(rows, 1):
        lines.append(f"{i}. **{short(names[r], 26)}** \u00b7 {cur} \u00b7 best W{lw} \u00b7 worst L{ll}")
    hot, cold = rows[0], rows[-1]
    head = f"\U0001F525 Hottest: **{names[hot[1]]}** ({hot[2]})  \u00b7  \U0001F9CA Coldest: **{names[cold[1]]}** ({cold[2]})"
    return "Streak Watch", f"{head}\n{lst('Current streak \u00b7 longest win streak \u00b7 longest losing streak', lines)}", plain(lines)


# ----- scoring model + projections -----

def score_model(games, rids, k=3):
    """Per-team scoring mean and spread, pulled toward the league average early in the season
    (k pseudo-games), so a week-2 sample doesn't make anyone look like a lock or a lost cause."""
    scores = defaultdict(list)
    for wk, a, b, pa, pb in games:
        scores[a].append(pa)
        scores[b].append(pb)
    allv = [x for s in scores.values() for x in s]
    lm = sum(allv) / len(allv) if allv else 100.0
    lv = statistics.pvariance(allv) if len(allv) > 1 else 400.0
    mu, sd = {}, {}
    for r in rids:
        s = scores[r]
        n = len(s)
        m = sum(s) / n if n else lm
        v = statistics.pvariance(s) if n > 1 else lv
        mu[r] = (n * m + k * lm) / (n + k)
        sd[r] = max(8.0, ((n * v + k * lv) / (n + k)) ** 0.5)
    return mu, sd


def feat_projection(week, names, rids, last_reg, sims=5000):
    games = played_games(week)
    by_week = defaultdict(dict)
    for wk, a, b, pa, pb in games:
        by_week[wk][a], by_week[wk][b] = pa, pb
    now_w, now_wn = defaultdict(int), defaultdict(int)
    for sc in by_week.values():
        now_w[max(sc, key=sc.get)] += 1
        now_wn[min(sc, key=sc.get)] += 1
    mu, sd = score_model(games, rids)
    remaining = max(0, last_reg - week)
    rnd = random.Random(week)
    add_w, add_wn = defaultdict(float), defaultdict(float)
    for _ in range(sims):
        for _wk in range(remaining):
            sc = {r: rnd.gauss(mu[r], sd[r]) for r in rids}
            add_w[max(sc, key=sc.get)] += 1
            add_wn[min(sc, key=sc.get)] += 1
    proj_w = {r: now_w[r] + add_w[r] / sims for r in rids}
    proj_wn = {r: now_wn[r] + add_wn[r] / sims for r in rids}
    order = sorted(rids, key=lambda r: (-proj_w[r], proj_wn[r], names[r]))
    lines = []
    for i, r in enumerate(order, 1):
        lines.append(f"{i}. **{short(names[r], 26)}** \u00b7 \U0001F3C6 {now_w[r]}\u2192{proj_w[r]:.1f} "
                     f"\u00b7 \U0001F32D {now_wn[r]}\u2192{proj_wn[r]:.1f}")
    top_w = max(rids, key=lambda r: proj_w[r])
    top_wn = max(rids, key=lambda r: proj_wn[r])
    head = (f"\U0001F3C6 Most Winners by season's end: **{names[top_w]}** (~{proj_w[top_w]:.1f})\n"
            f"\U0001F32D Most Weenies by season's end: **{names[top_wn]}** (~{proj_wn[top_wn]:.1f})")
    note = (f"Final regular-season totals if the remaining {remaining} weeks are simulated {sims:,} times from each "
            "team's scoring average and spread. Early-season numbers lean toward the league average.")
    return "Winner & Weenie Projections", f"{head}\n{lst('Winners and Weenies: now \u2192 projected final', lines)}\n\n*{note}*", plain(lines)


# ----- consistency -----

def feat_consistency(week, names, rids, last_reg):
    scores = defaultdict(list)
    for wk, a, b, pa, pb in played_games(week):
        scores[a].append(pa)
        scores[b].append(pb)
    rows = []
    for r in rids:
        s = scores[r]
        rows.append((statistics.pstdev(s) if len(s) > 1 else 0, r, sum(s) / len(s), max(s), min(s)))
    rows.sort()
    lines = []
    for i, (sd, r, avg, hi, lo) in enumerate(rows, 1):
        lines.append(f"{i}. **{short(names[r], 26)}** \u00b7 avg {avg:.1f} \u00b7 {lo:.0f}\u2013{hi:.0f} \u00b7 \u00b1{sd:.1f}")
    head = (f"\U0001F9D8 Most consistent: **{names[rows[0][1]]}**  \u00b7  "
            f"\U0001F3A2 Boom or bust: **{names[rows[-1][1]]}**")
    note = "Spread is the standard deviation of weekly scores. Lower means steadier."
    return "Boom or Bust", f"{head}\n{lst('Average \u00b7 low\u2013high \u00b7 spread', lines)}\n\n*{note}*", plain(lines)


# ----- players by position -----

POSITIONS = ["QB", "RB", "WR", "TE", "K"]
OUT_STATUSES = {"Out", "IR", "PUP", "Sus", "COV", "NA"}
TOP_N = 3  # players shown per position in Position Kings and the Bust Report


def pname(pid, db):
    p = db.get(pid) or {}
    nm = (p.get("full_name") or " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x)
          or f"Player {pid}")
    return f"{nm} ({p['team']})" if p.get("team") else nm


def start_log(week):
    """-> (weeks played, {(player id, roster id): [points in each week that roster started him]})."""
    log, played = defaultdict(list), 0
    for wk in range(1, week + 1):
        ms = weekly(wk)
        if not any((m.get("points") or 0) > 0 for m in ms):
            continue
        played += 1
        for m in ms:
            pp = m.get("players_points") or {}
            for pid in m.get("starters") or []:
                if pid and pid != "0":
                    log[(pid, m["roster_id"])].append(pp.get(pid) or 0)
    return played, log


def feat_positions(week, names, rids, last_reg):
    try:
        db = fetch_players()
    except Exception as e:
        print(f"Couldn't load Sleeper's player list ({e}); skipping the position report.")
        return None
    played, log = start_log(week)
    need = max(3, int(played / 2) + 1)  # more than half of the weeks played, and at least 3 (byes don't count against anyone)
    per_player = defaultdict(lambda: {"pts": 0.0, "owners": defaultdict(float), "starts": 0})
    for (pid, rid), pts in log.items():
        pos = (db.get(pid) or {}).get("position")
        if pos not in POSITIONS:
            continue
        d = per_player[pid]
        d["pts"] += sum(pts)
        d["starts"] += len(pts)
        d["owners"][rid] += sum(pts)
    out, facts = [], []
    for pos in POSITIONS:
        top = sorted((x for x in per_player.items()
                      if (db.get(x[0]) or {}).get("position") == pos and x[1]["starts"] >= need),
                     key=lambda x: -x[1]["pts"] / x[1]["starts"])[:TOP_N]
        out.append(f"**{pos}**")
        if not top:
            out.append("Nobody qualifies yet.")
        for i, (pid, d) in enumerate(top, 1):
            owner = max(d["owners"], key=d["owners"].get)
            line = (f"{i}. **{pname(pid, db)}** \u00b7 {d['pts'] / d['starts']:.1f} pts/wk \u00b7 "
                    f"{d['starts']} wks \u00b7 {short(names[owner], 26)}")
            out.append(line)
            facts.append(f"{pos}: {line}")
        out.append("")
    head = "\U0001F451 The best player at every position, by points per week in a starting lineup."
    note = (f"Average points in the weeks a team started the player, so bye weeks and short stints don't count "
            f"against anyone. Only players started in more than half of the {played} weeks played so far. "
            "Kickers included, defenses not.")
    body = f"{head}\n\n" + "\n".join(out).strip() + f"\n\n*{note}*"
    return "Position Kings", body, plain(facts)


def feat_busts(week, names, rids, last_reg):
    try:
        db = fetch_players()
    except Exception as e:
        print(f"Couldn't load Sleeper's player list ({e}); skipping the bust report.")
        return None
    played, log = start_log(week)
    need = max(3, int(played / 2) + 1)  # more than half of the weeks played, and at least 3
    rows = defaultdict(list)
    skipped_injured = 0
    for (pid, rid), pts in log.items():
        p = db.get(pid) or {}
        pos = p.get("position")
        if pos not in POSITIONS or len(pts) < need:
            continue
        if p.get("injury_status") in OUT_STATUSES:
            skipped_injured += 1
            continue
        med = statistics.median(pts)
        rows[pos].append((med, sum(pts) / len(pts), pid, rid, len(pts)))
    out, facts = [], []
    for pos in POSITIONS:
        worst = sorted(rows[pos], key=lambda x: (x[0], x[1]))[:TOP_N]
        out.append(f"**{pos}**")
        if not worst:
            out.append("Nobody qualifies yet.")
        for i, (med, avg, pid, rid, n) in enumerate(worst, 1):
            line = (f"{i}. **{pname(pid, db)}** \u00b7 median {med:.1f} \u00b7 started {n} of {played} wks "
                    f"\u00b7 {short(names[rid], 26)}")
            out.append(line)
            facts.append(f"{pos}: {line}")
        out.append("")
    head = "\U0001F4A9 The worst players who keep getting started, by position."
    note = (f"Only players a team started in more than half of the {played} weeks played so far. Ranked by median "
            "points per start, so one rough game doesn't sink anyone. Players currently listed Out, IR or PUP "
            "are left out.")
    body = f"{head}\n\n" + "\n".join(out).strip() + f"\n\n*{note}*"
    return "Bust Report", body, plain(facts)


# ----- transactions -----

PLAYERS_URL = "https://api.sleeper.app/v1/players/nfl"


_PLAYERS = {}


def fetch_players():
    """Sleeper's full NFL player list (large, so it's only fetched when a report needs names)."""
    if not _PLAYERS:
        r = requests.get(PLAYERS_URL, timeout=90)
        r.raise_for_status()
        _PLAYERS.update(r.json())
    return _PLAYERS


def player_label(pid, db):
    p = db.get(pid) or {}
    name = (p.get("full_name") or " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x)
            or f"Player {pid}")
    if p.get("position") == "DEF":
        return name
    tag = ", ".join(x for x in (p.get("position"), p.get("team")) if x)
    return f"{name} ({tag})" if tag else name


def feat_transactions(week, names, rids, last_reg):
    # points each player scored in a team's starting lineup, week by week
    started = {}
    for wk in range(1, week + 1):
        for m in weekly(wk):
            if (m.get("points") or 0) <= 0:
                continue
            pp = m.get("players_points") or {}
            for pid in m.get("starters") or []:
                if pid in pp:
                    started[(wk, m["roster_id"], pid)] = pp[pid] or 0

    def since(rid, pid, wk0):
        return sum(started.get((w, rid, pid), 0) for w in range(wk0, week + 1))

    trades, claims = [], []
    for wk in range(1, week + 1):
        for t in get(f"/league/{LEAGUE_ID}/transactions/{wk}") or []:
            if t.get("status") != "complete":
                continue
            adds = t.get("adds") or {}
            if t.get("type") == "trade":
                sides = {rid: [] for rid in (t.get("roster_ids") or [])}
                for pid, rid in adds.items():
                    sides.setdefault(rid, []).append(pid)
                pts = {rid: sum(since(rid, p, wk) for p in pids) for rid, pids in sides.items()}
                trades.append({"wk": wk, "sides": sides, "pts": pts, "total": sum(pts.values()),
                               "picks": len(t.get("draft_picks") or []), "t": t})
            elif t.get("type") == "waiver":
                bid = (t.get("settings") or {}).get("waiver_bid")
                for pid, rid in adds.items():
                    claims.append({"wk": wk, "rid": rid, "pid": pid, "bid": bid, "pts": since(rid, pid, wk)})
    top_trades = sorted(trades, key=lambda x: -x["total"])[:3]
    top_claims = sorted(claims, key=lambda x: -x["pts"])[:3]

    try:
        db = fetch_players()
    except Exception as e:
        print(f"Couldn't load Sleeper's player list ({e}); showing player ids instead.")
        db = {}

    def label(pid):
        return player_label(pid, db)

    out = ["\U0001F501 **Most impactful trades**"]
    if not top_trades:
        out.append("No trades yet this season.")
    for i, tr in enumerate(top_trades, 1):
        title = " \u21c4 ".join(names.get(r, f"Team {r}") for r in tr["sides"])
        out.append(f"**{i}. Week {tr['wk']}: {title}**")
        for rid, pids in tr["sides"].items():
            got = ", ".join(f"{label(p)} \u00b7 {since(rid, p, tr['wk']):.1f}" for p in pids) or "picks only"
            out.append(f"\u2003{names.get(rid, rid)} got {got}")
        ranked = sorted(tr["pts"].items(), key=lambda kv: -kv[1])
        if len(ranked) >= 2 and ranked[0][1] - ranked[1][1] >= 1:
            out.append(f"\u2003\u2192 **{names.get(ranked[0][0])}** is ahead by {ranked[0][1] - ranked[1][1]:.1f} pts since the deal")
        faab = tr["t"].get("waiver_budget") or []
        if faab:
            out.append("\u2003" + ", ".join(f"${f.get('amount')} FAAB to {names.get(f.get('receiver'), f.get('receiver'))}" for f in faab))
        if tr["picks"]:
            out.append(f"\u2003Plus {tr['picks']} draft pick{'s' if tr['picks'] != 1 else ''}")
    out.append("")
    out.append("\U0001F4B8 **Most impactful waiver claims**")
    if not top_claims:
        out.append("No waiver claims yet this season.")
    for i, c in enumerate(top_claims, 1):
        bid = f"${c['bid']} FAAB" if c["bid"] is not None else "no FAAB bid"
        out.append(f"**{i}. {names.get(c['rid'], c['rid'])}** claimed **{label(c['pid'])}** in week {c['wk']} "
                   f"for {bid} \u2192 **{c['pts']:.1f} pts** in the lineup since")
    out.append("")
    out.append("*Impact = points the player has scored in the acquiring team's starting lineup since the move. "
               "Waiver claims only (not free-agent pickups).*")
    body = "\n".join(out)
    return "Transaction Leaders", body, body


# ----- schedule strength -----

def feat_schedule(week, names, rids, last_reg):
    games = played_games(week)
    rec = records(games, rids)
    gp = {r: max(1, rec[r]["w"] + rec[r]["l"] + rec[r]["t"]) for r in rids}
    avg_pf = {r: rec[r]["pf"] / gp[r] for r in rids}
    pa_pg = {r: rec[r]["pa"] / gp[r] for r in rids}
    ros = defaultdict(list)
    for wk in range(week + 1, last_reg + 1):
        for a, b in pairings(wk):
            ros[a].append(avg_pf[b])
            ros[b].append(avg_pf[a])
    ros_avg = {r: (sum(ros[r]) / len(ros[r]) if ros[r] else None) for r in rids}
    has_ros = any(v is not None for v in ros_avg.values())
    order = sorted(rids, key=lambda r: (-(ros_avg[r] or 0), -pa_pg[r])) if has_ros else sorted(rids, key=lambda r: -pa_pg[r])
    lines = []
    for i, r in enumerate(order, 1):
        extra = f" \u00b7 opp avg {ros_avg[r]:.1f}" if has_ros and ros_avg[r] is not None else ""
        lines.append(f"{i}. **{short(names[r], 26)}** \u00b7 allowed {pa_pg[r]:.1f}/g{extra}")
    if has_ros:
        head = (f"\U0001FAA8 Toughest road ahead: **{names[order[0]]}**  \u00b7  "
                f"\U0001F6CB Easiest: **{names[order[-1]]}**")
        note = ("PA/G = points allowed per game so far. Rest-of-way is the average season scoring of the "
                "opponents each team still has to face, sorted hardest first.")
    else:
        easy, hard = min(rids, key=lambda r: pa_pg[r]), max(rids, key=lambda r: pa_pg[r])
        head = f"\U0001F6CB Easiest: **{names[easy]}**  \u00b7  \U0001FAA8 Toughest: **{names[hard]}**"
        note = "PA/G = points allowed per game."
    legend = "Points allowed per game \u00b7 average scoring of remaining opponents" if has_ros else "Points allowed per game"
    return "Strength of Schedule", f"{head}\n{lst(legend, lines)}\n\n*{note}*", plain(lines)


# ----- playoff odds -----

def feat_odds(week, names, rids, last_reg, sims=5000):
    games = played_games(week)
    rec = records(games, rids)
    mu, sd = score_model(games, rids)
    future = [p for wk in range(week + 1, last_reg + 1) for p in pairings(wk)]
    rnd = random.Random(week)
    made = defaultdict(int)
    for _ in range(sims):
        w = {r: rec[r]["w"] + 0.5 * rec[r]["t"] for r in rids}
        pf = {r: rec[r]["pf"] for r in rids}
        for a, b in future:
            sa, sb = rnd.gauss(mu[a], sd[a]), rnd.gauss(mu[b], sd[b])
            pf[a] += sa
            pf[b] += sb
            if sa > sb:
                w[a] += 1
            elif sb > sa:
                w[b] += 1
            else:
                w[a] += 0.5
                w[b] += 0.5
        for r in sorted(rids, key=lambda r: (w[r], pf[r]), reverse=True)[:PLAYOFF_SPOTS]:
            made[r] += 1
    order = sorted(rids, key=lambda r: (-made[r], names[r]))
    lines = []
    for i, r in enumerate(order, 1):
        pct = 100 * made[r] / sims
        if made[r] == sims:
            shown, tag = "100%", " \u2705 IN"
        elif made[r] == 0:
            shown, tag = "0%", " \u274c OUT"
        elif pct > 99.9:
            shown, tag = ">99.9%", ""
        elif pct < 0.1:
            shown, tag = "<0.1%", ""
        else:
            shown, tag = f"{pct:.1f}%", ""
        lines.append(f"{i}. **{short(names[r], 26)}** \u00b7 {fmt_rec(rec[r])} \u00b7 {shown}{tag}")
    bubble = [r for r in order if 0 < made[r] < sims]
    head = f"\U0001F3AF Games left: {last_reg - week}. " + (
        f"Closest to the cut line: **{names[min(bubble, key=lambda r: abs(made[r] / sims - 0.5))]}**." if bubble else "The field is set.")
    note = (f"Odds from {sims:,} simulations of the remaining schedule using each team's scoring average and spread "
            "(early-season numbers lean toward the league average). Seeds approximated by wins, then points scored.")
    return "Playoff Odds", f"{head}\n{lst('Record \u00b7 chance to make the Mikki', lines)}\n\n*{note}*", plain(lines)


# ----- records -----

def feat_records(week, names, rids, last_reg):
    games = played_games(week)
    singles = []
    for wk, a, b, pa, pb in games:
        singles.append((pa, wk, a, pa > pb))
        singles.append((pb, wk, b, pb > pa))
    singles.sort(reverse=True)
    best = [f"{i}. **{short(names[r], 26)}** \u00b7 {p:.1f} (wk {wk})" for i, (p, wk, r, _) in enumerate(singles[:5], 1)]
    worst = [f"{i}. **{short(names[r], 26)}** \u00b7 {p:.1f} (wk {wk})" for i, (p, wk, r, _) in enumerate(singles[::-1][:5], 1)]
    losses = [s for s in singles if not s[3]]
    wins = [s for s in singles if s[3]]
    hard = losses[0]
    steal = wins[-1]
    extra = (f"\U0001F494 Most points in a loss: **{names[hard[2]]}** ({hard[0]:.1f}, wk {hard[1]})\n"
             f"\U0001F62E\u200d\U0001F4A8 Fewest points in a win: **{names[steal[2]]}** ({steal[0]:.1f}, wk {steal[1]})")
    body = (f"\U0001F3C5 **Hall of Fame**\n" + "\n".join(best) +
            f"\n\n\U0001F4A9 **Hall of Shame**\n" + "\n".join(worst) + f"\n\n{extra}")
    return "Hall of Fame & Shame", body, plain(best + worst)


FEATURES = {
    "power": feat_power, "tally": feat_tally, "projection": feat_projection,
    "luck": feat_luck, "streaks": feat_streaks, "consistency": feat_consistency,
    "positions": feat_positions, "busts": feat_busts,
    "transactions": feat_transactions, "schedule": feat_schedule, "odds": feat_odds, "records": feat_records,
}


def post_insight(week, last_reg_week):
    forced = os.environ.get("FEATURE")
    if forced and forced not in FEATURES:
        print(f"Unknown FEATURE {forced!r}. Choose from: {', '.join(FEATURES)}")
        return
    if week > last_reg_week and not forced:
        print(f"Regular season is over (last scored week {week}); no Wednesday data drop.")
        return
    feature = forced or INSIGHTS.get(week)
    if not feature:
        print(f"No insight planned for week {week}; skipping.")
        return
    full_names, rosters = load_teams()
    names, key = abbreviate_names(full_names)
    rids = [r["roster_id"] for r in rosters]
    result = FEATURES[feature](week, names, rids, last_reg_week)
    if not result:
        print(f"Skipped the {feature} message.")
        return
    title, body, facts = result
    if key:
        body += f"\n\n*{key}*"
        facts += f"\n({key})"
    quip = commentary(title, facts)
    if quip:
        body += f"\n\n{quip}"
    embed = {
        "title": f"\U0001F4CA Week {week} \u00b7 {title}",
        "description": body[:4000],
        "color": 0x3498DB,
        "footer": {"text": "Wednesday data drop"},
    }
    if DRY_RUN:
        print(f"{embed['title']}\n\n{embed['description']}")
    else:
        post_embeds([embed])
        print(f"Posted week {week} insight: {feature}.")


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


# ---------- offseason: NFL Week 1 countdown + the occasional flirty message ----------

OFFSEASON_START = (2, 1)   # flirty messages run Feb 1 ...
OFFSEASON_END = (8, 31)    # ... through Aug 31
FLIRT_CHANCE = 0.12        # per day; with the gap below that is roughly 6-9 a year
FLIRT_MIN_GAP = 21         # at least three weeks between flirty messages

FLIRTY_FALLBACK = [
    "Hey boys \U0001F618 miss you. It's so quiet in here I can hear my own circuits.",
    "Just thinking about you... and your terrible lineup decisions. Come back to me. \U0001F48B",
    "It's been months since someone dropped a kicker for no reason. I'm lonely. \U0001F97A",
    "Hey fellas \U0001F495 I reread every \"my team is so cooked\" message tonight. I miss you.",
    "Still thinking about that trade offer you sent at 2am. Call me. \U0001F4DE",
    "Don't mind me, just a bot staring at last year's standings and sighing. \U0001F62E\u200d\U0001F4A8 Miss you boys.",
    "The waiver wire is so cold without you. Come warm it up. \U0001F60F",
    "Hey boys, you up? ...it's 9am. I'm a bot. But still. Miss you. \U0001F48B",
    "My love language is overpaying for a running back. Come back, I have FAAB to burn. \U0001F618",
    "Roses are red, violets are blue, my QB's on waivers, and I'm thinking of you. \U0001F339",
    "Nobody is talking trash and I've never felt so unwanted. Say something mean to me. \U0001F97A",
    "I told everyone I'm over you. Then I opened the group chat again. Hey boys. \U0001F60D",
]

COUNTDOWN_FALLBACK = {
    "two months": "Two months. Start stretching your draft-day trash talk.",
    "one month": "One month to go. Time to pretend you've been studying all summer.",
    "two weeks": "Two weeks out. Your sleeper pick is already a lock in your head.",
    "one week": "One week. Hydrate, scout, and stop texting your ex-kicker.",
    "24 hours": "Set your lineups early, gentlemen. No excuses this year.",
}

MONTH_MOOD = {
    2: "the Super Bowl just ended and football is over", 3: "free agency is happening",
    4: "the NFL Draft is around the corner", 5: "it is the quiet stretch of the offseason",
    6: "it is the dead zone of the offseason", 7: "training camps are about to open",
    8: "preseason games are on and drafts are coming up",
}


def today_et():
    forced = os.environ.get("OFFSEASON_DATE")
    if forced:
        return date.fromisoformat(forced)
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/New_York")).date()


def months_before(d, n):
    y, m = d.year, d.month - n
    while m <= 0:
        m += 12
        y -= 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def nfl_kickoff(today):
    """NFL Week 1 kickoff: NFL_KICKOFF if set, else the Thursday after Labor Day (first Monday of September)."""
    forced = os.environ.get("NFL_KICKOFF")
    if forced:
        return date.fromisoformat(forced)
    sept1 = date(today.year, 9, 1)
    labor_day = sept1 + timedelta(days=(0 - sept1.weekday()) % 7)
    return labor_day + timedelta(days=3)


def countdown_dates(kickoff):
    return {
        months_before(kickoff, 2): "two months",
        months_before(kickoff, 1): "one month",
        kickoff - timedelta(days=14): "two weeks",
        kickoff - timedelta(days=7): "one week",
        kickoff - timedelta(days=1): "24 hours",
    }


def in_flirt_window(d):
    return OFFSEASON_START <= (d.month, d.day) <= OFFSEASON_END


def flirt_dates(year, skip):
    """Every flirty-message date of a year. Each day gets a fixed pseudo-random roll; a roll only counts if the
    previous message was at least FLIRT_MIN_GAP days ago. Stateless: any run recomputes the same dates."""
    out, last, d = [], None, date(year, *OFFSEASON_START)
    while d <= date(year, *OFFSEASON_END):
        if (d not in skip and random.Random(f"flirt-{d.isoformat()}").random() < FLIRT_CHANCE
                and (last is None or (d - last).days >= FLIRT_MIN_GAP)):
            out.append(d)
            last = d
        d += timedelta(days=1)
    return out


def flirt_today(d, skip):
    return d in flirt_dates(d.year, skip)


def countdown_embed(label, kickoff, today):
    days = (kickoff - today).days
    title = "\U0001F3C8 24 hours until NFL Week 1" if label == "24 hours" else (
        f"\U0001F3C8 {label.capitalize()} until NFL Week 1" if label else f"\U0001F3C8 {days} days until NFL Week 1")
    when = "tomorrow night" if days <= 1 else f"{kickoff:%A, %B} {kickoff.day}"
    body = f"Kickoff is **{when}**" + ("." if days <= 1 else f", {days} days from now.")
    hype = ask_claude(
        f"You write for a group of friends' fantasy football Discord. It is {days} day(s) until the NFL season "
        "kickoff. Write ONE short, hype, cheeky sentence about the countdown (PG-13, no hashtags, no real "
        "people). Output only the sentence.", 80) or COUNTDOWN_FALLBACK.get(label, "Get your lineups ready.")
    return {"title": title, "description": f"{body}\n\n{hype}", "color": 0xE67E22}


def flirty_embed(today):
    msg = ask_claude(
        "You are the cheeky bot in a group of guy friends' fantasy football Discord, and it's the offseason "
        f"({MONTH_MOOD.get(today.month, 'the offseason')}). Today is {today:%B} {today.day}. Write ONE short, "
        "silly, flirty message (1-2 sentences, 1-2 emoji) in the spirit of \"hey boys, miss you\", like a "
        "lovesick ex who misses the group chat. PG-13 playful at most, nothing explicit, no slurs, nothing "
        "about anyone's real life, body or family. Keep it fresh and different each time. Output only the message.",
        120) or random.Random(f"pick-{today.isoformat()}").choice(FLIRTY_FALLBACK)
    return {"description": msg, "color": 0xE91E63}


def post_offseason():
    today = today_et()
    kickoff = nfl_kickoff(today)
    forced = (os.environ.get("FEATURE") or "").lower()
    if forced and forced not in ("countdown", "flirt"):
        print(f"Unknown offseason FEATURE {forced!r}. Choose countdown or flirt.")
        return
    if today > kickoff and not forced:
        print("The season is underway; no offseason messages.")
        return
    marks = countdown_dates(kickoff)
    embed = None
    if forced == "countdown":
        embed = countdown_embed(marks.get(today, ""), kickoff, today)
    elif forced == "flirt":
        embed = flirty_embed(today)
    elif today in marks:
        embed = countdown_embed(marks[today], kickoff, today)
    elif flirt_today(today, set(marks)):
        embed = flirty_embed(today)
    if embed is None:
        print(f"Nothing scheduled for {today} (kickoff {kickoff}).")
        return
    if DRY_RUN:
        print(f"{embed.get('title', '(no title)')}\n\n{embed['description']}")
    else:
        post_embeds([embed])
        print(f"Posted offseason message for {today}.")


def main():
    if MODE == "offseason":
        post_offseason()
        return
    week = find_week()
    if week is None:
        print("No week with scores found; skipping.")
        return

    league = get(f"/league/{LEAGUE_ID}")
    playoff_start = (league.get("settings") or {}).get("playoff_week_start") or 15
    last_reg_week = playoff_start - 1
    mode = MODE

    if mode == "insight":
        post_insight(week, last_reg_week)
        return

    if mode == "auto":
        mode = "bracket" if week >= last_reg_week else "recap"

    if mode == "recap" and week > last_reg_week:
        if SCHEDULED:
            mode = "champion"  # Tuesdays after the regular season: only the champion post
        else:
            print(f"Playoffs are underway (last scored week {week}); use mode bracket or champion.")
            return

    if mode in ("bracket", "champion"):
        if week < last_reg_week:
            print(f"Regular season still on (last scored week {week}); no playoff posts yet.")
            return
        names, rosters = load_teams()
        if mode == "champion":
            post_champion(week, league, names, rosters)
        else:
            post_brackets(week, league, names, rosters)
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
