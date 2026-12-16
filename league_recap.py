"""Weekly Sleeper fantasy football recap -> Discord webhook.

Env vars:
  SLEEPER_LEAGUE_ID    (required) your Sleeper league id
  DISCORD_WEBHOOK_URL  (required unless DRY_RUN=1)
  ANTHROPIC_API_KEY    (optional) enables a fresh AI-written blurb every week;
                       without it, a random pre-written blurb is used
  WEEK                 (optional) force a specific week, e.g. 7
  MODE                 (optional) recap | bracket | champion | auto (default auto)
  DRY_RUN              (optional) set to 1 to print instead of posting
"""
import io
import json
import os
import random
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


def check_seeding(winners, seeds, playoff_teams):
    """Warn (in the run log) if Sleeper's round-1 matchups don't match the
    league's own tiebreaker seeding, e.g. 1v8, 4v5, 2v7, 3v6 for 8 teams."""
    r1 = [m for m in winners if m["r"] == 1 and m.get("t1") and m.get("t2")]
    n = len(r1) * 2
    if not playoff_teams or n != playoff_teams:
        return
    expected = {frozenset((i, n + 1 - i)) for i in range(1, n // 2 + 1)}
    actual = {frozenset((seeds.get(m["t1"]), seeds.get(m["t2"]))) for m in r1}
    if actual != expected:
        fmt = lambda s: sorted(tuple(sorted(p, key=lambda x: (x is None, x))) for p in s)
        print("WARNING: Sleeper's round-1 matchups don't match the league's tiebreaker seeding.")
        print(f"  Sleeper has (by our seeds): {fmt(actual)}")
        print(f"  Expected:                   {fmt(expected)}")


def split_winners(winners):
    """Sleeper's winners_bracket can also contain consolation games (for example the
    quarterfinal losers playing on). Keep only the real playoff bracket: every game on the
    chain of 'winner' links leading to the championship, plus the 3rd place game."""
    by_m = {m["m"]: m for m in winners}
    final = next((m for m in winners if m.get("p") == 1), None)
    keep = set()
    if final:
        stack = [final]
        while stack:
            m = stack.pop()
            if m["m"] in keep:
                continue
            keep.add(m["m"])
            for k in ("t1_from", "t2_from"):
                src_id = (m.get(k) or {}).get("w")
                if src_id in by_m:
                    stack.append(by_m[src_id])
    if len(keep) < 3:  # no link info from Sleeper: take the first games of each round, in order
        total_rounds = max(m["r"] for m in winners)
        keep = {final["m"]} if final else set()
        for r in range(1, total_rounds + 1):
            games = sorted([m for m in winners if m["r"] == r and not m.get("p")], key=lambda m: m["m"])
            keep |= {m["m"] for m in games[: 2 ** (total_rounds - r)]}
    return [m for m in winners if m["m"] in keep or m.get("p") == 3]


def build_consolation(winners, label, score, seeds, week, total_rounds, start, round_type):
    """The Mikki's consolation bracket for the quarterfinal losers.

    Losers of the two quarterfinals feeding one semifinal (1v8 + 4v5) meet in one game;
    losers of the other two (2v7 + 3v6) meet in the other. Those winners play for 5th,
    those losers play for 7th. Games are scored from each team's weekly points, so
    this works whether or not Sleeper tracks these games itself."""
    qf = sorted([m for m in winners if m["r"] == 1 and not m.get("p")], key=lambda m: m["m"])
    if len(qf) != 4:
        return None
    by_id = {m["m"]: m for m in qf}

    # group the quarterfinals by the semifinal they feed (falls back to bracket order)
    groups = None
    sf = sorted([m for m in winners if m["r"] == 2 and not m.get("p")], key=lambda m: m["m"])
    if len(sf) == 2:
        g = [sorted(x for x in [(m.get("t1_from") or {}).get("w"), (m.get("t2_from") or {}).get("w")] if x)
             for m in sf]
        if all(len(x) == 2 and all(i in by_id for i in x) for x in g) and len({i for x in g for i in x}) == 4:
            groups = [[by_id[i] for i in x] for x in g]
    if groups is None:
        groups = [qf[:2], qf[2:]]

    def loser(m):
        if m.get("l") is not None:
            return m["l"]
        w, t1, t2 = m.get("w"), m.get("t1"), m.get("t2")
        if w is not None and t1 is not None and t2 is not None:
            return t2 if w == t1 else t1
        return None

    def short(rid):
        return f"({seeds[rid]})" if rid in seeds else "?"

    def loser_slot(m):
        rid = loser(m)
        if rid is not None:
            return label(rid), rid
        if m.get("t1") and m.get("t2"):
            return f"Loser of {short(m['t1'])} v {short(m['t2'])}", None
        return "TBD", None

    def round_done(r):
        return round_weeks(r, total_rounds, start, round_type)[-1] <= week

    def game(mid, r, title, a, b, col, row):
        (la, ra), (lb, rb) = a, b
        decided = False
        sa = sb = None
        winner = None
        if ra is not None and rb is not None and round_done(r):
            sa, sb = score(ra, r), score(rb, r)
            if sa or sb:  # both zero means no points were recorded, so don't guess
                decided = True
                if sa != sb:
                    winner = 0 if sa > sb else 1
                else:  # exact tie: higher seed advances
                    winner = 0 if seeds.get(ra, 99) <= seeds.get(rb, 99) else 1
        return {
            "m": mid, "r": r, "p": None, "place": None, "title": title,
            "teams": [la, lb], "scores": [sa, sb] if decided else [None, None],
            "winner": winner, "feeds": [None, None], "rids": [ra, rb],
            "col": col, "row": row,
        }

    c1 = game("c1", 2, "Consolation 1", loser_slot(groups[0][0]), loser_slot(groups[0][1]), 0, 0)
    c2 = game("c2", 2, "Consolation 2", loser_slot(groups[1][0]), loser_slot(groups[1][1]), 0, 1)

    def advance(g, which, text):
        if g["winner"] is None:
            return text, None
        i = g["winner"] if which == "w" else 1 - g["winner"]
        rid = g["rids"][i]
        return label(rid), rid

    g5 = game("c5", 3, "5th place game",
              advance(c1, "w", "Winner: Consolation 1"), advance(c2, "w", "Winner: Consolation 2"), 1, 0)
    g7 = game("c7", 3, "7th place game",
              advance(c1, "l", "Loser: Consolation 1"), advance(c2, "l", "Loser: Consolation 2"), 1, 1)

    return {
        "nodes": [c1, c2, g5, g7],
        "links": [("c1", "c5"), ("c2", "c5"), ("c1", "c7"), ("c2", "c7")],
    }


def prepare_bracket(week, league, names, rosters):
    """Load Sleeper's brackets and turn them into drawable data (None if not ready)."""
    settings = league.get("settings") or {}
    start = settings.get("playoff_week_start") or 15
    round_type = settings.get("playoff_round_type") or 0

    winners = get(f"/league/{LEAGUE_ID}/winners_bracket") or []
    losers = get(f"/league/{LEAGUE_ID}/losers_bracket") or []
    if not winners:
        return None

    standings = seed_teams(rosters, head_to_head_games(start - 1), names)
    seeds = {r["roster_id"]: i for i, r in enumerate(standings, 1)}
    check_seeding(winners, seeds, settings.get("playoff_teams"))

    playoff_teams = settings.get("playoff_teams") or len(
        {t for m in winners if m["r"] == 1 for t in (m.get("t1"), m.get("t2")) if t}
    )

    points = {}
    for wk in range(start, week + 1):
        points[wk] = {
            m["roster_id"]: m.get("points") or 0
            for m in get(f"/league/{LEAGUE_ID}/matchups/{wk}")
        }
    total_rounds = max(m["r"] for m in winners)
    final_week = round_weeks(total_rounds, total_rounds, start, round_type)[-1]

    def label(rid):
        if rid is None:
            return "TBD"
        seed = seeds.get(rid)
        name = names.get(rid, f"Team {rid}")
        return f"({seed}) {name}" if seed else name

    def score(rid, r):
        return sum(
            points.get(wk, {}).get(rid, 0)
            for wk in round_weeks(r, total_rounds, start, round_type)
        )

    def to_nodes(matches, place_offset):
        out = []
        for m in matches:
            t1, t2, w = m.get("t1"), m.get("t2"), m.get("w")
            decided = w is not None and t1 is not None and t2 is not None
            p = m.get("p")
            out.append({
                "r": m["r"],
                "m": m["m"],
                "p": p,
                "place": p + place_offset if p else None,
                "teams": [label(t1), label(t2)],
                "scores": [score(t1, m["r"]), score(t2, m["r"])] if decided else [None, None],
                "winner": ((0 if w == t1 else 1) if decided else None),
                "feeds": [(m.get("t1_from") or {}).get("w"), (m.get("t2_from") or {}).get("w")],
            })
        return out

    real = split_winners(winners)
    consolation = build_consolation(real, label, score, seeds, week, total_rounds, start, round_type)
    # we draw the consolation games ourselves, so drop Sleeper's copies of them
    main_matches = real if consolation else winners

    final = next((m for m in winners if m.get("p") == 1 and m.get("w") is not None), None)
    champion = names.get(final["w"], f"Team {final['w']}") if final else None

    champion_info = None
    if final:
        t1, t2 = final.get("t1"), final.get("t2")
        champ_id = final["w"]
        runner_id = final.get("l") or (t2 if champ_id == t1 else t1)
        third = next((m for m in winners if m.get("p") == 3 and m.get("w") is not None), None)
        champion_info = {
            "champion": names.get(champ_id, f"Team {champ_id}"),
            "runner_up": names.get(runner_id, f"Team {runner_id}"),
            "champ_score": score(champ_id, final["r"]),
            "runner_score": score(runner_id, final["r"]),
            "third": names.get(third["w"], f"Team {third['w']}") if third else None,
            "season": league.get("season"),
        }

    data = {
        "week": week,
        "final_week": final_week,
        "champion_info": champion_info,
        "mikki": {
            "nodes": to_nodes(main_matches, 0),
            "champion": champion,
            "subtitle": None,
            "consolation": consolation,
        },
        "luedtke": None,
    }
    if losers:
        first = min(m["r"] for m in losers)
        n_teams = len({t for m in losers if m["r"] == first for t in (m.get("t1"), m.get("t2")) if t})
        subtitle = f"Places {playoff_teams + 1}\u2013{playoff_teams + n_teams}" if n_teams else None
        data["luedtke"] = {
            "nodes": to_nodes(losers, playoff_teams),  # Sleeper's 1st/3rd become 9th/11th
            "champion": None,
            "subtitle": subtitle,
            "consolation": None,
        }
    return data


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
    BOX_W, ROW_H, COL_GAP, SLOT_H = 368, 34, 72, 108
    BOX_H = ROW_H * 2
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
            put(x + 12, ry + ROW_H / 2, name, name_font, color, "lm")
            if score_txt:
                put(x + BOX_W - 12, ry + ROW_H / 2, score_txt, font, color, "rm")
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
            put(x2 + CH_W / 2, top + 20, "CHAMPION", f_label, accent, "mm")
            champ_font, champ_txt = shrink_fit(champ_name, True, sc(CH_W - 24))
            put(x2 + CH_W / 2, top + 47, champ_txt, champ_font, TEXT, "mm")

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
        print("Sleeper's playoff bracket isn't available yet; skipping.")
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

    season = f"{info['season']} " if info.get("season") else ""
    spaced(f"{season}MIKKI CHAMPION".upper(), 952, _font(sc(26), True), GOLD, 4)

    detail = f"Defeated {info['runner_up']}, {info['champ_score']:.2f}\u2013{info['runner_score']:.2f}"
    dfont = _font(sc(24))
    while len(detail) > 12 and d.textlength(detail, font=dfont) > sc(W - 90):
        detail = detail[:-2]
    d.text((sc(cx), sc(1006)), detail, font=dfont, fill=MUTED, anchor="ms")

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
        print("Sleeper's playoff bracket isn't available yet; skipping.")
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

    league = get(f"/league/{LEAGUE_ID}")
    playoff_start = (league.get("settings") or {}).get("playoff_week_start") or 15
    last_reg_week = playoff_start - 1
    mode = MODE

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
