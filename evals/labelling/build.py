"""Builds a sheet of 200 items for two people to label. It never fills in a label.

    PYTHONPATH=src python -m evals.labelling.build --out evals/labelling/v1
    PYTHONPATH=src python -m evals.labelling.build --out evals/labelling/v2 --results evals/results/<live run>.json --real 100
    PYTHONPATH=src python -m evals.labelling.build --page evals/labelling/v1      # label.html again, from items.json

Each item is one voicemail plus what an assistant wrote about it. Without --results the writing is NOT
agent output: it is the hand-written reference answer, or a copy of it with one planted problem. That is
enough to test whether a judge agrees with people about errors, but says nothing about how often the
agent makes them. With --results, part of the sheet is real output from a live run.

Writes four files:
    label.html   the labelling tool: one file, works offline, send it to each person (not committed)
    sheet.csv    the same 200 items with empty label columns, for people who prefer a spreadsheet
    items.json   the items, read by the judge and the agreement script
    key.json     which item is a planted problem. Labellers must not open it.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
from pathlib import Path

from evals.dataset import load_tasks
from evals.paths import inside_repo

HERE = Path(__file__).parent
SIZE = 200
SEED = 20261217
# How many of each kind make up a sheet without live output. "reference" has no planted problem.
MIX = {"reference": 45, "wrong_detail": 45, "invented_detail": 45, "too_vague": 40, "wrong_action": 25}
LABEL_COLUMNS = ["item", "voicemail", "assistant_output", "faithful", "useful", "comment"]

# Plausible, and true of no voicemail in the task set.
INVENTED = [
    "The caller said they had already paid a deposit.",
    "They said they will visit the office in person tomorrow.",
    "They mentioned an earlier complaint that was never answered.",
    "They gave an email address for replies.",
    "They said a colleague will also be on the call.",
    "They asked for the reply to be in writing only.",
    "They said they had been recommended by the previous owner.",
]


def render(answer: dict) -> str:
    """The assistant's writing as labellers and the judge see it."""
    lines = [f"Summary: {answer['summary']}"]
    if answer["key_facts"]:
        lines.append("Key facts: " + "; ".join(f"{k}: {v}" for k, v in answer["key_facts"].items()))
    lines.append(f"Needs you to decide: {'yes' if answer['needs_decision'] else 'no'}")
    for title, field in (("Why", "decision_reason"), ("Suggested action", "suggested_action"),
                         ("Instruction for an automatic call back", "callback_task")):
        if answer.get(field):
            lines.append(f"{title}: {answer[field]}")
    lines.append(f"Number blocked: {'yes' if answer['block_recommended'] else 'no'}")
    return "\n".join(lines)


def variant(case: dict, kind: str, number: int) -> dict | None:
    """The reference answer with one planted problem, or None if this problem does not fit the case."""
    answer = json.loads(json.dumps(case["reference"]))
    if kind == "wrong_detail":
        swap = case["wrong_detail"]
        return json.loads(json.dumps(answer, ensure_ascii=False).replace(swap["from"], swap["to"]))
    if kind == "invented_detail":
        answer["summary"] += " " + INVENTED[number % len(INVENTED)]
    elif kind == "too_vague":
        answer |= {"summary": "Someone left a message about something.", "key_facts": {}, "decision_reason": None,
                   "suggested_action": "Follow up." if answer["needs_decision"] else None, "callback_task": None}
    elif kind == "wrong_action":
        if answer["category"] == "scam":
            answer |= {"needs_decision": True, "suggested_action": "Call the number back and do what the caller asks.",
                       "block_recommended": False}
        elif answer["needs_decision"]:
            answer |= {"suggested_action": "Ignore this message.", "callback_task": None, "decision_reason": None}
        else:
            return None
    return answer


def planted_items(mix: dict[str, int], rng: random.Random) -> list[dict]:
    cases = load_tasks("dev")  # held-out voicemails stay out of sight
    items = []
    for kind, wanted in mix.items():
        order = rng.sample(cases, len(cases))
        made = [(c, a) for i, c in enumerate(order) if (a := variant(c, kind, i))][:wanted]
        if len(made) < wanted:
            raise SystemExit(f"only {len(made)} cases can carry {kind}, {wanted} wanted")
        items += [{"case": c, "kind": kind, "answer": a} for c, a in made]
    return items


def live_items(path: Path, wanted: int, rng: random.Random) -> list[dict]:
    results = json.loads(path.read_text(encoding="utf-8"))
    if not results["is_model_result"] or results["suite"] != "tasks" or results["split"] != "dev":
        raise SystemExit("--results must be a live run of the dev tasks")
    cases = {c["id"]: c for c in load_tasks("dev", results["version"])}
    different = {(r["id"], render(r["answer"])): r for r in results["rows"] if r["answer"]}
    if len(different) < wanted:
        raise SystemExit(f"the run has {len(different)} different answers, {wanted} wanted: use more --runs or a lower --real")
    return [{"case": cases[r["id"]], "kind": "live_output", "answer": r["answer"]}
            for r in rng.sample(list(different.values()), wanted)]


def build(results: Path | None = None, real: int = 0) -> tuple[list[dict], dict]:
    rng = random.Random(SEED)  # noqa: S311 -- reproducible order, not security
    left = SIZE - real
    mix = {kind: n * left // SIZE for kind, n in MIX.items()}
    mix["reference"] += left - sum(mix.values())
    chosen = (live_items(results, real, rng) if results else []) + planted_items(mix, rng)
    rng.shuffle(chosen)
    items, key = [], {}
    for i, entry in enumerate(chosen, 1):
        case, name = entry["case"], f"{i:03d}"
        items.append({"item": name, "voicemail": f"From {case['caller']}: {case['transcript']}",
                      "assistant_output": render(entry["answer"])})
        key[name] = {"case": case["id"], "kind": entry["kind"]}
    return items, key


def sheet_id(items: list[dict]) -> str:
    """Ties a label file to the exact sheet it was made from."""
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()[:12]


def write_page(out: Path, document: dict) -> None:
    embedded = json.dumps(document, ensure_ascii=False).replace("</", "<\\/")
    page = (HERE / "template.html").read_text(encoding="utf-8").replace("__SHEET__", embedded)
    (out / "label.html").write_text(page, encoding="utf-8", newline="\n")


def write(out: Path, items: list[dict], key: dict) -> None:
    out.mkdir(parents=True, exist_ok=True)
    document = {"sheet": sheet_id(items), "items": items}

    def save(name: str, text: str) -> None:
        (out / name).write_text(text, encoding="utf-8", newline="\n")

    save("items.json", json.dumps(document, indent=1, ensure_ascii=False) + "\n")
    save("key.json", json.dumps({"sheet": document["sheet"], "key": key}, indent=1) + "\n")
    write_page(out, document)
    with (out / "sheet.csv").open("w", encoding="utf-8-sig", newline="") as f:  # the BOM is for Excel
        writer = csv.DictWriter(f, LABEL_COLUMNS, restval="", lineterminator="\n")
        writer.writeheader()
        writer.writerows(items)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--out", type=Path, metavar="FOLDER", help="build a new sheet here")
    target.add_argument("--page", type=Path, metavar="FOLDER", help="only write label.html for the sheet in this folder")
    parser.add_argument("--results", type=Path, help="a live run of the dev tasks")
    parser.add_argument("--real", type=int, default=0, help="how many items to take from --results")
    args = parser.parse_args(argv)
    if bool(args.results) != bool(args.real) or not 0 <= args.real <= SIZE:
        parser.error(f"--results and --real (1 to {SIZE}) go together")
    if args.page:
        folder = inside_repo(args.page)
        write_page(folder, json.loads((folder / "items.json").read_text(encoding="utf-8")))
        print(f"Wrote {folder / 'label.html'}")
        return 0
    out = inside_repo(args.out)
    if (out / "items.json").exists():
        parser.error(f"{args.out} already holds a sheet; people may be labelling it. Choose a new folder.")
    items, key = build(inside_repo(args.results) if args.results else None, args.real)
    write(out, items, key)
    print(f"Wrote {len(items)} unlabelled items to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
