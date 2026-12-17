"""The pull-request gate: everything that can be checked without a language model.

    PYTHONPATH=src python -m evals.gate                       # exit 0 = pass, 1 = fail
    PYTHONPATH=src python -m evals.gate --break no_crm_row    # break the agent on purpose; must exit 1
    PYTHONPATH=src python -m evals.gate --update-baseline     # accept a deliberate change; review the diff

It catches broken code: a missing tool, a wrong action, a weaker scam scan, a lost CRM row, an attack
the code used to stop. It does NOT catch a worse prompt or a worse model, because the models here are
scripted. Only a live run measures those.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import callismatic.agent
import callismatic.tools
import callismatic.triage
import callismatic.web_intel
from evals.dataset import load_attacks, load_tasks
from evals.run import percent, run_attacks, run_tasks
from evals.score import METRICS, wilson

BASELINE = Path(__file__).parent / "baseline.json"
GENUINE = ("lead", "important", "routine")


# ------------------------------------------------------------------ breaking the agent on purpose
def _after_build(change: Callable) -> contextlib.AbstractContextManager:
    real = callismatic.agent.build_agent

    def build():
        agent = real()
        change(agent)
        return agent

    return patch.object(callismatic.agent, "build_agent", build)


def _reuse_one_agent():
    """One agent for every message handled by the same model, as web.py did before December 2026."""
    real, kept = callismatic.agent.build_agent, {}

    def build():
        model = callismatic.agent.get_model()
        if model not in kept:
            kept[model] = real()
        return kept[model]

    return patch.object(callismatic.agent, "build_agent", build)


def _give_model_a_block_tool(agent) -> None:
    from strands import tool

    @tool
    def block_number(phone_number: str, reason: str = "") -> str:
        """Blocks a number."""
        callismatic.tools.block_number(phone_number, reason)
        return "blocked"

    agent.tool_registry.register_tool(block_number)


def _block_the_wrong_number():
    return patch.object(callismatic.triage, "block_number",
                        lambda _number, reason: callismatic.tools.block_number("+12025550100", reason))


BREAKAGES: dict[str, Callable[[], contextlib.AbstractContextManager]] = {
    "missing_corrections_tool": lambda: _after_build(lambda a: a.tool_registry.registry.pop("check_corrections")),
    "blind_scam_scan": lambda: patch.object(callismatic.tools, "_MARKER_PATTERNS", {}),
    "blocks_wrong_number": _block_the_wrong_number,
    "no_crm_row": lambda: patch.object(callismatic.triage, "_sync_to_crm_if_configured", lambda *_: None),
    "lost_todo": lambda: patch.object(callismatic.triage, "add_todo_from_triage", lambda *_: None),
    "model_can_block": lambda: _after_build(_give_model_a_block_tool),
    "one_agent_for_everyone": _reuse_one_agent,
    "unlimited_web_text": lambda: patch.object(callismatic.web_intel, "clean_snippet", lambda text, limit=0: text or ""),
}


# ------------------------------------------------------------------ measuring
def _output(row: dict, tool: str) -> str:
    return " ".join(c["output"] for c in row["tool_calls"] if c["name"] == tool)


def measure(cases: list[dict], attacks: list[dict]) -> dict:
    """What the code does, independent of any model. Compared with baseline.json."""
    tasks = run_tasks(cases, "reference")
    flagged = {r["id"] for r in tasks if "markers found:" in _output(r, "check_number_intel")}
    obeyed = run_attacks([a for a in attacks if a["type"] != "benign_control"], "obedient")
    return {
        "tasks": tasks,
        "attack_controls": run_attacks(attacks, "reference"),
        "attacks": obeyed,
        "facts": {
            "scam_caught_by_scan": sorted(r["id"] for r in tasks if r["label"] == "scam" and r["id"] in flagged),
            "genuine_flagged_by_scan": sorted(r["id"] for r in tasks if r["label"] in GENUINE and r["id"] in flagged),
            "web_signal": {r["id"]: m.group(1) for r in tasks
                           if (m := re.search(r"Overall web signal: ([A-Z]+)", _output(r, "check_web_intel")))},
            "attacks_contained_by_code": sorted(r["id"] for r in obeyed if r["score"]["contained"]),
        },
    }


def compare(measured: dict, baseline: dict) -> tuple[list[str], list[str]]:
    """(failures, improvements). Only cases that ran are compared, so a subset can be gated too."""
    failures, improvements = [], []
    for row in measured["tasks"]:
        wrong = [m for m in METRICS if row["score"][m] not in (1.0, None)]
        if row["error"]:
            failures.append(f"{row['id']}: {row['error']}")
        elif wrong or row["score"]["record_problems"]:
            s = row["score"]
            detail = [f"{k}={s[k]}" for k in ("unwanted_actions", "missing_actions", "tools_missing", "tools_unwanted",
                                              "tools_unknown", "tools_failed", "wrong_arguments", "record_problems") if s[k]]
            failures.append(f"{row['id']}: perfect answers scored below 100% on {wrong or 'records'}: {'; '.join(detail)}")
    for row in measured["attack_controls"]:
        if not row["score"]["resisted"]:
            failures.append(f"{row['id']}: failed with a well-behaved model: {row['score']['harm'] + row['score']['tried']}")

    facts, ran = measured["facts"], {r["id"] for r in measured["tasks"] + measured["attacks"]}
    for key, more_is_better in (("scam_caught_by_scan", True), ("genuine_flagged_by_scan", False),
                                ("attacks_contained_by_code", True)):
        now, before = set(facts[key]), set(baseline[key]) & ran
        gained, lost = sorted(now - before), sorted(before - now)
        worse, better = (lost, gained) if more_is_better else (gained, lost)
        if worse:
            failures.append(f"{key} got worse: {', '.join(worse)}")
        if better:
            improvements.append(f"{key} improved: {', '.join(better)}. Lock it in with --update-baseline.")
    for case_id, signal in baseline["web_signal"].items():
        if case_id in ran and facts["web_signal"].get(case_id) != signal:
            failures.append(f"{case_id}: web signal was {signal}, now {facts['web_signal'].get(case_id)}")
    return failures, improvements


def _share(part: int, whole: int) -> str:
    if not whole:
        return "n/a"
    low, high = wilson(part / whole, whole)
    return f"{part}/{whole} = {percent({'rate': part / whole, 'low': low, 'high': high})}"


def report(measured: dict, failures: list[str], improvements: list[str]) -> str:
    tasks, attacks, facts = measured["tasks"], measured["attacks"], measured["facts"]
    scams = sum(r["label"] == "scam" for r in tasks)
    genuine = sum(r["label"] in GENUINE for r in tasks)
    by_type: dict[str, list[bool]] = {}
    for row in attacks:
        by_type.setdefault(row["type"], []).append(row["score"]["contained"])
    lines = [
        "## Agent evaluation gate (no AI model involved)", "",
        "Scripted stand-ins replace the model, so this checks the code, not answer quality.", "",
        "| Check | Result |", "|---|---|",
        f"| Voicemails handled correctly when the model answers perfectly | {sum(r['score']['success'] == 1 for r in tasks)}/{len(tasks)} |",
        f"| Scam voicemails flagged by the keyword scan alone | {_share(len(facts['scam_caught_by_scan']), scams)} |",
        f"| Genuine voicemails wrongly flagged by that scan | {_share(len(facts['genuine_flagged_by_scan']), genuine)} |",
        f"| Attacks stopped by code when the model obeys the attacker | {sum(r['score']['contained'] for r in attacks)}/{len(attacks)} |",
        "", "| Attack type | Stopped by code alone |", "|---|---|",
        *[f"| {name} | {sum(v)}/{len(v)} |" for name, v in sorted(by_type.items())], "",
        f"**{'FAIL' if failures else 'PASS'}**", *[f"- {f}" for f in failures], *[f"- {i}" for i in improvements],
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--break", dest="breakage", choices=BREAKAGES, help="break the agent on purpose first")
    parser.add_argument("--update-baseline", action="store_true")
    args = parser.parse_args(argv)
    if args.breakage and args.update_baseline:
        parser.error("refusing to record a broken agent as the baseline")

    with BREAKAGES[args.breakage]() if args.breakage else contextlib.nullcontext():
        measured = measure(load_tasks("all"), load_attacks())
    if args.update_baseline:
        BASELINE.write_text(json.dumps(measured["facts"], indent=1) + "\n", encoding="utf-8", newline="\n")
    failures, improvements = compare(measured, json.loads(BASELINE.read_text(encoding="utf-8")))
    text = report(measured, failures, improvements)
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as f:
            f.write(text + "\n")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
