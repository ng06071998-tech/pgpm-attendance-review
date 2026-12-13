"""PGPM Attendance Review — Group 6 prototype (synthetic data only).

Run:  streamlit run app.py
"""

from __future__ import annotations

import csv
import html
import io
import json
from datetime import datetime, time, timedelta

import streamlit as st

from core import ai, checks
from core.data import IST, QUEUE_ORDER, build_state, roster
from core.rules import (FEED_ISSUE_ROUTES, LOG_FIELDS, ROUTE_MATCHED, ActionError, apply_review_action,
                        case_status, counters, dispute_unresolved, log_ai_approval, now_ist, route_case)

st.set_page_config(page_title="PGPM Attendance Review", page_icon="📋", layout="wide")

NAVY = "#1F2A44"
ACCENT = "#1565C0"
AMBER = "#B26A00"

CSS = f"""
<style>
h1, h2, h3, h4 {{ color: {NAVY} !important; }}
.app-subtitle {{ color: {NAVY}; opacity: .75; margin-top: -0.6rem; margin-bottom: .4rem; font-size: 1.02rem; }}
.banner {{ background: #FFF8E6; border: 1px solid #F0C36D; color: #6B4A00; padding: .45rem .8rem;
          border-radius: 6px; font-weight: 600; margin-bottom: .8rem; }}
.badge {{ display: inline-block; padding: .18rem .6rem; border-radius: 999px; font-size: .82rem;
         font-weight: 600; margin-right: .35rem; border: 1px solid transparent; }}
.tone-pending {{ background: #FFF4E0; color: {AMBER}; border-color: #F0C36D; }}
.tone-error   {{ background: #FDECEC; color: #A61B1B; border-color: #F3B3B3; }}
.tone-ok      {{ background: #E8F5EC; color: #1E6B35; border-color: #A8D5B5; }}
.tone-info    {{ background: #EAF1FB; color: {ACCENT}; border-color: #B7CDEB; }}
.tone-neutral {{ background: #F1F3F6; color: {NAVY}; border-color: #D5DAE1; }}
.nextstep {{ border: 1px solid #D5DAE1; border-left: 5px solid {ACCENT}; border-radius: 6px;
            padding: .6rem .9rem; margin: .6rem 0 .8rem 0; background: #FAFBFD; }}
.nextstep b {{ color: {NAVY}; }}
.tile {{ border: 1px solid #D5DAE1; border-radius: 8px; padding: .55rem .7rem; margin-bottom: .7rem;
        background: #FFFFFF; min-height: 92px; }}
.tile-h {{ font-weight: 700; color: {NAVY}; font-size: .92rem; display: flex; justify-content: space-between;
          gap: .4rem; }}
.eid {{ font-family: ui-monospace, Menlo, monospace; font-size: .78rem; color: {ACCENT}; background: #EAF1FB;
       padding: 0 .35rem; border-radius: 4px; white-space: nowrap; }}
.tile-b {{ font-size: .86rem; color: #2B3445; margin-top: .3rem; line-height: 1.45; }}
.tile-b .k {{ color: #5B6577; }}
a.cite {{ font-family: ui-monospace, Menlo, monospace; font-size: .8rem; color: {ACCENT}; background: #EAF1FB;
         padding: 0 .3rem; border-radius: 4px; text-decoration: none; }}
.note-box {{ border: 1px solid #D5DAE1; border-radius: 8px; padding: .7rem .9rem; background: #FAFBFD; }}
.small {{ font-size: .84rem; color: #5B6577; }}
</style>
"""

FILTERS = ["Open", "Disputed", "Feed issues", "All samples"]
FIELD_LABELS = {
    "session_id": "Session", "window_ist": "Window (IST)", "window_rule": "Window rule",
    "device_punches_ist": "Device punches (IST)", "time_ist": "Time (IST)", "battery_pct": "Battery %",
    "between_ist": "Between (IST)", "available_until": "Available until", "query_text": "Query text",
    "next_step": "Next step",
}
TONE_FOR_STATUS = {"New · not yet reviewed": "neutral", "No review needed": "ok"}


# ---------------------------------------------------------------------------
# State and settings
# ---------------------------------------------------------------------------
def init_state(force: bool = False) -> None:
    if force or "app" not in st.session_state:
        st.session_state.app = build_state()
        st.session_state.ai_drafts = {}
        st.session_state.selected_case = "C02"
        st.session_state.confirm_reset = False
        st.session_state.flash = None
        st.session_state.ai_check_live = None
        # clear per-case widget values so forms start clean after reset
        for k in list(st.session_state.keys()):
            if str(k).startswith(("act_", "ai_reviewer_", "ai_mode_", "ai_edit_")):
                del st.session_state[k]


def read_settings() -> tuple[str, str]:
    """Read GEMINI_API_KEY and LLM_MODEL from st.secrets. Never displayed or logged."""
    key, model = "", ai.DEFAULT_MODEL
    try:
        key = str(st.secrets.get("GEMINI_API_KEY", "") or "").strip()
        model = str(st.secrets.get("LLM_MODEL", "") or "").strip() or ai.DEFAULT_MODEL
    except Exception:  # no secrets file at all
        pass
    return key, model


def app_fingerprint() -> str:
    """Everything the checks must not change."""
    ss = st.session_state
    drafts = {k: {kk: vv for kk, vv in v.items() if kk != "packet"} for k, v in ss.get("ai_drafts", {}).items()}
    return json.dumps({"app": ss.app, "drafts": drafts, "selected": ss.get("selected_case")},
                      sort_keys=True, default=str)


def flash(kind: str, msg: str) -> None:
    st.session_state.flash = {"kind": kind, "msg": msg}


# ---------------------------------------------------------------------------
# Callbacks (run before the script body, so counters are always current)
# ---------------------------------------------------------------------------
def select_case(cid: str) -> None:
    st.session_state.selected_case = cid


def submit_action(cid: str) -> None:
    ss = st.session_state
    try:
        d = ss.get(f"act_date_{cid}")
        t = ss.get(f"act_time_{cid}")
        nxt = datetime.combine(d, t).replace(tzinfo=IST) if d and t else None
        entry = apply_review_action(ss.app, cid, ss.get(f"act_action_{cid}"), ss.get(f"act_reviewer_{cid}", ""),
                                    ss.get(f"act_owner_{cid}", ""), ss.get(f"act_note_{cid}", ""), nxt)
        ss[f"act_note_{cid}"] = ""
        flash("success", f"Logged '{entry['action']}' on {cid} ({entry['entry_id']}). "
                         f"Status: {entry['status_after']}. Source data and route unchanged.")
    except ActionError as exc:
        flash("error", f"Action not logged: {exc}")


def draft_ai(cid: str, key: str, model: str) -> None:
    ss = st.session_state
    res = ai.draft_note(ss.app, cid, api_key=key, model=model)
    res["approved"] = None
    ss.ai_drafts[cid] = res
    for k in (f"ai_edit_{cid}", f"ai_mode_{cid}"):
        ss.pop(k, None)


def approve_ai(cid: str) -> None:
    ss = st.session_state
    res = ss.ai_drafts.get(cid)
    if not res or not res["valid"] or res.get("approved"):
        flash("error", "There is no valid, unapproved draft to approve.")
        return
    reviewer = (ss.get(f"ai_reviewer_{cid}") or "").strip()
    original = ai.note_to_text(res["draft"])
    if ss.get(f"ai_mode_{cid}") == "Edit then approve":
        text = ss.get(f"ai_edit_{cid}", original)
        edited = text.strip() != original.strip()
    else:
        text, edited = original, False
    if not reviewer:
        flash("error", "Enter a reviewer name before approving.")
        return
    if edited:
        problems = ai.text_safety_reasons([text], res["packet"], roster(ss.app))
        if problems:
            flash("error", "Edited note not approved: " + " ".join(problems))
            return
    entry = log_ai_approval(ss.app, cid, reviewer, text, edited, res["model"], res["cited_ids"])
    res["approved"] = {"by": reviewer, "edited": edited, "at": entry["timestamp_ist"], "entry_id": entry["entry_id"]}
    flash("success", f"AI-drafted note approved by {reviewer} ({'edited' if edited else 'unedited'}, "
                     f"{res['model']}). Route, status and ERP values unchanged.")


def ask_reset() -> None:
    st.session_state.confirm_reset = True


def cancel_reset() -> None:
    st.session_state.confirm_reset = False


def do_reset() -> None:
    init_state(force=True)
    flash("success", "Demo reset: fixtures restored and activity log cleared.")


def run_live_checks(key: str, model: str) -> None:
    st.session_state.ai_check_live = checks.run_ai_checks("live", api_key=key, model=model,
                                                          app_state_fingerprint=app_fingerprint)


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------
def badge(text: str, tone: str) -> str:
    return f'<span class="badge tone-{tone}">{html.escape(text)}</span>'


def status_tone(status: str) -> str:
    return TONE_FOR_STATUS.get(status, "pending")


def tile_html(item: dict, anchor_prefix: str) -> str:
    rows = []
    for k, v in item["fields"].items():
        label = FIELD_LABELS.get(k, k.replace("_", " ").capitalize())
        val = html.escape(str(v))
        sv = str(v)
        if k == "status" and (sv in ("Pending", "Unavailable") or sv.startswith(("Missing", "Duplicate"))):
            val = badge(sv, "pending" if sv == "Pending" or sv.startswith("Missing") else "error")
        elif k == "dispute" and v == "Unresolved":
            val = badge("Unresolved", "pending")
        rows.append(f'<div><span class="k">{html.escape(label)}:</span> {val}</div>')
    eid = html.escape(item["evidence_id"])
    return (f'<div class="tile" id="{anchor_prefix}{eid}"><div class="tile-h">'
            f'<span>{html.escape(item["title"])}</span><span class="eid">{eid}</span></div>'
            f'<div class="tile-b">{"".join(rows)}</div></div>')


def render_tiles(items: list[dict], anchor_prefix: str, cols: int = 3) -> None:
    for i in range(0, len(items), cols):
        columns = st.columns(cols)
        for col, item in zip(columns, items[i:i + cols]):
            col.markdown(tile_html(item, anchor_prefix), unsafe_allow_html=True)


def linkify(text: str, ids: set[str]) -> str:
    esc = html.escape(text)

    def sub(m):
        tok = m.group(0)
        return f'<a class="cite" href="#ai-ev-{tok}">{tok}</a>' if tok in ids else tok
    return ai.ID_TOKEN.sub(sub, esc)


def log_csv(entries: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=LOG_FIELDS)
    w.writeheader()
    for e in entries:
        w.writerow({k: e.get(k, "") for k in LOG_FIELDS})
    return buf.getvalue()


def check_table(rows: list[checks.CheckRow]) -> None:
    t = checks.totals(rows)
    st.markdown(f"**{t['passed']} / {t['executed']} passed** · {t['failed']} failed")
    st.dataframe([{"Check": r.check, "Case": r.case, "Mode": r.mode, "Result": "Pass" if r.passed else "Fail",
                   "Actual": r.actual} for r in rows], hide_index=True, height=260)


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------
init_state()
KEY, MODEL = read_settings()
ss = st.session_state
app = ss.app

st.markdown(CSS, unsafe_allow_html=True)
st.title("PGPM Attendance Review")
st.markdown('<div class="app-subtitle">Group 6 · Evidence and dispute workflow</div>', unsafe_allow_html=True)
st.markdown('<div class="banner">Synthetic data · No live ERP connection</div>', unsafe_allow_html=True)

# ---- Sidebar -------------------------------------------------------------
with st.sidebar:
    st.header("Demo controls")
    with st.expander("Guided demo (about 3 minutes)", expanded=True):
        st.markdown(
            "1. **Reset** the demo (below) and confirm.\n"
            "2. **C02**: the ERP row is missing and the feed is pending. *Actions* → **Log feed recheck**.\n"
            "3. **C03**: approval AP03 against an ERP Absent. *Actions* → **Verify approval**. "
            "The correction stays pending.\n"
            "4. **C04**: the student disputes the absence. *Actions* → **Request evidence**. Then *AI note* → "
            "**Draft AI note**: the likely cause is 6% battery plus three failed face attempts, each cited. "
            "Approve it. The case is still *Awaiting evidence* with 1 unresolved dispute.\n"
            "5. Open **AI checks** below and show the totals. **Export** the log."
        )
        for demo_cid in ("C02", "C03", "C04"):
            st.button(f"Open {demo_cid}", on_click=select_case, args=(demo_cid,), key=f"demo_{demo_cid.lower()}",
                      width="stretch")

    st.subheader("Reset")
    if not ss.confirm_reset:
        st.button("Reset demo", on_click=ask_reset, key="reset_ask")
    else:
        st.warning("Reset restores all fixtures and clears the activity log and AI drafts. Continue?")
        r1, r2 = st.columns(2)
        r1.button("Yes, reset", type="primary", on_click=do_reset, key="reset_yes")
        r2.button("Cancel", on_click=cancel_reset, key="reset_no")

    st.subheader("Export activity log")
    stamp = now_ist().strftime("%Y%m%d_%H%M")
    e1, e2 = st.columns(2)
    e1.download_button("CSV", data=log_csv(app["log"]), file_name=f"activity_log_{stamp}.csv",
                       mime="text/csv", key="dl_csv")
    e2.download_button("JSON", data=json.dumps(app["log"], indent=2, ensure_ascii=False),
                       file_name=f"activity_log_{stamp}.json", mime="application/json", key="dl_json")
    st.caption(f"{len(app['log'])} log entries (review actions and AI approvals).")

    with st.expander("Rule checks", expanded=False):
        st.caption("Run on isolated copies of the fixtures; app state is not touched.")
        check_table(checks.run_rule_checks())

    with st.expander("AI checks", expanded=False):
        st.caption("C02–C07 and T-INJ, on isolated copies. Canned mode always runs; live mode runs on request "
                   "when a key is configured. 'Validator controls' feed deliberately bad drafts to the validator.")
        fp_before = app_fingerprint()
        canned_rows = checks.run_ai_checks("canned", app_state_fingerprint=app_fingerprint)
        control_rows = checks.run_validator_controls()
        st.markdown("**Canned mode**")
        check_table(canned_rows)
        st.markdown("**Validator controls**")
        check_table(control_rows)
        if KEY:
            st.button("Run live AI checks", on_click=run_live_checks, args=(KEY, MODEL), key="run_live_checks",
                      help="Makes 7 API calls (up to 20 s each).")
            if ss.ai_check_live:
                st.markdown(f"**Live mode · {MODEL}**")
                check_table(ss.ai_check_live)
        else:
            st.caption("Live mode not run: no GEMINI_API_KEY in secrets.")
        assert fp_before == app_fingerprint(), "AI checks changed app state"

# ---- Counters ------------------------------------------------------------
cnt = counters(app)
mcols = st.columns(6)
mcols[0].metric("Open review cases", cnt["open_cases"], help="Cases whose route is anything other than Matched.")
mcols[1].metric("Unresolved disputes", cnt["unresolved_disputes"])
mcols[2].metric("Corrections pending", cnt["corrections_pending"],
                help="Approved exception review + Record mismatch. Stays pending until ERP is corrected "
                     "outside this prototype.")
mcols[3].metric("Cases with activity", cnt["cases_with_activity"], help="Cases with at least one review action.")
mcols[4].metric("Activity entries", cnt["activity_entries"],
                help="Review actions. AI note approvals are counted separately.")
mcols[5].metric("AI notes approved", cnt["ai_notes_approved"])

if ss.flash:
    {"success": st.success, "error": st.error}.get(ss.flash["kind"], st.info)(ss.flash["msg"])
    ss.flash = None

left, right = st.columns([1, 2.3], gap="large")

# ---- Left: queue -----------------------------------------------------------
routes = {cid: route_case(app, cid) for cid in QUEUE_ORDER}
with left:
    st.subheader("Case queue")
    filt = st.radio("Filter", FILTERS, horizontal=True, key="queue_filter")
    query = st.text_input("Search case ID", key="queue_search", placeholder="e.g. C04").strip().upper()

    def visible(cid: str) -> bool:
        r = routes[cid]
        if filt == "Open" and r.route == ROUTE_MATCHED:
            return False
        if filt == "Disputed" and not dispute_unresolved(app["cases"][cid]):
            return False
        if filt == "Feed issues" and r.route not in FEED_ISSUE_ROUTES:
            return False
        return not query or query in cid

    shown = [c for c in QUEUE_ORDER if visible(c)]
    if not shown:
        st.info("No cases match this filter and search.")
    for cid in shown:
        r = routes[cid]
        stt = case_status(app, cid)
        st.button(f"**{cid}** · {r.route}", key=f"pick_{cid}", on_click=select_case, args=(cid,),
                  type="primary" if cid == ss.selected_case else "secondary", width="stretch",
                  help=f"Status: {stt}")
        st.markdown(f'<div class="small" style="margin:-.55rem 0 .45rem .2rem">Status: {html.escape(stt)}</div>',
                    unsafe_allow_html=True)
    st.caption(f"Showing {len(shown)} of {len(QUEUE_ORDER)} sample cases.")

# ---- Right: selected case --------------------------------------------------
with right:
    cid = ss.selected_case
    case = app["cases"][cid]
    sess = app["sessions"].get(case["session_id"], {})
    r = routes[cid]
    stt = case_status(app, cid)
    st.subheader(f"Selected case · {cid}")
    st.markdown(
        badge(f"Route: {r.route} (rule {r.rule})", r.tone)
        + badge(f"Status: {stt}", status_tone(stt))
        + (badge("Dispute: unresolved", "pending") if dispute_unresolved(case) else ""),
        unsafe_allow_html=True)
    st.markdown(
        f'<div class="nextstep"><b>Next step:</b> {html.escape(r.next_step)} &nbsp;·&nbsp; '
        f'<b>Owner:</b> {html.escape(r.owner)}<br><span class="small">{html.escape(r.reason)}</span></div>',
        unsafe_allow_html=True)
    stud = case["student"]
    st.caption(f"{case['session_id']} · {sess.get('room', '?')} · {sess.get('date', '?')} "
               f"{sess.get('start', '?')}–{sess.get('end', '?')} IST · Student (fictional): {stud['name']} "
               f"({stud['student_id']}) — never sent to the AI.")

    t_ev, t_act, t_log, t_ai = st.tabs(["Evidence", "Actions", "Activity", "AI note"])

    # Evidence
    with t_ev:
        render_tiles(ai.evidence_items(app, cid), "ev-")
        st.caption("Camera-log tiles record only that footage exists and its retention date. The app holds no "
                   "footage or images and has no face search.")

    # Actions
    with t_act:
        if r.route == ROUTE_MATCHED:
            st.success("Matched: no review needed. No actions are available for this case.")
        else:
            st.markdown(f"Current status: {badge(stt, status_tone(stt))}", unsafe_allow_html=True)
            st.caption("Actions append to the activity log only. They never edit source data, change the route, "
                       "or resolve a dispute.")
            tomorrow = (now_ist() + timedelta(days=1)).date()
            with st.form(key=f"action_form_{cid}", clear_on_submit=False):
                st.selectbox("Action", list(r.allowed_actions), key=f"act_action_{cid}")
                a1, a2 = st.columns(2)
                a1.text_input("Reviewer name", key=f"act_reviewer_{cid}")
                a2.text_input("Owner", value=r.owner, key=f"act_owner_{cid}")
                st.text_area("Note", key=f"act_note_{cid}", height=90)
                b1, b2 = st.columns(2)
                b1.date_input("Next review date", value=tomorrow, key=f"act_date_{cid}")
                b2.time_input("Next review time (IST)", value=time(10, 0), key=f"act_time_{cid}")
                st.form_submit_button("Log action", type="primary", on_click=submit_action, args=(cid,))

    # Activity
    with t_log:
        all_cases = st.toggle("Show all cases", key="log_all")
        entries = app["log"] if all_cases else [e for e in app["log"] if e["case_id"] == cid]
        if not entries:
            st.info("No activity yet." if all_cases else f"No activity for {cid} yet.")
        else:
            st.dataframe([{k: e.get(k, "") for k in LOG_FIELDS} for e in entries], hide_index=True)
        st.caption("Append-only: entries are never edited or deleted. Reset clears the whole demo.")

    # AI note
    with t_ai:
        if KEY:
            st.markdown(badge(f"Live AI configured · {MODEL}", "info"), unsafe_allow_html=True)
            st.caption(f"Falls back to canned mode on any error or after {ai.TIMEOUT_SECONDS} seconds.")
        else:
            st.markdown(badge("Canned mode · no GEMINI_API_KEY in secrets", "neutral"), unsafe_allow_html=True)
        packet = ai.build_packet(app, cid)
        with st.expander("What the AI sees"):
            st.caption("The exact packet sent to the model. Student names, aliases and IDs are excluded.")
            st.code(json.dumps(packet, indent=2, ensure_ascii=False), language="json")
        st.button("Draft AI note", type="primary", on_click=draft_ai, args=(cid, KEY, MODEL), key=f"draft_{cid}")

        res = ss.ai_drafts.get(cid)
        if res:
            st.markdown(badge(res["label"], "info" if res["mode"] == "live" else "neutral"), unsafe_allow_html=True)
            if KEY and res["mode"] == "canned" and res["fallback_reason"]:
                st.warning(f"Live AI unavailable ({res['fallback_reason']}). Showing the canned draft.")
            ids = ai.packet_ids(res["packet"])
            if not res["valid"]:
                st.error("Draft rejected by the validator:")
                st.markdown("\n".join(f"- {html.escape(x)}" for x in res["reasons"]))
                st.markdown("**Template note (shown instead):**")
                st.markdown(f'<div class="note-box">{linkify(res["template"], ids)}</div>', unsafe_allow_html=True)
            else:
                d = res["draft"]
                parts = [f"<p><b>Summary.</b> {linkify(d['summary'], ids)}</p>"]
                if d["likely_causes"]:
                    lis = []
                    for c in d["likely_causes"]:
                        cites = " ".join(linkify(e, ids) for e in c["evidence_ids"])
                        conf = c["confidence"]
                        tone = {"high": "error", "medium": "pending", "low": "neutral"}[conf]
                        lis.append(f"<li>{html.escape(c['cause'])} {badge(conf + ' confidence', tone)} {cites}</li>")
                    parts.append(f"<p><b>Likely causes</b></p><ul>{''.join(lis)}</ul>")
                parts.append(f"<p><b>Suggested next action.</b> {html.escape(d['suggested_next_action'])}</p>")
                if d["questions_for_staff"]:
                    qs = "".join(f"<li>{linkify(q, ids)}</li>" for q in d["questions_for_staff"])
                    parts.append(f"<p><b>Questions for staff</b></p><ul>{qs}</ul>")
                parts.append('<p class="small">cannot_determine_attendance: true. The AI cannot determine '
                             'attendance; staff decide.</p>')
                st.markdown(f'<div class="note-box">{"".join(parts)}</div>', unsafe_allow_html=True)

                cited_items = [it for it in ai.evidence_items(app, cid) if it["evidence_id"] in res["cited_ids"]]
                rte = next(e for e in res["packet"]["evidence"] if e["type"] == "rule_route")
                if rte["evidence_id"] in res["cited_ids"]:
                    cited_items.append({"evidence_id": rte["evidence_id"], "title": "Rule route",
                                        "fields": {k: rte[k] for k in ("rule", "route", "next_step", "owner")}})
                with st.expander(f"Cited evidence ({len(cited_items)} tiles)", expanded=True):
                    render_tiles(cited_items, "ai-ev-")

                st.markdown("#### Staff review")
                if res.get("approved"):
                    a = res["approved"]
                    st.success(f"Approved by {a['by']} ({'edited' if a['edited'] else 'unedited'}) at {a['at']} "
                               f"· {a['entry_id']}. Draft again to create a new note.")
                else:
                    st.text_input("Reviewer name", key=f"ai_reviewer_{cid}")
                    mode = st.radio("Approval", ["Approve", "Edit then approve"], horizontal=True,
                                    key=f"ai_mode_{cid}")
                    if mode == "Edit then approve":
                        st.text_area("Edit the note", value=ai.note_to_text(d), height=220, key=f"ai_edit_{cid}")
                    st.button("Approve note", type="primary", on_click=approve_ai, args=(cid,),
                              key=f"approve_{cid}")
                    st.caption("Approval logs the note only. It never changes the route, status, ERP value or "
                               "any counter except 'AI notes approved'.")
