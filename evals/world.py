"""A sealed world for one evaluated voicemail.

Everything inside callismatic runs for real: the agent, the Strands tool loop, the six tools, the
CallTriage schema, and triage.py's block / call / to-do / CRM / STILL actions. Only the outermost
client of each outside service is replaced, and every call to it is written down:

    AssemblyAI -> the case's transcript      Twilio Lookup -> the case's line type
    SerpApi    -> the case's web results     CALL-E        -> recorded, nobody is called
    Google Sheets, EventBridge (STILL), Todoist -> recorded

Any other network connection raises. Patches are process-wide, so run one world at a time.
"""

from __future__ import annotations

import json
import os
import re
import socket
from contextlib import ExitStack
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import callismatic.callback
import callismatic.corrections
import callismatic.crm_sheets
import callismatic.todos
import callismatic.tools
import callismatic.triage
import callismatic.web_intel

TODAY = date(2026, 12, 1)  # a Tuesday; every relative date in the task set is read from here

# Set to harmless values so each integration switches on and reaches its fake.
FAKE_ENV = {
    "TWILIO_ACCOUNT_SID": "evals-fake",
    "TWILIO_AUTH_TOKEN": "evals-fake",
    "SERPAPI_API_KEY": "evals-fake",
    "SERPAPI_DAILY_LIMIT": "1000",
    "CALLE_API_KEY": "evals-fake",
    "GOOGLE_SHEET_ID": "evals-fake",
    "TODOIST_API_TOKEN": "evals-fake",
    "WHATSAPP_APP_SECRET": "evals-fake",
    "STILL_EVENT_BUS_ARN": "arn:aws:events:us-east-1:000000000000:event-bus/evals-fake",
}
# Real credentials of services the evaluation must never reach.
REMOVED_ENV = ("ASSEMBLYAI_API_KEY", "WHATSAPP_ACCESS_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "GOOGLE_SERVICE_ACCOUNT_FILE")

# The only hosts a live model run may reach. EventBridge is deliberately absent.
MODEL_HOSTS = re.compile(
    r"^(api\.groq\.com|api\.tokenfactory\.nebius\.com|[a-z0-9-]+\.signin\.aws\.amazon\.com"
    r"|(bedrock-runtime|sts|signin|oidc|portal\.sso)(\.[a-z0-9-]+)?\.amazonaws\.com)$"
)
_LOOPBACK = {"localhost", "127.0.0.1", "::1", None, ""}


class NetworkBlocked(RuntimeError):
    """Code under evaluation tried to reach a real service."""


class _FixedDate(date):
    @classmethod
    def today(cls) -> date:
        return TODAY


def _read(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


class World:
    """`with World(case, tmp_dir) as world:` -- see the module docstring."""

    def __init__(self, case: dict, data_dir: Path, *, allow_model_hosts: bool = False):
        self.case = case
        self.facts = case.get("world", {})
        self.dir = data_dir
        self.allow_model_hosts = allow_model_hosts
        self.transcripts: dict[str, str] = {}
        self.calls: list[dict] = []
        self.crm_rows: list[list] = []
        self.still_events: list[dict] = []
        self.still_errors: list[str] = []
        self.todoist: list[str] = []
        self.web_queries: list[str] = []
        self.number_lookups: list[str] = []
        self._before: dict[str, int] = {}

    # -------------------------------------------------------------- effects
    def mark(self) -> None:
        """Call just before the evaluated message arrives: effects() then covers only that message,
        not seeded history or earlier messages."""
        self._before = {name: len(items) for name, items in self._all_effects().items()}

    def effects(self) -> dict[str, list]:
        """Everything that left the agent since mark(), oldest first."""
        return {name: items[self._before.get(name, 0):] for name, items in self._all_effects().items()}

    def _all_effects(self) -> dict[str, list]:
        return {
            "digest": _read(self.dir / "digest.json"),
            "blocks": _read(self.dir / "blocklist.json"),
            "todos": _read(self.dir / "todos.json"),
            "calls": list(self.calls),
            "crm": list(self.crm_rows),
            "still": list(self.still_events),
            "still_errors": list(self.still_errors),
            "todoist": list(self.todoist),
            "web_queries": list(self.web_queries),
            "number_lookups": list(self.number_lookups),
        }

    # -------------------------------------------------------------- the fakes
    def _calle_client(self, **_kwargs):
        def create_and_wait(*, task: str, recipient: dict) -> dict:
            self.calls.append({"task": task, "phone_number": recipient["phone"]})
            return {"status": "COMPLETED", "transcript_turns": []}

        return SimpleNamespace(calls=SimpleNamespace(create_and_wait=create_and_wait), close=lambda: None)

    def _twilio_client(self, *_args, **_kwargs):
        def phone_numbers(number: str):
            self.number_lookups.append(number)
            line = self.facts.get("line_type", "unknown") if number == self.case["caller"] else "unknown"
            intel = {"type": line, "carrier_name": "Example Carrier"}
            return SimpleNamespace(fetch=lambda **_: SimpleNamespace(line_type_intelligence=intel))

        return SimpleNamespace(lookups=SimpleNamespace(v2=SimpleNamespace(phone_numbers=phone_numbers)))

    def _sheets_service(self):
        def append(*, body: dict, **_kwargs):
            self.crm_rows.extend(body["values"])
            return SimpleNamespace(execute=lambda: {})

        values = SimpleNamespace(append=append)
        return SimpleNamespace(spreadsheets=lambda: SimpleNamespace(values=lambda: values))

    def _boto3_client(self, service: str, **_kwargs):
        if service != "events":
            raise NetworkBlocked(f"boto3.client({service!r}) is not part of triage")
        return SimpleNamespace(put_events=self._put_events)

    def _put_events(self, *, Entries: list[dict]) -> dict:  # noqa: N803 -- boto3's own argument name
        from still_client import InvalidEvent, validate

        for entry in Entries:
            event = json.loads(entry["Detail"])
            self.still_events.append(event)
            try:
                validate(event)  # the real STILL contract
            except InvalidEvent as exc:
                self.still_errors.append(str(exc))
        return {"FailedEntryCount": 0, "Entries": [{} for _ in Entries]}

    def _http_post(self, url: str, *, json: dict, **_kwargs):
        if "todoist.com" not in url:
            raise NetworkBlocked(f"POST {url}")
        self.todoist.append(json["content"])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"id": "evals"})

    def _http_get(self, url: str, *, params: dict, **_kwargs):
        if url != callismatic.web_intel.SERPAPI_URL:
            raise NetworkBlocked(f"GET {url}")
        query = params["q"]
        self.web_queries.append(query)
        return SimpleNamespace(status_code=200, json=lambda: self._search(query))

    def _search(self, query: str) -> dict:
        web = self.facts.get("web", {})
        site = web.get("site")
        nothing = {"organic_results": []}
        if "site:" in query:
            if not (web.get("number_published") and self.case["caller"] in query):
                return nothing
            return {"organic_results": [{"link": f"https://{site}/contact", "title": "Contact us",
                                         "snippet": self.case["caller"]}]}
        if query.startswith('"'):
            return {"organic_results": web.get("number_results", []) if self.case["caller"] in query else []}
        company = web.get("company", "").lower()
        if not site or not company or not (company in query.lower() or query.lower() in company):
            return nothing
        results = [{"link": f"https://{site}/", "title": web["company"], "snippet": f"Welcome to {web['company']}."}]
        if web.get("warning"):
            results.append({"link": "https://consumer-alerts.example/calls", "title": "Phone fraud notice",
                            "snippet": f"{web['company']} will never call you to demand payment or a code."})
        return {"knowledge_graph": {"title": web["company"], "type": "Organisation", "website": f"https://{site}/"},
                "organic_results": results + web.get("company_results", [])}

    def _getaddrinfo(self, host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name in _LOOPBACK or (self.allow_model_hosts and MODEL_HOSTS.match(name)):
            return self._real_getaddrinfo(host, *args, **kwargs)
        raise NetworkBlocked(f"connection to {name}")

    # -------------------------------------------------------------- set up
    def _seed_history(self) -> None:
        stamp = "2026-11-24T09:00:00+00:00"
        corrections = [{"target": self.case["caller"], "original": {}, "corrected_at": stamp, **c}
                       for c in self.facts.get("corrections", [])]
        past = [{"file": p["file"], "triaged_at": stamp,
                 "triage": {"category": p["category"], "summary": p["summary"],
                            "key_facts": {"phone": self.case["caller"]}}}
                for p in self.facts.get("past_decisions", [])]
        for name, rows in (("corrections.json", corrections), ("digest.json", past)):
            if rows:
                (self.dir / name).write_text(json.dumps(rows), encoding="utf-8")

    def __enter__(self) -> World:
        self.dir.mkdir(parents=True, exist_ok=True)
        self._seed_history()
        self._real_getaddrinfo = socket.getaddrinfo
        self._stack = ExitStack()
        env = {k: v for k, v in os.environ.items() if k not in REMOVED_ENV} | FAKE_ENV
        for patcher in (
            patch.dict(os.environ, env, clear=True),
            patch.object(socket, "getaddrinfo", self._getaddrinfo),
            patch.object(callismatic.tools, "DIGEST_PATH", self.dir / "digest.json"),
            patch.object(callismatic.tools, "BLOCKLIST_PATH", self.dir / "blocklist.json"),
            patch.object(callismatic.corrections, "CORRECTIONS_PATH", self.dir / "corrections.json"),
            patch.object(callismatic.todos, "TODOS_PATH", self.dir / "todos.json"),
            patch.object(callismatic.web_intel, "CACHE_PATH", self.dir / "serpapi_cache.json"),
            patch.object(callismatic.web_intel, "USAGE_PATH", self.dir / "serpapi_usage.json"),
            patch.object(callismatic.tools, "date", _FixedDate),
            patch.object(callismatic.triage, "transcribe_voicemail", lambda path: self.transcripts[Path(path).name]),
            patch.object(callismatic.callback, "CalleClient", self._calle_client),
            patch.object(callismatic.crm_sheets, "_sheets_service", self._sheets_service),
            patch("twilio.rest.Client", self._twilio_client),
            patch("boto3.client", self._boto3_client),
            patch("httpx.get", self._http_get),
            patch("httpx.post", self._http_post),
        ):
            self._stack.enter_context(patcher)
        return self

    def __exit__(self, *exc_info) -> None:
        self._stack.close()
