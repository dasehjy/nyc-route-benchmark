"""Run and audit the workspace ablation, scan-work sweep, and isolated memory measurements."""

import argparse
import csv
import io
import json
import os
import random
import statistics
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

from formal import NODES, environment, load_adjacency, now, quantiles, write_csv, write_json
from pilot import BUILD_FLAGS, ROOT, prepare_graph, sha256


GROUPS = "ABCD"
SEED = 2026121207
EDGES = (10, 100, 1000, 10000, 100000, 1000000)
SOURCES = ("route_bench.cpp", "workspace_bench.cpp", "workspace_experiment.py")


def records(path):
    return list(csv.DictReader(io.StringIO(path.read_text(encoding="ascii"))))


def run(binary, *args):
    return subprocess.run([str(binary), *map(str, args)], check=True, capture_output=True,
                          text=True, encoding="ascii", timeout=600)


def freeze(batch, out):
    protocol = json.loads((batch / "protocol.json").read_text(encoding="utf-8"))
    for name in ("cohort.csv", "warmup.csv", "schedule.txt", "warmup_schedule.txt"):
        raw = (batch / name).read_bytes()
        if sha256(raw) != protocol["input_sha256"][name]:
            raise ValueError(f"Frozen input changed: {name}")
        (out / name).write_bytes(raw)
    return protocol


def work_plan(binary, graph, out):
    used = {(int(row["source"]), int(row["target"])) for name in ("cohort.csv", "warmup.csv")
            for row in records(out / name)}
    rng = random.Random(SEED + 1)
    adjacency = load_adjacency(graph)
    candidates = []
    for steps in (3, 12, 32, 96, 256, 640, 1600, 0):
        count = 180 if steps else 240
        taken = 0
        while taken < count:
            s = rng.randint(1, NODES)
            if steps:
                prev, t = 0, s
                for _ in range(steps):
                    outgoing = adjacency[t]
                    if not outgoing:
                        break
                    choices = [v for v, _ in outgoing if v != prev] or [v for v, _ in outgoing]
                    prev, t = t, rng.choice(choices)
            else:
                t = rng.randint(1, NODES)
            if s != t and (s, t) not in used:
                used.add((s, t))
                candidates.append({"query": len(candidates) + 1, "source": s, "target": t,
                                   "generator": f"walk_{steps}" if steps else "uniform"})
                taken += 1
    write_csv(out / "work_candidates.csv", candidates)
    candidate_file = out / "work_candidates.txt"
    candidate_file.write_text("".join(f"{r['query']} {r['source']} {r['target']}\n" for r in candidates),
                              encoding="ascii", newline="\n")
    classification = run(binary, "--scan", graph, candidate_file).stdout
    (out / "work_classification.csv").write_text(classification, encoding="ascii", newline="\n")
    by_bin = defaultdict(list)
    for row in csv.DictReader(io.StringIO(classification)):
        edges = int(row["scanned_arcs"])
        source = candidates[int(row["query"]) - 1]
        for lo, hi in zip(EDGES, EDGES[1:]):
            if lo <= edges < hi:
                by_bin[lo].append({**row, "generator": source["generator"], "stratum": str(lo)})
                break
    selected = []
    availability = {}
    for lo in EDGES[:-1]:
        population = by_bin[lo]
        availability[str(lo)] = len(population)
        selected.extend(rng.sample(population, min(40, len(population))))
    if len(selected) == 0:
        raise ValueError("No reachable work-sweep pairs")
    write_csv(out / "work_cohort.csv", selected)
    plan = []
    for repeat in range(1, 6):
        for row in rng.sample(selected, len(selected)):
            order = "".join(rng.sample(GROUPS, len(GROUPS)))
            plan.append(f"{repeat} {row['query']} {row['source']} {row['target']} {row['distance']} {order}\n")
    (out / "work_schedule.txt").write_text("".join(plan), encoding="ascii", newline="\n")
    return availability


def audit_timings(out, name, plan_name, cohort_name):
    observed = records(out / f"{name}.csv")
    cohort = {int(row["query"]): row for row in records(out / cohort_name)}
    plan = [line.split() for line in (out / plan_name).read_text(encoding="ascii").splitlines()]
    if len(observed) != 8 * len(plan):
        raise ValueError(f"Incomplete observations: {name}")
    all_work, delays = {}, defaultdict(list)
    for i, (rnd, qid, s, t, cost, order) in enumerate(plan):
        point = cohort[int(qid)]
        if (s, t, cost) != tuple(point[k] for k in ("source", "target", "distance")):
            raise ValueError("Schedule and cohort differ")
        for slot, row in enumerate(observed[i * 8:(i + 1) * 8], 1):
            act = tuple(row[k] for k in ("round", "query", "source", "target", "distance", "slot", "group"))
            if act != (rnd, qid, s, t, cost, str(slot), order[(slot - 1) // 2]):
                raise ValueError("Observation deviates from schedule")
            key = (qid, row["group"] in "BD")
            work = (row["settled"], row["scanned_arcs"])
            if all_work.setdefault(key, work) != work:
                raise ValueError("Search work changed across layouts, storage mode or repeats")
            if "scanned_arcs" in point and not key[1] and point["scanned_arcs"] != work[1]:
                raise ValueError("Baseline work differs from frozen bin")
            delays[point["stratum"], row["group"], row["workspace"], qid].append(int(row["latency_ns"]))
        for slot in range(0, 8, 2):
            mode = {row["workspace"] for row in observed[i * 8 + slot:i * 8 + slot + 2]}
            if mode != {"fresh", "reuse"}:
                raise ValueError("Missing paired workspace observation")

    def pooled(band, group, mode, ids):
        p50, p95 = quantiles([n / 1e3 for q in ids for n in delays[band, group, mode, q]])
        return {"p50_us": p50, "p95_us": p95}

    def paired(band, first, second, ids):
        ratios = [statistics.median(delays[band, *first, q]) / statistics.median(delays[band, *second, q])
                  for q in ids]
        return {"per_pair_speedup_median": statistics.median(ratios), "wins": sum(r > 1 for r in ratios),
                "min_speedup": min(ratios), "max_speedup": max(ratios)}

    bands = {}
    for band in dict.fromkeys(row["stratum"] for row in cohort.values()):
        ids = [str(q) for q, row in cohort.items() if row["stratum"] == band]
        bands[band] = {
            "pairs": len(ids), "baseline_scans_median": statistics.median(int(all_work[q, False][1]) for q in ids),
            "latency": {group: {mode: pooled(band, group, mode, ids) for mode in ("fresh", "reuse")}
                        for group in GROUPS},
            "reuse": {group: paired(band, (group, "fresh"), (group, "reuse"), ids) for group in GROUPS},
            "comparisons": {mode: {a + b: paired(band, (a, mode), (b, mode), ids)
                                  for a, b in ("AB", "AC", "BD", "CD", "AD")}
                            for mode in ("fresh", "reuse")},
        }
    return {"verified_rows": len(observed), "bands": bands}


def collect_memory(binary, graph, out):
    rng = random.Random(SEED + 2)
    output = []
    for repeat in range(1, 6):
        for group in rng.sample(GROUPS, len(GROUPS)):
            result = run(binary, "--only", group, graph)
            for row in csv.DictReader(io.StringIO(result.stdout)):
                output.append({"repeat": repeat, "group": group, **row})
    write_csv(out / "process_memory.csv", output)


def audit_memory(out):
    rows = records(out / "process_memory.csv")
    data = {(r["group"], r["repeat"], r["phase"]): r for r in rows}
    capacities = {"A": 12215072, "B": 24430144, "C": 6928156, "D": 13856312}
    summary = {}
    if len(rows) != len(data) or len(rows) != 80:
        raise ValueError("Missing isolated process memory samples")
    for group in GROUPS:
        sample = defaultdict(list)
        for repeat in map(str, range(1, 6)):
            loaded, built, released = (data[group, repeat, phase] for phase in
                                       ("input_loaded", "graph_built", "input_released"))
            if int(built["graph_capacity_bytes"]) != capacities[group]:
                raise ValueError("Graph capacity mismatch")
            for metric in ("private_bytes", "working_set_bytes"):
                sample[metric + "_build_delta"].append(int(built[metric]) - int(loaded[metric]))
                sample[metric + "_released"].append(int(released[metric]))
        summary[group] = {"graph_capacity_bytes": capacities[group],
                          **{key: {"median": statistics.median(values), "min": min(values), "max": max(values)}
                             for key, values in sample.items()}}
    return summary


def audit(out):
    protocol = json.loads((out / "protocol.json").read_text(encoding="utf-8"))
    if protocol["status"] != "passed":
        raise ValueError("Supplemental batch did not finish")
    for name, digest in protocol["artifact_sha256"].items():
        if sha256((out / name).read_bytes()) != digest:
            raise ValueError(f"Artifact mismatch: {name}")
    result = {"workspace": audit_timings(out, "workspace", "schedule.txt", "cohort.csv"),
              "work_sweep": audit_timings(out, "work_sweep", "work_schedule.txt", "work_cohort.csv"),
              "process_memory": audit_memory(out)}
    write_json(out / "summary.json", result)
    return result


def collect(batch, source):
    stamp = now().replace("-", "").replace(":", "").replace(".", "")
    out = Path("results") / f"workspace_{stamp}"
    build = Path("build") / out.name
    out.mkdir(parents=True)
    build.mkdir(parents=True)
    print(out.as_posix(), flush=True)
    formal = freeze(batch, out)
    graph = Path("data/road-ny.gr")
    if not graph.exists() or sha256(graph.read_bytes()) != formal["graph"]["graph_sha256"]:
        graph = build / "road-ny.gr"
        prepare_graph(source, graph)
    graph_hash = sha256(graph.read_bytes())
    hashes = {name: sha256(Path(name).read_bytes()) for name in SOURCES}
    if graph_hash != formal["graph"]["graph_sha256"] or hashes[SOURCES[0]] != formal["source_sha256"][SOURCES[0]]:
        raise ValueError("Solver or graph does not match the formal baseline")
    binary = build / "workspace_bench.exe"
    command = ["g++", *BUILD_FLAGS, "workspace_bench.cpp", "-o", str(binary), "-lpsapi"]
    subprocess.run(command, check=True)
    (out / "self_test.txt").write_text(run(binary, "--self-test").stdout, encoding="ascii", newline="\n")
    protocol = {"status": "running", "formal_batch": batch.name, "graph_sha256": graph_hash,
                "source_sha256": hashes, "binary_sha256": sha256(binary.read_bytes()), "build": command,
                "compiler": subprocess.check_output(["g++", "--version"], text=True).splitlines()[0],
                "seed": SEED, "environment_before": environment()}
    write_json(out / "protocol.json", protocol)
    for name, plan, seed in (("workspace", "schedule.txt", SEED), ("work_sweep", "work_schedule.txt", SEED + 3)):
        if name == "work_sweep":
            protocol["candidate_pool_by_bin"] = work_plan(binary, graph, out)
            write_json(out / "protocol.json", protocol)
        args = ("--ablation", graph, out / "warmup_schedule.txt", out / plan, seed)
        result = run(binary, *args)
        (out / f"{name}.csv").write_text(result.stdout, encoding="ascii", newline="\n")
        (out / f"{name}_heap.txt").write_text(result.stderr, encoding="ascii", newline="\n")
        print(f"{name}: {len(result.stdout.splitlines()) - 1} checked timings", flush=True)
    collect_memory(binary, graph, out)
    protocol.update(status="passed", environment_after=environment(),
                    artifact_sha256={p.name: sha256(p.read_bytes()) for p in sorted(out.iterdir())
                                     if p.name != "protocol.json"})
    write_json(out / "protocol.json", protocol)
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--collect", type=lambda p: Path(p).resolve(), metavar="FORMAL_BATCH")
    modes.add_argument("--audit", type=lambda p: Path(p).resolve(), metavar="SUPPLEMENT_BATCH")
    parser.add_argument("--source", type=lambda p: Path(p).resolve(), default=ROOT / "data/road-ny.gsnp.gz")
    args = parser.parse_args()
    os.chdir(ROOT)
    out = collect(args.collect, args.source) if args.collect else args.audit
    result = audit(out)
    print(f"Audited {result['workspace']['verified_rows'] + result['work_sweep']['verified_rows']} timings and 80 memory snapshots")


if __name__ == "__main__":
    main()
