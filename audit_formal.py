"""Recompute the result tables from CSV and optionally verify a clean repeat."""

import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import json
from math import isclose
from pathlib import Path
from statistics import median


GROUPS = "ABCD"
STRATA = ("short", "medium", "long")
PAIRS = ("AB", "AC", "BD", "CD", "AD")


def check(condition, context):
    if not condition:
        raise ValueError(f"Audit failed: {context}")


def check_close(a, b, context):
    check(isclose(a, b, rel_tol=1e-9, abs_tol=1e-9), context)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def records(path):
    with path.open(encoding="ascii", newline="") as reader:
        return list(csv.DictReader(reader))


def p95(values):
    return sorted(values)[(95 * len(values) + 99) // 100 - 1]


def audit(run):
    protocol, summary = (load(run / f"{file}.json") for file in ("protocol", "summary"))
    check(load(run / "status.json")["status"] == "passed", "run did not complete")
    check(summary["raw_sha256"] == digest(run / "measurements.csv"), "raw log hash")
    check(summary["protocol_sha256"] == digest(run / "protocol.json"), "protocol hash")
    for key, root in (("source_sha256", run / "source"), ("input_sha256", run)):
        for name, expected_hash in protocol[key].items():
            check(digest(root / name) == expected_hash, name)

    cohort, warmup, candidates = (records(run / f"{file}.csv") for file in ("cohort", "warmup", "candidates"))
    check(len(candidates) == protocol["candidate_count"] == 1200, "candidate count")
    check(len({(r["source"], r["target"]) for r in candidates}) == 1200, "candidate uniqueness")
    check(Counter(r["origin"] for r in candidates) == {"uniform": 800, "local_walk": 400}, "candidate mix")
    check(sum(not r["distance"] for r in candidates) == protocol["unreachable_candidates"], "unreachable count")
    reachable = sorted((int(r["distance"]), int(r["query"])) for r in candidates if r["distance"])
    check(Counter(r["stratum"] for r in cohort) == dict.fromkeys(STRATA, 100), "cohort structure")
    check(Counter(r["stratum"] for r in warmup) == dict.fromkeys(STRATA, 5), "warmup structure")
    check(len({r["query"] for r in cohort + warmup}) == 315, "warmup intersects cohort")
    total = len(reachable)
    cuts = (0, total // 3, total * 2 // 3, total)
    for i, stratum in enumerate(STRATA):
        allowed = set(reachable[cuts[i]:cuts[i+1]])
        check(all((int(r["distance"]), int(r["query"])) in allowed
                  for r in cohort + warmup if r["stratum"] == stratum), "distance stratum")
    expected_pairs = {r["query"]: r for r in cohort}
    candidate_map = {r["query"]: r for r in candidates}
    for row in cohort + warmup:
        check(all(row[k] == candidate_map[row["query"]][k] for k in ("source", "target", "distance", "origin")),
              "candidate identity")
    correctness = load(run / "correctness_checks.json")
    check(len(correctness["fixtures"]) == 2, "independent fixture evidence")
    check(len(correctness["independent_solver_pairs"]) == 12, "12 independent real graph checks")
    for ref in correctness["independent_solver_pairs"]:
        pair = expected_pairs[str(ref["query"])]
        check(ref["match"] and ref["reference_distance"] == ref["distance"] == int(pair["distance"]),
              "independent reference answer")
    warmups = [line.split() for line in (run / "warmup_schedule.txt").read_text(encoding="ascii").splitlines()]
    check(len(warmups) == 15 and all(r[0] == "0" and sorted(r[-1]) == list(GROUPS) for r in warmups), "warmup plan")
    check({tuple(r[1:5]) for r in warmups} == {
        (r["query"], r["source"], r["target"], r["distance"]) for r in warmup
    }, "warmup plan and warmup cohort disagree")

    schedule = [line.split() for line in (run / "schedule.txt").read_text(encoding="ascii").splitlines()]
    check(len(schedule) == 1500, "schedule point pair count")
    planned = []
    for round_id, qid, source, target, distance, order in schedule:
        check(sorted(order) == list(GROUPS), "schedule group order")
        pair = expected_pairs[qid]
        check((source, target, distance) == (pair["source"], pair["target"], pair["distance"]), "cohort schedule identity")
        planned.extend((round_id, qid, source, target, distance, group) for group in order)
    raw = records(run / "measurements.csv")
    check(len(raw) == len(planned) == protocol["measurement_count"] == summary["formal_records"] == 6000, "measurement count")
    check(Counter((a, b, g) for a, b, _, _, _, g in planned) ==
          Counter((str(r), q, g) for r in range(1, 6) for q in expected_pairs for g in GROUPS), "every round complete")

    work = defaultdict(set)
    same_results = {}
    latencies = defaultdict(dict)
    for row, expected in zip(raw, planned, strict=True):
        observed = tuple(row[key] for key in ("round", "query", "source", "target", "distance", "group"))
        check(observed == expected, f"result order or exact answer: {expected}")
        rid, qid, _, _, distance, group = observed
        ns, settled, arcs = (int(row[field]) for field in ("latency_ns", "settled", "scanned_arcs"))
        check(min(ns, settled, arcs) > 0, "positive timing and search work")
        work[qid, group in "BD"].add((settled, arcs))
        latencies[qid, group][rid] = ns
        same_results[rid, qid, group] = int(distance), settled, arcs
    check(all(len(v) == 1 for v in work.values()), "work identical within algorithm across layout and round")

    for stratum in (*STRATA, "all"):
        ids = [qid for qid, pair in expected_pairs.items() if stratum == "all" or pair["stratum"] == stratum]
        bucket = summary["results"][stratum]
        recomputed = {}
        for group in GROUPS:
            observed = [v for qid in ids for v in latencies[qid, group].values()]
            per_round = [[latencies[qid, group][str(r)] for qid in ids] for r in range(1, 6)]
            costs = [next(iter(work[qid, group in "BD"])) for qid in ids]
            stats = bucket["groups"][group]
            check(stats["unique_pairs"] == len(ids) and stats["timings"] == len(observed), "group counts")
            for key, value in (
                ("p50_ms", median(observed) / 1e6), ("p95_ms", p95(observed) / 1e6),
                ("median_settled", median(a for a, _ in costs)), ("median_arcs", median(b for _, b in costs)),
            ):
                check_close(stats[key], value, (stratum, group, key))
            for saved, times in zip(stats["round_quantiles"], per_round, strict=True):
                check_close(saved["p50_ms"], median(times) / 1e6, "Round P50")
                check_close(saved["p95_ms"], p95(times) / 1e6, "Round P95")
            recomputed[group] = median(observed), p95(observed), [p95(times) for times in per_round], median(b for _, b in costs)
        for a, b in PAIRS:
            first, second = recomputed[a], recomputed[b]
            saved = bucket["comparisons"][a+b]
            ratios = [x/y for x, y in zip(first[2], second[2], strict=True)]
            for x, y in zip(saved["p95_speedup_each_round"], ratios, strict=True):
                check_close(x, y, "round P95 ratio")
            for key, value in (
                ("p50_speedup", first[0] / second[0]), ("p95_speedup", first[1] / second[1]),
                ("p95_reduction_pct", 100*(1-second[1]/first[1])),
                ("median_arc_reduction_pct", 100*(1-second[3]/first[3])),
                ("p95_speedup_round_min", min(ratios)), ("p95_speedup_round_max", max(ratios)),
            ):
                check_close(saved[key], value, (stratum, a+b, key))
            check(saved["pairs_with_lower_median_latency"] == sum(
                median(latencies[qid, b].values()) < median(latencies[qid, a].values()) for qid in ids), "paired wins")

    before, after = (load(run / f"environment_{name}.json") for name in ("before", "after"))
    check(protocol["frozen_at"] < summary["measurement_process_started"] < summary["measurement_process_ended"],
          "protocol was frozen before subprocess launch")
    details = before["platform_details"], after["platform_details"]
    check(all(details[0].get(key) == details[1].get(key)
              for key in ("cpu_model", "power_scheme", "ac_online")), "power/CPU observations differ within batch")
    return protocol, summary, same_results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first", type=Path)
    parser.add_argument("repeat", type=Path, nargs="?")
    parser.add_argument("--output", type=Path, help="Save verification JSON to this file")
    args = parser.parse_args()
    p0, s0, answers = audit(args.first)
    result = {
        "passed": True, "verified_at": datetime.now(timezone(timedelta(hours=8))).isoformat(),
        "first": args.first.name, "first_records": len(answers),
        "checks": ["input and source hashes", "unique candidate and cohort membership", "frozen order and warmups",
                   "all recorded distances and equal search work at identical algorithms",
                   "independent P50/P95 recomputation, per-round ratios and per-query wins", "environment snapshots"],
    }
    if args.repeat:
        p1, s1, repeat_answers = audit(args.repeat)
        fields = ("graph", "compiler", "build_flags", "source_sha256", "input_sha256")
        check(all(p0[field] == p1[field] for field in fields), "clean repeat diverged from graph, compiler, or schedule")
        check(repeat_answers == answers, "clean repeat did not reproduce every distance and work counter")
        check(s0["graph_capacity_bytes"] == s1["graph_capacity_bytes"], "clean graph capacities")
        result.update({
            "repeat": args.repeat.name, "repeat_records": len(repeat_answers),
            "frozen_inputs_and_sources_identical": True, "distances_and_work_counters_identical": True,
            "fixed_graph_capacity_identical": True,
            "p95_speedup_A_over_D": {
                label: {"first": s0["results"][label]["comparisons"]["AD"]["p95_speedup"],
                        "repeat": s1["results"][label]["comparisons"]["AD"]["p95_speedup"]}
                for label in (*STRATA, "all")
            },
        })
    output = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(output + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
