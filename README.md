# Apify Store Radar

A small data pipeline that takes a **daily snapshot of the [Apify Store](https://apify.com/store)** and turns it into a report of which niches are growing, where demand is high but supply is thin or weak, and which popular Actors are letting their users down. It exists to decide which scraper or data API to build next, and to show a complete, free-to-run data engineering loop: ingest, store, model, publish, schedule.

Everything runs on free tiers: Python, [DuckDB](https://duckdb.org), GitHub Actions and GitHub Pages. The report itself is written in Brazilian Portuguese because it is a decision tool for its author; code and docs are in English.

**Live report:** <https://filipeeers.github.io/apify-store-radar/> (online after the first workflow run, see [Deploy it](#deploy-it-free)).

```mermaid
flowchart LR
    A["Apify Store API<br/>public, no auth"] -->|"httpx, 1-2 min"| B["radar collect"]
    B -->|"1 Parquet file per day"| C[("branch data<br/>snapshots/snapshot_date=...")]
    C -->|"DuckDB view"| D["radar report<br/>metrics in SQL"]
    D --> E["index.html + report.md"]
    E -->|"GitHub Pages"| F["daily report"]
```

## Quick start

```bash
python -m venv .venv                # on a OneDrive-synced folder, create the venv outside the project
. .venv/bin/activate                # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"

radar run                           # today's snapshot into data/, report into site/
pytest                              # 55 offline tests
```

| Command | What it does |
| --- | --- |
| `radar collect` | Fetches today's snapshot and writes `data/snapshots/snapshot_date=YYYY-MM-DD/actors.parquet`. Options: `--data`, `--newest-pages` (default 3), `--pause` seconds between calls (default 1), `--date` (tests and backfills). |
| `radar report` | Reads every snapshot under `--data` and writes `site/index.html` and `site/report.md`: the opportunity ranking, the top niches' history charts and the metric tables. |
| `radar run` | `collect`, then `report`. This is what the workflow runs. |

The collector identifies itself with a neutral User-Agent. Set `RADAR_USER_AGENT` to add your own contact info.

## Data model

One immutable Parquet file per day, Hive-partitioned by `snapshot_date` and queried in place with DuckDB:

```sql
SELECT snapshot_date, count(*) AS actors, sum(users_30d) AS users_30d
FROM read_parquet('data/snapshots/*/actors.parquet', hive_partitioning = true)
GROUP BY 1 ORDER BY 1;
```

One row per Actor per day, 29 columns: identity (`actor_id`, `slug`, `owner`, `title`, `categories`), usage (`users_total`, `users_90d`, `users_30d`, `users_7d`, `runs_*`, `builds_total`, `last_run_at`), quality (`rating`, `reviews`, `bookmarks`, 30-day run outcomes), pricing (`pricing_model`, primary-event `price_usd`, `pricing_started_at`), `rank_popularity` / `rank_newest` (position in that day's listings) and `collected_at`.

- **The history is the product.** The Store does not expose creation dates, so "new Actor" and "growing niche" only exist as differences between daily files.
- **Append-only.** A day's file is written once; git never has to rewrite history. Rows are sorted by slug and compressed with ZSTD level 19: about 0.83 MB per day for ~13,000 Actors, roughly 300 MB per year.
- **Raw and derived are separate.** Niches are computed at report time from titles, so the taxonomy can change and be re-applied to the whole history. Descriptions and picture URLs are left out on purpose: they are heavy and git keeps every day forever.
- **Storage.** In CI the files live on a dedicated `data` branch, so `main` stays code-only.

## Metrics

All of it is SQL over the `snap` view (see `src/radar/metrics.py`; thresholds are constants at the top of that file).

| Metric | Definition |
| --- | --- |
| Demand | Sum of `users_30d` over the niche's Actors. A person can count in several Actors: it is a demand proxy, not a head count. |
| Supply | Actors in the niche; **active** Actors have at least 5 users in 30 days; **devs** are distinct owners (ten Actors from one developer are one competitor). |
| Concentration | The leader's share of the niche's users, plus the share held by official `apify/` Actors (about 35% of all Store users). |
| Growth | **Δ7d**: users 7d now over users 7d in the snapshot 7 to 14 days older, minus 1, only over Actors present in both (same-store, so entering or leaving the window does not fake growth). **Ritmo**: (users 30d ÷ users 90d) of the niche over the same ratio for the whole Store. Ritmo works from the first snapshot; new Actors score high by construction, so read it as "new or accelerating" and confirm with Δ7d. |
| Quality gap | An Actor with 30+ users that succeeds in under 85% of 100+ runs, or is rated under 3.5 by 5+ reviewers. The niche's gap share is the demand sitting on such Actors. |
| Under-served | At least 100 users, 1 to 12 active Actors, leader holds at most 80% and Apify at most 50%; ranked by users per active Actor. |
| Entrants | Actors first seen in the last 14 days (after the very first snapshot). A `rank_newest` means a genuinely new launch. |
| Personal-data hint | A warning when most of a niche's titles mention profiles, e-mails, followers or social networks. A keyword heuristic, not a legal analysis. |

### Opportunity score

The report opens with **Melhores oportunidades**: the top 15 niches (target + what is extracted, e.g. `taobao product`) by a 0 to 100 score, computed in SQL by `metrics.opportunity_scores`. Every component is scaled to 0..1 and multiplied by its weight; weights sum to 100. Each row of the report shows the raw value and the points it earned, so the ranking can be audited. Only niches with 100+ users in 30 days and at least one active Actor are scored.

| Component | Points | Measure | Why it is there |
| --- | --- | --- | --- |
| Demand | 25 | users 30d, log scale: 100 = 0, 10,000 = full | no users, no revenue; the log keeps one giant niche from crushing the rest |
| Growth | 20 | Δ7d (full at +40%, weight 60%) and ritmo (full at 1.50×, weight 40%); whichever exists; none = 0 | entering a growing niche is cheaper than taking users from incumbents; ritmo covers the first days, before any Δ7d |
| Few competitors | 12 | active Actors, log scale: 1 = full, 25+ = 0 | every active Actor splits the same demand |
| Weak leader | 10 | leader's share of users: 20% or less = full, 90%+ = 0 | a leader holding almost everything is hard to dislodge |
| No official Apify | 8 | share held by `apify/` Actors: 0% = full, 50%+ = 0 | official Actors hold a large share of the Store's users (about 35%); where they dominate, little is left for a new Actor |
| Quality gap | 15 | share of demand on Actors that fail or are rated badly (see above): 50%+ = full | unhappy users switch; the most direct opening for a better competitor |
| Price | 10 | median price per event, log scale: US$ 0.001 = 0, US$ 0.02 = full; no price = 0 | a very low price does not pay for maintaining the Actor |
| **Penalty** | −10 | most Actors of the niche look like personal data | LGPD / GDPR risk |
| **Penalty** | −15 | target (or leading Actor's slug) is a site that needs login or blocks scrapers: `BLOCKED_TARGETS` in `metrics.py` | expensive to maintain, breaks often |

Score = sum of the points minus the penalties, floored at 0. Unknown values never earn points (no price, no history, no shares). The anchors were set from the Store's real distribution (on the first ten snapshots the median niche had about 340 users and 3 active Actors) and live as constants at the top of `metrics.py`; the report prints the same weights from those constants, so the docs cannot drift. Known weak spots: the ranking reads only the latest day's snapshot, and the API skips ~15% of the Store at random each day, so a niche whose only active Actor was skipped that day drops out until the next; a niche with a single Actor gets full "few competitors" points but none for the leader, and the personal-data and blocked-target lists are keyword heuristics. The score is a filter to decide what to investigate, not a revenue forecast.

### History charts

Under the ranking, one small line chart per top niche shows its daily users 30d. They are inline SVG written by `report.chart_svg`: no JavaScript, no extra dependency, they follow the page's light and dark theme, and `report.md` carries the same data as a table with text sparklines. Because the API skips ~15% of the Store on any day, an Actor missing on a day keeps its value from up to 3 days before (an `ASOF JOIN` in `metrics.niche_history`); an Actor not yet seen counts as 0. On the first day of the window, an Actor the API skipped takes its value from the next snapshot, so the start is not understated. Niches use each Actor's latest title, applied to the whole history. The y axis does not start at zero, and a range under 10% of the level is drawn flat.

**Coverage breaks.** On 2026-11-24 the collector went from ~13,000 to ~115,000 Actors in one day (the API began returning the whole Store). Totals before and after are different samples, so `metrics.coverage_breaks` flags days whose Actor count jumps by more than 50% up or a third down and stays there (a one-day dip is ignored). The charts start at the last break, and Actors first seen within 5 days of the first snapshot or of a break are not listed as recent entrants, because the Actors the API skipped on that day show up in the following ones.

**Niches** come from titles, which follow "&lt;Target&gt; &lt;Thing&gt; Scraper" closely: the *target* is the site or product (`instagram`, `google`, `mercado livre`), the *niche* adds what is extracted (`instagram reel`, `google maps`). Two-word targets are learned from the data; marketing words, emoji and prices are stripped; categories are reported separately. It is a transparent heuristic, so every row shows its leading Actor for a sanity check.

## What the Store API gives you (measured 2026-11-10)

`GET https://api.apify.com/v2/store?limit=1000&offset=N&sortBy=popularity` is public, but:

- `offset` stops working at **15,000** for every `sortBy`: later pages come back empty, even though `total` says ~115,000.
- About **15% of each page is silently dropped** (a `limit=1000` page may hold 855 items) and smaller pages do not recover them.
- `total` wobbles between calls and `desc` is ignored.

So one ordering sees at most ~12,600 Actors. The collector reads `popularity` until the first empty page, then adds 3 pages of `newest` (about 500 Actors outside the popularity window). That is ~13,000 distinct Actors in about 18 requests.

## Deploy it (free)

1. Create a **public** GitHub repository and push this code. Public repos get unlimited Actions minutes and free Pages.
2. *Settings, Pages, Build and deployment, Source*: **GitHub Actions**.
3. *Actions, daily-snapshot, Run workflow*. The first run creates the `data` branch. After that it runs every day at 05:23 UTC ([`.github/workflows/daily.yml`](.github/workflows/daily.yml)): collect, push the day's file to `data`, deploy the report to Pages.

To work on the history locally, bring the `data` branch in as a worktree (move any local `data/` folder away first):

```bash
git fetch origin data && git worktree add data data
```

GitHub disables scheduled workflows in repositories with no activity for 60 days and warns by e-mail first. The daily commits go to the `data` branch, so do not count on them as activity: any push to `main` does, and a disabled workflow can be re-enabled from the Actions tab.

## Roadmap

- **Try the whole Store (~115,000 Actors).** One ordering is capped at 15,000 positions, so it takes sweeps by category x ordering x `pricingModel` or `username`, and the big categories do not fit in one sweep either (Automation 47k, Lead Generation 43k, Developer Tools 31k, E-commerce 24k, Social Media 23k, AI 15k, Business 13k). Measure real coverage and storage first: daily files would be several times larger, which may mean a hot subset in git and the rest in Releases.
- Move titles and categories to an append-only dimension table (only new or changed Actors per day) to shrink the daily files.
- Revisit the score weights once there are 30+ days of history, and backtest them: did last month's top niches actually grow?

## Limits

Users are not unique across Actors. The Store's popularity score is unknown, so `rank_popularity` is only comparable day to day. The long tail is under-counted (see the API section). This is an unofficial project that reads the public Store listing at about 20 requests per day.
