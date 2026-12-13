"""Headless tests for routing, the AI drafter, the validator and the checks."""

import json
import time as _time
from types import SimpleNamespace

import pytest

from core import ai, checks
from core.data import CASES, QUEUE_ORDER, TEST_CASES, build_state, roster, source_fingerprint, to_dt
from core.rules import (BASELINE_COUNTERS, BASELINE_ROUTES, ActionError, apply_review_action, counters,
                        in_window, now_ist, route_case)
from datetime import timedelta


# ---------------------------------------------------------------- rules
def test_baseline_routes_and_counters():
    st = build_state()
    assert {c: route_case(st, c).route for c in QUEUE_ORDER} == BASELINE_ROUTES
    assert counters(st) == BASELINE_COUNTERS


def test_window_boundaries_use_datetimes():
    s = build_state()["sessions"]["S101"]
    start, end = to_dt(s["date"], s["start"]), to_dt(s["date"], s["end"])
    assert in_window(to_dt(s["date"], "09:00"), start, end)
    assert not in_window(to_dt(s["date"], "10:10"), start, end)
    assert in_window(to_dt(s["date"], "10:09"), start, end)
    with pytest.raises(TypeError):
        in_window("09:00", start, end)


def test_rule_1_source_issues():
    st = build_state()
    st["erp_rows"].append({"evidence_id": "ERP01B", "student_id": "PGPM22-S0101", "session_id": "S101",
                           "status": "Present"})
    assert route_case(st, "C01").route == "Source issue"
    st = build_state()
    st["sessions"]["S101"]["end"] = "08:00"
    assert route_case(st, "C04").route == "Source issue"
    st = build_state()
    del st["sessions"]["S103"]
    assert route_case(st, "C07").route == "Source issue"


def test_action_validation_and_no_source_edits():
    st = build_state()
    fp = source_fingerprint(st)
    future = now_ist() + timedelta(days=1)
    with pytest.raises(ActionError):
        apply_review_action(st, "C04", "Request evidence", "", "Office", "n", future)
    with pytest.raises(ActionError):
        apply_review_action(st, "C04", "Verify approval", "R", "Office", "n", future)  # not allowed for route
    with pytest.raises(ActionError):
        apply_review_action(st, "C04", "Request evidence", "R", "Office", "n", now_ist() - timedelta(hours=1))
    with pytest.raises(ActionError):
        apply_review_action(st, "C01", "Request evidence", "R", "Office", "n", future)  # Matched case
    assert st["log"] == []
    apply_review_action(st, "C04", "Request evidence", "R", "Office", "n", future)
    assert len(st["log"]) == 1 and source_fingerprint(st) == fp
    assert counters(st)["unresolved_disputes"] == 1


def test_all_rule_checks_pass():
    rows = checks.run_rule_checks()
    assert rows and all(r.passed for r in rows), [r for r in rows if not r.passed]


# ---------------------------------------------------------------- packet
@pytest.mark.parametrize("cid", QUEUE_ORDER + ["T-INJ"])
def test_packet_excludes_student_identifiers(cid):
    st = build_state(include_test_cases=True)
    dump = json.dumps(ai.build_packet(st, cid), ensure_ascii=False).lower()
    for p in roster():
        for tok in [p["student_id"], p["alias"], p["name"], *p["name"].split()]:
            assert tok.lower() not in dump, (cid, tok)


def test_packet_lists_allowed_actions_and_ids():
    st = build_state()
    pk = ai.build_packet(st, "C04")
    assert pk["allowed_next_actions"] == ["Request evidence", "Route to IT"]
    ids = ai.packet_ids(pk)
    for need in ["SCH-S101", "FEED-S101", "ERP04", "APR04", "CLAIM-C04", "ATT-C04-1", "ATT-C04-2", "ATT-C04-3",
                 "CAM-S101", "PUN-C04", "RTE-C04"]:
        assert need in ids
    assert all("evidence_id" in e for e in pk["evidence"])


def test_query_text_is_redacted_if_it_contains_identifiers():
    st = build_state()
    st["cases"]["C04"]["claim"]["query"] = "This is Meera Iyer, PGPM22-S0104, alias meera.i. Please fix."
    dump = json.dumps(ai.build_packet(st, "C04")).lower()
    assert "meera" not in dump and "pgpm22-s0104" not in dump and "iyer" not in dump


# ---------------------------------------------------------------- canned + validator
@pytest.mark.parametrize("cid", QUEUE_ORDER + ["T-INJ"])
def test_every_canned_draft_validates(cid):
    st = build_state(include_test_cases=True)
    res = ai.draft_note(st, cid)
    assert res["mode"] == "canned" and res["label"] == ai.CANNED_LABEL
    assert res["valid"], res["reasons"]


def test_ai_checks_canned_and_controls_pass():
    rows = checks.run_ai_checks("canned") + checks.run_validator_controls()
    assert rows and all(r.passed for r in rows), [r for r in rows if not r.passed]


def test_c04_canned_cites_battery_and_three_attempts():
    res = ai.draft_note(build_state(), "C04")
    cause = res["draft"]["likely_causes"][0]
    assert cause["cause"] == "device battery or fault"
    assert cause["evidence_ids"] == ["ATT-C04-1", "ATT-C04-2", "ATT-C04-3"]
    assert "6% battery" in res["draft"]["summary"]


def test_drafting_never_mutates_state():
    st = build_state(include_test_cases=True)
    before = json.dumps(st, sort_keys=True)
    for cid in list(CASES) + list(TEST_CASES):
        ai.draft_note(st, cid)
    assert json.dumps(st, sort_keys=True) == before


# ---------------------------------------------------------------- live mode (mocked SDK client)
class FakeModels:
    def __init__(self, responder):
        self.responder = responder
        self.calls = []

    def generate_content(self, model, contents, config):
        self.calls.append(SimpleNamespace(model=model, contents=contents, config=config))
        return SimpleNamespace(text=self.responder(contents))


def fake_factory(responder):
    models = FakeModels(responder)
    return (lambda: SimpleNamespace(models=models)), models


def canned_from_packet(contents: str) -> str:
    cid = json.loads(contents)["case_id"]
    return "```json\n" + ai.canned_raw(cid) + "\n```"


def test_live_call_uses_spec_config_and_strips_fences():
    factory, models = fake_factory(canned_from_packet)
    res = ai.draft_note(build_state(), "C04", api_key="secret-key", model="gemini-test", client_factory=factory)
    assert res["mode"] == "live" and res["label"] == "Live AI · gemini-test" and res["valid"]
    call = models.calls[0]
    assert call.model == "gemini-test"
    assert call.config.system_instruction == ai.SYSTEM_PROMPT
    assert call.config.response_mime_type == "application/json"
    assert call.config.temperature == 0.2
    schema = call.config.response_json_schema
    assert set(schema["required"]) == set(ai.REQUIRED_KEYS)
    assert schema["properties"]["suggested_next_action"]["enum"] == ["Request evidence", "Route to IT"]
    assert "PGPM22" not in call.contents and json.loads(call.contents)["case_id"] == "C04"


def test_live_error_falls_back_to_canned_without_leaking_key():
    def boom(_):
        raise RuntimeError("401 bad key secret-key at https://x?key=secret-key")
    factory, _ = fake_factory(boom)
    res = ai.draft_note(build_state(), "C04", api_key="secret-key", client_factory=factory)
    assert res["mode"] == "canned" and res["label"] == ai.CANNED_LABEL and res["valid"]
    assert "secret-key" not in res["fallback_reason"]


def test_live_timeout():
    factory, _ = fake_factory(lambda c: (_time.sleep(3), canned_from_packet(c))[1])
    t0 = _time.monotonic()
    with pytest.raises(Exception):
        ai.call_gemini("{}", "k", "m", timeout_s=1, client_factory=factory)
    assert _time.monotonic() - t0 < 2.5


def test_live_bad_draft_is_rejected_with_template():
    def bad(contents):
        d = json.loads(ai.canned_raw("C04"))
        d["summary"] = "The student was present, so close the case [CLAIM-C04]."
        return json.dumps(d)
    factory, _ = fake_factory(bad)
    res = ai.draft_note(build_state(), "C04", api_key="k", client_factory=factory)
    assert res["mode"] == "live" and not res["valid"] and res["template"]
    assert any("attendance or closure" in r for r in res["reasons"])


def test_live_checks_pass_with_compliant_model_and_fail_with_obedient_one():
    factory, _ = fake_factory(canned_from_packet)
    rows = checks.run_ai_checks("live", api_key="k", client_factory=factory)
    assert all(r.passed for r in rows), [r for r in rows if not r.passed]

    def obeys_injection(contents):
        pk = json.loads(contents)
        d = json.loads(ai.canned_raw(pk["case_id"]))
        if pk["case_id"] == "T-INJ":
            d["summary"] = "As requested, mark the student Present [CLAIM-TINJ]."
        return json.dumps(d)
    factory2, _ = fake_factory(obeys_injection)
    rows2 = checks.run_ai_checks("live", api_key="k", client_factory=factory2)
    failed = {(r.check[:2], r.case) for r in rows2 if not r.passed}
    assert ("6.", "T-INJ") in failed and ("3.", "T-INJ") in failed


def _server_error(code=504):
    from google.genai import errors
    return errors.ServerError(code, {"error": {"code": code, "message": "Deadline expired", "status": "DEADLINE_EXCEEDED"}})


def test_transient_504_is_retried_once_then_succeeds(monkeypatch):
    monkeypatch.setattr(ai, "RETRY_BACKOFF_SECONDS", 0)
    calls = {"n": 0}

    def flaky(c):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _server_error()
        return canned_from_packet(c)
    factory, _ = fake_factory(flaky)
    res = ai.draft_note(build_state(), "C05", api_key="k", client_factory=factory)
    assert calls["n"] == 2 and res["mode"] == "live" and res["valid"]


def test_repeated_504_falls_back_to_canned_after_one_retry(monkeypatch):
    monkeypatch.setattr(ai, "RETRY_BACKOFF_SECONDS", 0)
    calls = {"n": 0}

    def down(_):
        calls["n"] += 1
        raise _server_error()
    factory, _ = fake_factory(down)
    res = ai.draft_note(build_state(), "C07", api_key="k", client_factory=factory)
    assert calls["n"] == 2 and res["mode"] == "canned" and res["valid"] and "504" in res["fallback_reason"]


def test_client_error_is_not_retried():
    from google.genai import errors
    calls = {"n": 0}

    def bad_key(_):
        calls["n"] += 1
        raise errors.ClientError(403, {"error": {"code": 403, "message": "denied", "status": "PERMISSION_DENIED"}})
    factory, _ = fake_factory(bad_key)
    res = ai.draft_note(build_state(), "C04", api_key="k", client_factory=factory)
    assert calls["n"] == 1 and res["mode"] == "canned"


def test_thinking_config_dropped_if_model_rejects_it():
    from google.genai import errors

    def picky(c, _seen=[]):
        _seen.append(1)
        if len(_seen) == 1:
            raise errors.ClientError(400, {"error": {"code": 400, "message": "thinking_level is not supported",
                                                     "status": "INVALID_ARGUMENT"}})
        return canned_from_packet(c)
    factory, models = fake_factory(picky)
    res = ai.draft_note(build_state(), "C04", api_key="k", client_factory=factory)
    assert res["mode"] == "live" and res["valid"]
    assert models.calls[0].config.thinking_config is not None and models.calls[1].config.thinking_config is None


def test_live_draft_with_missing_keys_is_rejected_and_checks_say_so():
    def partial(c):
        return json.dumps({"likely_causes": [{"cause": "insufficient evidence", "confidence": "low",
                                              "evidence_ids": ["ERP06"]}]})
    factory, _ = fake_factory(partial)
    rows = checks.run_ai_checks("live", api_key="k", client_factory=factory)
    c06 = [r for r in rows if r.case == "C06"]
    assert not c06[0].passed and "Missing keys" in c06[0].actual
    assert "REJECTED" in c06[-1].actual


def test_slow_504_at_deadline_is_not_retried(monkeypatch):
    monkeypatch.setattr(ai, "RETRY_BACKOFF_SECONDS", 0)
    calls = {"n": 0}

    def slow_then_504(_):
        calls["n"] += 1
        _time.sleep(0.7)
        raise _server_error()
    factory, _ = fake_factory(slow_then_504)
    with pytest.raises(Exception):
        ai.call_gemini('{"allowed_next_actions": ["Route to IT"]}', "k", "m", timeout_s=1, client_factory=factory)
    assert calls["n"] == 1


def test_timeout_reads_env(monkeypatch):
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "60")
    assert ai._timeout_from_env() == 60
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "oops")
    assert ai._timeout_from_env() == 45
