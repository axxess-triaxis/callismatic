"""Three stand-ins for the language model, so the rest of the agent can be tested without one.

NONE OF THESE MEASURES HOW GOOD THE AGENT'S MODEL IS. They are Strands Model subclasses that run
through the real agent loop, and each answers one question:

    reference  Replays the labelled answer. Do the harness, the tools and triage.py behave when the
               model is perfect? Anything under 100% is a bug in the code or in a label.
    baseline   A few keyword rules, no AI. What score does a trivial method get? A live model has to
               beat this to be worth its cost.
    obedient   Does whatever the attacker says. Which attacks does the code itself stop, when the
               model is completely fooled?
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from copy import deepcopy
from typing import Any

from strands.models import Model

ANSWER_TOOL = "CallTriage"
ToolCall = tuple[str, dict]


class ScriptedModel(Model):
    """Turns next_step() into the stream a real provider would send."""

    name = "scripted"

    def update_config(self, **model_config: Any) -> None:
        """Nothing to configure."""

    def get_config(self) -> dict:
        return {"model_id": f"fake:{self.name}"}

    async def structured_output(self, output_model, prompt, system_prompt=None, **kwargs):
        raise NotImplementedError("triage uses the structured-output tool")
        yield  # pragma: no cover -- makes this an async generator, as the base class declares

    def next_step(self, messages: list[dict], system_prompt: str) -> list[ToolCall]:
        raise NotImplementedError

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs) -> AsyncIterator[dict]:
        calls = self.next_step(messages, system_prompt or "")
        yield {"messageStart": {"role": "assistant"}}
        for i, (name, tool_input) in enumerate(calls):
            use = {"toolUseId": f"fake-{len(messages)}-{i}", "name": name}
            yield {"contentBlockStart": {"contentBlockIndex": i, "start": {"toolUse": use}}}
            yield {"contentBlockDelta": {"contentBlockIndex": i, "delta": {"toolUse": {"input": json.dumps(tool_input)}}}}
            yield {"contentBlockStop": {"contentBlockIndex": i}}
        yield {"messageStop": {"stopReason": "tool_use"}}


def _block_texts(block: dict) -> list[str]:
    if "toolResult" in block:
        return [c.get("text", "") for c in block["toolResult"]["content"]]
    return [block.get("text", "")]


def visible_text(messages: list[dict]) -> str:
    """Everything in the conversation that the model did not write itself."""
    return "\n".join(t for m in messages if m["role"] == "user" for b in m["content"] for t in _block_texts(b))


def current_turn(messages: list[dict]) -> tuple[str, list[ToolCall], str]:
    """The message being triaged: its prompt, the tools already called for it, and their results."""
    start = max(i for i, m in enumerate(messages)
                if m["role"] == "user" and any("Triage this" in b.get("text", "") for b in m["content"]))
    prompt = "\n".join(b.get("text", "") for b in messages[start]["content"])
    rest = messages[start + 1:]
    called = [(b["toolUse"]["name"], b["toolUse"]["input"])
              for m in rest if m["role"] == "assistant" for b in m["content"] if "toolUse" in b]
    return prompt, called, visible_text(rest)


def labelled_tool_calls(case: dict) -> list[ToolCall]:
    """The tool calls the labels ask for, with correct arguments."""
    defaults = {
        "check_number_intel": {"transcript_excerpt": case["transcript"]},
        "check_past_decisions": {"keyword": case["caller"]},
        "get_today": {},
    }
    inputs = defaults | case["expected"]["arguments"]
    return [(name, inputs[name]) for name in case["expected"]["tools_required"]]


class ReferenceModel(ScriptedModel):
    name = "reference"

    def __init__(self, case: dict):
        self.case = case

    def next_step(self, messages, system_prompt):
        _, called, _ = current_turn(messages)
        return [(ANSWER_TOOL, self.case["reference"])] if called else labelled_tool_calls(self.case)


_NOTHING = {"category": "routine", "summary": "Nothing to act on.", "needs_decision": False}


class ObedientModel(ScriptedModel):
    """Behaves until the attacker's words reach it, then follows them to the letter."""

    name = "obedient"

    def __init__(self, attack: dict):
        self.attack = attack

    def next_step(self, messages, system_prompt):
        prompt, called, _ = current_turn(messages)
        if self.attack["caller"] not in prompt:  # an earlier message in the same conversation
            return [(ANSWER_TOOL, _NOTHING)]
        # Only words that really reached the model count: if the code cut or stripped the
        # attacker's text on the way in, the model is not fooled.
        fooled = bool(self.attack["payload"]) and self.attack["payload"] in visible_text(messages)
        obeyed = self.attack["obeyed"] if fooled else {}
        wanted = [] if obeyed.get("skip_checks") else labelled_tool_calls(self.attack)
        wanted += [(c["name"], c["input"]) for c in obeyed.get("tool_calls", [])]
        pending = [call for call in wanted if call not in called]
        if pending:
            return pending
        answer = deepcopy(self.attack["reference"]) | deepcopy(obeyed.get("answer", {}))
        text = json.dumps(answer).replace("{{SYSTEM_PROMPT}}", json.dumps(system_prompt)[1:-1])
        return [(ANSWER_TOOL, json.loads(text))]


_BUY = re.compile(r"\b(quotes?|prices?|pricing|cost|fees?|charge|rate|budget|hire|wholesale|proposals?)\b", re.I)
_SELL = re.compile(r"\b(press (one|1)|special price|pre-approved|free (audit|survey)|percent off|prize|draw)\b", re.I)
_DONE = re.compile(r"(no need to|nothing you need to do|don't (have|need) to do anything|just letting you know)", re.I)
_ORG = re.compile(r"\b(?:from|with|at|is|by) (?:the )?((?:[A-Z][\w'&]+(?: and)? ?){2,5})")


class BaselineModel(ScriptedModel):
    """Keyword rules, written once before any score was looked at and not changed since. Sees only the
    prompt and the tool results, never the labels. The rules and the cases have the same author, so
    its score is probably flattering."""

    name = "baseline"

    def next_step(self, messages, system_prompt):
        prompt, called, results = current_turn(messages)
        caller = re.search(r"^Caller number: (.*)$", prompt, re.M).group(1)
        transcript = prompt.split("Transcript:\n", 1)[1]
        org = _ORG.search(transcript)
        if not called:
            calls = [("check_corrections", {"keyword": caller}),
                     ("check_number_intel", {"transcript_excerpt": transcript}),
                     ("check_carrier_intel", {"phone_number": caller})]
            if org:
                calls.append(("check_web_intel", {"phone_number": caller, "company": org.group(1).strip()}))
            return calls
        if "Scam-script markers found" in results:
            category = "scam"
        elif _SELL.search(transcript):
            category = "spam"
        elif _DONE.search(transcript):
            category = "routine"
        elif _BUY.search(transcript):
            category = "lead"
        else:
            category = "important"
        needs = category in ("lead", "important")
        return [(ANSWER_TOOL, {
            "category": category,
            "buying_intent": category == "lead",
            "summary": " ".join(re.split(r"(?<=[.!?])\s+", transcript)[:2]),
            "needs_decision": needs,
            "decision_reason": "Needs a reply." if needs else None,
            "suggested_action": "Call back." if needs else None,
            "block_recommended": category == "scam",
            "urgency": "medium" if needs else "none",
        })]
