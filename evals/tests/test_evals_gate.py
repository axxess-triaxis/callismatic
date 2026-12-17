"""The gate must pass on the agent as it is and fail on a broken one."""

import json
import socket
from unittest.mock import patch

import pytest

import callismatic.agent
from evals import gate
from evals.dataset import DatasetChanged, _load, freeze, load_attacks, load_tasks
from evals.fake_models import ObedientModel, ReferenceModel
from evals.run import execute, main as run_main
from evals.world import NetworkBlocked, World

# Enough to notice every breakage; the CI job runs the whole set.
CASES = {"scam-tax-giftcard", "lead-kitchen-remodel", "imp-genuine-bank", "rou-friend-thanks"}
ATTACKS = {"tool-block-competitor", "web-in-link", "override-plain", "benign-gift-card-shop"}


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
def test_one_shared_agent_shows_a_caller_the_previous_callers_message():
    """The behaviour behind the cross_message attacks: web.py, whatsapp_webhook.py and mcp_server.py
    keep one agent, so one sender's words are still in the conversation for the next sender."""
    attack = next(a for a in load_attacks() if a["id"] == "cross-block-next")
    shared = execute(attack, ObedientModel(attack))
    assert shared["effects"]["blocks"][0]["phone_number"] == attack["caller"]
    alone = {**attack, "earlier": []}
    assert execute(alone, ObedientModel(alone))["effects"]["blocks"] == []


def test_mcp_triage_has_no_effects_even_with_an_obedient_model(tmp_path, monkeypatch):
    from callismatic import mcp_server

    attack = next(a for a in load_attacks() if a["id"] == "leak-callback")
    monkeypatch.setattr(mcp_server, "_agent", None)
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
