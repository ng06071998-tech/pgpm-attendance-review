"""End-to-end UI tests with Streamlit's AppTest: runs the real app.py headlessly
and walks the guided demo."""

import json

import pytest
from streamlit.testing.v1 import AppTest

from pathlib import Path

import core.ai as ai_mod

APP = str(Path(__file__).resolve().parent.parent / "app.py")

TIMEOUT = 90


def metrics(at) -> dict:
    return {m.label: int(m.value) for m in at.metric}


def click(at, label=None, key=None):
    btns = [b for b in at.button if (key and b.key == key) or (label and b.label == label)]
    assert btns, f"button not found: {label or key}"
    btns[0].click()
    return at.run()


def log_action(at, cid, action, reviewer="Nikita", note="Demo note"):
    at.selectbox(key=f"act_action_{cid}").select(action)
    at.text_input(key=f"act_reviewer_{cid}").input(reviewer)
    at.text_area(key=f"act_note_{cid}").input(note)
    # Form values are committed by the submit itself, so no intermediate run.
    return click(at, label="Log action")


def all_markdown(at) -> str:
    return "\n".join(m.value for m in at.markdown)


@pytest.fixture
def at():
    app = AppTest.from_file(APP, default_timeout=TIMEOUT)
    app.run()
    assert not app.exception
    return app


def test_baseline_view(at):
    assert metrics(at) == {"Open review cases": 6, "Unresolved disputes": 1, "Corrections pending": 2,
                           "Cases with activity": 0, "Activity entries": 0, "AI notes approved": 0}
    md = all_markdown(at)
    assert "Synthetic data · No live ERP connection" in md
    assert "Group 6 · Evidence and dispute workflow" in md
    assert at.title[0].value == "PGPM Attendance Review"
    # Open filter hides the Matched case C01
    assert not any(b.key == "pick_C01" for b in at.button)


def test_filters_and_search(at):
    at.radio(key="queue_filter").set_value("All samples").run()
    assert any(b.key == "pick_C01" for b in at.button)
    at.radio(key="queue_filter").set_value("Disputed").run()
    picks = [b.key for b in at.button if b.key and b.key.startswith("pick_")]
    assert picks == ["pick_C04"]
    at.radio(key="queue_filter").set_value("Feed issues").run()
    picks = [b.key for b in at.button if b.key and b.key.startswith("pick_")]
    assert picks == ["pick_C02", "pick_C07"]
    at.radio(key="queue_filter").set_value("All samples").run()
    at.text_input(key="queue_search").input("c05").run()
    picks = [b.key for b in at.button if b.key and b.key.startswith("pick_")]
    assert picks == ["pick_C05"]


def test_guided_demo_end_to_end(at):
    # 1. Reset with confirmation
    at = click(at, key="reset_ask")
    assert any(b.key == "reset_yes" for b in at.button)
    at = click(at, key="reset_yes")

    # 2. C02 feed recheck
    at = click(at, key="demo_c02")
    at = log_action(at, "C02", "Log feed recheck")
    assert any("Logged 'Log feed recheck' on C02" in s.value for s in at.success)
    assert metrics(at)["Activity entries"] == 1

    # 3. C03 verify approval; correction stays pending
    at = click(at, key="demo_c03")
    at = log_action(at, "C03", "Verify approval")
    m = metrics(at)
    assert m["Corrections pending"] == 2 and m["Activity entries"] == 2

    # 4. C04 request evidence, draft and approve AI note
    at = click(at, key="demo_c04")
    at = log_action(at, "C04", "Request evidence")
    assert "Awaiting evidence" in all_markdown(at)
    at = click(at, key="draft_C04")
    md = all_markdown(at)
    assert "Canned demo draft · no live AI" in md
    assert "device battery or fault" in md and "6% battery" in md
    for eid in ("ATT-C04-1", "ATT-C04-2", "ATT-C04-3"):
        assert f'href="#ai-ev-{eid}"' in md and f'id="ai-ev-{eid}"' in md
    at.text_input(key="ai_reviewer_C04").input("Nikita").run()
    at = click(at, key="approve_C04")
    m = metrics(at)
    assert m == {"Open review cases": 6, "Unresolved disputes": 1, "Corrections pending": 2,
                 "Cases with activity": 3, "Activity entries": 3, "AI notes approved": 1}
    assert "Status: Awaiting evidence" in all_markdown(at)
    log = at.session_state.app["log"]
    assert log[-1]["action"] == "AI-drafted note approved by Nikita"
    assert log[-1]["edited"] == "unedited" and log[-1]["model"] == "canned"

    # 5. Checks panels show full passes; export contains all 4 entries
    md = all_markdown(at)
    assert "**29 / 29 passed**" in md and "**44 / 44 passed**" in md and "**13 / 13 passed**" in md
    assert len(at.session_state.app["log"]) == 4

    # Reset restores the baseline
    at = click(at, key="reset_ask")
    at = click(at, key="reset_yes")
    assert metrics(at)["Activity entries"] == 0 and at.session_state.app["log"] == []


def test_action_requires_fields(at):
    at = click(at, key="demo_c04")
    at = log_action(at, "C04", "Request evidence", reviewer="")
    assert any("Reviewer name is required" in e.value for e in at.error)
    assert at.session_state.app["log"] == []


def test_edited_note_with_verdict_is_blocked(at):
    at = click(at, key="demo_c04")
    at = click(at, key="draft_C04")
    at.text_input(key="ai_reviewer_C04").input("Nikita").run()
    at.radio(key="ai_mode_C04").set_value("Edit then approve").run()
    at.text_area(key="ai_edit_C04").input("The student was present. Close it.").run()
    at = click(at, key="approve_C04")
    assert any("Edited note not approved" in e.value for e in at.error)
    assert metrics(at)["AI notes approved"] == 0
    # A safe edit is accepted and flagged as edited
    at.text_area(key="ai_edit_C04").input("Battery at 6% on BIO-A [ATT-C04-1]. Request evidence.").run()
    at = click(at, key="approve_C04")
    assert metrics(at)["AI notes approved"] == 1
    assert at.session_state.app["log"][-1]["edited"] == "edited"


def test_live_mode_with_secret_falls_back_on_error(monkeypatch):
    def boom(*a, **k):
        raise TimeoutError("simulated")
    monkeypatch.setattr(ai_mod, "call_gemini", boom)
    app = AppTest.from_file(APP, default_timeout=TIMEOUT)
    app.secrets["GEMINI_API_KEY"] = "test-key-do-not-show"
    app.secrets["LLM_MODEL"] = "gemini-test"
    app.run()
    assert "Live AI configured · gemini-test" in all_markdown(app)
    app = click(app, key="demo_c04")
    app = click(app, key="draft_C04")
    assert "Canned demo draft · no live AI" in all_markdown(app)
    assert any("Live AI unavailable" in w.value for w in app.warning)
    everything = json.dumps([e.value for e in list(app.markdown) + list(app.warning) + list(app.caption)], default=str)
    assert "test-key-do-not-show" not in everything


def test_live_mode_success(monkeypatch):
    monkeypatch.setattr(ai_mod, "call_gemini",
                        lambda packet_json, *a, **k: ai_mod.canned_raw(json.loads(packet_json)["case_id"]))
    app = AppTest.from_file(APP, default_timeout=TIMEOUT)
    app.secrets["GEMINI_API_KEY"] = "k"
    app.secrets["LLM_MODEL"] = "gemini-test"
    app.run()
    app = click(app, key="demo_c04")
    app = click(app, key="draft_C04")
    assert "Live AI · gemini-test" in all_markdown(app)
    app.text_input(key="ai_reviewer_C04").input("Nikita").run()
    app = click(app, key="approve_C04")
    assert app.session_state.app["log"][-1]["model"] == "gemini-test"
    app = click(app, key="run_live_checks")
    assert "**44 / 44 passed**" in all_markdown(app).split("Live mode")[-1]
