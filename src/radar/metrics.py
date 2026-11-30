"""Niche metrics on top of the daily snapshots, computed in DuckDB.

Per niche (target, target + thing extracted, or Store category) for the latest snapshot:
demand (sum of 30d users), supply (Actors, and "active" Actors), concentration (leader's share),
growth (weekly change between snapshots, plus a single-snapshot "ritmo" that works from day 1)
and quality gaps (share of demand sitting on Actors that fail often or are rated badly).
"""

from __future__ import annotations

from datetime import timedelta

from radar import niches

# Tunable thresholds ---------------------------------------------------------------------------
MIN_ACTIVE_USERS = 5  # an Actor "competes" in its niche when it has at least this many 30d users
MIN_NICHE_DEMAND = 100  # rankings ignore niches below this many 30d users ...
MIN_NICHE_ACTORS = 3  # ... and, for targets, niches with fewer Actors than this
MIN_PREV_USERS7 = 20  # weekly growth needs a base at least this large to mean anything
MAX_COMPETITORS = 12  # "under-served": at most this many active Actors,
MAX_TOP_SHARE = 0.8  # no monopoly (the leader holds at most this share of the niche's users),
MAX_APIFY_SHARE = 0.5  # and official `apify/` Actors hold at most this share
GAP_MIN_USERS = 30  # quality gap: an Actor with this many 30d users that ...
GAP_MIN_RUNS, GAP_MAX_SUCCESS = 100, 0.85  # ... succeeds in under 85% of at least 100 runs, or ...
GAP_MIN_REVIEWS, GAP_MAX_RATING = 5, 3.5  # ... is rated under 3.5 by at least 5 reviewers
ENTRANT_DAYS = 14  # "recent entrant": first seen in the last 14 days (and after the very first snapshot)
REF_MIN_DAYS, REF_MAX_DAYS = 7, 14  # growth compares with the newest snapshot that is 7-14 days old
TOP = 20  # rows per ranking
INSERT_BATCH = 1000  # rows per INSERT when loading the niche map

# Opportunity score (0-100). Every component is scaled to 0..1 and multiplied by its weight; weights sum to 100.
# The anchors say what counts as "nothing" (0) and "full marks" (1); they were set from the real Store distribution.
WEIGHTS = {"demand": 25, "growth": 20, "active": 12, "leader": 10, "apify": 8, "gap": 15, "price": 10}
DEMAND_FLOOR, DEMAND_FULL = 100, 10_000  # users 30d, log scale: 100 -> 0, 10,000 -> 1
GROWTH_WOW_FULL, GROWTH_RITMO_FULL = 0.40, 0.50  # +40% weekly, or ritmo 1.50, is full marks
GROWTH_WOW_SHARE = 0.6  # when both exist, weekly growth counts 60% and ritmo 40% (ritmo is inflated by new Actors)
ACTIVE_FULL_PENALTY = 25  # log scale: 1 active Actor -> 1, 25 or more -> 0
LEADER_BEST, LEADER_WORST = 0.20, 0.90  # leader share of the niche's users: <= 20% -> 1, >= 90% -> 0
APIFY_WORST = 0.50  # official Actors holding half of the demand or more -> 0
GAP_FULL = 0.50  # half of the demand on Actors that fail or are rated badly -> full marks
PRICE_FLOOR, PRICE_FULL = 0.001, 0.02  # median USD per event, log scale; no price -> 0
PENALTY_PII = 10  # points off when most Actors of the niche look like personal data (LGPD / GDPR)
PENALTY_BLOCKED = 15  # points off when the target needs a login or is known for blocking scrapers
# Targets that need a login for most data or aggressively block scrapers (curated by hand; edit as you learn).
# A niche is penalized when its target is in the list or the leading Actor's slug names one of them.
BLOCKED_TARGETS = (
    "facebook", "instagram", "linkedin", "twitter", "tiktok", "whatsapp", "telegram",
    "snapchat", "tinder", "onlyfans", "discord", "threads",
)
CARRY_DAYS = 3  # history charts: an Actor the API skipped on a day keeps its value from up to this many days before
CHART_NICHES = 8  # niches drawn in the history charts
ENTRANT_GRACE_DAYS = 5  # ... but not in the first N days after the first snapshot or a coverage break
COVERAGE_JUMP = 0.5  # a day whose Actor count is 50% above (or a third below) the previous one is a coverage break

GAP_SQL = (
    f"(users_30d >= {GAP_MIN_USERS} AND ("
    f"(runs_30d >= {GAP_MIN_RUNS} AND runs_ok_30d::DOUBLE / runs_30d < {GAP_MAX_SUCCESS}) "
    f"OR (reviews >= {GAP_MIN_REVIEWS} AND rating < {GAP_MAX_RATING})))"
)
_KEY_SQL = {"target": "target", "niche": "niche", "category": "unnest(categories)"}


def _rows(con, sql: str) -> list[dict]:
    cur = con.execute(sql)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def pick_reference(dates: list, latest) -> object | None:
    """Newest snapshot that is 7-14 days older than `latest`, or None."""
    ok = [d for d in dates if timedelta(days=REF_MIN_DAYS) <= latest - d <= timedelta(days=REF_MAX_DAYS)]
    return max(ok) if ok else None


def _load_niches(con) -> None:
    """Classify every Actor in the history by its latest title into the temp table `niche_map`."""
    rows = con.execute("SELECT actor_id, arg_max(title, snapshot_date), arg_max(slug, snapshot_date) FROM snap GROUP BY actor_id").fetchall()
    mapping = niches.classify(rows)
    con.execute("CREATE OR REPLACE TEMP TABLE niche_map (actor_id VARCHAR, target VARCHAR, niche VARCHAR, pii BOOLEAN)")
    def lit(text: str) -> str:
        return "'" + text.replace("'", "''") + "'"

    items = [f"({lit(a)}, {lit(n.target)}, {lit(n.niche)}, {str(n.pii).upper()})" for a, n in mapping.items()]
    for i in range(0, len(items), INSERT_BATCH):  # bound parameters are very slow from Python: use literals, in batches
        con.execute("INSERT INTO niche_map VALUES " + ", ".join(items[i : i + INSERT_BATCH]))


def _niche_table(con, kind: str) -> list[dict]:
    """One row per niche of `kind` (target | niche | category) from the temp tables `cur` and `prev`."""
    key = _KEY_SQL[kind]
    con.execute(f"CREATE OR REPLACE TEMP TABLE cur_k AS SELECT *, {key} AS k FROM cur")
    con.execute(f"CREATE OR REPLACE TEMP TABLE prev_k AS SELECT *, {key} AS k FROM prev")
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE nt_{kind} AS
        WITH g AS (SELECT sum(users_30d)::DOUBLE AS u30, sum(users_90d)::DOUBLE AS u90 FROM cur),
        agg AS (
          SELECT k AS name,
                 arg_max(target, users_30d) AS target,
                 count(*) AS actors,
                 count(*) FILTER (WHERE users_30d >= {MIN_ACTIVE_USERS}) AS active,
                 count(DISTINCT owner) AS owners,
                 sum(users_30d) AS users30,
                 sum(users_90d) AS users90,
                 sum(users_7d) AS users7,
                 max(users_30d) AS top_users,
                 arg_max(slug, users_30d) AS leader,
                 coalesce(sum(users_30d) FILTER (WHERE owner = 'apify'), 0) AS apify_users,
                 coalesce(sum(users_30d) FILTER (WHERE {GAP_SQL}), 0) AS gap_users,
                 avg(CAST(pii AS INTEGER)) AS pii_share,
                 median(price_usd) AS median_price
          FROM cur_k GROUP BY k),
        grow AS (  -- same-store growth: only Actors present in both snapshots
          SELECT c.k AS name, sum(c.users_7d)::DOUBLE AS now7, sum(p.users_7d)::DOUBLE AS prev7
          FROM cur_k c JOIN prev_k p ON c.actor_id = p.actor_id AND c.k = p.k GROUP BY c.k)
        SELECT a.name, a.target, a.actors, a.active, a.owners, a.users30, a.users7, a.leader, a.pii_share, a.median_price,
               a.top_users::DOUBLE / nullif(a.users30, 0) AS top_share,
               a.apify_users::DOUBLE / nullif(a.users30, 0) AS apify_share,
               a.gap_users::DOUBLE / nullif(a.users30, 0) AS gap_share,
               a.users30::DOUBLE / nullif(a.active, 0) AS users_per_active,
               (a.users30::DOUBLE / nullif(a.users90, 0)) / (g.u30 / g.u90) AS ritmo,
               CASE WHEN gr.prev7 >= {MIN_PREV_USERS7} THEN gr.now7 / gr.prev7 - 1 END AS wow
        FROM agg a CROSS JOIN g LEFT JOIN grow gr USING (name)
        """
    )
    return _rows(con, f"SELECT * FROM nt_{kind}")


def opportunity_scores(con, table: str = "nt_niche") -> list[dict]:
    """Opportunity score per niche, in SQL, from a niche table like `nt_niche` (see `_niche_table`).

    Candidates need MIN_NICHE_DEMAND users in 30 days and at least one active Actor. Component points are
    returned next to the score so the report can show why a niche ranks where it does.
    """
    w = WEIGHTS
    blocked_re = "(^|[^a-z0-9])(" + "|".join(BLOCKED_TARGETS) + ")([^a-z0-9]|$)"  # whole words: "meta threads", "linkedin-company-..."
    con.execute("CREATE OR REPLACE TEMP MACRO clamp01(x) AS least(1.0, greatest(0.0, x))")
    return _rows(
        con,
        f"""
        WITH s AS (
          SELECT *,
            clamp01(ln(users30 / {DEMAND_FLOOR}.0) / ln({DEMAND_FULL}.0 / {DEMAND_FLOOR})) AS f_demand,
            -- growth: weekly change and ritmo when both exist, whichever exists otherwise, 0 when neither does
            CASE WHEN wow IS NULL AND ritmo IS NULL THEN 0.0
                 WHEN wow IS NULL THEN clamp01((ritmo - 1) / {GROWTH_RITMO_FULL})
                 WHEN ritmo IS NULL THEN clamp01(wow / {GROWTH_WOW_FULL})
                 ELSE {GROWTH_WOW_SHARE} * clamp01(wow / {GROWTH_WOW_FULL})
                      + {1 - GROWTH_WOW_SHARE} * clamp01((ritmo - 1) / {GROWTH_RITMO_FULL}) END AS f_growth,
            1 - clamp01(ln(active::DOUBLE) / ln({ACTIVE_FULL_PENALTY}.0)) AS f_active,
            1 - clamp01((coalesce(top_share, 1) - {LEADER_BEST}) / ({LEADER_WORST} - {LEADER_BEST})) AS f_leader,
            1 - clamp01(coalesce(apify_share, 0) / {APIFY_WORST}) AS f_apify,
            clamp01(coalesce(gap_share, 0) / {GAP_FULL}) AS f_gap,
            CASE WHEN median_price > 0
                 THEN clamp01(ln(median_price / {PRICE_FLOOR}) / ln({PRICE_FULL} / {PRICE_FLOOR})) ELSE 0.0 END AS f_price,
            CASE WHEN coalesce(pii_share, 0) >= 0.5 THEN {PENALTY_PII} ELSE 0 END AS pen_pii,
            CASE WHEN regexp_matches(target, '{blocked_re}') OR regexp_matches(leader, '{blocked_re}') THEN {PENALTY_BLOCKED} ELSE 0 END AS pen_blocked
          FROM {table}
          WHERE users30 >= {MIN_NICHE_DEMAND} AND active >= 1 AND name <> '(outros)'),
        p AS (
          SELECT *,
            {w['demand']} * f_demand AS p_demand, {w['growth']} * f_growth AS p_growth,
            {w['active']} * f_active AS p_active, {w['leader']} * f_leader AS p_leader,
            {w['apify']} * f_apify AS p_apify, {w['gap']} * f_gap AS p_gap, {w['price']} * f_price AS p_price
          FROM s)
        SELECT *, greatest(0.0, p_demand + p_growth + p_active + p_leader + p_apify + p_gap + p_price
                                - pen_pii - pen_blocked) AS score
        FROM p ORDER BY score DESC, users30 DESC, name""",
    )


def coverage_breaks(counts: list[tuple]) -> list:
    """Days where the collector's coverage changed for good, from [(date, actors)] sorted by date.

    The API drops ~15% of the Store at random every day, which is noise, and a bad collection day can dip further.
    A real break is a jump of more than COVERAGE_JUMP up (or a third down) that stays: a one-day dip or spike
    whose neighbours agree with each other is ignored. The latest day cannot be judged yet, so a jump on it counts.
    """
    low, high = 1 / (1 + COVERAGE_JUMP), 1 + COVERAGE_JUMP

    def jumps(before: int, after: int) -> bool:
        return bool(before) and not low <= after / before <= high

    kept = []  # the days left after dropping one-day outliers
    for i, (day, n) in enumerate(counts):
        if 0 < i < len(counts) - 1 and jumps(counts[i - 1][1], n) and not jumps(counts[i - 1][1], counts[i + 1][1]):
            continue
        kept.append((day, n))
    return [day for (_, before), (day, after) in zip(kept, kept[1:]) if jumps(before, after)]


def niche_history(con, names: list[str], since=None) -> dict[str, list[tuple]]:
    """Daily users 30d per niche -> {niche: [(date, users), ...]} over every snapshot, in SQL.

    The API silently skips ~15% of the Store on any given day, which would make a niche's sum jump around.
    So an Actor missing on a day keeps its last value from up to CARRY_DAYS days earlier (ASOF join; on the first
    day of the window, which has no past, the next snapshot's value instead); an Actor
    not seen yet counts as 0. Niches are the ones assigned from each Actor's latest title (`niche_map`).
    `since` drops the days before it (the last coverage break).
    """
    if not names:
        return {}
    wanted = ", ".join("'" + n.replace("'", "''") + "'" for n in names)
    rows = con.execute(
        f"""
        WITH days AS (SELECT DISTINCT snapshot_date AS day FROM snap WHERE snapshot_date >= DATE '{since or "1970-01-01"}'),
        actors AS (SELECT actor_id, niche FROM niche_map WHERE niche IN ({wanted})),
        grid AS (SELECT a.actor_id, a.niche, d.day FROM actors a CROSS JOIN days d),
        first_day AS (SELECT min(day) AS day FROM days),
        filled AS (
          SELECT g.niche, g.day,
                 CASE WHEN g.day - s.snapshot_date <= {CARRY_DAYS} THEN s.users_30d
                      -- first day of the window: nothing before it, so an Actor the API skipped takes its value from the next snapshot
                      WHEN g.day = (SELECT day FROM first_day) AND n.snapshot_date = (SELECT min(day) FROM days WHERE day > g.day) THEN n.users_30d
                      ELSE 0 END AS users
          FROM grid g
          ASOF LEFT JOIN snap s ON g.actor_id = s.actor_id AND g.day >= s.snapshot_date
          ASOF LEFT JOIN snap n ON g.actor_id = n.actor_id AND g.day <= n.snapshot_date)
        SELECT niche, day, coalesce(sum(users), 0)::BIGINT FROM filled GROUP BY niche, day ORDER BY niche, day"""
    ).fetchall()
    out: dict[str, list[tuple]] = {n: [] for n in names}
    for niche, day, users in rows:
        out[niche].append((day, users))
    return out


def analyze(con) -> dict:
    """Everything the report needs, from the `snap` view created by store.connect()."""
    dates = [r[0] for r in con.execute("SELECT DISTINCT snapshot_date FROM snap ORDER BY 1").fetchall()]
    latest, first = dates[-1], dates[0]
    ref = pick_reference(dates, latest)
    _load_niches(con)
    select = (
        "SELECT s.*, m.target, m.niche, m.pii FROM snap s JOIN niche_map m USING (actor_id) "
        "WHERE s.snapshot_date = DATE '{}'"
    )
    con.execute("CREATE OR REPLACE TEMP TABLE cur AS " + select.format(latest))
    con.execute("CREATE OR REPLACE TEMP TABLE prev AS " + select.format(ref or "1970-01-01"))  # no reference: empty

    meta = _rows(
        con,
        """SELECT count(*) AS actors,
                  count(*) FILTER (WHERE users_30d > 0) AS with_users,
                  sum(users_30d) AS users30,
                  sum(users_30d) FILTER (WHERE owner = 'apify')::DOUBLE / nullif(sum(users_30d), 0) AS apify_share
           FROM cur""",
    )[0]
    breaks = coverage_breaks(con.execute("SELECT snapshot_date, count(*) FROM snap GROUP BY 1 ORDER BY 1").fetchall())
    con.execute("CREATE OR REPLACE TEMP TABLE coverage_break (day DATE)")
    for day in [first, *breaks]:  # the first snapshot is a "break" too: its skipped 15% show up in the next days
        con.execute(f"INSERT INTO coverage_break VALUES (DATE '{day}')")
    meta.update(latest=latest, first=first, ref=ref, snapshots=len(dates), breaks=breaks)

    targets = [r for r in _niche_table(con, "target") if r["name"] != "(outros)"]
    fine = [r for r in _niche_table(con, "niche") if r["name"] != "(outros)"]
    categories = _niche_table(con, "category")

    growth = "wow" if ref else "ritmo"
    rising = sorted(
        (
            r
            for r in targets
            if r["users30"] >= MIN_NICHE_DEMAND and r["actors"] >= MIN_NICHE_ACTORS and r[growth] is not None
        ),
        key=lambda r: r[growth],
        reverse=True,
    )[:TOP]
    underserved = sorted(
        (
            r
            for r in fine
            if r["users30"] >= MIN_NICHE_DEMAND
            and 1 <= r["active"] <= MAX_COMPETITORS
            and r["top_share"] <= MAX_TOP_SHARE
            and r["apify_share"] <= MAX_APIFY_SHARE
        ),
        key=lambda r: r["users_per_active"],
        reverse=True,
    )[:TOP]

    gaps = _rows(
        con,
        f"""SELECT slug, title, niche, users_30d AS users30, runs_30d AS runs30,
                   CASE WHEN runs_30d > 0 THEN runs_ok_30d::DOUBLE / runs_30d END AS success,
                   rating::DOUBLE AS rating, reviews, price_usd
            FROM cur WHERE {GAP_SQL} ORDER BY users_30d DESC LIMIT {TOP + 5}""",
    )
    entrants = _rows(
        con,
        f"""WITH fs AS (SELECT actor_id, min(snapshot_date) AS first_seen FROM snap GROUP BY 1)
            SELECT c.slug, c.title, c.niche, c.users_30d AS users30, c.users_7d AS users7, fs.first_seen, c.rank_newest
            FROM cur c JOIN fs USING (actor_id)
            WHERE fs.first_seen > DATE '{first}' AND fs.first_seen >= DATE '{latest}' - INTERVAL {ENTRANT_DAYS} DAY
              -- Actors the API skipped on the first or a break day show up in the following days: not launches
              AND NOT EXISTS (SELECT 1 FROM coverage_break b
                              WHERE fs.first_seen BETWEEN b.day AND b.day + INTERVAL {ENTRANT_GRACE_DAYS} DAY)
            ORDER BY c.users_30d DESC LIMIT {TOP}""",
    )
    scores = opportunity_scores(con)
    top = scores[:TOP]
    history_since = breaks[-1] if breaks else None
    history = niche_history(con, [r["name"] for r in top[:CHART_NICHES]], history_since)
    meta["history_since"] = history_since
    return {
        "meta": meta,
        "opportunities": top,
        "history": history,
        "targets_demand": sorted(targets, key=lambda r: r["users30"], reverse=True)[:TOP],
        "rising": rising,
        "underserved": underserved,
        "gaps": gaps,
        "entrants": entrants,
        "categories": sorted(categories, key=lambda r: r["users30"], reverse=True),
    }
