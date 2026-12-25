"""Standalone, offline-friendly interactive HTML dashboard generator (£0 cost).

Reads ONLY anonymised aggregates from DuckDB (zero raw usernames, zero raw post
text) and writes a single self-contained `.html` file you can open directly in
any browser—no web server or internet connection needed.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .analyze import (
    ACCURACY_NOTE,
    DEFAULT_MIN_USERS,
    SMALL_N_THRESHOLD,
    _compute_dosage_tables,
    _compute_ror_signals,
    _count_product_users,
    _side_effect_filter_label,
    _fmt_ts,
    _external_api_cost,
    _get_extraction_provenance,
    _top_groups,
)
from .config import Settings
from .store import connect_db


def collect_dashboard_payload(
    subreddits: list[str],
    settings: Settings,
    *,
    min_signal_users: int = DEFAULT_MIN_USERS,
    min_dose_users: int = DEFAULT_MIN_USERS,
    max_stack_size: int = 4,
    all_experiences: bool = False,
) -> dict[str, Any]:
    """Build a JSON-serialisable dictionary of anonymised aggregates for the HTML explorer.

    Groups of fewer than `min_signal_users` people are left out, or set to None where the page shows "<5".
    """

    def hide_small(count: int) -> int | None:
        return None if 0 < count < min_signal_users else int(count)

    subs = [s.strip().lower().removeprefix("r/") for s in subreddits]
    conn = connect_db(settings)
    data_by_sub: dict[str, Any] = {}

    try:
        for sub in subs:
            n_posts, n_comments, n_users, min_ts, max_ts = conn.execute(
                """
                SELECT
                    count(*) FILTER (WHERE message_type = 'post'),
                    count(*) FILTER (WHERE message_type = 'comment'),
                    count(DISTINCT author_hash) FILTER (WHERE author_hash != 'DELETED'),
                    min(created_utc),
                    max(created_utc)
                FROM messages_with_context
                WHERE subreddit = ?
                """,
                [sub],
            ).fetchone()

            categories = [
                {"category": c, "unique_users": int(u), "mentions": int(m)}
                for c, u, m in conn.execute(
                    """
                    SELECT category,
                           count(DISTINCT author_hash) FILTER (WHERE author_hash != 'DELETED') AS u,
                           count(*) AS m
                    FROM product_mentions
                    WHERE subreddit = ?
                    GROUP BY category
                    ORDER BY u DESC, m DESC
                    """,
                    [sub],
                ).fetchall()
                if u >= min_signal_users
            ]

            products = [
                {
                    "compound": comp,
                    "category": cat,
                    "unique_users": int(u),
                    "mentions": int(m),
                    "first_hand": hide_small(fh),
                    "direct_pct": int(round(100 * d / m)) if m else 0,
                }
                for comp, cat, u, m, fh, d in conn.execute(
                    """
                    SELECT compound, category,
                           count(DISTINCT author_hash) FILTER (WHERE author_hash != 'DELETED') AS u,
                           count(*) AS m,
                           count(*) FILTER (WHERE experience_type = 'first_hand') AS fh,
                           count(*) FILTER (WHERE match_source = 'direct') AS d
                    FROM product_mentions
                    WHERE subreddit = ?
                    GROUP BY compound, category
                    ORDER BY u DESC, m DESC
                    LIMIT 60
                    """,
                    [sub],
                ).fetchall()
                if u >= min_signal_users
            ]

            stacks = [
                {"a": a, "b": b, "unique_users": int(u), "co_mentions": int(m)}
                for a, b, u, m in conn.execute(
                    """
                    SELECT a.compound, b.compound,
                           count(DISTINCT a.author_hash) FILTER (WHERE a.author_hash != 'DELETED') AS u,
                           count(DISTINCT a.message_id) AS m
                    FROM product_mentions a
                    JOIN product_mentions b
                        ON a.message_id = b.message_id
                        AND a.subreddit = b.subreddit
                        AND a.compound < b.compound
                    WHERE a.subreddit = ?
                      AND a.match_source = 'direct'
                      AND b.match_source = 'direct'
                    GROUP BY a.compound, b.compound
                    ORDER BY u DESC, m DESC
                    LIMIT 40
                    """,
                    [sub],
                ).fetchall()
                if u >= min_signal_users
            ]

            # Regimens (routes & schedules per compound, single-agent messages)
            regimen_rows = conn.execute(
                """
                SELECT compound, author_hash, routes_json, timings_json
                FROM product_mentions
                WHERE subreddit = ? AND author_hash != 'DELETED' AND stack_size = 1
                """,
                [sub],
            ).fetchall()
            routes_map: dict[str, dict[str, set[str]]] = {}
            timings_map: dict[str, dict[str, set[str]]] = {}
            for comp, u_hash, r_json, t_json in regimen_rows:
                for r in json.loads(r_json):
                    routes_map.setdefault(comp, {}).setdefault(r, set()).add(u_hash)
                for t in json.loads(t_json):
                    timings_map.setdefault(comp, {}).setdefault(t, set()).add(u_hash)

            regimens: dict[str, Any] = {}
            for comp in set(routes_map) | set(timings_map):
                regimens[comp] = {
                    "routes": [
                        {"name": k, "users": n}
                        for k, n in _top_groups(routes_map.get(comp, {}), min_signal_users, 5)
                    ],
                    "schedules": [
                        {"name": k, "users": n}
                        for k, n in _top_groups(timings_map.get(comp, {}), min_signal_users, 6)
                    ],
                }

            consensus_list, convergence_list = _compute_dosage_tables(
                conn, sub, first_hand_only=False, min_dose_users=min_dose_users
            )
            consensus = [
                {
                    "compound": c.compound,
                    "unit": c.unit,
                    "users": c.unique_users,
                    "median": round(c.median, 3),
                    "mode": round(c.mode, 3),
                    "p25": round(c.p25, 3),
                    "p75": round(c.p75, 3),
                    "min": round(c.min_dose, 3),
                    "max": round(c.max_dose, 3),
                    "pct_within_25": round(c.pct_within_25, 1),
                    "rel_iqr": round(c.rel_iqr, 2),
                    "verdict": c.consensus_label,
                    "small_n": c.unique_users < SMALL_N_THRESHOLD,
                }
                for c in consensus_list
            ]
            convergence = [
                {
                    "compound": cv.compound,
                    "unit": cv.unit,
                    "early_median": round(cv.early_median, 3),
                    "late_median": round(cv.late_median, 3),
                    "early_spread": round(cv.early_rel_iqr, 2),
                    "late_spread": round(cv.late_rel_iqr, 2),
                    "trend": cv.trend_label,
                    "slices": [
                        {
                            "label": s.label,
                            "users": s.unique_users,
                            "median": round(s.median, 3),
                            "spread": round(s.rel_iqr, 2),
                            "pct_within_25": round(s.pct_within_25, 1),
                        }
                        for s in cv.slices
                    ],
                }
                for cv in convergence_list
            ]

            total_exposed = _count_product_users(conn, sub, max_stack_size=max_stack_size)
            _, signals_raw = _compute_ror_signals(
                conn,
                sub,
                first_hand_only=not all_experiences,
                min_signal_users=min_signal_users,
                max_stack_size=max_stack_size,
            )
            signals = [
                {
                    "compound": s.compound,
                    "symptom": s.symptom,
                    "users": s.users_both,
                    "single_agent": hide_small(s.single_agent_users),
                    "ror": round(s.ror, 2),
                    "raw_ror": round(s.raw_ror, 2),
                    "ci_low": round(s.ci_low, 2),
                    "ci_high": round(s.ci_high, 2),
                    "p_value": round(s.p_value, 4),
                    "fdr_q": round(s.fdr_q, 4),
                    "significant_ci": s.significant_ci,
                    "significant_fdr": s.significant_fdr,
                    "small_n": s.users_both < SMALL_N_THRESHOLD,
                    "small_cell": s.small_cell,
                    "wide_ci": s.wide_ci,
                }
                for s in signals_raw[:60]
            ]

            benefits = [
                {"compound": c, "benefit": sym, "users": int(u)}
                for c, sym, u in conn.execute(
                    """
                    SELECT pm.compound, sm.symptom, count(DISTINCT pm.author_hash) AS u
                    FROM product_mentions pm
                    JOIN symptom_mentions sm
                        ON pm.message_id = sm.message_id AND pm.subreddit = sm.subreddit
                    WHERE pm.subreddit = ?
                      AND pm.author_hash != 'DELETED'
                      AND pm.stack_size <= ?
                      AND (sm.compound IS NULL OR sm.compound = pm.compound)
                      AND sm.polarity = 'benefit'
                      AND sm.negated = FALSE
                    GROUP BY pm.compound, sm.symptom
                    ORDER BY u DESC
                    LIMIT 40
                    """,
                    [sub, max_stack_size],
                ).fetchall()
                if u >= min_signal_users
            ]

            total_doses = conn.execute(
                "SELECT count(*) FROM dose_events WHERE subreddit = ?", [sub]
            ).fetchone()[0]
            provenance = _get_extraction_provenance(conn, sub)

            data_by_sub[sub] = {
                "overview": {
                    "subreddit": sub,
                    "posts": int(n_posts),
                    "comments": int(n_comments),
                    "messages": int(n_posts + n_comments),
                    "distinct_users": int(n_users),
                    "exposed_users": int(total_exposed),
                    "dose_events": int(total_doses),
                    "date_range": f"{_fmt_ts(min_ts)} → {_fmt_ts(max_ts)}",
                },
                "provenance": provenance,
                "categories": categories,
                "products": products,
                "consensus": consensus,
                "convergence": convergence,
                "regimens": regimens,
                "stacks": stacks,
                "signals": signals,
                "benefits": benefits,
            }
        external_cost = _external_api_cost(conn, subs)
    finally:
        conn.close()

    return {
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "subreddits": subs,
        "external_cost": external_cost,
        "accuracy_note": ACCURACY_NOTE,
        "min_group": min_signal_users,
        "signal_filter": _side_effect_filter_label(not all_experiences),
        "data": data_by_sub,
    }


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Reddit Biohacking Research — Interactive Explorer</title>
<style>
  :root {
    --bg: #0f1419; --card: #171e26; --card-alt: #1d2630; --border: #2a3644;
    --text: #e6edf3; --muted: #8b9bb0; --accent: #38bdf8; --accent-soft: rgba(56,189,248,0.14);
    --green: #34d399; --amber: #fbbf24; --red: #f87171; --purple: #a78bfa;
  }
  @media (prefers-color-scheme: light) {
    :root {
      --bg: #f6f8fa; --card: #ffffff; --card-alt: #f0f4f8; --border: #d8e1ea;
      --text: #111827; --muted: #526071; --accent: #0284c7; --accent-soft: rgba(2,132,199,0.10);
      --green: #059669; --amber: #d97706; --red: #dc2626; --purple: #7c3aed;
    }
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: var(--bg); color: var(--text); font-size: 14px; line-height: 1.5; }
  .wrap { max-width: 1240px; margin: 0 auto; padding: 20px 16px 48px; }
  header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
           gap: 12px; padding-bottom: 16px; border-bottom: 1px solid var(--border); margin-bottom: 18px; }
  h1 { margin: 0; font-size: 20px; }
  .subtitle { color: var(--muted); font-size: 13px; margin-top: 3px; }
  .pill-row { display: flex; flex-wrap: wrap; gap: 8px; }
  .btn { background: var(--card); color: var(--text); border: 1px solid var(--border);
         border-radius: 8px; padding: 7px 14px; cursor: pointer; font-size: 13px; font-weight: 600; }
  .btn.active { background: var(--accent); color: #fff; border-color: var(--accent); }
  .tabs { display: flex; gap: 6px; overflow-x: auto; border-bottom: 1px solid var(--border);
          margin-bottom: 18px; padding-bottom: 8px; }
  .tab { background: transparent; border: 1px solid transparent; color: var(--muted);
         padding: 7px 14px; border-radius: 8px; cursor: pointer; font-weight: 600; white-space: nowrap; }
  .tab.active { background: var(--accent-soft); color: var(--accent); border-color: var(--accent); }
  .grid-kpi { display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 12px; margin-bottom: 18px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }
  .kpi-label { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; }
  .kpi-val { font-size: 22px; font-weight: 700; margin-top: 4px; font-variant-numeric: tabular-nums; }
  .kpi-sub { color: var(--muted); font-size: 12px; margin-top: 2px; }
  .two-col { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 16px; margin-bottom: 18px; }
  .controls { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 14px; }
  input[type="search"], select { background: var(--card); color: var(--text); border: 1px solid var(--border);
         border-radius: 8px; padding: 7px 12px; font-size: 13px; min-width: 200px; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { padding: 8px 10px; border-bottom: 1px solid var(--border); text-align: left; }
  th { color: var(--muted); font-size: 12px; font-weight: 600; background: var(--card-alt); position: sticky; top: 0; }
  tr.clickable:hover { background: var(--accent-soft); cursor: pointer; }
  .num { text-align: right; font-variant-numeric: tabular-nums; }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; }
  .b-green { background: rgba(52,211,153,0.16); color: var(--green); }
  .b-amber { background: rgba(251,191,36,0.16); color: var(--amber); }
  .b-red { background: rgba(248,113,113,0.16); color: var(--red); }
  .b-blue { background: var(--accent-soft); color: var(--accent); }
  .b-purple { background: rgba(167,139,250,0.16); color: var(--purple); }
  .bar-bg { background: var(--card-alt); border-radius: 6px; height: 10px; width: 100%; overflow: hidden; }
  .bar-fill { height: 100%; border-radius: 6px; background: var(--accent); }
  .iqr-track { position: relative; height: 16px; background: var(--card-alt); border-radius: 8px; min-width: 120px; }
  .iqr-box { position: absolute; top: 3px; height: 10px; background: var(--accent); border-radius: 4px; opacity: 0.75; }
  .iqr-med { position: absolute; top: 1px; width: 3px; height: 14px; background: var(--green); border-radius: 2px; }
  .detail-box { border: 1px solid var(--accent); background: var(--card); border-radius: 12px; padding: 16px; margin-bottom: 18px; }
  .scroll-x { overflow-x: auto; }
  .note { color: var(--muted); font-size: 12px; margin-top: 8px; }
  code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Reddit Biohacking Research — Interactive Explorer</h1>
      <div class="subtitle" id="metaLine">Loading anonymised aggregates…</div>
    </div>
    <div class="pill-row" id="subSwitcher"></div>
  </header>
  <p class="note" id="accuracyNote" style="color: var(--text); font-size: 14px;"></p>

  <div class="grid-kpi" id="kpiRow"></div>

  <div class="tabs" id="tabRow">
    <button class="tab active" data-tab="overview">Overview &amp; Categories</button>
    <button class="tab" data-tab="consensus">Dosage Consensus &amp; Convergence</button>
    <button class="tab" data-tab="signals">Side-Effect Signals (ROR)</button>
    <button class="tab" data-tab="stacks">Stacks &amp; Regimens</button>
    <button class="tab" data-tab="compare">Compare Subreddits</button>
  </div>

  <div id="productDetail"></div>
  <main id="mainView"></main>
</div>

<script>
const PAYLOAD = __PAYLOAD_JSON__;

let activeSub = PAYLOAD.subreddits[0];
let activeTab = "overview";
let selectedCompound = null;
let searchQuery = "";
let categoryFilter = "all";
let singleAgentOnly = false;

function esc(s) {
  return String(s).replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}
// Counts covering fewer than PAYLOAD.min_group people arrive as null
function people(n) { return n == null ? `&lt;${PAYLOAD.min_group}` : n.toLocaleString(); }
function verdictBadge(v) {
  if (v.includes("Tight") || v.includes("Stable") || v.includes("Converging")) return `<span class="badge b-green">${esc(v)}</span>`;
  if (v.includes("Banded") || v.includes("Fluctuating")) return `<span class="badge b-amber">${esc(v)}</span>`;
  return `<span class="badge b-red">${esc(v)}</span>`;
}
function signalFlags(s) {
  const tags = [];
  if (!s.significant_ci) tags.push('<span class="badge" style="background:var(--card-alt);color:var(--muted)">not sig. (CI≤1)</span>');
  else if (s.significant_fdr) tags.push('<span class="badge b-red">FDR sig.</span>');
  else tags.push('<span class="badge b-amber">CI&gt;1 (FDR n.s.)</span>');
  if (s.small_n) tags.push('<span class="badge b-amber">small n</span>');
  else if (s.small_cell) tags.push('<span class="badge b-amber">small cell</span>');
  if (s.wide_ci) tags.push('<span class="badge b-amber">wide CI</span>');
  return tags.join(" ");
}
function renderHeader() {
  const cur = PAYLOAD.data[activeSub];
  const prov = cur.provenance || {dose_rule: 0, dose_llm: 0, symptom_rule: 0, symptom_llm: 0};
  const provLabel = (prov.dose_llm > 0 || prov.symptom_llm > 0)
    ? `Mixed rule/LLM (symptom: ${prov.symptom_rule} rule, ${prov.symptom_llm} LLM)`
    : `Stage-A rules only`;
  document.getElementById("metaLine").textContent =
    `Generated ${PAYLOAD.generated_utc} · Window: ${cur.overview.date_range} · Source: ${provLabel} · External Cost: ${PAYLOAD.external_cost} · Aggregates only`;
  document.getElementById("accuracyNote").textContent =
    `These are self-reported Reddit posts, not medical advice. Accuracy: ${PAYLOAD.accuracy_note} Figures covering fewer than ${PAYLOAD.min_group} people are left out or shown as <${PAYLOAD.min_group}.`;
  const sw = document.getElementById("subSwitcher");
  sw.innerHTML = PAYLOAD.subreddits.map(s =>
    `<button class="btn ${s === activeSub ? 'active' : ''}" onclick="setSub('${esc(s)}')">r/${esc(s)}</button>`
  ).join("");

  const ov = cur.overview;
  document.getElementById("kpiRow").innerHTML = [
    ["Usable Messages", ov.messages.toLocaleString(), `${ov.posts.toLocaleString()} posts · ${ov.comments.toLocaleString()} comments`],
    ["Distinct Users", ov.distinct_users.toLocaleString(), `${ov.exposed_users.toLocaleString()} discussing tracked items`],
    ["Normalised Doses", ov.dose_events.toLocaleString(), `${cur.consensus.length} compounds with consensus stats`],
    ["Side-Effect Signals", cur.signals.length.toLocaleString(), `User-deduplicated ROR (stack ≤ 4), ${PAYLOAD.signal_filter}`],
    ["External API Spend", PAYLOAD.external_cost.split(" (")[0], PAYLOAD.external_cost.startsWith("Paid") ? PAYLOAD.external_cost.slice(6, -1) : "Arctic Shift + local DuckDB"]
  ].map(([l, v, sub]) => `
    <div class="card">
      <div class="kpi-label">${esc(l)}</div>
      <div class="kpi-val">${esc(v)}</div>
      <div class="kpi-sub">${esc(sub)}</div>
    </div>
  `).join("");
}

function renderProductDetail() {
  const host = document.getElementById("productDetail");
  if (!selectedCompound) { host.innerHTML = ""; return; }
  const cur = PAYLOAD.data[activeSub];
  const prod = cur.products.find(p => p.compound === selectedCompound);
  const cons = cur.consensus.find(c => c.compound === selectedCompound);
  const conv = cur.convergence.find(c => c.compound === selectedCompound);
  const reg = cur.regimens[selectedCompound];
  const sigs = cur.signals.filter(s => s.compound === selectedCompound);
  const bens = cur.benefits.filter(b => b.compound === selectedCompound);
  const stks = cur.stacks.filter(s => s.a === selectedCompound || s.b === selectedCompound).slice(0, 8);

  const convHtml = conv ? `
    <div style="margin-top:10px">
      <strong>Convergence Over Time:</strong> ${verdictBadge(conv.trend)}
      <div class="note">Spread ${conv.early_spread} → ${conv.late_spread} · Median ${conv.early_median} → ${conv.late_median} ${esc(conv.unit)}</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:8px">
        ${conv.slices.map(sl => `
          <div class="card" style="padding:8px 10px;min-width:120px">
            <div class="kpi-label">${esc(sl.label)}</div>
            <div><strong>${sl.median} ${esc(conv.unit)}</strong></div>
            <div class="kpi-sub">spread ${sl.spread} · n=${sl.users}</div>
          </div>`).join("")}
      </div>
    </div>` : `<div class="note">Not enough multi-bucket dose volume for time convergence in this pilot window yet.</div>`;

  host.innerHTML = `
    <div class="detail-box">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap">
        <div>
          <span class="badge b-blue">${esc(prod ? prod.category : 'compound')}</span>
          <strong style="font-size:18px;margin-left:8px">${esc(selectedCompound)}</strong>
          <span class="note" style="margin-left:8px">in r/${esc(activeSub)} · ${prod ? people(prod.unique_users) + " unique users · " + people(prod.first_hand) + " first-hand" : "not among the products listed"}</span>
        </div>
        <button class="btn" onclick="clearSelection()">Close Detail ✕</button>
      </div>
      <div class="two-col" style="margin-top:14px;margin-bottom:0">
        <div>
          <h3 style="margin:0 0 8px;font-size:14px">Dosage Consensus &amp; Regimen</h3>
          ${cons ? `
            <div>Median: <strong>${cons.median} ${esc(cons.unit)}</strong> · Mode: <strong>${cons.mode}</strong> · IQR: ${cons.p25}–${cons.p75} (Range ${cons.min}–${cons.max})</div>
            <div style="margin-top:6px">${verdictBadge(cons.verdict)} <span class="note">Spread=${cons.rel_iqr} · ${cons.pct_within_25}% within ±25% (n=${cons.users})</span></div>
          ` : `<div class="note">Below minimum unique-user threshold for a normalised numeric dose.</div>`}
          ${convHtml}
          <div style="margin-top:10px">
            <strong>Routes:</strong> ${reg && reg.routes.length ? reg.routes.map(r => `<span class="badge b-purple">${esc(r.name)} (${r.users})</span>`).join(" ") : '<span class="note">—</span>'}
          </div>
          <div style="margin-top:6px">
            <strong>Schedules:</strong> ${reg && reg.schedules.length ? reg.schedules.map(t => `<span class="badge b-blue">${esc(t.name)} (${t.users})</span>`).join(" ") : '<span class="note">—</span>'}
          </div>
        </div>
        <div>
          <h3 style="margin:0 0 8px;font-size:14px">Side-Effect Signals, Benefits &amp; Common Stacks</h3>
          ${sigs.length ? `<table><thead><tr><th>Side Effect</th><th class="num">Users</th><th class="num">Single</th><th class="num">ROR</th></tr></thead><tbody>
            ${sigs.map(s => `<tr><td><code>${esc(s.symptom)}</code></td><td class="num">${s.users}</td><td class="num">${people(s.single_agent)}</td><td class="num"><strong>${s.ror}</strong></td></tr>`).join("")}
          </tbody></table>` : `<div class="note">No side-effect signals above threshold.</div>`}
          <div style="margin-top:10px">
            <strong>Perceived Benefits:</strong> ${bens.length ? bens.map(b => `<span class="badge b-green">${esc(b.benefit)} (${b.users})</span>`).join(" ") : '<span class="note">—</span>'}
          </div>
          <div style="margin-top:8px">
            <strong>Stacked With:</strong> ${stks.length ? stks.map(s => {
              const other = s.a === selectedCompound ? s.b : s.a;
              return `<button class="btn" style="padding:3px 8px;font-size:12px;margin:2px" onclick="selectCompound('${esc(other)}')">${esc(other)} (${s.unique_users})</button>`;
            }).join("") : '<span class="note">—</span>'}
          </div>
        </div>
      </div>
    </div>
  `;
}

function renderMain() {
  const el = document.getElementById("mainView");
  const cur = PAYLOAD.data[activeSub];

  if (activeTab === "overview") {
    const cats = cur.categories;
    const maxCat = Math.max(1, ...cats.map(c => c.unique_users));
    const filtered = cur.products.filter(p =>
      (categoryFilter === "all" || p.category === categoryFilter) &&
      (!searchQuery || p.compound.includes(searchQuery.toLowerCase()))
    );
    el.innerHTML = `
      <div class="two-col">
        <div class="card">
          <h2 style="margin:0 0 12px;font-size:16px">Category Mix — r/${esc(activeSub)}</h2>
          ${cats.slice(0, 14).map(c => `
            <div style="margin-bottom:9px">
              <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:3px">
                <code>${esc(c.category)}</code><span><strong>${c.unique_users}</strong> users (${c.mentions} mentions)</span>
              </div>
              <div class="bar-bg"><div class="bar-fill" style="width:${Math.max(2, Math.round(100 * c.unique_users / maxCat))}%"></div></div>
            </div>`).join("")}
        </div>
        <div class="card">
          <h2 style="margin:0 0 10px;font-size:16px">Product Explorer (Click any row for details)</h2>
          <div class="controls">
            <input type="search" placeholder="Search peptide or supplement…" value="${esc(searchQuery)}" oninput="onSearch(this.value)" />
            <select onchange="onCat(this.value)">
              <option value="all">All categories</option>
              ${cats.map(c => `<option value="${esc(c.category)}" ${categoryFilter===c.category?'selected':''}>${esc(c.category)}</option>`).join("")}
            </select>
          </div>
          <div class="scroll-x" style="max-height:460px;overflow-y:auto">
            <table>
              <thead><tr><th>Product</th><th>Category</th><th class="num">Users</th><th class="num">First-Hand</th><th class="num">Direct %</th></tr></thead>
              <tbody>
                ${filtered.map(p => `
                  <tr class="clickable" onclick="selectCompound('${esc(p.compound)}')">
                    <td><code><strong>${esc(p.compound)}</strong></code></td>
                    <td><span class="badge b-blue">${esc(p.category)}</span></td>
                    <td class="num">${p.unique_users}</td>
                    <td class="num">${people(p.first_hand)}</td>
                    <td class="num">${p.direct_pct}%</td>
                  </tr>`).join("")}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    `;
  } else if (activeTab === "consensus") {
    el.innerHTML = `
      <div class="card" style="margin-bottom:16px">
        <h2 style="margin:0 0 8px;font-size:16px">Dosage Consensus — r/${esc(activeSub)}</h2>
        <div class="note" style="margin-bottom:12px">Click any product to inspect convergence slices, regimens, and side effects. Spread = IQR / Median (≤0.35 Tight · 0.35–0.80 Banded · &gt;0.80 Wild West).</div>
        <div class="scroll-x">
          <table>
            <thead><tr><th>Product</th><th>Unit</th><th class="num">Users</th><th class="num">Median</th><th class="num">Mode</th><th>IQR Band (Visual)</th><th class="num">±25%</th><th class="num">Spread</th><th>Verdict</th></tr></thead>
            <tbody>
              ${cur.consensus.map(c => {
                const span = Math.max(0.0001, c.max - c.min);
                const left = Math.max(0, Math.min(100, ((c.p25 - c.min) / span) * 100));
                const width = Math.max(4, Math.min(100 - left, ((c.p75 - c.p25) / span) * 100));
                const med = Math.max(0, Math.min(98, ((c.median - c.min) / span) * 100));
                return `<tr class="clickable" onclick="selectCompound('${esc(c.compound)}')">
                  <td><code><strong>${esc(c.compound)}</strong></code></td>
                  <td><code>${esc(c.unit)}</code></td>
                  <td class="num">${c.users}${c.small_n ? ' <span class="badge b-amber" title="Small sample (n < 10)">small n</span>' : ''}</td>
                  <td class="num"><strong>${c.median}</strong></td>
                  <td class="num">${c.mode}</td>
                  <td>
                    <div class="iqr-track" title="Range ${c.min}–${c.max}, IQR ${c.p25}–${c.p75}, Median ${c.median}">
                      <div class="iqr-box" style="left:${left}%;width:${width}%"></div>
                      <div class="iqr-med" style="left:${med}%"></div>
                    </div>
                    <div class="note" style="margin-top:2px">${c.p25}–${c.p75} (min ${c.min}, max ${c.max})</div>
                  </td>
                  <td class="num">${c.pct_within_25}%</td>
                  <td class="num">${c.rel_iqr}</td>
                  <td>${verdictBadge(c.verdict)}</td>
                </tr>`;
              }).join("")}
            </tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <h2 style="margin:0 0 8px;font-size:16px">Convergence Upon Consensus Over Time</h2>
        <div class="scroll-x">
          ${cur.convergence.length ? `<table>
            <thead><tr><th>Product</th><th>Unit</th><th>Early → Late Median</th><th>Early → Late Spread</th><th>Trend</th><th>Chronological Slices</th></tr></thead>
            <tbody>
              ${cur.convergence.map(cv => `<tr class="clickable" onclick="selectCompound('${esc(cv.compound)}')">
                <td><code><strong>${esc(cv.compound)}</strong></code></td>
                <td><code>${esc(cv.unit)}</code></td>
                <td>${cv.early_median} → <strong>${cv.late_median}</strong></td>
                <td>${cv.early_spread} → <strong>${cv.late_spread}</strong></td>
                <td>${verdictBadge(cv.trend)}</td>
                <td>${cv.slices.map(s => `<span class="badge b-blue" style="margin:2px">${esc(s.label)}: ${s.median} (sp=${s.spread}, n=${s.users})</span>`).join(" → ")}</td>
              </tr>`).join("")}
            </tbody>
          </table>` : `<div class="note">Not enough multi-bucket dose volume in this pilot window yet.</div>`}
        </div>
      </div>
    `;
  } else if (activeTab === "signals") {
    const filtered = cur.signals.filter(s =>
      (!singleAgentOnly || s.single_agent >= PAYLOAD.min_group) &&
      (!searchQuery || s.compound.includes(searchQuery.toLowerCase()) || s.symptom.includes(searchQuery.toLowerCase()))
    );
    el.innerHTML = `
      <div class="card">
        <h2 style="margin:0 0 8px;font-size:16px">Side-Effect Signal Detection (User-Deduplicated ROR, stack ≤ 4, ${esc(PAYLOAD.signal_filter)})</h2>
        <div class="controls">
          <input type="search" placeholder="Filter product or symptom…" value="${esc(searchQuery)}" oninput="onSearch(this.value)" />
          <label style="font-size:13px;display:flex;align-items:center;gap:6px;cursor:pointer">
            <input type="checkbox" ${singleAgentOnly ? 'checked' : ''} onchange="onSingleOnly(this.checked)" />
            Require ≥ ${PAYLOAD.min_group} single-agent users (reduces stack confounding)
          </label>
        </div>
        <div class="scroll-x">
          <table>
            <thead><tr><th>Product</th><th>Side Effect</th><th class="num">Unique Users</th><th class="num">Single-Agent</th><th class="num">ROR</th><th>95% CI</th><th class="num">Raw ROR</th><th class="num">FDR q</th><th>Flags</th></tr></thead>
            <tbody>
              ${filtered.map(s => `<tr class="clickable" onclick="selectCompound('${esc(s.compound)}')">
                <td><code><strong>${esc(s.compound)}</strong></code></td>
                <td><code>${esc(s.symptom)}</code></td>
                <td class="num">${s.users}</td>
                <td class="num">${people(s.single_agent)}</td>
                <td class="num"><strong style="color:${s.significant_fdr ? 'var(--red)' : (s.significant_ci ? 'var(--amber)' : 'var(--muted)')}">${s.ror}</strong></td>
                <td>${s.ci_low} – ${s.ci_high}</td>
                <td class="num">${s.raw_ror}</td>
                <td class="num">${s.fdr_q}</td>
                <td>${signalFlags(s)}</td>
              </tr>`).join("")}
            </tbody>
          </table>
        </div>
        <div class="note">User-level 2×2 table over all non-deleted corpus users, split into bands of users with similar message counts so frequent posters do not create false links. ROR is the pooled Mantel–Haenszel estimate (Raw ROR is without the split), with two-sided stratified exact p-values and Benjamini–Hochberg FDR correction across all tested pairs. Rows with CI lower bound ≤ 1.0 are flagged as not significant. Run Local Qwen Stage B for causal separation of confounding by indication.</div>
      </div>
    `;
  } else if (activeTab === "stacks") {
    const regEntries = cur.products.slice(0, 25).filter(p => cur.regimens[p.compound]);
    el.innerHTML = `
      <div class="two-col">
        <div class="card">
          <h2 style="margin:0 0 10px;font-size:16px">Top Co-Mentioned Stacks — r/${esc(activeSub)}</h2>
          <div class="scroll-x">
            <table>
              <thead><tr><th>Product A</th><th>Product B</th><th class="num">Users</th><th class="num">Messages</th></tr></thead>
              <tbody>
                ${cur.stacks.slice(0, 25).map(s => `<tr>
                  <td><code class="clickable" onclick="selectCompound('${esc(s.a)}')"><strong>${esc(s.a)}</strong></code></td>
                  <td><code class="clickable" onclick="selectCompound('${esc(s.b)}')"><strong>${esc(s.b)}</strong></code></td>
                  <td class="num">${s.unique_users}</td>
                  <td class="num">${s.co_mentions}</td>
                </tr>`).join("")}
              </tbody>
            </table>
          </div>
        </div>
        <div class="card">
          <h2 style="margin:0 0 10px;font-size:16px">Regimen Patterns (Routes &amp; Schedules)</h2>
          <div class="scroll-x">
            <table>
              <thead><tr><th>Product</th><th>Routes</th><th>Schedules &amp; Timing</th></tr></thead>
              <tbody>
                ${regEntries.map(p => {
                  const r = cur.regimens[p.compound];
                  return `<tr class="clickable" onclick="selectCompound('${esc(p.compound)}')">
                    <td><code><strong>${esc(p.compound)}</strong></code></td>
                    <td>${r.routes.map(x => `<span class="badge b-purple">${esc(x.name)} (${x.users})</span>`).join(" ") || "—"}</td>
                    <td>${r.schedules.map(x => `<span class="badge b-blue">${esc(x.name)} (${x.users})</span>`).join(" ") || "—"}</td>
                  </tr>`;
                }).join("")}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    `;
  } else if (activeTab === "compare") {
    const subs = PAYLOAD.subreddits;
    const allCats = Array.from(new Set(subs.flatMap(s => PAYLOAD.data[s].categories.map(c => c.category))));
    allCats.sort((a, b) => {
      const sa = subs.reduce((acc, s) => acc + ((PAYLOAD.data[s].categories.find(x => x.category === a) || {unique_users:0}).unique_users), 0);
      const sb = subs.reduce((acc, s) => acc + ((PAYLOAD.data[s].categories.find(x => x.category === b) || {unique_users:0}).unique_users), 0);
      return sb - sa;
    });
    const sharedConsensus = Array.from(new Set(subs.flatMap(s => PAYLOAD.data[s].consensus.map(c => c.compound))))
      .filter(comp => subs.filter(s => PAYLOAD.data[s].consensus.some(c => c.compound === comp)).length >= 2);

    el.innerHTML = `
      <div class="card" style="margin-bottom:16px">
        <h2 style="margin:0 0 10px;font-size:16px">Community Focus Comparison (Unique Users by Category)</h2>
        <div class="scroll-x">
          <table>
            <thead><tr><th>Category</th>${subs.map(s => `<th class="num">r/${esc(s)}</th>`).join("")}</tr></thead>
            <tbody>
              ${allCats.slice(0, 18).map(cat => `<tr>
                <td><code>${esc(cat)}</code></td>
                ${subs.map(s => {
                  const found = PAYLOAD.data[s].categories.find(x => x.category === cat);
                  return `<td class="num">${people(found ? found.unique_users : null)}</td>`;
                }).join("")}
              </tr>`).join("")}
            </tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <h2 style="margin:0 0 10px;font-size:16px">Shared Product Dosage Consensus Comparison</h2>
        <div class="scroll-x">
          ${sharedConsensus.length ? `<table>
            <thead><tr><th>Product</th>${subs.map(s => `<th>r/${esc(s)}</th>`).join("")}</tr></thead>
            <tbody>
              ${sharedConsensus.map(comp => `<tr>
                <td><code><strong>${esc(comp)}</strong></code></td>
                ${subs.map(s => {
                  const c = PAYLOAD.data[s].consensus.find(x => x.compound === comp);
                  return `<td>${c ? `<strong>${c.median} ${esc(c.unit)}</strong> (IQR ${c.p25}–${c.p75}, n=${c.users}${c.small_n ? ', small n' : ''}) ${verdictBadge(c.verdict)}` : "—"}</td>`;
                }).join("")}
              </tr>`).join("")}
            </tbody>
          </table>` : `<div class="note">No shared dosage consensus products across subreddits yet.</div>`}
        </div>
      </div>
    `;
  }
}

function setSub(s) { activeSub = s; selectedCompound = null; renderAll(); }
function selectCompound(c) { selectedCompound = c; renderProductDetail(); window.scrollTo({top: 0, behavior: "smooth"}); }
function clearSelection() { selectedCompound = null; renderProductDetail(); }
function onSearch(v) { searchQuery = v; renderMain(); }
function onCat(v) { categoryFilter = v; renderMain(); }
function onSingleOnly(v) { singleAgentOnly = v; renderMain(); }

document.getElementById("tabRow").addEventListener("click", (e) => {
  const btn = e.target.closest(".tab");
  if (!btn) return;
  activeTab = btn.dataset.tab;
  document.querySelectorAll(".tab").forEach(t => t.classList.toggle("active", t === btn));
  renderMain();
});

function renderAll() { renderHeader(); renderProductDetail(); renderMain(); }
renderAll();
</script>
</body>
</html>
"""


def generate_dashboard_html(
    subreddits: list[str],
    settings: Settings,
    *,
    output_path: Path | None = None,
    min_signal_users: int = DEFAULT_MIN_USERS,
    min_dose_users: int = DEFAULT_MIN_USERS,
    max_stack_size: int = 4,
    all_experiences: bool = False,
) -> Path:
    """Render a standalone, offline-capable interactive HTML dashboard from DuckDB aggregates."""
    payload = collect_dashboard_payload(
        subreddits,
        settings,
        min_signal_users=min_signal_users,
        min_dose_users=min_dose_users,
        max_stack_size=max_stack_size,
        all_experiences=all_experiences,
    )
    out = output_path or (settings.reports_dir / "dashboard.html")
    out.parent.mkdir(parents=True, exist_ok=True)
    # Safely escape `</` inside embedded JSON so it can never break the <script> tag
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html = HTML_TEMPLATE.replace("__PAYLOAD_JSON__", safe_json)
    out.write_text(html, encoding="utf-8")
    return out
