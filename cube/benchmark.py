"""Score recorded runs against a declared answer key without contacting providers."""

import argparse
import json
import statistics
import unicodedata
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .school import REGISTRY


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(min_length=1, max_length=100)
    subject: str
    difficulty: int = Field(ge=1, le=5)
    accepted: list[str] = Field(min_length=1)


class Run(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    case_id: str
    model: str = Field(min_length=1)
    final_answer: str | None
    cost_micros: int | None = Field(default=None, ge=0)
    latency_ms: int | None = Field(default=None, ge=0)
    attempts: int = Field(default=1, ge=1)


def normalize(value):
    return " ".join(unicodedata.normalize("NFC", value).split())


def evaluate(cases, runs):
    by_id = {case.id: case for case in cases}
    if not cases or len(by_id) != len(cases) or any(case.subject not in REGISTRY for case in cases):
        raise ValueError("Набор содержит неизвестные предметы или повторяющиеся ID либо пуст")
    models = {}
    for run in runs:
        group = models.setdefault(run.model, {})
        if run.case_id not in by_id or run.case_id in group:
            raise ValueError("Неизвестный либо повторный результат для пары модель/задание")
        group[run.case_id] = run
    report = {}
    for model, records in sorted(models.items()):
        groups = {}
        for case in cases:
            key = f"{case.subject}/{case.difficulty}"
            row = groups.setdefault(key, {"total": 0, "observed": 0, "correct": 0, "retries": 0,
                                         "cost_micros_known": 0, "unpriced": 0, "durations": []})
            row["total"] += 1
            record = records.get(case.id)
            if not record:
                continue
            row["observed"] += 1
            row["correct"] += int(record.final_answer is not None and normalize(record.final_answer) in {
                normalize(value) for value in case.accepted
            })
            row["retries"] += record.attempts - 1
            row["cost_micros_known"] += record.cost_micros or 0
            row["unpriced"] += int(record.cost_micros is None)
            if record.latency_ms is not None:
                row["durations"].append(record.latency_ms)
        for row in groups.values():
            durations = row.pop("durations")
            row["median_latency_ms"] = statistics.median(durations) if durations else None
        report[model] = groups
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("runs", type=Path)
    args = parser.parse_args()
    cases = [Case.model_validate_json(line) for line in args.cases.read_text().splitlines() if line.strip()]
    runs = [Run.model_validate_json(line) for line in args.runs.read_text().splitlines() if line.strip()]
    print(json.dumps(evaluate(cases, runs), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
