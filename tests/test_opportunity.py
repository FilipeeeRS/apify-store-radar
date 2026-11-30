"""Opportunity score (SQL), niche history and the report sections built on them. All offline."""

from datetime import date

import duckdb
import pytest

from radar import metrics, report, store
from radar.normalize import SCHEMA

COLS = (
    "name VARCHAR, target VARCHAR, actors BIGINT, active BIGINT, owners BIGINT, users30 BIGINT, users7 BIGINT, "
    "leader VARCHAR, pii_share DOUBLE, median_price DOUBLE, top_share DOUBLE, apify_share DOUBLE, gap_share DOUBLE, "
    "users_per_active DOUBLE, ritmo DOUBLE, wow DOUBLE"
)

# A niche that earns every point: big demand, fast growth, one weak non-dominant competitor structure, good price.
BEST = dict(
    name="best", target="best", actors=3, active=1, owners=1, users30=10_000, users7=2_000, leader="dev/best-scraper",
    pii_share=0.0, median_price=0.02, top_share=0.2, apify_share=0.0, gap_share=0.5, users_per_active=10_000.0,
    ritmo=1.5, wow=0.4,
)


def scores(rows: list[dict]) -> dict[str, dict]:
    """Run the real score SQL over hand-written niche rows; {name: row}."""
    con = duckdb.connect()
    con.execute(f"CREATE TABLE niches ({COLS})")
    for r in rows:
        r = {**BEST, **r}
        con.execute(f"INSERT INTO niches VALUES ({', '.join('?' for _ in r)})", [r[c.split()[0]] for c in COLS.split(", ")])
    return {r["name"]: r for r in metrics.opportunity_scores(con, "niches")}


def test_weights_sum_to_100_and_a_perfect_niche_scores_100():
    assert sum(metrics.WEIGHTS.values()) == 100
    best = scores([{}])["best"]
    assert best["score"] == pytest.approx(100)
    assert best["pen_pii"] == 0 and best["pen_blocked"] == 0


def test_niche_without_history_still_gets_a_score_with_zero_growth_points():
    # no snapshot a week back (wow is NULL) and no 90d users (ritmo is NULL)
    row = scores([{"name": "new", "wow": None, "ritmo": None}])["new"]
    assert row["p_growth"] == 0
    assert 0 < row["score"] < 100
    # only ritmo available: it alone drives growth
    only_ritmo = scores([{"name": "r", "wow": None, "ritmo": 1.5}])["r"]
    assert only_ritmo["p_growth"] == pytest.approx(metrics.WEIGHTS["growth"])
    # shrinking niche: growth never goes negative
    assert scores([{"name": "s", "wow": -0.9, "ritmo": 0.4}])["s"]["p_growth"] == 0


def test_a_single_actor_niche_has_no_leader_points_but_full_competition_points():
    row = scores([{"name": "solo", "actors": 1, "active": 1, "top_share": 1.0}])["solo"]
    assert row["p_leader"] == 0
    assert row["p_active"] == pytest.approx(metrics.WEIGHTS["active"])
    assert row["score"] < scores([{"name": "x"}])["x"]["score"]


def test_official_apify_dominance_costs_points():
    free = scores([{"name": "free", "apify_share": 0.0}])["free"]
    half = scores([{"name": "half", "apify_share": 0.25}])["half"]
    dominant = scores([{"name": "dom", "apify_share": 0.9}])["dom"]
    assert free["p_apify"] == pytest.approx(metrics.WEIGHTS["apify"])
    assert 0 < half["p_apify"] < free["p_apify"]
    assert dominant["p_apify"] == 0
    assert dominant["score"] == pytest.approx(free["score"] - metrics.WEIGHTS["apify"])


def test_penalties_for_personal_data_and_blocked_targets_and_floor_at_zero():
    s = scores(
        [
            {"name": "pii", "pii_share": 0.8},
            {"name": "login", "target": "linkedin"},
            {"name": "leader", "target": "company", "leader": "someone/linkedin-company-employees-scraper"},
            {"name": "both", "target": "instagram", "pii_share": 1.0},
            {"name": "ok", "target": "linkedinfo", "leader": "dev/linkedinfo-scraper"},  # not the same word
            {"name": "weak", "target": "facebook", "pii_share": 1.0, "users30": 100, "median_price": None, "wow": None,
             "ritmo": None, "top_share": 1.0, "apify_share": 1.0, "gap_share": 0, "active": 40},
        ]
    )
    assert s["pii"]["pen_pii"] == metrics.PENALTY_PII and s["pii"]["score"] == pytest.approx(100 - metrics.PENALTY_PII)
    assert s["login"]["pen_blocked"] == metrics.PENALTY_BLOCKED
    assert s["leader"]["pen_blocked"] == metrics.PENALTY_BLOCKED
    assert s["both"]["score"] == pytest.approx(100 - metrics.PENALTY_PII - metrics.PENALTY_BLOCKED)
    assert s["ok"]["pen_blocked"] == 0
    assert s["weak"]["score"] == 0  # the penalties cannot push it below zero


def test_candidates_need_demand_and_an_active_actor():
    s = scores(
        [
            {"name": "ok"},
            {"name": "tiny", "users30": metrics.MIN_NICHE_DEMAND - 1},
            {"name": "dead", "active": 0},
            {"name": "(outros)"},
        ]
    )
    assert set(s) == {"ok"}


def test_missing_price_and_missing_shares_do_not_break_the_score():
    row = scores([{"name": "n", "median_price": None, "top_share": None, "apify_share": None, "gap_share": None}])["n"]
    assert row["p_price"] == 0 and row["p_gap"] == 0 and row["p_leader"] == 0  # unknown never earns points
    assert row["p_apify"] == metrics.WEIGHTS["apify"]  # no Apify users recorded means none
    assert 0 <= row["score"] <= 100


def test_more_demand_and_more_competition_move_the_score_the_right_way():
    s = scores(
        [
            {"name": "small", "users30": 200},
            {"name": "big", "users30": 5_000},
            {"name": "crowded", "active": 20},
            {"name": "roomy", "active": 2},
        ]
    )
    assert s["big"]["score"] > s["small"]["score"]
    assert s["crowded"]["score"] < s["roomy"]["score"]


# --- full pipeline on tiny snapshots -----------------------------------------------------------------


def row(actor_id, slug, title, users30, users7=1, users90=None, **extra):
    base = dict.fromkeys(SCHEMA)
    base.update(
        actor_id=actor_id, slug=slug, owner=slug.split("/")[0], title=title, categories=["OTHER"],
        users_30d=users30, users_7d=users7, users_90d=users90 or users30, users_total=users30,
        runs_30d=0, runs_ok_30d=0, reviews=0, rating=0,
    )
    base.update(extra)
    return base


@pytest.fixture
def con(tmp_path):
    foo = lambda users: row("a1", "dev/foo-scraper", "Foo Scraper", users, users7=users // 5)  # noqa: E731
    bar = row("b1", "dev2/bar-scraper", "Bar Scraper", 300)
    store.write_snapshot([foo(100), bar], tmp_path, "2026-11-01")
    store.write_snapshot([bar], tmp_path, "2026-11-02")  # the API skipped foo on this day
    store.write_snapshot([foo(150), bar, row("n1", "dev3/qux-scraper", "Qux Scraper", 200)], tmp_path, "2026-11-03")
    store.write_snapshot([foo(200), bar, row("n1", "dev3/qux-scraper", "Qux Scraper", 220)], tmp_path, "2026-11-09")
    return store.connect(tmp_path)


def test_analyze_returns_ranked_opportunities_with_their_component_points(con):
    result = metrics.analyze(con)
    ops = result["opportunities"]
    assert ops and [o["score"] for o in ops] == sorted((o["score"] for o in ops), reverse=True)
    for o in ops:
        parts = sum(o[k] for k in ("p_demand", "p_growth", "p_active", "p_leader", "p_apify", "p_gap", "p_price"))
        assert o["score"] == pytest.approx(max(0, parts - o["pen_pii"] - o["pen_blocked"]))
        assert 0 <= o["score"] <= 100


def test_history_carries_a_skipped_actor_forward_and_counts_unseen_actors_as_zero(con):
    metrics.analyze(con)
    hist = metrics.niche_history(con, ["foo", "qux"])
    assert hist["foo"] == [
        (date(2026, 11, 1), 100),
        (date(2026, 11, 2), 100),  # skipped that day: keeps the value from the day before
        (date(2026, 11, 3), 150),
        (date(2026, 11, 9), 200),
    ]
    assert [u for _, u in hist["qux"]] == [0, 0, 200, 220]  # not seen before day 3


def test_history_forgets_an_actor_after_the_carry_window(tmp_path):
    foo = row("a1", "dev/foo-scraper", "Foo Scraper", 100)
    bar = row("b1", "dev2/bar-scraper", "Bar Scraper", 300)
    store.write_snapshot([foo, bar], tmp_path, "2026-11-01")
    store.write_snapshot([bar], tmp_path, "2026-11-08")  # foo is gone for a week
    con = store.connect(tmp_path)
    metrics.analyze(con)
    assert metrics.niche_history(con, ["foo"])["foo"] == [(date(2026, 11, 1), 100), (date(2026, 11, 8), 0)]
    assert metrics.niche_history(con, []) == {}


def test_analysis_of_a_single_snapshot_works(tmp_path):
    store.write_snapshot([row("a1", "dev/foo-scraper", "Foo Scraper", 300)], tmp_path, "2026-11-01")
    result = metrics.analyze(store.connect(tmp_path))
    assert result["opportunities"][0]["wow"] is None and result["opportunities"][0]["p_growth"] >= 0
    assert all(len(pts) == 1 for pts in result["history"].values())


# --- report ---------------------------------------------------------------------------------------


def test_report_puts_opportunities_first_then_the_formula_and_the_charts(con):
    result = metrics.analyze(con)
    md = report.render_markdown(result)
    order = [md.index(h) for h in ("## Melhores oportunidades", "## Como a nota é calculada", "## Evolução dos nichos do topo", "## Nichos em alta")]
    assert order == sorted(order)
    for component, points, _, _ in report.SCORE_PARTS:
        assert f"| {component} | {points} |" in md
    page = report.render_html(result)
    assert page.index("Melhores oportunidades") < page.index("Como a nota é calculada") < page.index("Evolução dos nichos do topo")
    assert page.count("<svg") == len([s for s in result["history"].values() if len(s) >= 2])
    assert "<script" not in page


def test_opportunity_table_shows_the_top_15_with_points_and_penalties(con):
    result = metrics.analyze(con)
    base = dict(result["opportunities"][0])
    result["opportunities"] = [dict(base, name=f"niche {i}", score=90 - i, pen_pii=10 if i == 0 else 0) for i in range(20)]
    table = report.build_tables(result)[0]
    assert table.title == "Melhores oportunidades" and len(table.rows) == 15
    assert table.rows[0][1] == "niche 0" and "pessoal −10" in table.rows[0][8] and table.rows[1][8] == "–"
    assert all("(+" in cell for cell in (table.rows[0][3], table.rows[0][4], table.rows[0][5]))


def test_chart_is_valid_for_flat_short_and_zero_series_and_escapes_the_name():
    days = [date(2026, 11, d) for d in (1, 2, 3)]
    flat = report.chart_svg("flat", [(d, 50) for d in days])
    assert "nan" not in flat and "inf" not in flat and "<polyline" in flat
    zero = report.chart_svg("zero", [(d, 0) for d in days])
    assert "nan" not in zero and "%" not in zero  # no percentage change from a zero start
    evil = report.chart_svg('<img src=x onerror=1> "a"', [(days[0], 1), (days[2], 3)])
    assert "<img" not in evil and "&lt;img" in evil
    long_name = report.chart_svg("x" * 80, [(days[0], 1), (days[1], 2)])
    assert "…" in long_name


def test_report_without_history_says_so(tmp_path):
    store.write_snapshot([row("a1", "dev/foo-scraper", "Foo Scraper", 300)], tmp_path, "2026-11-01")
    result = metrics.analyze(store.connect(tmp_path))
    assert report.NO_HISTORY in report.render_html(result)
    assert report.NO_HISTORY in report.render_markdown(result)


def test_sparkline_scales_to_the_range():
    assert report.sparkline([1, 1, 1]) == "▁▁▁"
    assert report.sparkline([0, 5, 10]) == "▁▅█"
    assert report.sparkline([315, 316, 315, 316]) == "▁▁▁▁"  # a 1-user wiggle is not a trend
    assert report.sparkline([0, 0]) == "▁▁"


# --- coverage breaks (the collector went from ~13k to ~115k Actors in one day) ------------------------


def test_coverage_breaks_flag_big_jumps_but_not_the_api_s_daily_noise():
    d = [date(2026, 11, n) for n in range(1, 7)]
    noise = list(zip(d, [13_000, 10_900, 13_800, 11_300, 13_700, 14_000]))  # ~15-20% swings are normal
    assert metrics.coverage_breaks(noise) == []
    jump = list(zip(d, [13_000, 12_400, 115_000, 116_000, 40_000, 41_000]))
    assert metrics.coverage_breaks(jump) == [d[2], d[4]]  # up 9x, then down by more than a third
    assert metrics.coverage_breaks([]) == [] and metrics.coverage_breaks([(d[0], 5)]) == []
    dip = list(zip(d, [13_000, 13_500, 5_000, 13_200, 13_800, 13_900]))  # one bad collection day, then back to normal
    assert metrics.coverage_breaks(dip) == []
    assert metrics.coverage_breaks(list(zip(d[:3], [13_000, 13_500, 5_000]))) == [d[2]]  # the latest day cannot be judged yet


@pytest.fixture
def jump_con(tmp_path):
    """Day 1-2: 2 Actors. Day 3: the collector suddenly sees 30 Actors (coverage break). Day 4 as day 3."""
    old = [row("a1", "dev/foo-scraper", "Foo Scraper", 100), row("b1", "dev2/bar-scraper", "Bar Scraper", 300)]
    wide = old + [row(f"x{i}", f"dev{i}/zed-{i}", f"Zed{i} Scraper", 10) for i in range(30)]
    store.write_snapshot(old, tmp_path, "2026-11-01")
    store.write_snapshot(old, tmp_path, "2026-11-02")
    store.write_snapshot(wide, tmp_path, "2026-11-03")
    store.write_snapshot(wide, tmp_path, "2026-11-04")
    store.write_snapshot(wide + [row("n1", "dev9/qux-scraper", "Qux Scraper", 50)], tmp_path, "2026-11-12")
    return store.connect(tmp_path)


def test_a_coverage_break_is_not_a_wave_of_entrants_and_cuts_the_history(jump_con):
    result = metrics.analyze(jump_con)
    assert result["meta"]["breaks"] == [date(2026, 11, 3)] and result["meta"]["history_since"] == date(2026, 11, 3)
    assert [e["slug"] for e in result["entrants"]] == ["dev9/qux-scraper"]  # the 30 Actors seen on the break day are not launches
    for points in result["history"].values():
        assert [d for d, _ in points] == [date(2026, 11, 3), date(2026, 11, 4), date(2026, 11, 12)]  # nothing before the break
    assert "começa em 2026-11-03" in report.render_markdown(result)


def test_actors_the_api_skipped_on_the_break_day_are_not_entrants_either(tmp_path):
    old = [row("a1", "dev/foo-scraper", "Foo Scraper", 100)]
    wide = [row(f"x{i}", f"dev{i}/zed-{i}", f"Zed{i} Scraper", 10) for i in range(40)]
    store.write_snapshot(old, tmp_path, "2026-11-01")
    store.write_snapshot(old, tmp_path, "2026-11-02")
    store.write_snapshot(old + wide[:34], tmp_path, "2026-11-03")  # the jump; 6 Actors skipped that day
    store.write_snapshot(old + wide, tmp_path, "2026-11-04")  # ... and they appear here
    assert metrics.analyze(store.connect(tmp_path))["entrants"] == []


def test_a_bad_collection_day_does_not_cut_the_history(tmp_path):
    rows = [row(f"x{i}", f"dev{i}/zed-{i}", "Zed Scraper", 10) for i in range(40)]
    for day, n in (("2026-11-01", 40), ("2026-11-02", 40), ("2026-11-03", 12), ("2026-11-04", 40), ("2026-11-05", 40)):
        store.write_snapshot(rows[:n], tmp_path, day)
    result = metrics.analyze(store.connect(tmp_path))
    assert result["meta"]["breaks"] == [] and result["meta"]["history_since"] is None
    assert all(len(points) == 5 for points in result["history"].values())


def test_history_start_is_not_inflated_by_actors_the_api_skipped_that_day(tmp_path):
    rows = [row(f"x{i}", f"dev{i}/zed-{i}", "Zed Scraper", 100) for i in range(20)]
    store.write_snapshot(rows[:17], tmp_path, "2026-11-01")  # 3 of 20 skipped on the first day
    store.write_snapshot(rows, tmp_path, "2026-11-02")
    store.write_snapshot(rows, tmp_path, "2026-11-03")
    [(name, points)] = metrics.niche_history(_history_con(tmp_path), ["zed"]).items()
    assert [u for _, u in points] == [2000, 2000, 2000]  # flat, not 1700 -> 2000


def _history_con(tmp_path):
    con = store.connect(tmp_path)
    metrics.analyze(con)  # builds niche_map
    return con


def test_without_a_break_the_history_starts_at_the_first_snapshot(tmp_path):
    rows = [row("a1", "dev/foo-scraper", "Foo Scraper", 100), row("b1", "dev2/bar-scraper", "Bar Scraper", 300)]
    for day in ("2026-11-01", "2026-11-02", "2026-11-03"):
        store.write_snapshot(rows, tmp_path, day)
    result = metrics.analyze(store.connect(tmp_path))
    assert result["meta"]["breaks"] == [] and result["meta"]["history_since"] is None
    assert all(len(points) == 3 for points in result["history"].values())
