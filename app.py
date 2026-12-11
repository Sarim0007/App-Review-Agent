"""Streamlit entry point. M1: find/fetch/clean. M2: tag reviews with Gemini."""
from collections import Counter

import altair as alt
import pandas as pd
import streamlit as st

import config
from pipeline.cache import TagCache
from pipeline.clean import clean_reviews
from pipeline.insights import pick_examples
from pipeline.fetch import (
    STAR_FILTERS,
    FetchError,
    fetch_reviews,
    filter_by_date,
    get_app_info,
    parse_app_input,
    search_apps,
)
from pipeline.llm import GeminiClient, LLMError
from pipeline.rank import rank_themes
from pipeline.tag import tag_reviews
from pipeline.themes import build_themes

st.set_page_config(page_title="App Review Insight Agent", page_icon="🔍", layout="wide")

# Streamlit reruns this whole file on every click, so choices live in session_state.
st.session_state.setdefault("package_id", None)
st.session_state.setdefault("search_results", [])


# Columns a reviewer may want to filter on, in table order. Empty selection = no filter.
FILTER_COLUMNS = ["theme", "stars", "is_actionable", "sentiment", "journey_stage", "issue_type",
                  "severity", "churn_signal", "quote_fallback"]


def column_filters(df: pd.DataFrame, key: str, columns: list[str] | None = None) -> tuple[pd.DataFrame, int]:
    """A compact 'Filters' button that opens one multi-select per column.

    Streamlit tables can't show filter buttons in column headers, so this popover
    is the closest clean equivalent. Returns (filtered rows, number of active filters).
    """
    def label(value) -> str:
        if isinstance(value, (bool,)) or str(value) in ("True", "False"):
            return "Yes" if str(value) == "True" else "No"
        return str(value) if str(value) != "" else "(none)"

    picked: dict[str, list] = {}
    columns = columns or FILTER_COLUMNS
    active_now = sum(bool(st.session_state.get(f"{key}_f_{c}")) for c in columns if c in df)
    with st.popover(f"Filters ({active_now})" if active_now else "Filters"):
        for col in columns:
            if col not in df:
                continue
            values = sorted(df[col].unique(), key=lambda v: str(v))
            counts = df[col].value_counts()
            picked[col] = st.multiselect(col.replace("_", " "), values, key=f"{key}_f_{col}",
                                         format_func=lambda v, c=counts: f"{label(v)} ({c[v]})",
                                         placeholder="All")
    for col, values in picked.items():
        if values:
            df = df[df[col].isin(values)]
    return df, sum(bool(v) for v in picked.values())


def md_escape(text: str) -> str:
    """Show review text literally: stop *, _, # or $ in a review being read as formatting."""
    for ch in "\\`*_{}[]<>#+-.!$|":
        text = text.replace(ch, "\\" + ch)
    return text


def render_themes(state: dict) -> None:
    """Problem themes: who can fix what, the ranked list, one theme's details, journey view (PRD 6.8 items 3-4)."""
    ranked, records, stats = state["ranked"], state["records"], state["stats"]
    if stats["fallback"]:
        st.warning(f"AI theme grouping was unavailable ({stats['fallback']}). "
                   "Reviews are grouped by journey stage instead; click the button again to retry.")
    if not ranked:
        st.info("No actionable reviews to group.")
        return
    fixes = [f"{stats[k]} {name}" for k, name in [("unmapped", "missed label(s) put in 'Other issues'"),
                                                   ("duplicates", "duplicate label(s) removed"),
                                                   ("invented", "invented label(s) ignored")] if stats[k]]
    total = sum(t["count"] for t in ranked)
    st.caption(f"{total} complaints grouped into {len(ranked)} themes · Gemini calls: {stats.get('calls', 0)}"
               + (f" · checks fixed {'; '.join(fixes)}" if fixes else ""))

    # 1. The headline: who can fix the root cause of these complaints?
    actionable = [r for r in records if r["is_actionable"] and not r.get("failure")]
    type_counts = Counter(r.get("issue_type") or "" for r in actionable)
    type_counts.pop("", None)
    if type_counts:
        st.markdown("**Who can fix the root cause?**")
        n = sum(type_counts.values())
        for col, issue_type in zip(st.columns(len(config.ISSUE_TYPES)), config.ISSUE_TYPES):
            col.metric(config.ISSUE_TYPE_LABELS[issue_type], f"{type_counts.get(issue_type, 0) / n:.0%}",
                       help=f"{type_counts.get(issue_type, 0)} of {n} complaints. Owner: {config.FIX_OWNERS[issue_type]}")

    # 2. Ranked themes: one row each, priority shown as a bar
    st.markdown("**Ranked themes**")
    table = pd.DataFrame([{
        "#": t["rank"],
        "Theme": t["theme_name"],
        "Who can fix it": config.ISSUE_TYPE_LABELS.get(t["fix_layer"], "Not tagged"),
        "Journey stage": config.STAGE_LABELS.get(t["primary_journey_stage"], t["primary_journey_stage"]),
        "Complaints": t["count"],
        "Share": t["share"],
        "Severity": t["avg_severity"],
        "Priority": t["priority"],
    } for t in ranked])
    view, _ = column_filters(table, key="themes", columns=["Who can fix it", "Journey stage"])
    event = st.dataframe(
        view, hide_index=True, width="stretch", key="themes_table",
        on_select="rerun", selection_mode="single-row",
        column_config={
            "#": st.column_config.NumberColumn(width="small"),
            "Share": st.column_config.NumberColumn("Share of complaints", format="percent"),
            "Severity": st.column_config.NumberColumn(
                format="%.1f", help="Average severity: 1 = annoyance, 2 = blocks a task or long delay, 3 = money lost, safety or account locked"),
            "Priority": st.column_config.ProgressColumn(
                format="%.0f", min_value=0, max_value=max(float(table["Priority"].max()), 1.0),
                help="Share of complaints (%) × average severity ÷ 3. See 'How is this ranked?' below."),
        })
    if view.empty:
        st.info("No themes match these filters.")
        return
    st.caption("Click a row to see what the theme is about and the real reviews behind it.")
    rows = event.selection.rows if event and event.selection else []
    chosen_rank = int(view.iloc[rows[0]]["#"] if rows else view.iloc[0]["#"])
    render_theme_detail(next(t for t in ranked if t["rank"] == chosen_rank), records)

    # 3. Journey view: where in the customer journey the problems happen (Phase 2 builds on this)
    st.markdown("**Journey view: where problems happen**")
    stage_counts = Counter(r["journey_stage"] for r in actionable).most_common()
    stage_df = pd.DataFrame([{"stage": f"{config.STAGE_LABELS.get(s_, s_)} ({n_})", "complaints": n_}
                             for s_, n_ in stage_counts])
    st.altair_chart(
        alt.Chart(stage_df).mark_bar(color="#FF4B4B", cornerRadiusEnd=3).encode(
            x=alt.X("complaints:Q", title="complaints", axis=alt.Axis(tickMinStep=1)),
            y=alt.Y("stage:N", sort="-x", title=None, axis=alt.Axis(labelLimit=360)),
            tooltip=["stage", "complaints"],
        ).properties(height=34 * len(stage_df) + 30),
        width="stretch")

    with st.expander("How is this ranked?"):
        st.markdown("""
**Priority = share of complaints (%) × average severity ÷ 3**

It is **how common** a problem is times **how bad** it is, on a 0-100 scale. This is the same frequency × severity
idea used in risk matrices (likelihood × impact) and in UX severity ratings.

- **Share of complaints**: this theme's complaints ÷ all complaints (actionable reviews only).
- **Severity** (tagged per review, then averaged): 1 = annoyance · 2 = blocks a task or a long delay · 3 = money lost, a safety/fraud risk or a locked account.
- Example: 20% of complaints, all severity 3 → **20**. 30% of complaints, all severity 1 → **10**, so it ranks lower.
- Every number is computed by Python from the tagged reviews. The AI only names the themes.
- **Who can fix it** is the most common issue type among the theme's reviews, mapped to a team by a fixed table, not by the AI.
""")


def render_theme_detail(theme: dict, records: list[dict]) -> None:
    """What one theme is about, who owns it, and real reviews picked by code (PRD 6.7 rule)."""
    members = [r for r in records if r.get("theme_id") == theme["theme_id"]]
    with st.container(border=True):
        st.markdown(f"#### {theme['rank']}. {theme['theme_name']}")
        st.write(theme["description"])
        layer = config.ISSUE_TYPE_LABELS.get(theme["fix_layer"], "Not tagged")
        stage = config.STAGE_LABELS.get(theme["primary_journey_stage"], theme["primary_journey_stage"])
        st.markdown(f"**Where:** {stage}  \n**Who can fix it:** {layer} → {theme['owner'] or 'n/a'}")
        if len(theme.get("fix_split") or {}) > 1:
            parts = ", ".join(f"{config.ISSUE_TYPE_LABELS[k]} {v:.0%}"
                              for k, v in sorted(theme["fix_split"].items(), key=lambda kv: -kv[1]))
            st.caption(f"Mixed theme: {parts}")
        st.markdown(f"**What users say** ({len(members)} complaints)")
        for r in pick_examples(members):
            quote = r["evidence_quote"] or str(r["text"])[:220]
            stars = int(r["stars"])
            date = r["date"].strftime("%d %b %Y") if hasattr(r["date"], "strftime") else str(r["date"])[:10]
            st.markdown(f"> “{md_escape(quote)}”  \n> {'★' * stars}{'☆' * (5 - stars)} · {date}")

def pick_demo(package_id: str) -> None:
    st.session_state.package_id = package_id
    st.session_state.search_results = []


# ---------------- Sidebar ----------------
with st.sidebar:
    st.header("Choose an app")
    # A form makes pressing Enter in the box work the same as clicking "Find app".
    with st.form("find_form", border=False):
        query = st.text_input("App name, Play Store link or package id", placeholder="e.g. Zepto")
        find_clicked = st.form_submit_button("Find app")

    if find_clicked:
        try:
            kind, value = parse_app_input(query)
            if kind == "package":
                pick_demo(value)
            else:
                st.session_state.search_results = search_apps(value)
        except FetchError as exc:
            st.error(str(exc))

    results = st.session_state.search_results
    if results:
        labels = [f"{r['title']} — {r['developer']} (★{(r.get('score') or 0):.1f}, {r.get('installs', '?')})" for r in results]
        choice = st.radio("Pick the right app", range(len(results)), format_func=lambda i: labels[i])
        if st.button("Use this app"):
            pick_demo(results[choice]["appId"])
            st.rerun()

    st.caption("Or try a demo app (live fetch for now; instant demos come in M6)")
    cols = st.columns(2)
    for i, (name, pid) in enumerate(config.DEMO_APPS.items()):
        cols[i % 2].button(name, on_click=pick_demo, args=(pid,), key=f"demo_{pid}")

    st.divider()
    st.header("Settings")
    count = st.selectbox("Number of reviews", config.REVIEW_COUNT_OPTIONS,
                         index=config.REVIEW_COUNT_OPTIONS.index(config.DEFAULT_REVIEW_COUNT))
    star_filter = st.selectbox("Star filter", list(STAR_FILTERS))
    window = st.selectbox("Date window", list(config.DATE_WINDOW_OPTIONS),
                          index=list(config.DATE_WINDOW_OPTIONS).index(config.DEFAULT_DATE_WINDOW))

    package_id = st.session_state.package_id
    run = st.button("Fetch reviews", type="primary", disabled=package_id is None)
    st.caption("Uses public Play Store reviews only. Live runs are limited per day to stay on the free tier.")

# ---------------- Main area ----------------
st.title("App Review Insight Agent")

if package_id is None:
    st.info("Pick an app in the sidebar to begin: search by name, paste a link, or click a demo app.")
    st.stop()

# App header (cached so clicking around doesn't re-hit the Play Store)
@st.cache_data(ttl=3600, show_spinner=False)
def cached_info(pid: str) -> dict:
    return get_app_info(pid)


try:
    info = cached_info(package_id)
except FetchError as exc:
    st.error(str(exc))
    st.stop()

head_icon, head_text = st.columns([1, 6])
head_icon.image(info["icon"], width=80)
head_text.subheader(info["title"])
head_text.caption(f"{info['developer']} · ★ {info['score']:.2f} from {info['ratings']:,} ratings · {info['installs']} installs · `{package_id}`")

if run:
    try:
        with st.spinner("Fetching reviews from the Play Store…"):
            raw = fetch_reviews(package_id, count, star_filter)
        in_window = filter_by_date(raw, config.DATE_WINDOW_OPTIONS[window])
        kept, counts = clean_reviews(in_window)
        counts["fetched"] = len(raw)
        counts["outside_window"] = len(raw) - len(in_window)
        st.session_state.result = {"package_id": package_id, "kept": kept, "counts": counts, "requested": count}
        st.session_state.pop("tagged", None)  # new reviews: old tags no longer match them
        st.session_state.pop("themes", None)
    except FetchError as exc:
        st.session_state.pop("result", None)
        st.error(str(exc))

result = st.session_state.get("result")
if not (result and result["package_id"] == package_id):
    st.stop()

c, kept = result["counts"], result["kept"]
if c["fetched"] < result["requested"]:
    st.warning(f"Only {c['fetched']} reviews were available (you asked for {result['requested']}). Continuing with those.")
dropped = c["outside_window"] + c["dropped_short"] + c["dropped_duplicate"]
st.success(f"Analysed {c['kept']} of {c['fetched']} reviews; {dropped} dropped "
           f"({c['outside_window']} outside date window, {c['dropped_short']} too short, {c['dropped_duplicate']} duplicate).")
if c["kept"] == 0:
    st.warning("No reviews left after cleaning. Try 'All fetched' for the date window or more reviews.")
    st.stop()

# ---------------- Step 1: tagging (M2) ----------------
if st.button("Tag reviews with Gemini", type="primary"):
    progress_bar = st.progress(0.0, text="Starting…")

    def on_progress(done: int, total: int, message: str) -> None:
        progress_bar.progress(done / total, text=message)

    try:
        client = GeminiClient(config.GEMINI_API_KEY)
        cache = TagCache.for_current_settings(client.model)
        records, tag_stats = tag_reviews(client, info["title"], kept, on_progress=on_progress, cache=cache)
        st.session_state.tagged = {"package_id": package_id, "records": records, "stats": tag_stats}
        st.session_state.pop("themes", None)  # new tags: old themes no longer match them
    except LLMError as exc:
        st.session_state.pop("tagged", None)
        st.error(str(exc))
    except Exception as exc:  # last safety net: plain message in the UI, details in the console
        print(f"[unexpected tagging error] {exc!r}")
        st.session_state.pop("tagged", None)
        st.error("Something went wrong while tagging. Please try again; if it keeps happening, check the terminal for details.")
    progress_bar.empty()

tagged = st.session_state.get("tagged")
if tagged and tagged["package_id"] == package_id:
    s, records = tagged["stats"], tagged["records"]
    failed = s["api_failed"] + s["tag_failed"]
    tagged_ok = s["reviews"] - failed
    actionable_pct = 100 * s["actionable"] / max(tagged_ok, 1)

    m = st.columns(5)
    m[0].metric("Reviews tagged", tagged_ok)
    m[1].metric("Actionable", f"{actionable_pct:.0f}%")
    m[2].metric("Time taken", f"{s['seconds']:.0f}s")
    m[3].metric("Gemini calls", s.get("calls", 0),
                help=f"Requests sent to Gemini in this run: one per batch of up to {config.TAG_BATCH_SIZE} reviews. "
                     "A batch is only re-sent if Gemini's answer was broken.")
    m[4].metric("From cache", f"{s['from_cache']} of {s['reviews']}",
                help="Reviews already tagged in an earlier run (same prompt and model). These cost no Gemini calls. "
                     "The first run of an app is always 0; tag again and it shows all of them.")
    st.caption(
        f"Tokens in / out / thinking: {s.get('input_tokens', 0):,} / {s.get('output_tokens', 0):,} / {s.get('thinking_tokens', 0):,} · "
        f"batch retries: {s['batch_retries']} · splits: {s['splits']} · quotes repaired in code: {s.get('quote_snapped', 0)} · "
        f"quote fallbacks: {s['quote_fallbacks']} · prompt: tag_{s['prompt_version']} · model: {s['model']}"
    )

    if s["api_failed"]:
        stop_note = " The run stopped early so no more quota was used." if s["stopped_early"] else ""
        st.warning(f"{s['api_failed']} review(s) were not tagged because Gemini refused the request: "
                   f"{s['failure_reason']}{stop_note} Everything tagged so far is saved — click "
                   "'Tag reviews with Gemini' again later and only these reviews will be sent.")
    if s["tag_failed"]:
        st.warning(f"{s['tag_failed']} review(s) still gave broken answers after retries and were skipped.")
    if s["actionable"] < config.MIN_ACTIONABLE_WARNING:
        st.warning("Too few detailed reviews for reliable themes.")

    # ---------------- Steps 2 + 3: themes and ranking (M3) ----------------
    st.divider()
    st.subheader("Problem themes")
    if st.button("Group into themes and rank (1 Gemini call)", type="primary"):
        with st.spinner("Grouping issue labels into themes…"):
            try:
                theme_client = GeminiClient(config.GEMINI_API_KEY)
                themes, themed_records, theme_stats = build_themes(theme_client, info["title"], records)
                theme_stats["calls"] = theme_client.totals()["calls"]
                st.session_state.themes = {"package_id": package_id, "ranked": rank_themes(themes, themed_records),
                                           "records": themed_records, "stats": theme_stats}
            except LLMError as exc:  # e.g. no key; build_themes itself never raises for API errors
                st.error(str(exc))
            except Exception as exc:  # last safety net
                print(f"[unexpected themes error] {exc!r}")
                st.error("Something went wrong while grouping themes. Please try again.")

    theme_state = st.session_state.get("themes")
    if theme_state and theme_state["package_id"] == package_id:
        render_themes(theme_state)
        records = theme_state["records"]  # the table below gets a theme column
    else:
        st.caption("Groups the issue labels into 6-10 product themes and ranks them by a transparent score.")

    st.divider()
    st.subheader("Tagged reviews")
    df = pd.DataFrame(records)
    shown = df[df["failure"] == ""].copy()
    shown, active = column_filters(shown, key="tagged")
    st.caption(f"Showing {len(shown)} of {s['reviews'] - failed} tagged reviews"
               + (f" · {active} filter(s) on" if active else ""))
    table_cols = (["theme"] if "theme" in shown else []) + [
        "date", "stars", "text", "is_actionable", "sentiment", "journey_stage", "issue_type",
        "issue_label", "severity", "churn_signal", "evidence_quote", "quote_fallback"]
    st.dataframe(shown[table_cols], width="stretch", hide_index=True)
else:
    df = pd.DataFrame(kept).rename(columns={
        "reviewId": "review_id", "content": "text", "score": "stars",
        "at": "date", "thumbsUpCount": "thumbs_up", "reviewCreatedVersion": "app_version",
    })
    st.dataframe(df[["date", "stars", "text", "thumbs_up", "app_version", "has_reply"]],
                 width="stretch", hide_index=True)
