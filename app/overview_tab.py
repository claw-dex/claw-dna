"""Tab: Overview — suggestions, goal performance, evolution balance, health.

Every number on this page is read pre-computed from the local DuckDB metrics
store (see ``scripts/metrics_db.py`` and ``app/data/metrics.py``). This module is
pure presentation: it formats and renders, it never aggregates.

Sections: live health strip · Today at a Glance · Suggestions | Evolution
Balance · Goal Performance · Cycle Velocity · Recent Improvements (with an
HTMX "show last N" selector at ``overview/improvements``).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fasthtml.common import Div, Form, Span, Style

from app import ui
from app.data.metrics import (
    is_available,
    load_balance_metrics,
    load_day_glance,
    load_goal_metrics,
    load_health,
    load_improvements,
    load_suggestions,
    load_velocity_metrics,
)
from app.shared import heartbeat_freshness

# Category → semantic tone (colour comes from the design-system CSS vars)
_CATEGORY_TONES = {
    "capability": "info",
    "observability": "accent",
    "reliability": "success",
    "efficiency": "warning",
    "prompt_evolution": "danger",
    "memory_consolidation": "accent",
    "deep_sleep": "info",
}
_CATEGORY_ICONS = {
    "capability": "⚡",
    "observability": "👁️",
    "reliability": "🛡️",
    "efficiency": "⏩",
    "prompt_evolution": "✏️",
    "memory_consolidation": "🧠",
    "deep_sleep": "💤",
}
_TYPE_ICONS = {
    "bootstrap": "🌱",
    "evolve": "🧬",
    "goal": "🎯",
    "self-heal": "🔧",
    "dream": "💤",
}
# Cycle type → chart colour token
_TYPE_COLORS = {
    "evolve": "--success",
    "goal": "--info",
    "bootstrap": "--warning",
    "self-heal": "--danger",
    "dream": "--accent",
}
_STATUS_ICONS = {
    "idle": "🟡",
    "running": "🟢",
    "healing": "🔴",
    "bootstrapping": "🔵",
    "awaiting_first_heartbeat": "⚪",
}
_IMPROVEMENT_OPTIONS = [5, 10, 20, 50]

_CSS = Style("""
#ov-root .ov-today-list { max-height: 280px; overflow-y: auto; border: 1px solid var(--border);
  border-radius: var(--radius-sm); padding: 6px 10px; font-family: var(--mono); }
#ov-root .ov-today-row { display: flex; align-items: flex-start; gap: 6px; padding: 5px 0;
  border-bottom: 1px solid var(--border); }
#ov-root .ov-today-row:last-child { border-bottom: none; }
#ov-root .ov-time { color: var(--faint); font-size: 11px; min-width: 36px; padding-top: 2px; }
#ov-root .ov-icons { font-size: 14px; }
#ov-root .ov-title { font-size: 12px; font-weight: 600; margin-right: 4px; }
#ov-root .ov-dur { color: var(--muted); font-size: 11px; margin-left: 4px; }
#ov-root .ov-summary { color: var(--text-2); font-size: 11px; margin-top: 1px; white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis; }
#ov-root .ov-chips { margin-top: 6px; display: flex; flex-wrap: wrap; gap: 4px; }
#ov-root .ov-imp-head { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-bottom: 4px; }
#ov-root .ov-imp-meta { color: var(--muted); font-size: 12px; margin-left: auto; }
""")


def _status_icon(status):
    return _STATUS_ICONS.get(status, "⚪")


def _cat_label(cat: str) -> str:
    return cat.replace("_", " ")


def _cat_pill(cat: str, count=None):
    text = f"{_CATEGORY_ICONS.get(cat, '•')} {_cat_label(cat)}"
    if count is not None:
        text += f" {count}"
    return ui.pill(text, _CATEGORY_TONES.get(cat, "neutral"))


def _short_dur(seconds) -> str:
    """Compact duration label: '45s', '3m20s', '1h 5m'."""
    if not seconds:
        return ""
    secs = int(seconds)
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m{secs % 60:02d}s"
    return f"{secs // 3600}h {(secs % 3600) // 60}m"


def _long_dur(seconds) -> str:
    """Duration for metric cards: '45s', '3m 20s', '1h 5m'."""
    secs = int(seconds or 0)
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m {secs % 60}s"
    return f"{secs // 3600}h {(secs % 3600) // 60}m"


def _num(cycle: dict):
    n = cycle.get("cycle_number")
    return "?" if n is None else n


# ── Health strip ──────────────────────────────────────────────────────────
def _health_strip():
    health = load_health()
    hb_age, hb_icon = heartbeat_freshness(health["last_heartbeat"])
    status = health["agent_status"]
    errors = health["errors_24h"]
    out = [
        ui.kpis(
            ui.metric("Agent Status", f"{_status_icon(status)} {status}"),
            ui.metric("Heartbeat", f"{hb_icon} {hb_age}"),
            ui.metric("Cycle #", health["cycle_number"]),
            ui.metric("Active Goals", health["active_goals"]),
            ui.metric("Tab Errors (24h)", f"🔴 {errors}" if errors else "🟢 0"),
        )
    ]
    if errors:
        affected = ", ".join(str(t) for t in health["error_tabs"]) or "?"
        out.append(
            ui.warning(
                f"**{errors} tab error(s)** in last 24h — affected: "
                f"{affected}. See ⚙️ System tab."
            )
        )
    if health["inbox_count"]:
        out.append(
            ui.info(
                f"**{health['inbox_count']} message(s)** in inbox — agent will "
                "process on next heartbeat."
            )
        )
    return Div(*out)


# ── Today at a Glance ─────────────────────────────────────────────────────
def _timeline_row(c: dict):
    ctype = c.get("cycle_type") or "?"
    cat = c.get("cycle_category") or ""
    status = c.get("cycle_status") or ""
    summary = c.get("summary") or ""
    status_icon = {"completed": "✅", "failed": "❌", "in_progress": "🔄"}.get(
        status, "⏳"
    )
    return Div(
        Span(str(c.get("start_ts") or "")[11:16], cls="ov-time"),
        Span(f"{status_icon}{_TYPE_ICONS.get(ctype, '•')}", cls="ov-icons"),
        Div(
            Span(f"#{_num(c)} {ctype}", cls="ov-title"),
            ui.pill(status.replace("_", " ") or "?", ui.status_tone(status)),
            _cat_pill(cat) if cat else "",
            Span(_short_dur(c.get("duration_seconds")), cls="ov-dur"),
            Div(summary[:90], cls="ov-summary", title=summary[:300]),
            cls="grow",
        ),
        cls="ov-today-row",
    )


def _today_glance(now_utc):
    today = now_utc.strftime("%Y-%m-%d")
    day = load_day_glance(today, (now_utc - timedelta(days=1)).strftime("%Y-%m-%d"))
    completed, prev = day["cycles_completed"], day["prev_completed"]
    evolve = day["evolve_cycles"]
    cats = sorted(day["categories"].items(), key=lambda x: -x[1])
    cat_list = ", ".join(
        f"{_CATEGORY_ICONS.get(c, '•')} {_cat_label(c)}" for c, _ in cats
    )
    body = [
        ui.kpis(
            ui.metric(
                "Cycles Today",
                completed,
                delta=f"{completed - prev:+d} vs yesterday" if prev else None,
            ),
            ui.metric("Time Active Today", _long_dur(day["active_seconds"])),
            ui.metric(
                "Goals Run",
                day["goal_cycles"],
                delta=f"{evolve} evolve" if evolve else None,
            ),
            ui.metric(
                "Categories",
                day["category_count"],
                help=cat_list or "No categories today",
            ),
        )
    ]
    if day["timeline"]:
        body.append(
            Div(*[_timeline_row(c) for c in day["timeline"]], cls="ov-today-list")
        )
        if cats:
            body.append(Div(*[_cat_pill(c, n) for c, n in cats], cls="ov-chips"))
    else:
        body.append(ui.info("No cycles yet today — agent starts fresh each heartbeat."))
    return ui.section(
        "Today at a Glance", *body, caption=f"Activity summary for {today} (UTC)"
    )


# ── Suggestions / Evolution balance ───────────────────────────────────────
def _suggestions():
    suggestions = load_suggestions()
    out = []
    if not suggestions:
        out.append(ui.success("No suggestions — agent is on track!"))
    for s in suggestions:
        priority = s.get("priority", "low")
        icon = {"high": "🔴", "medium": "🟡", "low": "🟢"}.get(priority, "⚪")
        out.append(
            ui.expander(
                f"{icon} {str(s.get('action') or '')[:70]}",
                ui.caption(
                    f"**Priority:** {priority} | **Category:** "
                    f"{s.get('category') or ''}"
                ),
                ui.md(s.get("reason")),
            )
        )
    return ui.section("Suggestions", *out)


_SCORE_PARTS = (
    ("base_need", "need"),
    ("recency_boost", "recency"),
    ("goal_alignment", "goals"),
    ("roi_bonus", "roi"),
)


def _evolution_balance():
    balance = load_balance_metrics()
    total = balance["total_evolve_cycles"]
    focus = balance["suggestion"]
    out = []
    if balance["has_weights"]:
        # Dynamic weights — score-based bars with their signal breakdown
        max_score = balance["max_score"]
        for row in balance["rows"]:
            cat, score = row["category"], row["score"] or 0
            out.append(
                ui.progress(
                    max(0.0, min(1.0, score / max_score)) if max_score > 0 else 0,
                    text=f"{_CATEGORY_ICONS.get(cat, '')} "
                    f"{_cat_label(cat).title()}{' ★' if row['is_suggested'] else ''}: "
                    f"score {score:g} ({row['all_time_count']} cycles)",
                )
            )
            parts = [
                f"{label}={row[field]:g}"
                for field, label in _SCORE_PARTS
                if (row[field] or 0) > 0
            ]
            if (row["maturity_penalty"] or 0) > 0:
                parts.append(f"maturity=-{row['maturity_penalty']:g}")
            if parts:
                out.append(ui.caption("  ".join(parts)))
    elif total == 0:
        out.append(ui.caption("No evolve cycles yet."))
    else:
        # Count-based bars until the weights file exists
        for row in balance["rows"]:
            count = row["all_time_count"]
            out.append(
                ui.progress(
                    count / total,
                    text=f"{_cat_label(row['category']).title()}"
                    f"{' 💡' if row['is_suggested'] else ''}: {count}/{total}",
                )
            )
    if focus and out:
        out.append(ui.info(f"Next focus: **{_cat_label(focus).title()}**"))
    if balance["has_weights"]:
        for gs in balance["goal_signals"][:3]:
            aligned = ", ".join(gs.get("aligned_categories", []))
            goal = str(gs.get("goal", ""))[:60]
            out.append(ui.caption(f'🎯 "{goal}" → {aligned}'))
    return ui.section("Evolution Balance", *out)


# ── Goal performance ──────────────────────────────────────────────────────
def _goal_performance():
    gs = load_goal_metrics()
    total = gs.get("total", 0)
    completed = gs.get("completed", 0)
    rate = gs.get("completion_rate", 0.0) or 0.0
    out = [
        ui.kpis(
            ui.metric("Total Goals", total),
            ui.metric("Completed", completed),
            ui.metric("Failed", gs.get("failed", 0)),
            ui.metric("Completion Rate", f"{round(rate * 100)}%"),
        )
    ]
    if total > 0:
        out.append(ui.progress(rate, text=f"{completed} of {total} goals completed"))

    avg_dur = gs.get("avg_goal_duration_seconds")
    if avg_dur is not None:
        out.append(ui.caption(f"Avg goal cycle duration: **{_long_dur(avg_dur)}**"))

    durations = gs.get("goal_cycle_durations", [])
    if len(durations) >= 2:
        out.append(
            ui.bar_chart(
                [
                    {
                        "name": "Duration",
                        "data": [round(float(d or 0)) for _, d in durations],
                    }
                ],
                categories=["?" if cn is None else str(cn) for cn, _ in durations],
                colors=["--info"],
                y_format="secs",
                height=200,
                legend=False,
            )
        )
        out.append(
            ui.caption(
                f"Goal cycle durations by cycle number — last {len(durations)} goal cycles"
            )
        )

    recent = gs.get("recent_goals", [])
    if recent:
        icons = {
            "completed": "✅",
            "failed": "❌",
            "in_progress": "🔄",
            "pending": "⏳",
        }
        items = []
        for g in recent:
            gstatus = g.get("status") or ""
            items.append(
                Div(
                    ui.pill(
                        f"{icons.get(gstatus, '•')} {gstatus.replace('_', ' ') or '?'}",
                        ui.status_tone(gstatus),
                    ),
                    Span((g.get("content") or "")[:80], cls="strong"),
                    Span((g.get("created_at") or "")[:10], cls="ov-imp-meta"),
                    cls="ov-imp-head",
                )
            )
        out.append(ui.expander("Recent Goals", *items))
    return ui.section("Goal Performance", *out)


# ── Cycle velocity ────────────────────────────────────────────────────────
def _cycle_velocity():
    velocity = load_velocity_metrics()
    recent = velocity["rows"]
    if len(recent) < 3:
        return ui.section(
            "Cycle Velocity", ui.caption("Need 3+ completed cycles for velocity chart.")
        )

    # One stacked series per cycle type → each bar is coloured by its type
    # and the chart legend doubles as the type legend.
    types = list(_TYPE_COLORS)
    if any(c.get("cycle_type") not in _TYPE_COLORS for c in recent):
        types.append("other")
    series = [
        {
            "name": t,
            "data": [
                (
                    round(c["duration_seconds"])
                    if t == (c["cycle_type"] if c["cycle_type"] in types else "other")
                    else None
                )
                for c in recent
            ],
        }
        for t in types
    ]
    averages = [
        ui.metric(label, _long_dur(velocity[key]))
        for label, key in (
            ("Avg Duration (all)", "avg_all"),
            ("Avg Evolve", "avg_evolve"),
            ("Avg Goal", "avg_goal"),
        )
        if velocity[key] is not None
    ]
    return ui.section(
        "Cycle Velocity",
        ui.bar_chart(
            series,
            categories=[str(_num(c)) for c in recent],
            colors=[_TYPE_COLORS.get(t, "--muted") for t in types],
            stacked=True,
            y_format="secs",
            height=240,
            legend=True,
        ),
        ui.caption(
            f"Cycle duration by cycle number — last {len(recent)} completed cycles"
        ),
        ui.kpis(*averages) if averages else "",
    )


# ── Recent improvements ───────────────────────────────────────────────────
def _improvements_list(show_n: int):
    cycles = load_improvements(show_n)
    if not cycles:
        return ui.info("No completed evolve or goal cycles yet.")

    out = []
    for c in cycles:
        cycle_num = _num(c)
        ctype = c.get("cycle_type") or "evolve"
        category = c.get("cycle_category") or ""
        start = str(c.get("start_ts") or "")[:16].replace("T", " ")
        dur = c.get("duration_seconds")
        summary = c.get("summary") or ""
        actions = c.get("actions") or []

        type_icon = "🎯" if ctype == "goal" else "🧬"
        cat_icon = _CATEGORY_ICONS.get(category, "•")
        dur_str = f"⏱ {_short_dur(dur)}  " if dur else ""

        head = Div(
            Span(f"#{cycle_num}", cls="strong"),
            ui.pill(f"{type_icon} {ctype}", "info" if ctype == "goal" else "accent"),
            _cat_pill(category) if category else "",
            Span(f"{dur_str}{start}", cls="ov-imp-meta"),
            cls="ov-imp-head",
        )
        body = [head, ui.caption(f"Started: {start}")]
        if summary:
            body.append(ui.md(summary))
        if actions:
            body.append(ui.md("**Actions taken:**"))
            body.append(ui.md("\n".join(f"- {str(a).strip()}" for a in actions[:10])))
        if not summary and not actions:
            body.append(ui.caption("(No detailed summary recorded)"))

        short = str(summary or "No summary available")[:80]
        label = f"#{cycle_num} · {type_icon} {ctype}"
        if category:
            label += f" · {cat_icon} {_cat_label(category)}"
        label += f"  — {short}"
        out.append(ui.expander(label, *body))
    return Div(*out)


def _improvements(sess):
    show_n = ui.state(sess).get("ov_improvements_n", 10)
    selector = Form(
        Div(
            Span("Show last N improvements", cls="ui-label"),
            ui.radio_pills("n", _IMPROVEMENT_OPTIONS, value=show_n),
            cls="ui-field",
        ),
        hx_get="overview/improvements",
        hx_trigger="change",
        hx_target="#ov-improvements",
        hx_swap="innerHTML",
    )
    return ui.section(
        "Recent Improvements",
        selector,
        Div(_improvements_list(show_n), id="ov-improvements"),
        caption="What the agent has built and improved — latest first.",
    )


# ── Page ──────────────────────────────────────────────────────────────────
def _guard(label, fn, *args):
    return ui.guard("Overview", label, fn, *args)


def render(req, sess):
    now_utc = datetime.now(timezone.utc)
    return Div(
        _CSS,
        ui.header("Overview"),
        ui.caption(
            "Suggestions, goal performance, evolution balance, and health — all in one place."
        ),
        (
            ""
            if is_available()
            else ui.warning(
                "The metrics store is not available yet, so the figures below are "
                "empty. It is built by the metrics daemon and at every cycle close."
            )
        ),
        _guard("Health", _health_strip),
        _guard("Today at a Glance", _today_glance, now_utc),
        ui.columns(
            _guard("Suggestions", _suggestions),
            _guard("Evolution Balance", _evolution_balance),
        ),
        _guard("Goal Performance", _goal_performance),
        _guard("Cycle Velocity", _cycle_velocity),
        _guard("Recent Improvements", _improvements, sess),
        id="ov-root",
    )


def register(rt):
    @rt("/overview/improvements")
    def get_improvements(req, sess, n: int = 10):
        if n not in _IMPROVEMENT_OPTIONS:
            n = 10
        ui.state(sess)["ov_improvements_n"] = n
        return _improvements_list(n)
