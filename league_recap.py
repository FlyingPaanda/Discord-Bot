"""Weekly Sleeper fantasy football recap -> Discord webhook.

Env vars:
  SLEEPER_LEAGUE_ID    (required) your Sleeper league id
  DISCORD_WEBHOOK_URL  (required unless DRY_RUN=1)
  ANTHROPIC_API_KEY    (optional) enables a fresh AI-written blurb every week;
                       without it, a random pre-written blurb is used
  WEEK                 (optional) force a specific week, e.g. 7
  MODE                 (optional) recap | bracket | auto (default auto)
  DRY_RUN              (optional) set to 1 to print instead of posting
"""
import io
import json
import os
import random
import sys
from collections import defaultdict

import requests

API = "https://api.sleeper.app/v1"
LEAGUE_ID = os.environ["SLEEPER_LEAGUE_ID"]
DRY_RUN = os.environ.get("DRY_RUN") == "1"
# recap = Winner/Weenie recap, bracket = playoff brackets, auto = pick based on the calendar
MODE = (os.environ.get("MODE") or "auto").lower()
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

    final = next((m for m in winners if m.get("p") == 1 and m.get("w") is not None), None)
    champion = names.get(final["w"], f"Team {final['w']}") if final else None

    data = {
        "week": week,
        "mikki": {"nodes": to_nodes(winners, 0), "champion": champion, "subtitle": None},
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
        }
    return data


# ---------- text fallback (used if image rendering fails) ----------

def render_bracket_text(bracket, is_winners):
    by_round = defaultdict(list)
    for n in bracket["nodes"]:
        by_round[n["r"]].append(n)
    last = max(by_round)
    lines = []
    for r in sorted(by_round):
        lines.append(f"**{round_title(r, last) if is_winners else f'Round {r}'}**")
        for n in sorted(by_round[r], key=lambda n: (n["p"] or 99, n["m"])):
            lbl = place_label(n, is_winners)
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
            lines.append((f"{lbl}: " if lbl else "") + body)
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
    BOX_W, ROW_H, COL_GAP, SLOT_H = 340, 34, 72, 108
    BOX_H = ROW_H * 2
    MARGIN, HEADER_H, LABEL_H, FOOTER_H, CH_W = 40, 124, 24, 44, 260
    BG, PANEL, BORDER = (43, 45, 49), (30, 31, 34), (86, 89, 97)
    TEXT, MUTED = (242, 243, 245), (128, 132, 140)
    WIN_BG = tuple(int(PANEL[i] * 0.72 + accent[i] * 0.28) for i in range(3))

    nodes = bracket["nodes"]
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
    for i, n in enumerate(extra):  # placement games stack under the final
        pos[n["m"]] = (final_col, bottom + 56 + LABEL_H + i * (BOX_H + 52 + LABEL_H))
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
    f_row, f_bold, f_foot = _font(sc(17)), _font(sc(17), True), _font(sc(14))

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

    # connectors (drawn first so boxes sit on top)
    for f, t in links:
        (fc, fy), (tc, ty) = pos[f], pos[t]
        x1, y1 = col_x(fc) + BOX_W, y0 + fy + BOX_H / 2
        x2, y2 = col_x(tc), y0 + ty + BOX_H / 2
        xm = x1 + COL_GAP / 2
        d.line([sc(x1), sc(y1), sc(xm), sc(y1), sc(xm), sc(y2), sc(x2), sc(y2)],
               fill=BORDER, width=sc(2), joint="curve")

    # match boxes
    for n in nodes:
        c, y = pos[n["m"]]
        x, top = col_x(c), y0 + y
        lbl = place_label(n, is_winners)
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
            color = MUTED if (lost or name == "TBD") else TEXT
            font = f_bold if won else f_row
            score = n["scores"][i]
            score_txt = f"{score:.2f}" if score is not None else ""
            score_w = d.textlength(score_txt, font=font) / S if score_txt else 0
            name = fit(name, font, sc(BOX_W - 28 - score_w - (8 if score_txt else 0)))
            put(x + 12, ry + ROW_H / 2, name, font, color, "lm")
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
            put(x2 + CH_W / 2, top + 47, fit(champ_name, f_bold, sc(CH_W - 24)), f_bold, TEXT, "mm")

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

    if mode == "bracket":
        if week < last_reg_week:
            print(f"Regular season still on (last scored week {week}); no bracket yet.")
            return
        names, rosters = load_teams()
        post_brackets(week, league, names, rosters)
        return

    # recap mode: weekly Winner/Weenie recap, regular season only
    if week > last_reg_week:
        print(f"Playoffs are underway (last scored week {week}); weekly recap not posted.")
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
