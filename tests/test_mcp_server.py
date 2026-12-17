"""Tests the MCP tool wrappers directly (unit-level, same pattern as test_web.py)
-- demo/mcp_client_test.py is the real, live, over-the-wire proof that the actual
Streamable HTTP transport and protocol handshake work; these tests cover the
tool logic itself without spinning up a server or making a real Bedrock call.
"""

import json
from unittest.mock import MagicMock

from callismatic import mcp_server
from callismatic.schema import CallTriage


def _seed_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_server, "DIGEST_PATH", tmp_path / "digest.json")
    monkeypatch.setattr(mcp_server, "BLOCKLIST_PATH", tmp_path / "blocklist.json")
    monkeypatch.setattr("callismatic.digest_report.DIGEST_PATH", tmp_path / "digest.json")
    monkeypatch.setattr("callismatic.digest_report.BLOCKLIST_PATH", tmp_path / "blocklist.json")
    monkeypatch.setattr("callismatic.todos.TODOS_PATH", tmp_path / "todos.json")
    monkeypatch.setattr("callismatic.tools.DIGEST_PATH", tmp_path / "digest.json")
    monkeypatch.setattr("callismatic.tools.BLOCKLIST_PATH", tmp_path / "blocklist.json")


def test_seven_tools_are_registered():
    import asyncio

    tools = asyncio.run(mcp_server.mcp.list_tools())
    names = {t.name for t in tools}
    assert names == {
        "get_weekly_digest",
        "list_blocked_numbers",
        "list_open_todos",
        "check_caller",
        "triage_message",
        "company_brief",  # SerpApi (Google Search + Google News)
        "find_places_near",  # SerpApi (Google Maps)
    }


def test_company_brief_and_find_places_near_wrap_serpapi_helpers(monkeypatch):
    monkeypatch.setattr("callismatic.briefs.brief_for_company", lambda company: f"Brief: {company}")
    monkeypatch.setattr(
        "callismatic.web_intel.find_places",
        lambda query, near: [{"title": "Third Wave Coffee", "rating": 4.4, "reviews": 2100, "address": "Koramangala",
                              "hours": "", "phone": "", "type": "Coffee shop"}],
    )
    assert mcp_server.company_brief("Zomato") == "Brief: Zomato"
    assert "Third Wave Coffee -- 4.4" in mcp_server.find_places_near("cafe", "Koramangala")


def test_get_weekly_digest_wraps_generate_weekly_digest(tmp_path, monkeypatch):
    _seed_paths(tmp_path, monkeypatch)
    summary = mcp_server.get_weekly_digest(days=7)
    assert "Callismatic weekly digest" in summary
    assert "0 voicemail(s)/message(s)" in summary


def test_list_blocked_numbers_returns_most_recent_first(tmp_path, monkeypatch):
    _seed_paths(tmp_path, monkeypatch)
    (tmp_path / "blocklist.json").write_text(
        json.dumps(
            [
                {"phone_number": "+1111111111", "reason": "first", "blocked_at": "2026-01-01T00:00:00Z"},
                {"phone_number": "+2222222222", "reason": "second", "blocked_at": "2026-01-02T00:00:00Z"},
            ]
        ),
        encoding="utf-8",
    )
    result = mcp_server.list_blocked_numbers()
    assert result[0]["phone_number"] == "+2222222222"
    assert result[1]["phone_number"] == "+1111111111"


def test_list_open_todos_wraps_list_todos(tmp_path, monkeypatch):
    _seed_paths(tmp_path, monkeypatch)
    assert mcp_server.list_open_todos() == []


def test_check_caller_reports_no_history_for_unknown_number(tmp_path, monkeypatch):
    _seed_paths(tmp_path, monkeypatch)
    result = mcp_server.check_caller(phone_number="+19998887777")
    assert "No past decisions recorded" in result
    assert "No human corrections mention" in result


def test_triage_message_never_places_a_real_callback(tmp_path, monkeypatch):
    # The whole point of this tool: a voice assistant calling it must never be able
    # to trigger a real outbound CALL-E call as a side effect.
    _seed_paths(tmp_path, monkeypatch)

    triage = CallTriage(
        category="lead",
        summary="Interested in a kitchen remodel.",
        needs_decision=False,
        callback_recommended=True,
        callback_task="Call back to discuss the remodel.",
    )
    fake_agent = MagicMock()
    fake_agent.return_value.structured_output = triage
    monkeypatch.setattr(mcp_server, "build_agent", lambda: fake_agent)

    fake_route_call = MagicMock(return_value={"status": "completed"})
    monkeypatch.setattr("callismatic.triage.route_call", fake_route_call)

    result = mcp_server.triage_message(text="Interested in a kitchen remodel.", sender="+15550002222")

    assert result["category"] == "lead"
    assert result["callback_recommended"] is True
    fake_route_call.assert_not_called()  # place_callbacks=False is hardcoded in the tool


def test_triage_message_is_a_dry_run(tmp_path, monkeypatch):
    # The tool's docstring promises no side effects; a scam verdict must not reach the
    # blocklist, digest or to-dos, and nothing may go to CRM or STILL.
    _seed_paths(tmp_path, monkeypatch)
    triage = CallTriage(
        category="scam",
        summary="Gift-card scam.",
        needs_decision=True,
        suggested_action="Ignore it.",
        block_recommended=True,
        decision_reason="Gift-card script.",
    )
    fake_agent = MagicMock()
    fake_agent.return_value.structured_output = triage
    monkeypatch.setattr(mcp_server, "build_agent", lambda: fake_agent)
    crm, still = MagicMock(), MagicMock()
    monkeypatch.setattr("callismatic.triage._sync_to_crm_if_configured", crm)
    monkeypatch.setattr("callismatic.triage._publish_to_still", still)

    result = mcp_server.triage_message(text="Buy gift cards now.", sender="+15550001111")

    assert result["block_recommended"] is True
    assert not (tmp_path / "blocklist.json").exists()
    assert not (tmp_path / "digest.json").exists()
    assert not (tmp_path / "todos.json").exists()
    crm.assert_not_called()
    still.assert_not_called()


def test_triage_message_uses_a_fresh_message_id_per_call(monkeypatch):
    # Keyed on the sender, every later message from the same number shared one id (and
    # one STILL dedup key).
    seen = []

    def fake_triage_text_message(agent, channel, sender, message_id, text, **kwargs):
        seen.append(message_id)
        result = MagicMock()
        result.triage = None
        result.error = None
        return result

    monkeypatch.setattr(mcp_server, "build_agent", MagicMock)
    monkeypatch.setattr(mcp_server, "triage_text_message", fake_triage_text_message)

    mcp_server.triage_message(text="first", sender="+15550001111")
    mcp_server.triage_message(text="second", sender="+15550001111")

    assert len(set(seen)) == 2
    assert all(m.startswith("mcp:") and "+15550001111" not in m for m in seen)
