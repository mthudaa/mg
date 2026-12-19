"""Grade repeated local test observations, keeping untested tools visible."""

from mg.compat import schema_id
from collections import defaultdict
import json
from pathlib import Path

from mg.agent import registry, runio
from mg.agent.envelope import Result
from mg.config import repo_root
from mg.output_paths import _artifact_path

WEIGHTS = {
    "function": 25,
    "verification": 25,
    "robustness": 15,
    "reproducibility": 10,
    "errors": 10,
    "performance": 5,
    "regression": 5,
    "documentation": 5,
}
GRADES = ((95, "A+"), (90, "A"), (80, "B"), (70, "C"), (60, "D"), (0, "F"))


def grade(observations):
    """Score complete evidence only. Repeated observations have equal weight per dimension."""
    grouped = defaultdict(list)
    critical = False
    for obs in observations:
        axis = obs["axis"]
        if axis not in WEIGHTS or obs["status"] not in (
            "PASS",
            "FAIL",
            "PARTIAL",
            "NOT RUN",
            "NOT AVAILABLE",
        ):
            raise ValueError("invalid audit observation")
        if obs["status"] in ("NOT RUN", "NOT AVAILABLE"):
            continue
        grouped[axis].append(obs["status"] == "PASS")
        critical |= bool(obs.get("critical") and obs["status"] != "PASS")
    coverage = {axis: {"pass": sum(vals), "total": len(vals)} for axis, vals in grouped.items()}
    missing = sorted(set(WEIGHTS) - grouped.keys())
    if not grouped:
        return dict(status="NOT RUN", grade=None, missing=missing, evidence={})
    covered = sum(WEIGHTS[k] for k in grouped)
    score = 100 * sum(WEIGHTS[k] * sum(v) / len(v) for k, v in grouped.items()) / covered
    if critical:
        score = min(score, 69)
    label = next(label for threshold, label in GRADES if score >= threshold)
    if missing:
        return dict(
            status="PARTIAL",
            grade=None,
            missing=missing,
            evidence=coverage,
            observed_grade=label,
            observed_score=round(score, 2),
            weight_covered=covered,
        )
    return dict(
        status="FAIL" if critical or score < 80 else "PASS",
        score=round(score, 2),
        grade=label,
        evidence=coverage,
    )


def run(args, ctx):
    """Input rows assign a tool result to one audit axis. No fabricated scores for gaps."""
    root = Path(repo_root())
    rows = defaultdict(list)
    seen = set()
    for item in args["observations"]:
        path = _artifact_path(item["result"], repository=root)
        if path.name != "result.json" or path in seen:
            raise ValueError("each observation requires a distinct result.json")
        seen.add(path)
        data = json.loads(path.read_text())
        if schema_id(data.get("schema")) != "mg.result/1" or not registry.get(data.get("tool")):
            raise ValueError("unknown tool or evidence schema")
        status = data["status"]
        if status == "PASS" and (not data.get("ok") or data.get("error")):
            status = "FAIL"
        rows[data["tool"]].append(
            dict(axis=item["axis"], status=status, critical=item.get("critical", False))
        )
    report = {t.id: grade(rows[t.id]) for t in registry.TOOLS}
    result = ctx.run_dir / "grades.json"
    result.write_text(
        json.dumps({"weights": WEIGHTS, "tools": report, "observations": args["observations"]}, indent=2)
    )
    count = sum(v["grade"] is not None for v in report.values())
    status = (
        "FAIL"
        if any(v["status"] == "FAIL" for v in report.values())
        else ("PASS" if count == len(report) else "PARTIAL" if seen else "NOT RUN")
    )
    return Result(
        tool="audit.run",
        status=status,
        summary=f"{count}/{len(report)} tools with complete scoring evidence",
        metrics={"graded": count, "tools": len(report)},
        artifacts={"grades": runio.rel(result)},
    )
