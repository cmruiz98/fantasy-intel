"""Playoff odds: simulate the rest of your league's regular season thousands of times.

For every remaining matchup week, each team's expected score is its best lineup that week
(every slot your league starts, D/ST and kicker included) from week-by-week projections:
byes, injuries, quarterback changes, the Vegas total when a line is posted, and for
defenses and kickers the opponent they face that week. Each simulated week draws every
starter's score around his projection with the spread real players show (2022-25, by
position and scoring level), so a lineup full of boom-or-bust players is riskier than a
steady one.

Injuries are played out game by game, not averaged. A player listed this week plays or
sits (a 75% Questionable player sits in a quarter of the simulations, full points or zero),
a known injury keeps him out for its expected length (drawn per simulation, so "out 2-3
games" is sometimes 2 and sometimes 3), and from the following week on any player can get
hurt: measured on 2023-25 fantasy starters, about 5.7% of games start a new absence, lasting
2.4 games on average (3.3 for quarterbacks), half of them a single game. Each simulated week
every manager starts his best AVAILABLE lineup, so the bench covers injuries and byes, and
when a starting running back sits his backup gets the fill-in role (75% of the starter's
points). When the bench can't cover a slot (a tight end on bye and no second tight end),
the manager picks someone up: every team can also start a waiver-wire player at each
position, worth what the free agents are projected for that week (the 2nd- and 3rd-best
available, since the very best may get claimed first). A smaller team-level factor (sd 5%) covers what else no projection knows yet:
breakouts, slumps, role changes.

Weeks already played count as they finished; a week in progress uses ESPN's live score and
live projection. Then standings are built the way ESPN seeds your league: record first,
then the tiebreaker your league uses (total points by default), division winners
guaranteed a spot and the top seeds (one per division, ordered by record) if your league
has divisions. Teams beyond the playoff bracket's power of two get first-round byes
(6 teams -> the top 2).
"""
import math

import numpy as np

SLOT_ORDER = ["QB", "RB", "WR", "TE", "FLEX", "OP", "D/ST", "K"]
FITS = {"QB": {"QB"}, "RB": {"RB"}, "WR": {"WR"}, "TE": {"TE"}, "FLEX": {"RB", "WR", "TE"},
        "OP": {"QB", "RB", "WR", "TE"}, "D/ST": {"D/ST"}, "K": {"K"}}
# weekly standard deviation of a player's points around his own level: a + b * level
# (fit on every 2023-25 player-season with 8+ games, half-PPR)
SD_FIT = {"QB": (6.60, 0.063), "RB": (3.37, 0.299), "WR": (2.76, 0.372), "TE": (1.74, 0.473)}
UNIT_SD = {"D/ST": 5.5, "K": 4.8}
TEAM_SD = 0.05     # season-long uncertainty in each team's level (injuries are simulated separately)
# new injuries per game played, and their average length in games (2023-25 fantasy starters)
HAZARD = {"QB": 0.059, "RB": 0.053, "WR": 0.060, "TE": 0.057}
DURATION = {"QB": 3.3, "RB": 2.4, "WR": 2.5, "TE": 2.4}
HANDCUFF_SHARE = 0.75
PICKUP_GAP = 0.5   # a manager grabs a free agent when his best option scores under half of one
SIMS = 20000


def player_sd(pos, mean, scale=1.0):
    if pos in UNIT_SD:
        return UNIT_SD[pos] * scale if mean > 0 else 0.0
    a, b = SD_FIT.get(pos, (3.0, 0.35))
    return a + b * mean if mean > 0 else 0.0


def availability(r, sims, rng):
    """(sims x weeks) True where he's available, for one player."""
    full = r.get("full") or r["wk"]
    W = len(full)
    A = np.ones((sims, W), bool)
    if r["pos"] not in HAZARD:
        return A  # defenses and kickers always "play"
    if r.get("fa"):
        return A  # a waiver pickup is whoever is healthy that week
    pp = r.get("play")
    pp = 1.0 if pp is None or pp != pp else float(pp)
    e = r.get("exp")
    e = 0.0 if e is None or e != e else float(e)
    remaining = np.zeros(sims)
    p_out = 1 - pp if pp < 0.99 else min(e, 1.0)
    if p_out > 0.005:
        if e >= 50:  # season-ending
            length = np.full(sims, 1e9)
        else:
            cond = max(e / p_out, 1.0)  # games out, given he misses the first one
            base = math.floor(cond)
            length = base + (rng.random(sims) < cond - base)
        remaining = np.where(rng.random(sims) < p_out, length, 0.0)
    haz, dur = HAZARD[r["pos"]], DURATION[r["pos"]]
    k = 0
    for w in range(W):
        if full[w] <= 0:
            continue  # bye
        out = remaining > 0
        if k > 0:  # new injuries from his next game on
            new = ~out & (rng.random(sims) < haz)
            remaining = np.where(new, rng.geometric(1 / dur, sims), remaining)
            out = out | new
        A[:, w] = ~out
        remaining = np.where(out, remaining - 1, remaining)
        k += 1
    return A


def best_lineup(rows, slots, w):
    """(expected points, variance, starters) for week index w. Free-agent rows (fa=True)
    only start when the roster's best option for the slot is empty or under PICKUP_GAP of
    them: they fill holes, they don't replace starters a manager would keep."""
    val = lambda r: r["wk"][w] if w < len(r["wk"]) else 0.0
    pool = sorted([r for r in rows if not r.get("fa")], key=lambda r: -val(r))
    fas = sorted([r for r in rows if r.get("fa")], key=lambda r: -val(r))
    used, mean, var, starters = set(), 0.0, 0.0, []
    for slot in SLOT_ORDER:
        for _ in range(int(slots.get(slot, 0) or 0)):
            pick = next((r for r in pool if r["id"] not in used and r["pos"] in FITS[slot]), None)
            fa = next((r for r in fas if r["id"] not in used and r["pos"] in FITS[slot]), None)
            if fa and (pick is None or val(pick) < PICKUP_GAP * val(fa)):
                pick = fa
            if pick is None:
                continue
            v = val(pick)
            used.add(pick["id"])
            mean += v
            var += player_sd(pick["pos"], v, pick.get("scale", 1.0)) ** 2
            starters.append((slot, pick["id"], round(v, 1)))
    return mean, var, starters


def _seed(wins, pf, team_ids, n_playoff, divisions, h2h_rule):
    """Order of finish for one simulated season (indices into team_ids).

    With divisions, each division's best record (points as tiebreaker) gets a top seed,
    division winners first in order of record, then everyone else by record."""
    key = [(-wins[i], -pf[i]) for i in range(len(team_ids))]
    order = sorted(range(len(team_ids)), key=lambda i: key[i])
    if divisions:
        winners = []
        for d in set(divisions.values()):
            members = [i for i in order if divisions.get(team_ids[i]) == d]
            if members:
                winners.append(members[0])
        winners = sorted(winners, key=lambda i: key[i])
        return winners + [i for i in order if i not in winners]
    return order


def waiver_rows(waiver: dict | None) -> list:
    """Virtual free agents every team can pick up: waiver = {pos: [per week, 1st option],
    [per week, 2nd option]]}. Two at RB and WR (two starters on bye at once happens),
    one elsewhere."""
    rows = []
    for pos, opts in (waiver or {}).items():
        for k, wk in enumerate(opts[:2 if pos in ("RB", "WR") else 1]):
            wk = [float(max(v, 0.0)) for v in wk]
            rows.append({"id": f"FA_{pos}_{k}", "pos": pos, "wk": wk, "full": wk, "fa": True,
                         "play": 1.0, "exp": 0.0, "hc_of": None, "scale": 1.0})
    return rows


def simulate(league, rows_by_team: dict, plan_week: int, sims: int = SIMS, seed: int = 11,
             extra: dict | None = None, waiver: dict | None = None) -> dict:
    """rows_by_team: team_id -> [{"id", "pos", "wk": expected points per week (plan_week on),
    "full": points if he plays, "play": chance to play this week, "exp": expected games missed,
    "hc_of": the starter he backs up, "scale"}]. extra: id -> same, for starters whose
    backups are rostered but who aren't on any roster themselves.
    waiver: replacement-level free agents by position and week (see waiver_rows)."""
    rng = np.random.default_rng(seed)
    fa = waiver_rows(waiver)
    rows_by_team = {t: list(rows) + [dict(r) for r in fa] for t, rows in rows_by_team.items()}
    teams = sorted(league.teams)
    idx = {t: i for i, t in enumerate(teams)}
    T = len(teams)
    slots = league.slots_full or {"QB": 1, "RB": 2, "WR": 2, "TE": 1, "FLEX": 1, "D/ST": 1, "K": 1}
    rec = league.records or {}
    wins0 = np.array([rec.get(t, {}).get("w", 0) + 0.5 * rec.get(t, {}).get("t", 0) for t in teams], float)
    pf0 = np.array([rec.get(t, {}).get("pf", 0.0) for t in teams], float)

    games = [m for m in league.schedule if m["week"] <= league.reg_weeks and m["winner"] == "UNDECIDED"]
    weeks = sorted({max(m["week"], plan_week) for m in games})
    # expected score and variance of every team in every remaining week
    proj = {}
    lineups = {}
    for t in teams:
        rows = rows_by_team.get(t, [])
        for w in weeks:
            wi = w - plan_week
            if wi < 0:
                continue
            mu, var, st = best_lineup(rows, slots, wi)
            proj[(t, w)] = (mu, var)
            lineups[(t, w)] = st
    # season-long level of each team, one draw per simulated season
    level = np.exp(rng.normal(0, TEAM_SD, size=(sims, T)) - TEAM_SD ** 2 / 2)
    # who is available in every simulated week (shared across teams: one Jefferson injury
    # hits his owner and helps whoever rosters his backup)
    info = {r["id"]: r for t in teams for r in rows_by_team.get(t, [])}  # FA rows share an id: same values
    for r in list(info.values()):
        hs_ = r.get("hc_of")
        if hs_ and hs_ not in info and extra and hs_ in extra:
            info[hs_] = extra[hs_]
    avail = {pid: availability(r, sims, rng) for pid, r in info.items()}
    ar = np.arange(sims)
    cache = {}

    def team_scores(t, wi):
        """Simulated score of team t in week index wi: best available lineup, realized points."""
        if (t, wi) in cache:
            return cache[(t, wi)]
        rows = rows_by_team.get(t, [])
        n = len(rows)
        E, R = np.zeros((sims, n)), np.zeros((sims, n))
        for j, r in enumerate(rows):
            full = r.get("full") or r["wk"]
            f = full[wi] if wi < len(full) else 0.0
            if f <= 0:
                continue
            a = avail[r["id"]][:, wi]
            mean = np.full(sims, float(f))
            st = r.get("hc_of")
            if st and st in avail:
                sf = info[st].get("full") or info[st]["wk"]
                sfw = sf[wi] if wi < len(sf) else 0.0
                if sfw > 0 and HANDCUFF_SHARE * sfw > f:
                    mean = np.where(avail[st][:, wi], f, HANDCUFF_SHARE * sfw)  # the starter sits: he starts
            if r["pos"] in UNIT_SD:
                sd = UNIT_SD[r["pos"]] * (r.get("scale") or 1.0)
            else:
                a0, b0 = SD_FIT.get(r["pos"], (3.0, 0.35))
                sd = a0 + b0 * mean
            E[:, j] = mean * a
            R[:, j] = a * rng.normal(mean, sd)
        pos = [r["pos"] for r in rows]
        is_fa = np.array([bool(r.get("fa")) for r in rows], bool)
        used = np.zeros((sims, n), bool)
        total = np.zeros(sims)
        for slot in SLOT_ORDER:
            elig = np.array([p in FITS[slot] for p in pos], bool)
            for _ in range(int(slots.get(slot, 0) or 0)):
                if not elig.any():
                    break
                own = np.where((elig & ~is_fa)[None, :] & ~used, E, -np.inf)
                fa = np.where((elig & is_fa)[None, :] & ~used, E, -np.inf)
                j, fj = own.argmax(1), fa.argmax(1)
                oe, fe = own[ar, j], fa[ar, fj]
                take_fa = (fe > -np.inf) & ((oe == -np.inf) | (oe < PICKUP_GAP * fe))
                j = np.where(take_fa, fj, j)
                ok = take_fa | (oe > -np.inf)
                total += np.where(ok, R[ar, j], 0.0)
                used[ar[ok], j[ok]] = True
        cache[(t, wi)] = total
        return total

    wins, pf = np.tile(wins0, (sims, 1)), np.tile(pf0, (sims, 1))
    game_info = []
    for m in games:
        h, a, w = idx[m["home"]], idx[m["away"]], m["week"]
        live = m.get("live") or {}
        if w < plan_week and len(live) == 2:
            # in progress: ESPN's live score and live projection; only what's left is uncertain
            (hc, hp), (ac, ap) = live["home"], live["away"]
            sh, sa = max(2.0, 0.45 * max(hp - hc, 0)), max(2.0, 0.45 * max(ap - ac, 0))
            hs, as_ = rng.normal(hp, sh, sims), rng.normal(ap, sa, sims)
        else:
            wi = max(w, plan_week) - plan_week  # a week in progress without live data: next week stands in
            hs = team_scores(m["home"], wi) * level[:, h]
            as_ = team_scores(m["away"], wi) * level[:, a]
        mh, vh, ma, va = float(hs.mean()), float(hs.var()), float(as_.mean()), float(as_.var())
        hw = (hs > as_).astype(float) + 0.5 * (hs == as_)
        wins[:, h] += hw
        wins[:, a] += 1 - hw
        pf[:, h] += hs
        pf[:, a] += as_
        game_info.append((m, h, a, mh, vh, ma, va, hw))

    n_play = min(league.playoff_teams, T)
    pow2 = 1 << max(0, (n_play - 1).bit_length())
    n_bye = pow2 - n_play if n_play > 2 else 0
    made = np.zeros((sims, T), bool)
    bye = np.zeros((sims, T), bool)
    seedpos = np.zeros((sims, T), int)
    divs = league.divisions or {}
    n_divs = len(set(divs.values()))
    div_won = np.zeros((sims, T), bool)
    h2h = "H2H" in (league.seeding_rule or "").upper()
    for s in range(sims):
        order = _seed(wins[s], pf[s], teams, n_play, divs, h2h)
        for pos_, i in enumerate(order):
            seedpos[s, i] = pos_ + 1
        made[s, order[:n_play]] = True
        bye[s, order[:n_bye]] = True
        if divs:
            div_won[s, order[:n_divs]] = True

    # Mathematical clinch / elimination (a guarantee, not "happened in every simulation"):
    # clinched if, even losing every remaining game, fewer than the playoff spots' worth of
    # teams could finish level with or ahead of him; eliminated if enough teams are already
    # guaranteed to finish ahead even if he wins out. Ties count against him (tiebreakers
    # aren't settled yet), and with divisions any other division's winner counts as a threat.
    left = np.zeros(T)
    for m, h, a, *_ in game_info:
        left[h] += 1
        left[a] += 1
    min_w, max_w = wins0, wins0 + left
    math_clinch, math_elim = np.zeros(T, bool), np.zeros(T, bool)
    for i in range(T):
        threats = sum(1 for j in range(T) if j != i and max_w[j] >= min_w[i])
        if divs:
            other_divs = {divs.get(teams[j]) for j in range(T) if divs.get(teams[j]) != divs.get(teams[i])}
            threats = max(threats, sum(1 for j in range(T) if j != i and max_w[j] >= min_w[i]) + len(other_divs))
        math_clinch[i] = threats < n_play
        ahead = sum(1 for j in range(T) if j != i and min_w[j] > max_w[i])
        elim = ahead >= n_play
        if divs and elim:  # can he still win his own division?
            mates = [j for j in range(T) if j != i and divs.get(teams[j]) == divs.get(teams[i])]
            if not any(min_w[j] > max_w[i] for j in mates):
                elim = False
        math_elim[i] = elim
    # "can't happen" for the top spots: someone already guaranteed more wins than his best case
    # either wins his own division (no title) or, in the other division, makes sure that
    # division's winner finishes ahead of him (no #1 seed). Ties stay possible (tiebreakers).
    no_div, no_first, no_bye = np.zeros(T, bool), np.zeros(T, bool), np.zeros(T, bool)
    for i in range(T):
        better = [j for j in range(T) if j != i and min_w[j] > max_w[i]]
        if divs:
            no_div[i] = any(divs.get(teams[j]) == divs.get(teams[i]) for j in better)
            no_first[i] = bool(better)
            # a bye needs a top-n_bye seed: division winners come first
            no_bye[i] = no_div[i] and (n_bye <= n_divs or len(better) >= n_bye)
        else:
            no_first[i] = bool(better)
            no_bye[i] = len(better) >= n_bye
    sure_div = np.array([bool(divs) and all(min_w[i] > max_w[j] for j in range(T)
                                            if j != i and divs.get(teams[j]) == divs.get(teams[i])) for i in range(T)])
    sure_first = np.array([all(min_w[i] > max_w[j] for j in range(T) if j != i) for i in range(T)])
    no_div |= math_elim
    no_first |= math_elim
    no_bye |= math_elim

    def odds(v, sure_yes, sure_no):
        """Never show 100% or 0% unless it's mathematically certain."""
        v = float(v)
        if not sure_yes:
            v = min(v, 0.999)
        if not sure_no:
            v = max(v, 0.001)
        return round(v, 4)

    out = {"sims": sims, "playoff_teams": n_play, "byes": n_bye, "reg_weeks": league.reg_weeks,
           "seeding_rule": league.seeding_rule, "divisions": bool(divs), "n_divisions": n_divs, "weeks_left": len(weeks), "teams": {}}
    for t in teams:
        i = idx[t]
        sched = []
        for m, h, a, mh, vh, ma, va, hw in game_info:
            if i not in (h, a):
                continue
            me_home = i == h
            opp = m["away"] if me_home else m["home"]
            p_win = float(hw.mean() if me_home else 1 - hw.mean())
            w_mask = hw == 1 if me_home else hw == 0
            # how much this game moves his playoff odds
            lev = float(made[w_mask, i].mean() - made[~w_mask, i].mean()) if 0 < w_mask.mean() < 1 else 0.0
            sched.append({"week": m["week"], "opp": opp, "p_win": round(p_win, 3),
                          "my_proj": round(mh if me_home else ma, 1), "opp_proj": round(ma if me_home else mh, 1),
                          "swing": round(lev, 3), "live": bool(m.get("live")) and m["week"] < plan_week})
        w_final = wins[:, i]
        out["teams"][t] = {
            "playoff_pct": odds(made[:, i].mean(), math_clinch[i], math_elim[i]),
            "bye_pct": odds(bye[:, i].mean(), False, no_bye[i]) if n_bye else None,
            "first_pct": odds((seedpos[:, i] == 1).mean(), sure_first[i], no_first[i]),
            "div_pct": odds(div_won[:, i].mean(), sure_div[i], no_div[i]) if divs else None,
            "div_clinched": bool(sure_div[i]),
            "last_pct": round(float((seedpos[:, i] == T).mean()), 4),
            "avg_seed": round(float(seedpos[:, i].mean()), 2),
            "proj_wins": round(float(w_final.mean()), 2),
            "proj_losses": round(float(len(sched) + sum(rec.get(t, {}).get(k, 0) for k in ("w", "l", "t")) - w_final.mean()), 2),
            "proj_pf": round(float(pf[:, i].mean()), 1),
            "wins_dist": [round(float((np.round(w_final) == k).mean()), 3) for k in range(0, league.reg_weeks + 1)],
            "ppw": round(float(np.mean([proj[(t, w)][0] for w in weeks if (t, w) in proj])) if weeks else 0.0, 1),
            "sos": round(float(np.mean([g["opp_proj"] for g in sched])) if sched else 0.0, 1),
            "schedule": sched,
            "clinched": bool(math_clinch[i]), "eliminated": bool(math_elim[i]),
        }
    out["lineups"] = {f"{t}|{w}": st for (t, w), st in lineups.items() if w == plan_week}
    return out
