"""Weekly power rankings with a write-up for every team.

Power score (0-100), recomputed after every week:
  30%  all-play record: how often the team's weekly score would have beaten every other
       team's that week (the record without schedule luck)
  20%  actual win percentage
  20%  recent form: average score over the last three weeks vs the league average
  30%  roster strength: projected points per week the rest of the way (best lineup each week,
       D/ST and kicker included, injuries counted) vs the league average
Last week's ranking uses results through the previous week with the same roster strength,
so the arrows show what the latest results did.

The write-ups come from your league's ESPN box scores (who started, who scored), its
transaction log (trades, waiver and free-agent pickups) and your draft. When ESPN's box
scores aren't available (the demo league), players' real NFL points stand in, with each
team's lineup set by projection.
"""
import hashlib

import numpy as np
import pandas as pd

from . import dstk, sources

SLOTS_ORDER = ["QB", "RB", "WR", "TE", "FLEX", "OP", "D/ST", "K"]
FITS = {"QB": {"QB"}, "RB": {"RB"}, "WR": {"WR"}, "TE": {"TE"}, "FLEX": {"RB", "WR", "TE"},
        "OP": {"QB", "RB", "WR", "TE"}, "D/ST": {"D/ST"}, "K": {"K"}}
WEIGHTS = {"allplay": 0.30, "win": 0.20, "form": 0.20, "strength": 0.30}


# ------------------------------------------------------------------ box scores
def nfl_points(season: int, rec_pts: float) -> dict:
    """(player_id or DST_TEAM, week) -> fantasy points from real NFL games."""
    pts = {}
    w = sources.weekly_stats(season)
    if w is not None and len(w):
        w = w[w.season_type == "REG"]
        for r in w.itertuples(index=False):
            v = float(r.fantasy_points or 0) + rec_pts * float(r.receptions or 0) if pd.notna(r.fantasy_points) else 0.0
            pts[(r.player_id, int(r.week))] = round(v, 2)
    tw = dstk.team_weeks([season])
    for r in tw.itertuples(index=False):
        pts[(dstk.dst_id(r.team), int(r.week))] = round(float(r.dst_pts), 2)
    return pts, tw


def synthesize(league, df: pd.DataFrame, season: int, weeks: list, rewrite_scores: bool) -> None:
    """Box scores from real NFL points for current rosters (lineups set by projection).
    For the demo league the matchup scores and records are rebuilt from them too."""
    pts, tw = nfl_points(season, league.rec_pts or 0.5)
    kicker_team = {}
    for r in df[df.position == "K"].itertuples(index=False):
        kicker_team[r.player_id] = r.team
    kpts = {(r.team, int(r.week)): float(r.k_pts) for r in tw.itertuples(index=False)}
    info = df.set_index("player_id")
    slots = league.slots_full or {"QB": 1, "RB": 2, "WR": 2, "TE": 1, "FLEX": 1, "D/ST": 1, "K": 1}
    for w in weeks:
        league.boxscores[w] = {}
        for tid, entries in league.rosters.items():
            rows = []
            for e in entries:
                pid = e.get("player_id")
                if not pid or pid not in info.index:
                    continue
                r = info.loc[pid]
                pos = r.position
                v = kpts.get((kicker_team.get(pid), w), 0.0) if pos == "K" else pts.get((pid, w), 0.0)
                played = (kicker_team.get(pid), w) in kpts if pos == "K" else (pid, w) in pts
                rows.append({"player_id": pid, "name": r["name"], "pos": pos, "slot": 20, "starter": False,
                             "pts": round(float(v), 2), "proj": float(r.proj_ppg or 0) if played else -1.0})
            used = set()
            for slot in SLOTS_ORDER:
                for _ in range(int(slots.get(slot, 0) or 0)):
                    cand = [x for x in rows if x["player_id"] not in used and x["pos"] in FITS[slot]]
                    if cand:
                        best = max(cand, key=lambda x: x["proj"])
                        used.add(best["player_id"])
                        best["starter"] = True
            league.boxscores[w][tid] = rows
    if rewrite_scores:
        for t in league.records:
            league.records[t] = {"w": 0, "l": 0, "t": 0, "pf": 0.0, "pa": 0.0}
        for m in league.schedule:
            if m["week"] in league.boxscores:
                hp = sum(x["pts"] for x in league.boxscores[m["week"]].get(m["home"], []) if x["starter"])
                ap = sum(x["pts"] for x in league.boxscores[m["week"]].get(m["away"], []) if x["starter"])
                m.update(home_pts=round(hp, 1), away_pts=round(ap, 1),
                         winner="HOME" if hp > ap else "AWAY" if ap > hp else "TIE")
                for t, a, b in ((m["home"], hp, ap), (m["away"], ap, hp)):
                    rec = league.records[t]
                    rec["w" if a > b else "l" if b > a else "t"] += 1
                    rec["pf"] += a
                    rec["pa"] += b
        for t, r in league.records.items():
            league.teams[t]["record"] = f"{r['w']}-{r['l']}"


def optimal(rows, slots):
    """Best possible lineup by actual points (what perfect hindsight would have started)."""
    used, total = set(), 0.0
    for slot in SLOTS_ORDER:
        for _ in range(int(slots.get(slot, 0) or 0)):
            cand = [x for x in rows if id(x) not in used and x["pos"] in FITS[slot]]
            if cand:
                b = max(cand, key=lambda x: x["pts"])
                used.add(id(b))
                total += b["pts"]
    return total


# ------------------------------------------------------------------ scores
def _standing(league, through: int):
    teams = list(league.teams)
    wins = {t: 0.0 for t in teams}
    games = {t: 0 for t in teams}
    weekly = {}
    for m in league.schedule:
        if m["week"] > through or m["winner"] == "UNDECIDED":
            continue
        weekly.setdefault(m["week"], {})[m["home"]] = m["home_pts"]
        weekly[m["week"]][m["away"]] = m["away_pts"]
        for t, a, b in ((m["home"], m["home_pts"], m["away_pts"]), (m["away"], m["away_pts"], m["home_pts"])):
            wins[t] += 1.0 if a > b else 0.5 if a == b else 0.0
            games[t] += 1
    allplay = {t: [0, 0] for t in teams}
    for w, sc in weekly.items():
        for t, v in sc.items():
            others = [x for u, x in sc.items() if u != t]
            allplay[t][0] += sum(v > x for x in others) + 0.5 * sum(v == x for x in others)
            allplay[t][1] += len(others)
    return wins, games, allplay, weekly


def power_scores(league, through: int, strength: dict) -> dict:
    wins, games, allplay, weekly = _standing(league, through)
    weeks = sorted(weekly)[-3:]
    lg = np.mean([v for w in weeks for v in weekly[w].values()]) if weeks else 1.0
    s_avg = np.mean(list(strength.values())) if strength else 1.0
    out = {}
    for t in league.teams:
        ap = allplay[t][0] / allplay[t][1] if allplay[t][1] else 0.5
        wp = wins[t] / games[t] if games[t] else 0.5
        form = np.mean([weekly[w].get(t, lg) for w in weeks]) / lg if weeks else 1.0
        st = strength.get(t, s_avg) / s_avg if s_avg else 1.0
        sc = 100 * (WEIGHTS["allplay"] * ap + WEIGHTS["win"] * wp
                    + WEIGHTS["form"] * float(np.clip((form - 0.8) / 0.4, 0, 1))
                    + WEIGHTS["strength"] * float(np.clip((st - 0.85) / 0.3, 0, 1)))
        out[t] = {"score": round(sc, 1), "allplay_pct": round(ap, 3), "win_pct": round(wp, 3),
                  "form": round(float(form), 3), "strength": round(float(st), 3),
                  "allplay_w": round(allplay[t][0], 1), "allplay_g": allplay[t][1]}
    order = sorted(out, key=lambda t: -out[t]["score"])
    for i, t in enumerate(order):
        out[t]["rank"] = i + 1
    return out


# ------------------------------------------------------------------ write-ups
def _pick(options, key):
    """Deterministic variety: the same team and week always get the same phrasing."""
    h = int(hashlib.md5(key.encode()).hexdigest(), 16)
    return options[h % len(options)]


def _f(x):
    return f"{x:.1f}"


def build(league, df: pd.DataFrame, playoffs: dict | None, season: int) -> dict | None:
    done = sorted({m["week"] for m in league.schedule if m["winner"] != "UNDECIDED"})
    if not done:
        return None
    W = done[-1]
    source = "nfl" if getattr(league, "mock", False) else "espn"
    if not league.boxscores or any(w not in league.boxscores for w in done):
        missing = [w for w in done if w not in league.boxscores]
        synthesize(league, df, season, missing, rewrite_scores=bool(getattr(league, "mock", False)))
        source = "nfl" if len(missing) == len(done) else "mixed"
        done = sorted({m["week"] for m in league.schedule if m["winner"] != "UNDECIDED"})
        W = done[-1]
    names = {t: v["name"] for t, v in league.teams.items()}
    slots = league.slots_full or {"QB": 1, "RB": 2, "WR": 2, "TE": 1, "FLEX": 1, "D/ST": 1, "K": 1}
    po = (playoffs or {}).get("teams", {})
    strength = {t: float(po.get(t, {}).get("ppw") or 0) for t in league.teams} if po else {}
    if not any(strength.values()):
        strength = {t: 1.0 for t in league.teams}
    now = power_scores(league, W, strength)
    prev = power_scores(league, W - 1, strength) if W > 1 else None
    info = df.set_index("player_id")

    # ---- the week across the league
    games = [m for m in league.schedule if m["week"] == W and m["winner"] != "UNDECIDED"]
    scores = {}
    for m in games:
        scores[m["home"]], scores[m["away"]] = m["home_pts"], m["away_pts"]
    hi_t = max(scores, key=scores.get)
    lo_t = min(scores, key=scores.get)
    margin = {m["week"]: 0 for m in games}
    close = min(games, key=lambda m: abs(m["home_pts"] - m["away_pts"]))
    blow = max(games, key=lambda m: abs(m["home_pts"] - m["away_pts"]))
    box = league.boxscores.get(W, {})
    top_perf = max(((t, x) for t, rows in box.items() for x in rows if x["starter"]), key=lambda z: z[1]["pts"], default=None)

    # ---- season totals per team and player (started points while on that team)
    season_pts = {}   # (team, player) -> [points started, games started]
    for w in done:
        for t, rows in league.boxscores.get(w, {}).items():
            for x in rows:
                if x["starter"] and x["player_id"]:
                    a = season_pts.setdefault((t, x["player_id"]), [0.0, 0, x["name"], x["pos"]])
                    a[0] += x["pts"]
                    a[1] += 1

    def since(team, pid, week):
        tot = 0.0
        for w in done:
            if w >= week:
                for x in league.boxscores.get(w, {}).get(team, []):
                    if x["player_id"] == pid and x["starter"]:
                        tot += x["pts"]
        return tot

    pname = lambda pid: (info.loc[pid, "name"] if pid in info.index else None)
    trades, pickups = {}, {}
    for tr in league.transactions:
        if tr["type"].startswith("TRADE"):
            for it in tr["items"]:
                if it["kind"] == "TRADE" and it.get("to") is not None and it["player_id"]:
                    trades.setdefault(int(it["to"]), []).append((tr["week"], it["player_id"], it.get("from"),
                                                                 [x["player_id"] for x in tr["items"]
                                                                  if x["kind"] == "TRADE" and x.get("from") == it["to"]]))
        else:
            for it in tr["items"]:
                if it["kind"] == "ADD" and it.get("to") is not None and it["player_id"]:
                    pickups.setdefault(int(it["to"]), []).append((tr["week"], it["player_id"], tr["type"]))

    out = []
    order = sorted(league.teams, key=lambda t: now[t]["rank"])
    n = len(order)
    for t in order:
        s = now[t]
        rec = league.records.get(t, {})
        key = f"{t}-{W}"
        name = names[t]
        pr = prev[t]["rank"] if prev else s["rank"]
        move = pr - s["rank"]
        m = next((g for g in games if t in (g["home"], g["away"])), None)
        paras = []
        # -- the matchup
        if m:
            home = m["home"] == t
            mine, theirs = (m["home_pts"], m["away_pts"]) if home else (m["away_pts"], m["home_pts"])
            opp = m["away"] if home else m["home"]
            diff = mine - theirs
            rows = sorted(box.get(t, []), key=lambda x: -x["pts"])
            starters = [x for x in rows if x["starter"]]
            orows = sorted([x for x in box.get(opp, []) if x["starter"]], key=lambda x: -x["pts"])
            best = starters[0] if starters else None
            second = starters[1] if len(starters) > 1 else None
            dud = min((x for x in starters if x["pos"] not in ("K", "D/ST")), key=lambda x: x["pts"], default=None)
            opt = optimal(rows, slots)
            left = opt - mine
            verb = "beat" if diff > 0 else "lost to" if diff < 0 else "tied"
            if abs(diff) >= 35:
                feel = _pick(["in a rout", "and it was never close", "by a mile"], key) if diff > 0 else \
                    _pick(["and it was never close", "in a game that got away early"], key)
            elif abs(diff) < 5:
                feel = _pick(["in a nail-biter", "by a whisker", "in the closest kind of finish"], key)
            else:
                feel = ""
            line = f"Week {W}: {verb} {names[opp]} {_f(mine)}–{_f(theirs)}{' ' + feel if feel else ''}."
            if best:
                line += f" {best['name']} led the way with {_f(best['pts'])}"
                line += f", with {second['name']} adding {_f(second['pts'])}." if second and second["pts"] >= 12 else "."
            if orows and diff < 0 and orows[0]["pts"] >= 20:
                line += f" {orows[0]['name']} did the damage on the other side ({_f(orows[0]['pts'])})."
            if dud and diff < 0 and dud["pts"] <= 5:
                line += f" {dud['name']} managed just {_f(dud['pts'])}."
            if left >= 15 and diff < 0 and opt > theirs:
                line += f" The painful part: {_f(left)} points sat on the bench, enough to have won."
            elif left >= 20:
                line += f" {_f(left)} points were left on the bench."
            if t == hi_t:
                line += " It was the highest score in the league this week."
            elif t == lo_t:
                line += " It was the lowest score in the league this week."
            ap_week = sum(mine > v for u, v in scores.items() if u != t)
            if diff < 0 and ap_week >= n - 4:
                line += f" Rough luck: that score beats {ap_week} of the other {n - 1} teams."
            elif diff > 0 and ap_week <= 3:
                line += f" A lucky one: that score beats only {ap_week} of the other {n - 1} teams."
            paras.append(line)
        # -- the season
        w_, l_, ti = rec.get("w", 0), rec.get("l", 0), rec.get("t", 0)
        exp_w = s["allplay_pct"] * (w_ + l_ + ti)
        luck = w_ + 0.5 * ti - exp_w
        mine_pts = sorted(((v[0], v[1], v[2], v[3], pid) for (tt, pid), v in season_pts.items() if tt == t), reverse=True)
        season_line = f"At {w_}-{l_}{'-' + str(ti) if ti else ''} with {_f(rec.get('pf', 0))} points scored"
        season_line += f" (all-play {s['allplay_w']:.0f}-{s['allplay_g'] - s['allplay_w']:.0f})."
        if luck >= 1.5:
            season_line += f" The record is about {luck:.0f} win{'s' if round(luck) != 1 else ''} better than the scoring, so some of it is schedule luck."
        elif luck <= -1.5:
            season_line += f" The scoring deserves about {-luck:.0f} more win{'s' if round(-luck) != 1 else ''}: the schedule has been cruel."
        if mine_pts:
            mvp = mine_pts[0]
            season_line += f" {mvp[2]} has carried the load: {_f(mvp[0])} points in {mvp[1]} start{'s' if mvp[1] != 1 else ''}"
            pick = league.drafted.get(mvp[4])
            drafter = league.draft_team.get(mvp[4])
            if pick and pick >= 7 * n and drafter == t:
                season_line += f", a round-{(pick - 1) // n + 1} steal"
            elif league.drafted and mvp[4] not in league.drafted:
                season_line += ", and he wasn't even drafted"
            season_line += "."
            if len(mine_pts) > 1 and mine_pts[1][0] >= 0.6 * mvp[0]:
                season_line += f" {mine_pts[1][2]} ({_f(mine_pts[1][0])}) is the other pillar."
        paras.append(season_line)
        # -- how they built it: trades and pickups that paid off
        built = []
        for wk, pid, frm, gave in sorted(trades.get(t, []), key=lambda x: -x[0])[:3]:
            got = since(t, pid, wk)
            nm = pname(pid) or "a player"
            gave_names = [pname(g) for g in gave if pname(g)]
            txt = f"traded for {nm} in week {wk}" + (f" (sending {', '.join(gave_names)})" if gave_names else "")
            txt += f", and he's put up {_f(got)} points in their lineup since" if got >= 10 else ""
            built.append(txt)
        hits = sorted(((since(t, pid, wk), wk, pid) for wk, pid, _ in pickups.get(t, [])), reverse=True)
        for got, wk, pid in hits[:2]:
            if got >= 25 and pname(pid):
                built.append(f"grabbed {pname(pid)} off waivers in week {wk} ({_f(got)} points started since)")
        if built:
            paras.append("How they got here: " + "; ".join(built) + ".")
        # -- health and outlook
        hurt = []
        for e in league.rosters.get(t, []):
            pid = e.get("player_id")
            if pid in info.index:
                r = info.loc[pid]
                if (r.get("exp_missed") or 0) >= 1 and (r.get("proj_ppg") or 0) >= 10:
                    hurt.append(f"{r['name']} ({'out for the season' if r.exp_missed >= 50 else f'out ~{r.exp_missed:.0f} more game' + ('s' if round(r.exp_missed) != 1 else '')})")
        o = po.get(t)
        outlook = ""
        if hurt:
            outlook += "Injuries: " + ", ".join(hurt[:3]) + ". "
        if o:
            nxt = o["schedule"][0] if o.get("schedule") else None
            pct = o["playoff_pct"]
            ptxt = "clinched" if o.get("clinched") else "eliminated" if o.get("eliminated") else \
                (">99%" if pct >= 0.995 else "<1%" if pct <= 0.005 else f"{pct:.0%}")
            outlook += f"Playoff odds: {ptxt}."
            if nxt:
                outlook += f" Next: {names.get(nxt['opp'], 'TBD')} in week {nxt['week']}, {nxt['p_win']:.0%} to win."
        if outlook:
            paras.append(outlook.strip())
        out.append({"team_id": t, "name": name, "rank": s["rank"], "prev": pr, "move": move, "score": s["score"],
                    "record": f"{w_}-{l_}{'-' + str(ti) if ti else ''}", "pf": round(rec.get("pf", 0), 1),
                    "allplay": f"{s['allplay_w']:.0f}-{s['allplay_g'] - s['allplay_w']:.0f}",
                    "form": s["form"], "strength": s["strength"], "playoff": (o or {}).get("playoff_pct"),
                    "week_pts": scores.get(t), "paras": paras})
    notes = [f"High score: {names[hi_t]} ({_f(scores[hi_t])}). Low score: {names[lo_t]} ({_f(scores[lo_t])}).",
             f"Closest game: {names[close['home']]} vs {names[close['away']]}, {_f(close['home_pts'])}–{_f(close['away_pts'])}. "
             f"Biggest blowout: {names[blow['home']]} vs {names[blow['away']]}, {_f(blow['home_pts'])}–{_f(blow['away_pts'])}."]
    if top_perf:
        notes.append(f"Performance of the week: {top_perf[1]['name']} ({_f(top_perf[1]['pts'])}) for {names[top_perf[0]]}.")
    return {"week": W, "source": source, "teams": out, "notes": notes, "weights": WEIGHTS}
