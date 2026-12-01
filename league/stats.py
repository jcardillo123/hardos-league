"""Derived metrics: optimal lineups, all-play records, luck.

Pure functions over rows, so they can be unit-checked without a database and
reused by both ingest and the API.
"""

from .config import FLEX_POSITIONS, FLEX_SLOTS, IR_SLOT, LINEUP


def optimal_lineup(players, lineup=None, flex_slots=FLEX_SLOTS,
                   flex_positions=FLEX_POSITIONS):
    """The highest-scoring legal lineup available from one week's roster.

    `players` is an iterable of dicts with `position`, `points` and
    `lineup_slot`. Returns (total, chosen) where chosen is the list of players
    in the optimal lineup.

    Greedy is provably optimal for this slot structure. The dedicated slots take
    a fixed count at a named position and the FLEX slots accept any of
    `flex_positions`, so the constraint is "at least 2 RB, at least 2 WR, at
    least 1 TE, plus 2 more from their union". Filling each named slot with that
    position's best and then the flex slots with the best of whatever remains
    cannot be beaten: swapping any chosen player for an unchosen one of the same
    eligibility trades down by construction, and a flex pick is eligible
    everywhere a leftover is.

    Players on IR are excluded. ESPN will not let an IR player into a lineup, so
    counting his points as "available" would invent a decision the manager never
    had.
    """
    lineup = lineup or LINEUP
    pool = [p for p in players if p.get("lineup_slot") != IR_SLOT]
    by_pos = {}
    for p in pool:
        by_pos.setdefault(p.get("position"), []).append(p)
    for v in by_pos.values():
        v.sort(key=lambda p: p.get("points") or 0.0, reverse=True)

    chosen, used = [], set()
    for pos, count in lineup.items():
        for p in by_pos.get(pos, [])[:count]:
            chosen.append(p)
            used.add(id(p))

    flex_pool = sorted(
        (p for pos in flex_positions for p in by_pos.get(pos, [])
         if id(p) not in used),
        key=lambda p: p.get("points") or 0.0, reverse=True,
    )
    chosen.extend(flex_pool[:flex_slots])

    return round(sum(p.get("points") or 0.0 for p in chosen), 2), chosen


def started_total(players):
    """What the lineup the manager actually set scored."""
    return round(
        sum(p.get("points") or 0.0 for p in players if p.get("started")), 2
    )


def bench_total(players):
    """Points that sat on the bench, excluding IR.

    Not the same as `optimal - actual`: most bench points were never startable,
    because only so many lineup slots exist. This is the raw total; the gap that
    actually cost games is `optimal - actual`.
    """
    return round(
        sum(p.get("points") or 0.0 for p in players
            if not p.get("started") and p.get("lineup_slot") != IR_SLOT), 2
    )


def all_play(score, other_scores):
    """Record against every other score in the same week.

    The luck-free strength measure: a team's schedule decides who it played, but
    not how it would have done against the whole league.
    """
    w = sum(1 for s in other_scores if score > s)
    l = sum(1 for s in other_scores if score < s)
    t = sum(1 for s in other_scores if score == s)
    return w, l, t


def expected_wins(all_play_w, all_play_l, all_play_t):
    """Wins a team "should" have had, from its all-play record.

    A team that beat 8 of 11 opponents' scores in a week won 8/11 of a win that
    week regardless of whom it was scheduled against. Summed over a season this
    is what actual wins gets compared to.
    """
    games = all_play_w + all_play_l + all_play_t
    if not games:
        return 0.0
    return (all_play_w + 0.5 * all_play_t) / games


# --------------------------------------------------------------------------- #
#  playoff seeding, and the scenarios still open
# --------------------------------------------------------------------------- #

# Seed orders ship to the browser as one character per team, so a team id has to
# fit in a single base-36 digit. ESPN numbers teams 1..n within a season, so this
# leaves 24 ids of headroom over the largest league this has seen.
SEED_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"

# 2**14 = 16384 finishes. The cap exists because every finish is enumerated and
# shipped: at two weeks to go that is 4096 orders of twelve characters, about
# 48 KB, and each further week of a six-game slate multiplies it by 64. Past the
# cap the tab shows the standings and the remaining schedule and says the
# scenarios are not enumerable yet, which is more honest than a sampled
# approximation would be - the point of the tab is that "eliminated" means
# eliminated, and no number of simulations can establish that.
MAX_SCENARIO_BITS = 14


def _seed_key(wins, points_for, team_id):
    """ESPN's seeding comparison for this league, best first.

    Wins, then total points scored, then team id so two teams level on both
    still order reproducibly. `playoffSeedingRule` in the league settings reads
    TOTAL_POINTS_SCORED and `verify` fails if it ever reads anything else,
    because this tuple is the entire seeding model.

    Ties count a half win each. Games played are equal by construction - every
    team plays every regular-season week, byes start in week 15 - so comparing
    win totals is the same as comparing win rates.
    """
    return (-wins, -(points_for or 0.0), team_id)


def playoff_seeding(teams):
    """Order teams the way ESPN seeds this league, best seed first.

    Division winners take the top seeds - as many as there are divisions - and
    the rest of the field follows on the same key. ESPN documents this nowhere
    it exposes; it was read back off the seeds ESPN itself publishes, and it is
    the only rule that reproduces all 56 team-seasons on record, across both the
    10-team/2-division era and the 12-team/3-division one. It is doing real work
    rather than agreeing by luck: in the 2026 standings it lifts the fifth-best
    record to the 3 seed and drops the third-best to 4, exactly as ESPN has it.
    `verify` re-checks that after every ingest, which is what makes it safe to
    seed a hypothetical finish with the same function.

    `teams` is dicts with team_id, division_id, wins, ties and points_for.
    """
    key = lambda t: _seed_key((t["wins"] or 0) + 0.5 * (t["ties"] or 0),
                              t["points_for"], t["team_id"])
    divisions = {}
    for t in teams:
        divisions.setdefault(t["division_id"], []).append(t)
    champions = sorted((min(grp, key=key) for grp in divisions.values()), key=key)
    taken = {t["team_id"] for t in champions}
    rest = sorted((t for t in teams if t["team_id"] not in taken), key=key)
    return [t["team_id"] for t in champions + rest]


def playoff_outlook(teams, games, playoff_teams):
    """Seed every way the remaining schedule can finish, then count.

    `games` is the unplayed regular-season matchups as (week, home, away), and
    bit *i* of a scenario mask means "the home team of games[i] won". Enumerating
    all 2**n of them instead of sampling is what lets this answer in absolutes: a
    team that misses in every one of 4096 finishes is eliminated, full stop.

    What the enumeration cannot know is how many points those wins come with, and
    points are the tiebreaker. Each team's total is held at what it has actually
    scored, which is the only figure that exists - so a finish whose cut line
    falls between two teams on the same record is flagged in `cut` rather than
    quietly reported as settled.

    Every game is weighted equally, which makes the percentages a share of the
    ways the season can still finish and not a forecast. The UI calls them paths
    and says so; nothing here knows which teams are good.

    Returns a dict ready to serialise. `seeds` is every finish concatenated,
    `n_teams` base-36 characters each, indexed by mask - the browser slices that
    string rather than reimplementing any of the above.
    """
    ids = [t["team_id"] for t in teams]
    if any(not 0 <= i < len(SEED_ALPHABET) for i in ids):
        raise ValueError(f"team ids {ids} do not fit one base-36 digit")
    n, size = len(games), len(teams)
    if n > MAX_SCENARIO_BITS:
        return {"scenarios": 0, "too_many": 2 ** n, "seeds": "", "cut": "",
                "cut_pct": None, "teams": []}

    at = {tid: i for i, tid in enumerate(ids)}
    base = [(t["wins"] or 0) + 0.5 * (t["ties"] or 0) for t in teams]
    pf = [t["points_for"] or 0.0 for t in teams]
    divs = {}
    for i, t in enumerate(teams):
        divs.setdefault(t["division_id"], []).append(i)
    groups = list(divs.values())
    pairs = [(at[h], at[a]) for _, h, a in games]
    own = [[g for g, (h, a) in enumerate(pairs) if x in (h, a)]
           for x in range(size)]
    # For each of a team's own games, whether winning it means the home bit is
    # set - so a mask can be scored for that team without rebuilding its record.
    own_home = [{g: pairs[g][0] == x for g in own[x]} for x in range(size)]

    spots = min(playoff_teams, size)
    made = [0] * size                        # finishes in which the team is in
    div_won = [0] * size                     # finishes it wins its division
    hist = [[0] * size for _ in range(size)]     # team -> seed-1 -> finishes
    by_record = [{} for _ in range(size)]        # own wins -> [made, finishes]
    swept = [[0, 0] for _ in range(size)]        # made, finishes, winning out
    seeds, cut, cuts = [], [], 0

    for mask in range(1 << n):
        wins = list(base)
        for g, (h, a) in enumerate(pairs):
            wins[h if mask >> g & 1 else a] += 1
        key = lambda i: _seed_key(wins[i], pf[i], ids[i])
        champions = sorted((min(grp, key=key) for grp in groups), key=key)
        taken = set(champions)
        order = champions + sorted((i for i in range(size) if i not in taken),
                                   key=key)

        seeds.append("".join(SEED_ALPHABET[ids[i]] for i in order))
        # A cut line between two teams on the same record is a cut decided on
        # points, and points are the one input a win/loss scenario cannot set.
        on_points = (spots < size
                     and wins[order[spots - 1]] == wins[order[spots]])
        cut.append("1" if on_points else "0")
        cuts += on_points

        for i in champions:
            div_won[i] += 1
        for seed, i in enumerate(order, start=1):
            hist[i][seed - 1] += 1
            got_in = seed <= spots
            made[i] += got_in
            w = sum(1 for g, home in own_home[i].items()
                    if bool(mask >> g & 1) == home)
            rec = by_record[i].setdefault(w, [0, 0])
            rec[0] += got_in
            rec[1] += 1
            if w == len(own[i]):
                swept[i][0] += got_in
                swept[i][1] += 1

    total = 1 << n
    pct = lambda k: round(100 * k / total, 1)
    out = []
    for i, t in enumerate(teams):
        live = [s + 1 for s, k in enumerate(hist[i]) if k]
        out.append({
            "team_id": t["team_id"],
            "paths": pct(made[i]),
            "finishes_in": made[i],
            "clinched": made[i] == total,
            "eliminated": made[i] == 0,
            # "Win out and you are in": no combination of other people's results
            # can keep this team out once it sweeps its own remaining games.
            "own_destiny": swept[i][1] > 0 and swept[i][0] == swept[i][1],
            "division_paths": pct(div_won[i]),
            "division_clinched": div_won[i] == total,
            "division_eliminated": div_won[i] == 0,
            "best_seed": live[0],
            "worst_seed": live[-1],
            # The seed it lands on in more finishes than any other. Ties go to
            # the better seed, which is the one a manager would quote.
            "likely_seed": max(range(size), key=lambda s: (hist[i][s], -s)) + 1,
            "seed_paths": [{"seed": s + 1, "finishes": k, "paths": pct(k)}
                           for s, k in enumerate(hist[i]) if k],
            "by_record": [{"wins": w, "paths": round(100 * v[0] / v[1], 1),
                           "finishes": v[1]}
                          for w, v in sorted(by_record[i].items(), reverse=True)],
        })
    return {"scenarios": total, "too_many": None,
            "seeds": "".join(seeds), "cut": "".join(cut), "cut_pct": pct(cuts),
            "teams": out}
