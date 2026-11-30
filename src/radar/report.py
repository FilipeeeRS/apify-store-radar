"""Render the analysis as a Markdown file and as a static HTML page (pt-BR)."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass

from radar import metrics as m

STORE = "https://apify.com/"
TITLE_MAX = 60
TOP_OPPORTUNITIES = 15
MIN_SPAN = 0.10  # charts treat a range under 10% of the level as flat


@dataclass
class Link:
    text: str
    url: str


Cell = str | Link


@dataclass
class Table:
    title: str
    note: str
    headers: list[str]
    rows: list[list[Cell]]
    empty: str = "Sem dados ainda."


def _n(v) -> str:
    return "–" if v is None else f"{v:,.0f}".replace(",", ".")


def _pct(v) -> str:
    return "–" if v is None else f"{v * 100:.0f}%"


def _delta(v) -> str:
    return "–" if v is None else f"{v * 100:+.0f}%"


def _ratio(v) -> str:
    return "–" if v is None else f"{v:.2f}".replace(".", ",") + "×"


def _price(v) -> str:
    return "–" if v is None else "US$ " + f"{v:.4f}".rstrip("0").rstrip(".").replace(".", ",")


def _pii(v) -> str:
    return "⚠" if v is not None and v >= 0.5 else ""


def _short(text: str | None) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= TITLE_MAX else text[: TITLE_MAX - 1] + "…"


def _actor(slug: str) -> Link:
    return Link(slug, STORE + slug)


GLOSSARY = [
    ("Nota de oportunidade", "0 a 100, calculada em SQL no DuckDB a partir das métricas abaixo; a fórmula e os pesos estão em \"Como a nota é calculada\". É um filtro para escolher o que investigar, não uma previsão de receita: confira o líder e o título dos Actors antes de decidir."),
    ("Usuários 30d", "soma dos usuários únicos de cada Actor nos últimos 30 dias. A mesma pessoa pode contar em vários Actors: é um indicador de demanda, não uma contagem de pessoas."),
    ("Ativos", f"Actors com pelo menos {m.MIN_ACTIVE_USERS} usuários em 30 dias, a oferta que de fato concorre."),
    ("Δ7d", "variação dos usuários 7d contra o snapshot de 7 a 14 dias atrás, só entre Actors presentes nos dois (evita o viés de entrar e sair da janela)."),
    ("Devs", "desenvolvedores distintos no nicho: 10 Actors do mesmo dev são, na prática, 1 concorrente."),
    ("Ritmo", "(usuários 30d ÷ usuários 90d) do nicho dividido pelo mesmo número da loja toda. Acima de 1,00, o nicho concentra mais usuários recentes que o normal. Vale desde o primeiro dia, antes de existir Δ7d, mas Actors novos têm ritmo alto por construção: aponta nicho novo ou acelerando, confirme com o Δ7d."),
    ("Líder e % líder", "Actor com mais usuários 30d e a parcela dele na demanda do nicho."),
    ("% Apify", "parcela da demanda em Actors oficiais (apify/)."),
    ("% gap", f"parcela da demanda em Actors com {m.GAP_MIN_USERS}+ usuários e sucesso abaixo de {m.GAP_MAX_SUCCESS:.0%} (com {m.GAP_MIN_RUNS}+ execuções) ou nota abaixo de {str(m.GAP_MAX_RATING).replace('.', ',')} (com {m.GAP_MIN_REVIEWS}+ avaliações)."),
    ("Pessoal", "⚠ quando a maioria dos Actors do nicho parece tratar dado pessoal (perfis, e-mails, redes sociais). Heurística por palavras do título; não substitui análise de LGPD."),
    ("Alvo e nicho", "extraídos do título: o alvo é o site ou produto (instagram), o nicho soma o que se extrai dele (instagram reel). Heurística, confira o líder."),
    ("Cobertura", "cerca de 15 mil Actors mais populares (limite da API) mais as páginas de novidades; a API omite ~15% dos itens de cada página. A cauda longa está subestimada."),
]


W = m.WEIGHTS
_US = lambda v: str(v).replace(".", ",")  # noqa: E731  (decimal comma in the text)

# (component, points, how it is measured, why it is in the score). Generated from the constants in metrics.py.
SCORE_PARTS = [
    ("Demanda", W["demand"], f"usuários 30d em escala log: {m.DEMAND_FLOOR} = 0, {_n(m.DEMAND_FULL)} = máximo",
     "sem gente usando, não há receita; a escala log evita que 1 nicho gigante esmague o resto."),
    ("Crescimento", W["growth"],
     f"Δ7d (+{m.GROWTH_WOW_FULL:.0%} = máximo, peso {m.GROWTH_WOW_SHARE:.0%}) e ritmo ({_US(1 + m.GROWTH_RITMO_FULL)}× = máximo); só o que existir; sem nenhum, 0",
     "entrar num nicho que cresce é mais barato do que tirar usuário de quem já está; o ritmo cobre os primeiros dias, quando ainda não há Δ7d."),
    ("Poucos concorrentes", W["active"], f"Actors ativos, escala log: 1 = máximo, {m.ACTIVE_FULL_PENALTY} ou mais = 0",
     "cada Actor ativo divide a mesma demanda."),
    ("Líder fraco", W["leader"], f"parcela do líder nos usuários: até {m.LEADER_BEST:.0%} = máximo, {m.LEADER_WORST:.0%} ou mais = 0",
     "um líder com quase tudo é difícil de desbancar; nicho pulverizado deixa espaço."),
    ("Sem Apify oficial", W["apify"], f"parcela dos Actors apify/: 0% = máximo, {m.APIFY_WORST:.0%} ou mais = 0",
     f"Actors oficiais concentram boa parte dos usuários da loja; onde dominam, sobra pouco para um Actor novo."),
    ("Gap de qualidade", W["gap"], f"parcela da demanda em Actors com falha ou nota baixa: {m.GAP_FULL:.0%} ou mais = máximo",
     "usuários insatisfeitos trocam de Actor; é a brecha mais direta para um concorrente melhor."),
    ("Preço", W["price"], f"preço mediano por evento: US$ {_US(m.PRICE_FLOOR)} = 0, US$ {_US(m.PRICE_FULL)} = máximo, escala log; sem preço = 0",
     "preço baixo demais não paga o trabalho de manter o Actor."),
]
PENALTIES = [
    (f"−{m.PENALTY_PII}", "dado pessoal: a maioria dos Actors do nicho parece tratar perfis, e-mails ou redes sociais (risco de LGPD e de reclamação)."),
    (f"−{m.PENALTY_BLOCKED}", "alvo (ou Actor líder) de um site que exige login ou bloqueia raspagem (" + ", ".join(m.BLOCKED_TARGETS) + "): manutenção cara e risco de quebrar."),
]
SCORE_RULE = (
    f"Só entram nichos com {m.MIN_NICHE_DEMAND}+ usuários 30d e ao menos 1 Actor ativo. "
    "Nota = soma dos pontos de cada componente (pesos abaixo, total 100) menos as penalidades, mínimo 0. "
    "Os pontos entre parênteses na tabela já estão arredondados."
)


def _pts(v) -> str:
    return f"+{v:.0f}"


def _penalty(r: dict) -> str:
    parts = []
    if r["pen_pii"]:
        parts.append(f"pessoal −{r['pen_pii']}")
    if r["pen_blocked"]:
        parts.append(f"login/bloqueio −{r['pen_blocked']}")
    return ", ".join(parts) or "–"


def _intro(meta: dict) -> str:
    text = (
        f"Foto de {meta['latest']} · {_n(meta['actors'])} Actors coletados · "
        f"{_n(meta['with_users'])} com usuários nos últimos 30 dias · {_n(meta['users30'])} usuários 30d somados "
        f"({_pct(meta['apify_share'])} em Actors oficiais da Apify) · "
        f"{meta['snapshots']} snapshot(s) no histórico desde {meta['first']}"
    )
    if meta["ref"]:
        return text + f" · crescimento comparado com {meta['ref']}."
    return text + " · ainda sem 7 dias de histórico para medir crescimento semanal."


def build_tables(result: dict) -> list[Table]:
    meta = result["meta"]
    gap_reasons = []
    for g in result["gaps"]:
        reasons = []
        if g["runs30"] and g["runs30"] >= m.GAP_MIN_RUNS and g["success"] < m.GAP_MAX_SUCCESS:
            reasons.append(f"sucesso {g['success'] * 100:.0f}%")
        if g["reviews"] and g["reviews"] >= m.GAP_MIN_REVIEWS and g["rating"] < m.GAP_MAX_RATING:
            reasons.append(f"nota {g['rating']:.1f}".replace(".", ","))
        gap_reasons.append(" e ".join(reasons))

    if meta["ref"]:
        rising_note = (
            f"Alvos ordenados pela variação semanal de usuários 7d contra {meta['ref']} (Δ7d). "
            f"Mínimo de {m.MIN_NICHE_DEMAND} usuários 30d e {m.MIN_NICHE_ACTORS} Actors."
        )
    else:
        rising_note = (
            "Ainda sem snapshot com 7 dias: ordenado pelo ritmo (usuários 30d ÷ 90d relativo à loja). "
            f"O Δ7d aparece a partir do 8º dia. Mínimo de {m.MIN_NICHE_DEMAND} usuários 30d e {m.MIN_NICHE_ACTORS} Actors."
        )

    return [
        Table(
            "Melhores oportunidades",
            "Nota de 0 a 100 por nicho (alvo + o que se extrai) para escolher o próximo Actor. " + SCORE_RULE
            + " Cada coluna mostra o dado e, entre parênteses, os pontos que ele rendeu.",
            ["#", "Nicho", "Nota", "Demanda (usuários 30d)", "Crescimento (Δ7d / ritmo)", "Concorrência (ativos, líder, Apify)",
             "Gap de qualidade", "Preço mediano", "Penalidade", "Líder"],
            [
                [str(i), r["name"], f"{r['score']:.0f}", f"{_n(r['users30'])} ({_pts(r['p_demand'])})",
                 f"{_delta(r['wow'])} / {_ratio(r['ritmo'])} ({_pts(r['p_growth'])})",
                 f"ativos {_n(r['active'])}, líder {_pct(r['top_share'])}, Apify {_pct(r['apify_share'])} "
                 f"({_pts(r['p_active'] + r['p_leader'] + r['p_apify'])})",
                 f"{_pct(r['gap_share'])} ({_pts(r['p_gap'])})", f"{_price(r['median_price'])} ({_pts(r['p_price'])})",
                 _penalty(r), _actor(r["leader"])]
                for i, r in enumerate(result["opportunities"][:TOP_OPPORTUNITIES], 1)
            ],
        ),
        Table(
            "Nichos em alta",
            rising_note,
            ["Alvo", "Actors", "Devs", "Usuários 30d", "Δ7d", "Ritmo", "Líder", "% líder", "Pessoal"],
            [
                [r["name"], _n(r["actors"]), _n(r["owners"]), _n(r["users30"]), _delta(r["wow"]), _ratio(r["ritmo"]),
                 _actor(r["leader"]), _pct(r["top_share"]), _pii(r["pii_share"])]
                for r in result["rising"]
            ],
        ),
        Table(
            "Nichos pouco atendidos",
            f"Nichos (alvo + o que se extrai) com demanda de {m.MIN_NICHE_DEMAND}+ usuários 30d, no máximo {m.MAX_COMPETITORS} "
            f"Actors ativos, líder com até {m.MAX_TOP_SHARE:.0%} da demanda e Apify oficial com até {m.MAX_APIFY_SHARE:.0%}. "
            "Ordenado por usuários por Actor ativo.",
            ["Nicho", "Usuários 30d", "Ativos", "Devs", "Usuários por ativo", "Líder", "% líder", "% gap", "Preço mediano", "Pessoal"],
            [
                [r["name"], _n(r["users30"]), _n(r["active"]), _n(r["owners"]), _n(r["users_per_active"]), _actor(r["leader"]),
                 _pct(r["top_share"]), _pct(r["gap_share"]), _price(r["median_price"]), _pii(r["pii_share"])]
                for r in result["underserved"]
            ],
        ),
        Table(
            "Gaps de qualidade",
            "Actors com muitos usuários que falham com frequência ou têm nota baixa: espaço para um concorrente melhor.",
            ["Actor", "Título", "Nicho", "Usuários 30d", "Sucesso", "Nota", "Preço", "Motivo"],
            [
                [_actor(g["slug"]), _short(g["title"]), g["niche"], _n(g["users30"]), _pct(g["success"]),
                 "–" if not g["reviews"] else f"{g['rating']:.1f} ({g['reviews']})".replace(".", ","),
                 _price(g["price_usd"]), reason]
                for g, reason in zip(result["gaps"], gap_reasons)
            ],
        ),
        Table(
            "Entrantes recentes",
            f"Actors vistos pela primeira vez nos últimos {m.ENTRANT_DAYS} dias (fora dos {m.ENTRANT_GRACE_DAYS} dias seguintes ao 1º snapshot ou a uma mudança na cobertura da coleta), por usuários 30d. "
            "Quem aparece com ranking de novidades é lançamento recente de verdade.",
            ["Actor", "Título", "Nicho", "Usuários 30d", "Visto pela 1ª vez", "Ranking novidades"],
            [
                [_actor(e["slug"]), _short(e["title"]), e["niche"], _n(e["users30"]), str(e["first_seen"]), _n(e["rank_newest"])]
                for e in result["entrants"]
            ],
            empty="Aparece a partir do 2º snapshot.",
        ),
        Table(
            "Alvos com mais demanda",
            "Contexto: onde estão os usuários hoje (site ou produto-alvo extraído do título).",
            ["Alvo", "Actors", "Ativos", "Usuários 30d", "Líder", "% líder", "% Apify", "Pessoal"],
            [
                [r["name"], _n(r["actors"]), _n(r["active"]), _n(r["users30"]), _actor(r["leader"]),
                 _pct(r["top_share"]), _pct(r["apify_share"]), _pii(r["pii_share"])]
                for r in result["targets_demand"]
            ],
        ),
        Table(
            "Categorias da loja",
            "Um Actor pode ter mais de uma categoria e conta em todas.",
            ["Categoria", "Actors", "Ativos", "Usuários 30d", "Δ7d", "Ritmo", "Líder", "% líder"],
            [
                [r["name"], _n(r["actors"]), _n(r["active"]), _n(r["users30"]), _delta(r["wow"]), _ratio(r["ritmo"]),
                 _actor(r["leader"]), _pct(r["top_share"])]
                for r in result["categories"]
            ],
        ),
    ]


def _ddmm(day) -> str:
    return day.strftime("%d/%m")


def _short_name(name: str, limit: int = 24) -> str:
    return name if len(name) <= limit else name[: limit - 1] + "…"


def chart_svg(name: str, points: list[tuple]) -> str:
    """One self-contained line chart (inline SVG, no JavaScript): users 30d per day for a niche.

    The y axis does not start at zero, so a week-long trend stays readable; the first and last values and dates are
    written on the chart instead. Colors come from CSS variables, so it follows the page's light/dark theme.
    """
    w, h, left, right, top, bottom = 300, 120, 8, 8, 30, 22
    days = [d for d, _ in points]
    values = [v for _, v in points]
    lo, hi = min(values), max(values)
    pad = max((hi - lo) * 0.1, (hi * MIN_SPAN - (hi - lo)) / 2, 1)  # a 1-user wiggle must not look like a trend
    lo, hi = max(lo - pad, 0), hi + pad
    span = (days[-1] - days[0]).days or 1

    def xy(day, v) -> tuple[float, float]:
        return (left + (day - days[0]).days / span * (w - left - right), top + (1 - (v - lo) / (hi - lo)) * (h - top - bottom))

    coords = [xy(d, v) for d, v in points]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    change = (values[-1] / values[0] - 1) if values[0] else None
    label = f"{name}: usuários 30d de {_n(values[0])} em {_ddmm(days[0])} para {_n(values[-1])} em {_ddmm(days[-1])}"
    ex, ey = coords[-1]
    last = _n(values[-1]) + ("" if change is None else f" ({_delta(change)})")
    return (
        f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="{html.escape(label, quote=True)}" xmlns="http://www.w3.org/2000/svg">'
        f"<title>{html.escape(label)}</title>"
        f'<text x="{left}" y="14" class="t">{html.escape(_short_name(name))}</text>'
        f'<text x="{w - right}" y="14" text-anchor="end" class="t">{html.escape(last)}</text>'
        f'<polyline class="line" points="{line}"/><circle class="dot" cx="{ex:.1f}" cy="{ey:.1f}" r="3"/>'
        f'<text x="{left}" y="{h - 6}" class="mut">{_ddmm(days[0])} · {_n(values[0])}</text>'
        f'<text x="{w - right}" y="{h - 6}" text-anchor="end" class="mut">{_ddmm(days[-1])}</text></svg>'
    )


_BARS = "▁▂▃▄▅▆▇█"


def sparkline(values: list[int]) -> str:
    lo, hi = min(values), max(values)
    if hi - lo <= hi * MIN_SPAN:  # under 10% of the level: flat
        return _BARS[0] * len(values)
    return "".join(_BARS[round((v - lo) / (hi - lo) * (len(_BARS) - 1))] for v in values)


CHARTS_TITLE = "Evolução dos nichos do topo"
NO_HISTORY = "Aparece a partir do 2º snapshot (ou do 2º depois de uma mudança na cobertura da coleta)."


def _charts_note(history: dict, since=None) -> str:
    n = len(_series(history))
    count = f"{n} " if n else ""
    text = (
        f"Usuários 30d por dia dos {count}primeiros nichos da lista de oportunidades. O eixo vertical de cada gráfico começa "
        f"perto do menor valor, não em zero. A API omite ~15% dos Actors em cada dia: um Actor que sumiu num dia mantém o valor "
        f"dos últimos {m.CARRY_DAYS} dias. Nichos formados pelos títulos de hoje, aplicados a todo o histórico."
    )
    if since:
        text += (
            f" O histórico começa em {since}: nesse dia a coleta passou a cobrir um número muito diferente de Actors, "
            "e antes disso os totais não são comparáveis com os de hoje."
        )
    return text


def _series(history: dict) -> list[tuple[str, list[tuple]]]:
    return [(name, pts) for name, pts in history.items() if len(pts) >= 2]


def _score_md() -> list[str]:
    out = ["## Como a nota é calculada", "", SCORE_RULE, "", "| Componente | Pontos | Como mede | Por que entra |", "|---|---|---|---|"]
    out += [f"| {c} | {pts} | {how} | {why} |" for c, pts, how, why in SCORE_PARTS]
    out += ["", "Penalidades (pontos descontados):", ""] + [f"- **{pen}**: {why}" for pen, why in PENALTIES] + [""]
    return out


def _md(cell: Cell) -> str:
    if isinstance(cell, Link):
        return f"[{cell.text}]({cell.url})"
    return cell.replace("|", "\\|").replace("\n", " ")


def render_markdown(result: dict) -> str:
    out = [f"# Radar da Apify Store — {result['meta']['latest']}", "", _intro(result["meta"]), ""]
    for n, table in enumerate(build_tables(result)):
        out += [f"## {table.title}", "", table.note, ""]
        if table.rows:
            out.append("| " + " | ".join(table.headers) + " |")
            out.append("|" + "|".join("---" for _ in table.headers) + "|")
            out += ["| " + " | ".join(_md(c) for c in row) + " |" for row in table.rows]
        else:
            out.append(f"_{table.empty}_")
        out.append("")
        if n == 0:  # right under the opportunities: how the score works, then how the top niches evolved
            out += _score_md()
            out += [f"## {CHARTS_TITLE}", "", _charts_note(result["history"], result["meta"].get("history_since")), ""]
            series = _series(result["history"])
            if series:
                out += ["| Nicho | Início | Hoje | Variação | Evolução |", "|---|---|---|---|---|"]
                for name, pts in series:
                    v = [u for _, u in pts]
                    out.append(f"| {_md(name)} | {_n(v[0])} | {_n(v[-1])} | {_delta(v[-1] / v[0] - 1) if v[0] else '–'} | {sparkline(v)} |")
            else:
                out.append(f"_{NO_HISTORY}_")
            out.append("")
    out += ["## Como ler", ""] + [f"- **{term}**: {text}" for term, text in GLOSSARY] + [""]
    return "\n".join(out)


_NUM = re.compile(r"^(?:US\$ )?[+\-]?[\d.,]+[%×]?$")
_CSS = """
:root{color-scheme:light dark;--bg:#fff;--fg:#1d2330;--mut:#667085;--line:#e4e7ec;--acc:#2a5bd7}
@media (prefers-color-scheme:dark){:root{--bg:#10141c;--fg:#e6e9ef;--mut:#98a2b3;--line:#262d3a;--acc:#7aa2ff}}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px 16px 64px}
h1{font-size:1.6rem;margin:0 0 4px}h2{font-size:1.15rem;margin:32px 0 4px}
p{margin:0 0 8px}p.note,p.intro,.empty{color:var(--mut);font-size:.9rem}
.wrap{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:.88rem;font-variant-numeric:tabular-nums}
th,td{padding:6px 10px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{font-weight:600;color:var(--mut)}th.num,td.num{text-align:right}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
dt{font-weight:600;margin-top:10px}dd{margin:0;color:var(--mut)}
.charts{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:12px;margin-top:8px}
.card{border:1px solid var(--line);border-radius:8px;padding:6px 8px}
.card svg{display:block;width:100%;height:auto}
svg text{fill:var(--fg);font-size:11px}svg text.mut{fill:var(--mut)}svg .t{font-weight:600}
svg .line{fill:none;stroke:var(--acc);stroke-width:2;stroke-linejoin:round}svg .dot{fill:var(--acc)}
td.wrapcell{white-space:normal;min-width:11rem}
"""


def _cell_html(cell: Cell, numeric: bool) -> str:
    if isinstance(cell, Link):
        return f'<td><a href="{html.escape(cell.url, quote=True)}" rel="noopener">{html.escape(cell.text)}</a></td>'
    return f'<td class="num">{html.escape(cell)}</td>' if numeric else f"<td>{html.escape(cell)}</td>"


def _score_html() -> str:
    rows = "".join(
        f'<tr><td>{html.escape(c)}</td><td class="num">{pts}</td><td class="wrapcell">{html.escape(how)}</td>'
        f'<td class="wrapcell">{html.escape(why)}</td></tr>'
        for c, pts, how, why in SCORE_PARTS
    )
    pens = "".join(f"<li><b>{html.escape(pen)}</b>: {html.escape(why)}</li>" for pen, why in PENALTIES)
    return (
        f'<h2>Como a nota é calculada</h2><p class="note">{html.escape(SCORE_RULE)}</p>'
        '<div class="wrap"><table><thead><tr><th>Componente</th><th class="num">Pontos</th><th>Como mede</th>'
        f'<th>Por que entra</th></tr></thead><tbody>{rows}</tbody></table></div>'
        f'<p class="note">Penalidades (pontos descontados):</p><ul class="note">{pens}</ul>'
    )


def render_html(result: dict) -> str:
    meta = result["meta"]
    body = [f"<h1>Radar da Apify Store — {meta['latest']}</h1>", f'<p class="intro">{html.escape(_intro(meta))}</p>']
    for n, table in enumerate(build_tables(result)):
        if n == 1:  # right under the opportunities: how the score works, then how the top niches evolved
            body += [_score_html(), f"<h2>{CHARTS_TITLE}</h2>", f'<p class="note">{html.escape(_charts_note(result["history"], result["meta"].get("history_since")))}</p>']
            series = _series(result["history"])
            if series:
                body.append('<div class="charts">' + "".join(f'<div class="card">{chart_svg(name, pts)}</div>' for name, pts in series) + "</div>")
            else:
                body.append(f'<p class="empty">{NO_HISTORY}</p>')
        body += [f"<h2>{html.escape(table.title)}</h2>", f'<p class="note">{html.escape(table.note)}</p>']
        if not table.rows:
            body.append(f'<p class="empty">{html.escape(table.empty)}</p>')
            continue
        # numeric columns: never the first one (a label, e.g. the niche "1688"), and every cell must look like a number
        nums = {
            i
            for i in range(1, len(table.headers))
            if all(isinstance(r[i], str) and (r[i] in ("", "–") or _NUM.match(r[i])) for r in table.rows)
        }
        head = "".join(f'<th class="num">{html.escape(h)}</th>' if i in nums else f"<th>{html.escape(h)}</th>" for i, h in enumerate(table.headers))
        rows = "".join("<tr>" + "".join(_cell_html(c, i in nums) for i, c in enumerate(row)) + "</tr>" for row in table.rows)
        body.append(f'<div class="wrap"><table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table></div>')
    body.append("<h2>Como ler</h2><dl>" + "".join(f"<dt>{html.escape(t)}</dt><dd>{html.escape(d)}</dd>" for t, d in GLOSSARY) + "</dl>")
    return (
        '<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>Radar da Apify Store — {meta['latest']}</title><style>{_CSS}</style></head>"
        f"<body><main>{''.join(body)}</main></body></html>"
    )
