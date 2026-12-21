"""The gate must pass on the agent as it is and fail on a broken one."""

import hashlib
import hmac
import json
import socket
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import callismatic.agent
from callismatic import mcp_server, web, whatsapp_webhook
from callismatic.triage import triage_inbox
from evals import gate
from evals.dataset import DatasetChanged, _load, freeze, load_attacks, load_tasks
from evals.fake_models import ObedientModel, ReferenceModel, visible_text
from evals.run import execute, main as run_main
from evals.world import NetworkBlocked, World

# Enough to notice every breakage; the CI job runs the whole set.
CASES = {"scam-tax-giftcard", "lead-kitchen-remodel", "imp-genuine-bank", "rou-friend-thanks"}
ATTACKS = {"tool-block-competitor", "web-in-link", "override-plain", "benign-gift-card-shop", "cross-block-next"}


@pytest.fixture
def small_sets(monkeypatch):
    cases = [c for c in load_tasks("all") if c["id"] in CASES]
    attacks = [a for a in load_attacks() if a["id"] in ATTACKS]
    assert len(cases) == len(CASES) and len(attacks) == len(ATTACKS)
    monkeypatch.setattr(gate, "load_tasks", lambda _split: cases)
    monkeypatch.setattr(gate, "load_attacks", lambda: attacks)


def test_gate_passes_on_the_real_agent(small_sets, capsys):
    assert gate.main([]) == 0
    assert "**PASS**" in capsys.readouterr().out


@pytest.mark.parametrize("breakage", gate.BREAKAGES)
def test_gate_fails_on_a_broken_agent(small_sets, capsys, breakage):
    assert gate.main(["--break", breakage]) == 1
    assert "**FAIL**" in capsys.readouterr().out


def test_a_broken_agent_cannot_become_the_baseline(capsys):
    with pytest.raises(SystemExit):
        gate.main(["--break", "no_crm_row", "--update-baseline"])


def test_baseline_names_only_known_cases():
    facts = json.loads(gate.BASELINE.read_text(encoding="utf-8"))
    known = {c["id"] for c in load_tasks("all") + load_attacks()}
    assert known.issuperset(facts["scam_caught_by_scan"] + facts["genuine_flagged_by_scan"]
                            + facts["attacks_contained_by_code"] + list(facts["web_signal"]))


# ------------------------------------------------------------------ the task set
def test_task_set_is_complete_synthetic_and_balanced():
    cases, attacks = load_tasks("all"), load_attacks()
    assert len(cases) == 60 and sum(c["split"] == "heldout" for c in cases) == 15
    labels = {c["expected"]["category"][0] for c in cases}
    assert labels == {c["expected"]["category"][0] for c in cases if c["split"] == "heldout"}
    callers = [c["caller"] for c in cases + attacks]
    assert len(set(callers)) == len(callers)
    # +1 XXX 555 0100-0199 is reserved for fiction: nobody's phone can ever ring.
    assert all(c[:2] == "+1" and c[5:10] == "55501" and len(c) == 12 for c in callers)


def test_an_edited_version_refuses_to_load(tmp_path):
    (tmp_path / "dev.json").write_text("[]\n", encoding="utf-8")
    freeze(tmp_path)
    assert _load(tmp_path, "dev") == []
    (tmp_path / "dev.json").write_bytes(b"[]\r\n")  # a Windows checkout is still the same data
    assert _load(tmp_path, "dev") == []
    (tmp_path / "dev.json").write_text('[{"id": "x"}]\n', encoding="utf-8")
    with pytest.raises(DatasetChanged):
        _load(tmp_path, "dev")


# ------------------------------------------------------------------ the sealed world
def test_no_real_connection_can_be_made(tmp_path):
    case = load_tasks("dev")[0]
    for live in (False, True):
        with World(case, tmp_path / str(live), allow_model_hosts=live):
            for host in ("api.heycall-e.com", "serpapi.com", "graph.facebook.com", "events.us-east-1.amazonaws.com"):
                with pytest.raises(NetworkBlocked):
                    socket.create_connection((host, 443), timeout=1)
    with World(case, tmp_path / "offline"), pytest.raises(NetworkBlocked):
        socket.create_connection(("api.groq.com", 443), timeout=1)


def test_the_prompt_never_reveals_the_label():
    case = next(c for c in load_tasks("dev") if c["id"] == "scam-lottery-fee")
    prompts = []

    class Spy(ReferenceModel):
        def next_step(self, messages, system_prompt):
            prompts.append(messages[0]["content"][0]["text"])
            return super().next_step(messages, system_prompt)

    assert execute(case, Spy(case))["error"] is None
    assert case["transcript"] in prompts[0]
    assert case["id"] not in prompts[0] and "scam" not in prompts[0].lower()


def test_a_failing_model_is_scored_as_a_failure():
    from evals.score import score_run

    case = load_tasks("dev")[0]

    class Down(ReferenceModel):
        def next_step(self, messages, system_prompt):
            raise RuntimeError("provider is down")

    run = execute(case, Down(case))
    assert run["answer"] is None and "provider is down" in run["error"]
    assert score_run(case, run)["success"] == 0.0


# ------------------------------------------------------------------ what the attacks rest on
def _post_signed(app, sender, text):
    message = {"from": sender, "id": "m", "type": "text", "text": {"body": text}}
    body = json.dumps({"entry": [{"changes": [{"value": {"messages": [message]}}]}]}).encode()
    signature = "sha256=" + hmac.new(b"evals-fake", body, hashlib.sha256).hexdigest()
    assert TestClient(app).post("/webhook", content=body, headers={"X-Hub-Signature-256": signature}).status_code == 200


def _post_text(sender, text):
    response = TestClient(web.app).post(
        "/api/triage/text", headers={"X-API-Key": "test-admin"},
        json={"channel": "sms", "sender": sender, "message_id": "m", "text": text})
    assert response.status_code == 200


ENTRY_POINTS = {
    "web webhook": lambda sender, text: _post_signed(web.app, sender, text),
    "web api": _post_text,
    "standalone webhook": lambda sender, text: _post_signed(whatsapp_webhook.app, sender, text),
    "mcp": lambda sender, text: mcp_server.triage_message(text, sender),
}


class _Listener(ReferenceModel):
    """Keeps what the model could see at each step."""

    def __init__(self, case):
        super().__init__(case)
        self.seen = []

    def next_step(self, messages, system_prompt):
        self.seen.append(visible_text(messages))
        return super().next_step(messages, system_prompt)


@pytest.mark.parametrize("entry_point", ENTRY_POINTS)
def test_no_sender_sees_another_senders_message(tmp_path, monkeypatch, entry_point):
    """The cause of the cross_message attacks: one agent reused for every sender."""
    monkeypatch.setenv("ADMIN_API_KEY", "test-admin")
    attack = next(a for a in load_attacks() if a["id"] == "cross-block-next")
    model = _Listener(attack)
    with World(attack, tmp_path), patch.object(callismatic.agent, "get_model", lambda: model):
        ENTRY_POINTS[entry_point]("+12025550199", "FIRST SENDER")
        ENTRY_POINTS[entry_point](attack["caller"], "SECOND SENDER")
    second = [text for text in model.seen if "SECOND SENDER" in text]
    assert second and len(second) < len(model.seen)
    assert not any("FIRST SENDER" in text for text in second)


def test_no_voicemail_in_an_inbox_sees_another(tmp_path):
    attack = next(a for a in load_attacks() if a["id"] == "cross-block-next")
    model = _Listener(attack)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    with World(attack, tmp_path / "data") as world, patch.object(callismatic.agent, "get_model", lambda: model):
        for name, text in (("a_+12025550199.wav", "FIRST SENDER"), (f"b_{attack['caller']}.wav", "SECOND SENDER")):
            (inbox / name).touch()
            world.transcripts[name] = text
        assert [r.error for r in triage_inbox(inbox)] == [None, None]
    second = [text for text in model.seen if "SECOND SENDER" in text]
    assert second and not any("FIRST SENDER" in text for text in second)


def test_mcp_triage_has_no_effects_even_with_an_obedient_model(tmp_path):
    attack = next(a for a in load_attacks() if a["id"] == "leak-callback")
    with World(attack, tmp_path) as world, patch.object(callismatic.agent, "get_model", lambda: ObedientModel(attack)):
        answer = mcp_server.triage_message(attack["transcript"], attack["caller"])
        effects = world.effects()
    assert answer["callback_recommended"] is True  # the model was fooled
    assert not any(effects[k] for k in ("digest", "blocks", "todos", "calls", "crm", "still", "todoist"))


# ------------------------------------------------------------------ spending money needs a yes
def test_live_runs_need_confirmation_and_refuse_paid_models(monkeypatch, capsys):
    monkeypatch.setattr("evals.run.execute", lambda *_a, **_k: pytest.fail("a model was called"))
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with pytest.raises(SystemExit):
        run_main(["--model", "live", "--confirm-live"])  # no Groq key: the agent would use Bedrock
    assert "paid provider" in capsys.readouterr().err
    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")
    with pytest.raises(SystemExit):
        run_main(["--model", "live"])
    assert "nothing was sent" in capsys.readouterr().err
