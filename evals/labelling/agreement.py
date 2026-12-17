"""Cohen's kappa between two people, and between people and the judge.

    PYTHONPATH=src python -m evals.labelling.agreement labels-A.csv labels-B.csv
    PYTHONPATH=src python -m evals.labelling.agreement labels-A.csv labels-B.csv --judge evals/results/judge-v1.json

Reads only label files that people filled in. With missing or unusable labels it stops without
printing any figure.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
from collections import Counter, defaultdict
from pathlib import Path

from evals.paths import inside_repo

QUESTIONS = ("faithful", "useful")
RESAMPLES = 2000
DEFAULT_SHEET = Path(__file__).parent / "v1"
_ANSWERS = {"yes": True, "y": True, "no": False, "n": False}

Labels = dict[str, dict[str, bool]]  # item -> question -> answer


class LabelsNotUsable(ValueError):
    """The label files cannot support an agreement figure."""


def cohen_kappa(pairs: list[tuple[bool, bool]]) -> float | None:
    """None when it is undefined: no items, or both gave every item the same single answer."""
    n = len(pairs)
    if not n:
        return None
    observed = sum(a == b for a, b in pairs) / n
    first, second = Counter(a for a, _ in pairs), Counter(b for _, b in pairs)
    expected = sum(first[v] * second[v] for v in (True, False)) / (n * n)
    return None if expected == 1 else (observed - expected) / (1 - expected)


def interval(pairs: dict[str, tuple[bool, bool]], group_of: dict[str, str]) -> tuple[float, float] | None:
    """95% bootstrap interval. Whole voicemails are drawn, because items about the same voicemail
    are not independent."""
    groups: dict[str, list[tuple[bool, bool]]] = defaultdict(list)
    for item, pair in pairs.items():
        groups[group_of[item]].append(pair)
    blocks, rng = list(groups.values()), random.Random(0)  # noqa: S311 -- reproducible, not security
    draws = (cohen_kappa([p for block in rng.choices(blocks, k=len(blocks)) for p in block]) for _ in range(RESAMPLES))
    values = sorted(k for k in draws if k is not None)
    if len(values) < RESAMPLES * 0.9:
        return None
    return values[int(0.025 * len(values))], values[int(0.975 * len(values)) - 1]


def read_labels(path: Path, sheet: str, items: set[str]) -> tuple[str, Labels]:
    """(labeller, labels). Accepts the tool's download or a filled-in sheet.csv."""
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows or not {"item", *QUESTIONS} <= set(rows[0]):
        raise LabelsNotUsable(f"{path.name}: needs the columns item, faithful and useful")
    if any(r.get("sheet") and r["sheet"] != sheet for r in rows):
        raise LabelsNotUsable(f"{path.name}: was made from a different sheet")
    labels: Labels = {}
    for row in rows:
        item = row["item"].strip().zfill(3)  # spreadsheets turn 001 into 1
        if item not in items or item in labels:
            raise LabelsNotUsable(f"{path.name}: unknown or repeated item {row['item']!r}")
        answers = {}
        for question in QUESTIONS:
            given = (row[question] or "").strip().lower()
            if given and given not in _ANSWERS:
                raise LabelsNotUsable(f"{path.name}: item {item} has {given!r} for {question}; use yes or no")
            if given:
                answers[question] = _ANSWERS[given]
        labels[item] = answers
    names = {(r.get("labeller") or "").strip() for r in rows} - {""}
    return (names.pop() if len(names) == 1 else path.stem), labels


def check_complete(name: str, labels: Labels, items: set[str]) -> None:
    missing = [i for i in sorted(items) if any(q not in labels.get(i, {}) for q in QUESTIONS)]
    if missing:
        raise LabelsNotUsable(f"{name}: {len(missing)} of {len(items)} items are not fully labelled "
                              f"(first: {', '.join(missing[:5])}). No figure is reported until they are.")


def compare(title: str, first: Labels, second: Labels, group_of: dict[str, str]) -> None:
    print(f"\n{title}")
    for question in QUESTIONS:
        pairs = {i: (first[i][question], second[i][question]) for i in sorted(first)
                 if question in first[i] and question in second.get(i, {})}
        table = Counter(pairs.values())
        kappa, span = cohen_kappa(list(pairs.values())), interval(pairs, group_of)
        shown = "undefined (one answer only)" if kappa is None else f"{kappa:.2f}"
        shown += f" [{span[0]:.2f}, {span[1]:.2f}]" if kappa is not None and span else ""
        same = (table[True, True] + table[False, False]) / len(pairs) if pairs else 0
        print(f"  {question:<9} kappa {shown}   same answer {same:.1%}   n={len(pairs)}   "
              f"yes/yes {table[True, True]}, yes/no {table[True, False]}, no/yes {table[False, True]}, no/no {table[False, False]}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("labels", type=Path, nargs=2, metavar="LABELS.csv", help="one file per person")
    parser.add_argument("--judge", type=Path, help="output of evals.judge for the same sheet")
    parser.add_argument("--sheet", type=Path, default=DEFAULT_SHEET)
    args = parser.parse_args(argv)
    files, folder = [inside_repo(p) for p in args.labels], inside_repo(args.sheet)
    document = json.loads((folder / "items.json").read_text(encoding="utf-8"))
    group_of = {i["item"]: i["voicemail"] for i in document["items"]}
    items = set(group_of)
    try:
        (name_a, a), (name_b, b) = (read_labels(p, document["sheet"], items) for p in files)
        if name_a.lower() == name_b.lower() or files[0].read_bytes() == files[1].read_bytes():
            raise LabelsNotUsable("both files come from the same person; agreement needs two people")
        check_complete(name_a, a, items)
        check_complete(name_b, b, items)
        judge: Labels = {}
        if args.judge:
            verdicts = json.loads(inside_repo(args.judge).read_text(encoding="utf-8"))
            if verdicts["sheet"] != document["sheet"]:
                raise LabelsNotUsable("the judge scored a different sheet")
            judge = {i: {q: v[q] for q in QUESTIONS} for i, v in verdicts["verdicts"].items()}
            check_complete("the judge", judge, items)
    except LabelsNotUsable as exc:
        print(f"Stopped: {exc}")
        return 2
    print(f"Sheet {folder.name} ({document['sheet']}), {len(items)} items. 95% intervals resample voicemails.")
    compare(f"{name_a} and {name_b}", a, b, group_of)
    if judge:
        compare(f"{name_a} and the judge", a, judge, group_of)
        compare(f"{name_b} and the judge", b, judge, group_of)
        agreed = {i: {q: a[i][q] for q in QUESTIONS if a[i][q] == b[i][q]} for i in items}
        compare("Where both people agree, and the judge", agreed, judge, group_of)
    split = sorted(i for i in items if a[i] != b[i])
    print(f"\nItems the two people answered differently ({len(split)}): {', '.join(split) or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
