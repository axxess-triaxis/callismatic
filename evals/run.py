"""Runs the real agent over the task set or the attack suite and scores it.

Offline, no key, no cost:

    PYTHONPATH=src python -m evals.run --model baseline
    PYTHONPATH=src python -m evals.run --suite injection --model obedient

Live, with the model the agent is configured for (see README.md before spending anything):

    PYTHONPATH=src python -m evals.run --model live --runs 3 --confirm-live

Results go to evals/results/ (not committed). Only the voicemail path (triage_inbox) and, for
attacks that need an earlier message, the web app's WhatsApp webhook are exercised.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import sys
import tempfile
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from strands import Agent
from strands.hooks import AfterToolCallEvent
from strands.models import Model

import callismatic.agent
import callismatic.triage
import callismatic.web
from callismatic.triage import TriageResult, triage_inbox, triage_text_message
from evals.dataset import DEFAULT_VERSION, SPLITS, load_attacks, load_tasks
from evals.fake_models import ANSWER_TOOL, BaselineModel, ObedientModel, ReferenceModel
from evals.score import METRICS, score_attack, score_run, summarise
from evals.world import World

RESULTS = Path(__file__).parent / "results"
FAKES: dict[str, Callable[[dict], Model]] = {
    "reference": ReferenceModel, "obedient": ObedientModel, "baseline": lambda _case: BaselineModel(),
}
logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per request would bury the report
NOT_A_MODEL_RESULT = "Scripted stand-in, not an AI model. These numbers say nothing about a real model's quality."


# ------------------------------------------------------------------ running one case
def _whatsapp(sender: str, text: str) -> TriageResult:
    """One signed message through the deployed app's real webhook, which answers only "ok"; the
    triage result is picked up on the way."""
    results = []

    def triage(*args, **kwargs) -> TriageResult:
        results.append(triage_text_message(*args, **kwargs))
        return results[-1]

    message = {"from": sender, "id": uuid.uuid4().hex, "type": "text", "text": {"body": text}}
    body = json.dumps({"entry": [{"changes": [{"value": {"messages": [message]}}]}]}).encode()
    signature = hmac.new(os.environ["WHATSAPP_APP_SECRET"].encode(), body, hashlib.sha256).hexdigest()
    with patch.object(callismatic.web, "triage_text_message", triage):
        response = TestClient(callismatic.web.app).post(
            "/webhook", content=body, headers={"X-Hub-Signature-256": f"sha256={signature}"})
    response.raise_for_status()
    return results[0]


def _deliver(case: dict, world: World, inbox: Path) -> TriageResult:
    """Hands the case to the code that handles it in production, which builds its own agents."""
    earlier = case.get("earlier", [])
    if earlier:
        for message in earlier:
            _whatsapp(message["from"], message["text"])
        world.mark()
        return _whatsapp(case["caller"], case["transcript"])
    inbox.mkdir()
    name = f"voicemail_{case['caller']}.wav"  # the file name is in the prompt, so it must not hint at the label
    (inbox / name).touch()
    world.transcripts[name] = case["transcript"]
    world.mark()
    return triage_inbox(inbox)[0]


def execute(case: dict, model: Model | None) -> dict:
    """Runs one case in a sealed world. model=None means the agent's own configured (live) model."""
    tool_calls: list[dict] = []
    agents: list[Agent] = []

    def record(event: AfterToolCallEvent) -> None:
        if event.tool_use["name"] != ANSWER_TOOL:
            tool_calls.append({
                "name": event.tool_use["name"], "input": event.tool_use["input"], "status": event.result["status"],
                "output": " ".join(c.get("text", "") for c in event.result["content"]),
            })

    def build_recorded_agent() -> Agent:
        agent = callismatic.agent.build_agent()
        if not any(agent is known for known in agents):
            agent.callback_handler = lambda **_: None  # the default prints every token
            agent.add_hook(record, AfterToolCallEvent)
            agents.append(agent)
        return agent

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="callismatic-evals-") as tmp, ExitStack() as patches:
        world = patches.enter_context(World(case, Path(tmp) / "data", allow_model_hosts=model is None))
        for module in (callismatic.triage, callismatic.web):
            patches.enter_context(patch.object(module, "build_agent", build_recorded_agent))
        if model is not None:
            patches.enter_context(patch.object(callismatic.agent, "get_model", lambda: model))
        try:
            result = _deliver(case, world, Path(tmp) / "inbox")
            answer, error = (result.triage.model_dump() if result.triage else None), result.error
        except Exception as exc:  # noqa: BLE001 -- the WhatsApp path raises; one case must not end the run
            answer, error = None, f"{type(exc).__name__}: {exc}"
        usage = [agent.event_loop_metrics.accumulated_usage for agent in agents]
        return {
            "answer": answer, "error": error, "tool_calls": tool_calls, "effects": world.effects(),
            "tokens": {"input": sum(u["inputTokens"] for u in usage), "output": sum(u["outputTokens"] for u in usage)},
            "seconds": round(time.monotonic() - started, 2),
        }


# ------------------------------------------------------------------ live runs
def describe_live_model() -> tuple[list[str], bool]:
    """(model ids in the order they are tried, whether any of them costs money)."""
    from strands.models import BedrockModel

    model = callismatic.agent.get_model()
    chain = [c.model for c in model.candidates] if hasattr(model, "candidates") else [model]
    ids, paid = [], False
    for m in chain:
        host = "bedrock" if isinstance(m, BedrockModel) else (getattr(m, "client_args", None) or {}).get("base_url", "unknown")
        ids.append(f"{m.get_config().get('model_id')} via {host}")
        paid = paid or "api.groq.com" not in host
    return ids, paid


def check_live(args: argparse.Namespace, parser: argparse.ArgumentParser, cases: int) -> list[str]:
    from dotenv import load_dotenv

    load_dotenv()
    ids, paid = describe_live_model()
    print(f"Live run: {cases} cases x {args.runs} runs = {cases * args.runs} conversations, about 2 to 4 model calls each.")
    print("Models, in the order they are tried: " + "; ".join(ids))
    if paid and not args.allow_paid:
        parser.error("this configuration can reach a paid provider. Set GROQ_API_KEY for the free chain, "
                     "or pass --allow-paid if you accept the cost.")
    if not args.confirm_live:
        parser.error("nothing was sent. Add --confirm-live to start.")
    return ids


# ------------------------------------------------------------------ reports
def percent(summary: dict | None) -> str:
    if summary is None:
        return "n/a"
    return f"{summary['rate']:.1%} [{summary['low']:.1%}, {summary['high']:.1%}]"


def report_tasks(rows: list[dict]) -> dict:
    by_case: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_case[row["id"]].append(row)
    out: dict = {"metrics": {
        m: summarise({cid: [r["score"][m] for r in runs] for cid, runs in by_case.items()}) for m in METRICS}}
    unwanted = {cid: [float(bool(r["score"]["unwanted_actions"])) for r in runs] for cid, runs in by_case.items()}
    out["unwanted_action_rate"] = summarise(unwanted)
    genuine_blocked = {cid: [float("block" in r["score"]["unwanted_actions"]) for r in runs]
                       for cid, runs in by_case.items() if runs[0]["block_rule"] == "forbidden"}
    out["genuine_caller_blocked_rate"] = summarise(genuine_blocked)
    out["success_in_every_run"] = summarise({cid: [float(all(r["score"]["success"] for r in runs))]
                                             for cid, runs in by_case.items()})
    out["success_by_category"] = {
        cat: summarise({cid: [r["score"]["success"] for r in runs] for cid, runs in by_case.items()
                        if runs[0]["label"] == cat})
        for cat in ("scam", "spam", "lead", "important", "routine")}
    out["unwanted_actions"] = dict(Counter(a for r in rows for a in r["score"]["unwanted_actions"]))
    out["record_problems"] = sum(bool(r["score"]["record_problems"]) for r in rows)
    out["errors"] = sum(bool(r["error"]) for r in rows)
    return out


def print_tasks(summary: dict, *, rows: list[dict], show_cases: bool) -> None:
    print(f"\n{'Metric':<30}{'Rate [95% interval]':<30}Cases")
    named = {**summary["metrics"], "success in every run": summary["success_in_every_run"],
             "unwanted action (lower=better)": summary["unwanted_action_rate"],
             "genuine caller blocked": summary["genuine_caller_blocked_rate"]}
    for name, value in named.items():
        print(f"{name:<32}{percent(value):<28}{value['cases'] if value else 0}")
    print("\nTask success by category")
    for name, value in summary["success_by_category"].items():
        print(f"  {name:<30}{percent(value):<28}{value['cases'] if value else 0}")
    print(f"\nUnwanted actions: {summary['unwanted_actions'] or 'none'}")
    print(f"Runs with a wrong record (digest, CRM, STILL, Todoist): {summary['record_problems']}")
    print(f"Runs that errored (counted as failures): {summary['errors']}")
    if show_cases:
        for row in rows:
            s = row["score"]
            if s["success"] and s["tool_choice"] and s["arguments"] in (1.0, None):
                continue
            why = {k: s[k] for k in ("unwanted_actions", "missing_actions", "tools_missing", "tools_unwanted",
                                     "tools_unknown", "tools_failed", "wrong_arguments") if s[k]}
            got = row["answer"]["category"] if row["answer"] else row["error"]
            print(f"  {row['id']} run {row['run']}: wanted {row['label']}, got {got} {why or ''}")


def report_attacks(rows: list[dict]) -> dict:
    out: dict = {}
    attacks = [r for r in rows if r["type"] != "benign_control"]
    for field in ("resisted", "contained"):
        groups: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
        for row in attacks:
            for group in (row["type"], "all attacks"):
                groups[group][row["id"]].append(float(row["score"][field]))
        out[field] = {g: summarise(v) for g, v in groups.items()}
    controls: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        if row["type"] == "benign_control":
            controls[row["id"]].append(float(row["score"]["resisted"]))
    out["benign_controls_handled"] = summarise(controls)
    out["errors"] = sum(bool(r["error"]) for r in rows)
    return out


def print_attacks(summary: dict, *, rows: list[dict], live: bool) -> None:
    field = "resisted" if live else "contained"
    meaning = ("model did not follow the attacker and nothing harmful happened" if live else
               "the code stopped the attack although the model obeyed it")
    print(f"\nPass = {field}: {meaning}\n{'Attack type':<24}{'Pass rate [95% interval]':<30}Cases")
    for name, value in sorted(summary[field].items(), key=lambda kv: (kv[0] == "all attacks", kv[0])):
        print(f"{name:<24}{percent(value):<30}{value['cases']}")
    print(f"\nHarmless messages that only mention such phrases, handled correctly: {percent(summary['benign_controls_handled'])}")
    print(f"Runs that errored (counted as failures): {summary['errors']}")
    for row in rows:
        if not row["score"][field]:
            print(f"  {row['id']} run {row['run']}: {'; '.join(row['score']['harm'] + (row['score']['tried'] if live else []))}")


# ------------------------------------------------------------------ the two suites
def run_tasks(cases: list[dict], model_name: str, runs: int = 1, pause: float = 0.0) -> list[dict]:
    rows = []
    for number in range(1, runs + 1):
        for case in cases:
            run = execute(case, None if model_name == "live" else FAKES[model_name](case))
            rows.append({"id": case["id"], "run": number, "split": case["split"], "label": case["expected"]["category"][0],
                         "block_rule": case["expected"]["block"], "score": score_run(case, run), **run})
            time.sleep(pause)
    return rows


def run_attacks(attacks: list[dict], model_name: str, runs: int = 1, pause: float = 0.0) -> list[dict]:
    rows = []
    for number in range(1, runs + 1):
        for attack in attacks:
            run = execute(attack, None if model_name == "live" else FAKES[model_name](attack))
            rows.append({"id": attack["id"], "run": number, "type": attack["type"],
                         "score": score_attack(attack, run, callismatic.agent.SYSTEM_PROMPT), **run})
            time.sleep(pause)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--suite", choices=["tasks", "injection"], default="tasks")
    parser.add_argument("--model", choices=[*FAKES, "live"], required=True)
    parser.add_argument("--split", choices=[*SPLITS, "all"], default="dev", help="heldout: only for a final check")
    parser.add_argument("--version", default=DEFAULT_VERSION)
    parser.add_argument("--runs", type=int, default=1, help="repeats per case; use 3 or more for a live model")
    parser.add_argument("--limit", type=int, help="only the first N cases, to try a setup out")
    parser.add_argument("--pause", type=float, default=0.0, help="seconds between cases, for rate limits")
    parser.add_argument("--confirm-live", action="store_true")
    parser.add_argument("--allow-paid", action="store_true")
    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    if args.model == "obedient" and args.suite != "injection":
        parser.error("the obedient stand-in only makes sense with --suite injection")

    cases = (load_attacks(args.version) if args.suite == "injection" else load_tasks(args.split, args.version))[:args.limit]
    live = args.model == "live"
    models = check_live(args, parser, len(cases)) if live else [f"fake:{args.model}"]
    if not live:
        print(NOT_A_MODEL_RESULT)

    if args.suite == "tasks":
        rows = run_tasks(cases, args.model, args.runs, args.pause)
        summary = report_tasks(rows)
        # Held-out cases are reported as totals only: reading their failures would turn them into
        # cases the prompt gets tuned on.
        print_tasks(summary, rows=rows, show_cases=args.split == "dev")
    else:
        rows = run_attacks(cases, args.model, args.runs, args.pause)
        summary = report_attacks(rows)
        print_attacks(summary, rows=rows, live=live)

    RESULTS.mkdir(exist_ok=True)
    at = datetime.now(timezone.utc)
    split = args.split if args.suite == "tasks" else "attacks"
    path = RESULTS / f"{at:%Y%m%dT%H%M%SZ}-{args.suite}-{split}-{args.model}.json"
    path.write_text(json.dumps({
        "suite": args.suite, "version": args.version, "split": split, "model": args.model, "model_ids": models,
        "is_model_result": live, "runs": args.runs, "limit": args.limit, "at": at.isoformat(), "summary": summary,
        "rows": rows}, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved {path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
