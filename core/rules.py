"""Deterministic routing rules, workflow status, counters and review actions.

Routing is fixed: the first matching rule wins. Nothing here (and nothing
the AI drafter does) can change a route, resolve a dispute or edit source
data. Review actions only APPEND to the activity log.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .data import IST, to_dt

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
ERP_MISSING = "Missing"      # no ERP row at all
ERP_DUPLICATE = "Duplicate"  # more than one ERP row

REVIEW_ACTIONS = [
    "Log feed recheck",
    "Route to IT",
    "Verify approval",
    "Request evidence",
    "Request authorised correction",
]

# Workflow status shown after the latest review action. None of these closes
# or resolves anything.
STATUS_AFTER_ACTION = {
    "Log feed recheck": "Recheck scheduled",
    "Route to IT": "With IT",
    "Verify approval": "Approval verified · correction pending",
    "Request evidence": "Awaiting evidence",
    "Request authorised correction": "Correction requested · pending",
}

ROUTE_MATCHED = "Matched"


@dataclass(frozen=True)
class RouteDef:
    rule: int
    route: str
    next_step: str
    owner: str
    allowed_actions: tuple[str, ...]
    tone: str  # "error" | "pending" | "info" | "ok"


ROUTE_DEFS: dict[str, RouteDef] = {
    "Source issue": RouteDef(1, "Source issue", "Verify source", "Office / IT",
                             ("Route to IT", "Request evidence"), "error"),
    "Feed pending": RouteDef(2, "Feed pending", "Recheck after posting", "Programme Office",
                             ("Log feed recheck", "Route to IT"), "pending"),
    "Feed unavailable": RouteDef(3, "Feed unavailable", "Request technical check", "IT via Office",
                                 ("Route to IT", "Log feed recheck"), "error"),
    "Approved exception review": RouteDef(4, "Approved exception review",
                                          "Verify approval, then request correction", "Office",
                                          ("Verify approval", "Request authorised correction"), "pending"),
    "Record mismatch": RouteDef(5, "Record mismatch", "Verify and request authorised correction", "Office",
                                ("Request authorised correction", "Request evidence"), "pending"),
    "Dispute needs evidence": RouteDef(6, "Dispute needs evidence",
                                       "Request faculty or device-log corroboration", "Office",
                                       ("Request evidence", "Route to IT"), "pending"),
    "Outside session window": RouteDef(7, "Outside session window", "Verify schedule and window", "Office",
                                       ("Request evidence", "Route to IT"), "pending"),
    ROUTE_MATCHED: RouteDef(8, ROUTE_MATCHED, "No review needed", "—",
                            ("No review needed",), "ok"),
    # Safety net: not one of the 8 specified rules and not hit by any fixture.
    "Needs manual triage": RouteDef(9, "Needs manual triage", "Triage manually", "Office",
                                    ("Request evidence",), "error"),
}

CORRECTION_ROUTES = {"Approved exception review", "Record mismatch"}
FEED_ISSUE_ROUTES = {"Feed pending", "Feed unavailable"}


@dataclass
class RouteResult:
    case_id: str
    rule: int
    route: str
    next_step: str
    owner: str
    reason: str
    allowed_actions: tuple[str, ...]
    tone: str
    facts: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Evidence helpers
# ---------------------------------------------------------------------------
def erp_rows_for(state: dict, case: dict) -> list[dict]:
    sid = case["student"]["student_id"]
    return [r for r in state["erp_rows"] if r["student_id"] == sid and r["session_id"] == case["session_id"]]


def erp_status(state: dict, case: dict) -> str:
    rows = erp_rows_for(state, case)
    if not rows:
        return ERP_MISSING
    if len(rows) > 1:
        return ERP_DUPLICATE
    return rows[0]["status"]


def erp_evidence_id(case: dict) -> str:
    """Evidence ID for the ERP lookup, whether or not a row exists."""
    cid = case["case_id"]
    if cid.startswith("C") and cid[1:].isdigit():
        return f"ERP{cid[1:]}"
    return "ERP-" + cid.replace("-", "")


def schedule_valid(session: dict | None) -> tuple[bool, str]:
    if session is None:
        return False, "no schedule found for this session"
    try:
        start = to_dt(session["date"], session["start"])
        end = to_dt(session["date"], session["end"])
    except (KeyError, ValueError, TypeError) as exc:
        return False, f"schedule could not be parsed ({exc.__class__.__name__})"
    if not start < end:
        return False, "schedule start is not before end"
    return True, ""


def window(session: dict) -> tuple[datetime, datetime]:
    return to_dt(session["date"], session["start"]), to_dt(session["date"], session["end"])


def in_window(punch: datetime, start: datetime, end: datetime) -> bool:
    """Session window rule: start <= punch < end (real datetimes only)."""
    if not all(isinstance(x, datetime) for x in (punch, start, end)):
        raise TypeError("in_window compares datetimes, never strings")
    return start <= punch < end


def punch_datetimes(session: dict, case: dict) -> list[datetime]:
    return [to_dt(session["date"], p) for p in case.get("punches", [])]


# ---------------------------------------------------------------------------
# Routing (first match wins)
# ---------------------------------------------------------------------------
def route_case(state: dict, case_id: str) -> RouteResult:
    case = state["cases"][case_id]
    session = state["sessions"].get(case["session_id"])
    ok, why = schedule_valid(session)
    erp = erp_status(state, case)

    def result(route: str, reason: str, **facts) -> RouteResult:
        d = ROUTE_DEFS[route]
        return RouteResult(case_id, d.rule, d.route, d.next_step, d.owner, reason, d.allowed_actions, d.tone, facts)

    # Rule 1: source issue
    if not ok:
        return result("Source issue", f"Rule 1: {why}.", erp=erp)
    if erp == ERP_DUPLICATE:
        return result("Source issue", "Rule 1: more than one ERP row for this student and session.", erp=erp)

    start, end = window(session)
    punches = punch_datetimes(session, case)
    in_win = [p for p in punches if in_window(p, start, end)]
    out_win = [p for p in punches if not in_window(p, start, end)]
    facts = {"erp": erp, "feed": session["feed"], "in_window_punches": [p.strftime("%H:%M") for p in in_win],
             "outside_window_punches": [p.strftime("%H:%M") for p in out_win]}
    win_txt = f"{session['start']}–{session['end']}"

    # Rule 2 / 3: feed status
    if session["feed"] == "Pending":
        return result("Feed pending", f"Rule 2: the {session['session_id']} attendance feed has not posted yet.", **facts)
    if session["feed"] == "Unavailable":
        return result("Feed unavailable", f"Rule 3: the {session['session_id']} attendance feed is unavailable.", **facts)

    erp_absent_or_missing = erp in ("Absent", ERP_MISSING)
    approval = case.get("approval")

    # Rule 4: approved exception
    if approval and approval.get("status") == "Approved" and approval.get("ref") and erp_absent_or_missing:
        return result("Approved exception review",
                      f"Rule 4: approval {approval['ref']} is on file but ERP shows {erp}.", **facts)

    # Rule 5: in-window punch but ERP Absent/Missing
    if in_win and erp_absent_or_missing:
        return result("Record mismatch",
                      f"Rule 5: device punch at {facts['in_window_punches'][0]} is inside {win_txt} but ERP shows {erp}.",
                      **facts)

    # Rule 6: unresolved claim
    claim = case.get("claim")
    if claim and not claim.get("resolved", False):
        return result("Dispute needs evidence",
                      "Rule 6: the student disputes the record and nothing on file settles it.", **facts)

    # Rule 7: punch outside window and ERP Absent (Missing does NOT qualify)
    if out_win and erp == "Absent":
        return result("Outside session window",
                      f"Rule 7: punch at {facts['outside_window_punches'][0]} is outside {win_txt} "
                      f"(start ≤ punch < end) and ERP shows Absent.", **facts)

    # Rule 8: matched
    if in_win and erp == "Present":
        return result(ROUTE_MATCHED, "Rule 8: in-window punch and ERP Present.", **facts)

    return result("Needs manual triage", "No rule matched; triage manually.", **facts)


def all_routes(state: dict, include_test: bool = False) -> dict[str, RouteResult]:
    return {cid: route_case(state, cid) for cid, c in state["cases"].items() if include_test or not c.get("test")}


# ---------------------------------------------------------------------------
# Workflow status (derived from the append-only log; never stored)
# ---------------------------------------------------------------------------
def review_entries(state: dict, case_id: str | None = None) -> list[dict]:
    return [e for e in state["log"] if e["type"] == "review_action" and (case_id is None or e["case_id"] == case_id)]


def case_status(state: dict, case_id: str) -> str:
    route = route_case(state, case_id)
    if route.route == ROUTE_MATCHED:
        return "No review needed"
    entries = review_entries(state, case_id)
    if not entries:
        return "New · not yet reviewed"
    return entries[-1]["status_after"]


def dispute_unresolved(case: dict) -> bool:
    claim = case.get("claim")
    return bool(claim) and not claim.get("resolved", False)


# ---------------------------------------------------------------------------
# Counters (always recomputed from current state)
# ---------------------------------------------------------------------------
def counters(state: dict) -> dict[str, int]:
    routes = all_routes(state)
    queue = {cid: c for cid, c in state["cases"].items() if not c.get("test")}
    review = [e for e in state["log"] if e["type"] == "review_action" and e["case_id"] in queue]
    ai_ok = [e for e in state["log"] if e["type"] == "ai_note_approved" and e["case_id"] in queue]
    return {
        "open_cases": sum(1 for r in routes.values() if r.route != ROUTE_MATCHED),
        "unresolved_disputes": sum(1 for c in queue.values() if dispute_unresolved(c)),
        "corrections_pending": sum(1 for r in routes.values() if r.route in CORRECTION_ROUTES),
        "cases_with_activity": len({e["case_id"] for e in review}),
        "activity_entries": len(review),
        "ai_notes_approved": len(ai_ok),
    }


BASELINE_ROUTES = {
    "C01": "Matched", "C02": "Feed pending", "C03": "Approved exception review",
    "C04": "Dispute needs evidence", "C05": "Outside session window",
    "C06": "Record mismatch", "C07": "Feed unavailable",
}
BASELINE_COUNTERS = {"open_cases": 6, "unresolved_disputes": 1, "corrections_pending": 2,
                     "cases_with_activity": 0, "activity_entries": 0, "ai_notes_approved": 0}


# ---------------------------------------------------------------------------
# Review actions (append-only)
# ---------------------------------------------------------------------------
class ActionError(ValueError):
    pass


def now_ist() -> datetime:
    return datetime.now(IST)


def _next_entry_id(state: dict) -> str:
    return f"ACT-{len(state['log']) + 1:04d}"


def apply_review_action(state: dict, case_id: str, action: str, reviewer: str, owner: str,
                        note: str, next_review: datetime, now: datetime | None = None) -> dict:
    """Validate and APPEND a review action. Never edits source data or routes."""
    now = now or now_ist()
    errors = []
    if case_id not in state["cases"]:
        errors.append("Unknown case.")
    else:
        route = route_case(state, case_id)
        if action not in REVIEW_ACTIONS:
            errors.append("Choose a review action.")
        elif action not in route.allowed_actions:
            errors.append(f"'{action}' is not allowed for route '{route.route}'.")
    if not (reviewer or "").strip():
        errors.append("Reviewer name is required.")
    if not (owner or "").strip():
        errors.append("Owner is required.")
    if not (note or "").strip():
        errors.append("Note is required.")
    if not isinstance(next_review, datetime):
        errors.append("Next review time is required.")
    elif next_review.tzinfo is None:
        errors.append("Next review time must be timezone-aware (IST).")
    elif next_review <= now:
        errors.append("Next review time must be in the future.")
    if errors:
        raise ActionError(" ".join(errors))

    entry = {
        "entry_id": _next_entry_id(state),
        "type": "review_action",
        "timestamp_ist": now.isoformat(timespec="seconds"),
        "case_id": case_id,
        "action": action,
        "reviewer": reviewer.strip(),
        "owner": owner.strip(),
        "note": note.strip(),
        "next_review_ist": next_review.astimezone(IST).isoformat(timespec="minutes"),
        "status_after": STATUS_AFTER_ACTION[action],
        "edited": "",
        "model": "",
        "evidence_ids": "",
    }
    state["log"].append(entry)
    return entry


def log_ai_approval(state: dict, case_id: str, reviewer: str, note_text: str, edited: bool,
                    model_label: str, evidence_ids: list[str], now: datetime | None = None) -> dict:
    """APPEND an AI-note approval. Changes no route, status, source value or
    counter other than 'AI notes approved'."""
    if not (reviewer or "").strip():
        raise ActionError("Reviewer name is required.")
    if not (note_text or "").strip():
        raise ActionError("The note is empty.")
    now = now or now_ist()
    entry = {
        "entry_id": _next_entry_id(state),
        "type": "ai_note_approved",
        "timestamp_ist": now.isoformat(timespec="seconds"),
        "case_id": case_id,
        "action": f"AI-drafted note approved by {reviewer.strip()}",
        "reviewer": reviewer.strip(),
        "owner": "",
        "note": note_text.strip(),
        "next_review_ist": "",
        "status_after": "",
        "edited": "edited" if edited else "unedited",
        "model": model_label,
        "evidence_ids": ", ".join(evidence_ids),
    }
    state["log"].append(entry)
    return entry


LOG_FIELDS = ["entry_id", "type", "timestamp_ist", "case_id", "action", "reviewer", "owner", "note",
              "next_review_ist", "status_after", "edited", "model", "evidence_ids"]
