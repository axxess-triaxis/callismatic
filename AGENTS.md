# AGENTS.md

Guidance for AI coding agents (Claude Code, Codex, Copilot, Cursor and others) working in this repository.

## Purpose

Callismatic is a personal secretary AI agent with a phone operator built in: WhatsApp, to-dos, calendar, CRM and meeting notes, plus voicemail triage. In the Triaxis stack it handles sales calls. Deployed with AWS SAM.

## Repository map

- `src/callismatic/`: the package: call router, briefs, calendar sync, CRM (Sheets), meeting notes, MCP server, auth
- `lambda_handler.py`, `template.yaml`: Lambda entry point and SAM template
- `infra/`: deploy role for staging
- `tests/`: pytest suites with `conftest.py`
- `sample_voicemails/`, `demo/`: demo inputs
- `docs/`: architecture, demo script, submission

## Commands

```bash
pip install -r requirements-dev.txt
PYTHONPATH=src python -m pytest -q   # CI sets CALLISMATIC_DATA_DIR to a temp dir
```

## CI

`ci.yml` calls the shared `axxess-workflows` Python CI (with a temporary `CALLISMATIC_DATA_DIR`) and RepoWatch on pull requests; `deploy-staging.yml` is manual.

## Rules

- Tests must not call real phone, WhatsApp, Google or CRM APIs; use the fixtures and fakes.
- Keep personal data out of fixtures and sample voicemails; use synthetic data.
- Ask before deploying (staging or production) or changing `template.yaml` or `infra/`.
- Never commit secrets, tokens or `.env` files; document new variables by name only.
- Keep changes small and focused; match the style of the surrounding code.

## Further reading

- `docs/AMD_ACT3_ARCHITECTURE.md`
- `docs/DEMO_SCRIPT.md`
