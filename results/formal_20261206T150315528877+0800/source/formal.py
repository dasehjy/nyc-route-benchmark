"""Run the frozen four-way routing experiment and summarize its raw records."""

import argparse
import csv
import ctypes
from ctypes import wintypes
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import io
import json
import math
import os
from pathlib import Path
import platform
import random
import shutil
import statistics
import subprocess
import time
import traceback
from collections import Counter, defaultdict

from pilot import ARCS, BUILD_FLAGS, NODES, ROOT, prepare_graph, sha256


GROUPS = "ABCD"
STRATA = ("short", "medium", "long")
ROUNDS = 5
UNIFORM_PAIRS, LOCAL_PAIRS = 800, 400
PAIRS_PER_STRATUM, WARMUPS_PER_STRATUM = 100, 5
CANDIDATE_SEED, COHORT_SEED, ORDER_SEED = 2026120601, 2026120602, 2026120603
LAYOUTS = ("forward_list", "reverse_list", "forward_csr", "reverse_csr")
COMPARISONS = ("AB", "AC", "BD", "CD", "AD")
CHINA_TIME = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class Candidate:
    query: int
    source: int
    target: int
    origin: str


@dataclass(frozen=True)
class Pair:
    query: int
    source: int
    target: int
    origin: str
    distance: int
    stratum: str


def now():
    return datetime.now(CHINA_TIME).isoformat()


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def write_csv(path, rows):
    with path.open("w", encoding="ascii", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def windows_environment():
    import winreg

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as cpu:
        cpu_name = winreg.QueryValueEx(cpu, "ProcessorNameString")[0].strip()

    class Power(ctypes.Structure):
        _fields_ = [("ac", ctypes.c_ubyte), ("flags", ctypes.c_ubyte), ("battery", ctypes.c_ubyte),
                    ("saver", ctypes.c_ubyte), ("remaining", wintypes.DWORD), ("full", wintypes.DWORD)]

    class Memory(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("load_pct", wintypes.DWORD)] + [
            (field, ctypes.c_uint64) for field in (
                "physical_total", "physical_available", "page_total", "page_available",
                "virtual_total", "virtual_available", "extended_available",
            )
        ]

    power_cfg = subprocess.run(["powercfg", "/getactivescheme"], check=False, capture_output=True)
    try:
        power_scheme = power_cfg.stdout.decode("utf-8").strip()
    except UnicodeDecodeError:
        power_scheme = power_cfg.stdout.decode("oem", errors="replace").strip()
    power, memory = Power(), Memory()
    memory.length = ctypes.sizeof(memory)
    power_ok = kernel.GetSystemPowerStatus(ctypes.byref(power))
    memory_ok = kernel.GlobalMemoryStatusEx(ctypes.byref(memory))

    def system_times():
        idle, system, user = [wintypes.FILETIME() for _ in range(3)]
        if not kernel.GetSystemTimes(ctypes.byref(idle), ctypes.byref(system), ctypes.byref(user)):
            raise ctypes.WinError(ctypes.get_last_error())
        return [(t.dwHighDateTime << 32) + t.dwLowDateTime for t in (idle, system, user)]

    start = system_times()
    time.sleep(1)
    end = system_times()
    idle, system, user = (last - first for first, last in zip(start, end))
    return {
        "cpu_model": cpu_name,
        "physical_memory_bytes": memory.physical_total if memory_ok else None,
        "available_memory_bytes": memory.physical_available if memory_ok else None,
        "power_scheme": power_scheme if power_cfg.returncode == 0 else None,
        "ac_online": bool(power.ac) if power_ok and power.ac in (0, 1) else None,
        "battery_pct": int(power.battery) if power_ok and power.battery <= 100 else None,
        "battery_saver": bool(power.saver) if power_ok and power.saver in (0, 1) else None,
        "system_one_second_cpu_busy_pct": round(100 * (1 - idle / (system + user)), 2) if system + user else None,
    }


def environment():
    return {
        "recorded_at": now(), "os": platform.platform(), "architecture": platform.machine(),
        "logical_processors": os.cpu_count(), "process_cpu_count": os.process_cpu_count(),
        "python": platform.python_version(), "platform_details": windows_environment() if os.name == "nt" else {},
    }


def load_adjacency(graph):
    # Only used in untimed setup and the independent Python reference.
    adjacency = [[] for _ in range(NODES + 1)]
    with graph.open(encoding="ascii") as source:
        if next(source).split() != ["p", "sp", str(NODES), str(ARCS)]:
            raise ValueError("Normalized graph header mismatch")
        for line in source:
            mark, tail, head, weight = line.split()
            if mark != "a":
                raise ValueError("Expected a DIMACS arc")
            adjacency[int(tail)].append((int(head), int(weight)))
    return adjacency


def candidates(adjacency):
    rng = random.Random(CANDIDATE_SEED)
    taken = set()
    pairs = []
    for origin, count in (("uniform", UNIFORM_PAIRS), ("local_walk", LOCAL_PAIRS)):
        added = 0
        for _ in range(count * 20):
            source = rng.randint(1, NODES)
            if origin == "uniform":
                target = rng.randint(1, NODES)
            else:
                previous, target = 0, source
                for _ in range(rng.randint(2, 16)):
                    neighbors = adjacency[target]
                    if not neighbors:
                        break
                    choices = [node for node, _ in neighbors if node != previous]
                    previous, target = target, rng.choice(choices or [node for node, _ in neighbors])
            if source == target or (source, target) in taken:
                continue
            taken.add((source, target))
            pairs.append(Candidate(len(pairs) + 1, source, target, origin))
            added += 1
            if added == count:
                break
        if added != count:
            raise ValueError(f"Unable to generate {count} distinct {origin} pairs")
    return pairs


def select_cohort(pairs, raw):
    by_id = {pair.query: pair for pair in pairs}
    classified = {}
    for row in csv.DictReader(io.StringIO(raw)):
        qid = int(row["candidate"])
        pair = by_id[qid]
        if qid in classified or (int(row["source"]), int(row["target"])) != (pair.source, pair.target):
            raise ValueError("Candidate classifier returned a duplicate or a changed endpoint")
        classified[qid] = int(row["distance"]) if row["distance"] else None
    if set(classified) != set(by_id):
        raise ValueError("Candidate classifier returned incomplete results")
    reachable = sorted((distance, qid) for qid, distance in classified.items() if distance is not None)
    count = len(reachable)
    thresholds = (0, count // 3, 2 * count // 3, count)
    generator = random.Random(COHORT_SEED)
    main, warmup, strata = [], [], {}
    for i, stratum in enumerate(STRATA):
        bucket = reachable[thresholds[i]:thresholds[i + 1]]
        if len(bucket) < PAIRS_PER_STRATUM + WARMUPS_PER_STRATUM:
            raise ValueError("Insufficient reachable candidates in a stratum")
        picked = generator.sample(bucket, PAIRS_PER_STRATUM + WARMUPS_PER_STRATUM)
        full = [Pair(**asdict(by_id[qid]), distance=distance, stratum=stratum) for distance, qid in picked]
        chosen = full[:PAIRS_PER_STRATUM]
        main.extend(sorted(chosen, key=lambda pair: pair.query))
        warmup.extend(full[PAIRS_PER_STRATUM:])
        strata[stratum] = {
            "reachable_pool_pairs": len(bucket), "pool_min": bucket[0][0], "pool_max": bucket[-1][0],
            "selected_min": min(pair.distance for pair in chosen),
            "selected_max": max(pair.distance for pair in chosen),
            "selected_origins": dict(Counter(pair.origin for pair in chosen)),
        }
    annotated = [{**asdict(pair), "distance": classified[pair.query]} for pair in pairs]
    return main, warmup, strata, annotated


def reference_answers(main, adjacency):
    from heapq import heappop, heappush

    def shortest(source, target):
        distances = [math.inf] * (NODES + 1)
        distances[source] = 0
        queue = [(0, source)]
        while queue:
            cost, node = heappop(queue)
            if cost != distances[node]:
                continue
            if node == target:
                return cost
            for neighbor, weight in adjacency[node]:
                distance = cost + weight
                if distance < distances[neighbor]:
                    distances[neighbor] = distance
                    heappush(queue, (distance, neighbor))
        return None

    verified = []
    for stratum in STRATA:
        ordered = sorted((p for p in main if p.stratum == stratum), key=lambda p: (p.distance, p.query))
        for index in (0, len(ordered) // 3, 2 * len(ordered) // 3, len(ordered) - 1):
            pair = ordered[index]
            computed = shortest(pair.source, pair.target)
            if computed != pair.distance:
                raise ValueError(f"Independent Python route solver disagrees for {pair.query}")
            verified.append({**asdict(pair), "reference_distance": computed, "match": True})
    return verified


def plan_for(pairs, randomizer, rounds, shuffle_pairs):
    for round_number in rounds:
        order = list(pairs)
        if shuffle_pairs:
            randomizer.shuffle(order)
        for pair in order:
            order_of_groups = list(GROUPS)
            randomizer.shuffle(order_of_groups)
            yield round_number, pair, "".join(order_of_groups)


def save_plan(path, plan):
    with path.open("w", encoding="ascii", newline="\n") as output:
        for round_number, pair, groups in plan:
            output.write(f"{round_number} {pair.query} {pair.source} {pair.target} {pair.distance} {groups}\n")


def quantiles(values):
    ordered = sorted(values)
    return statistics.median(ordered), ordered[math.ceil(.95 * len(ordered)) - 1]


def summarize(raw, plan):
    rows = list(csv.DictReader(io.StringIO(raw)))
    expected = [(r, p, g) for r, p, order in plan for g in order]
    if len(rows) != len(expected):
        raise ValueError("Missing measurements")
    work = {}
    latency = defaultdict(list)
    for row, (round_number, pair, group) in zip(rows, expected):
        observed = tuple(int(row[key]) for key in ("round", "query", "source", "target", "distance"))
        if observed != (round_number, pair.query, pair.source, pair.target, pair.distance) or row["group"] != group:
            raise ValueError(f"Wrong frozen endpoint, distance, or order for query {pair.query}")
        amount = int(row["settled"]), int(row["scanned_arcs"])
        work_key = (pair.query, "single" if group in "AC" else "bidirectional")
        if work.setdefault(work_key, amount) != amount:
            raise ValueError("A layout or a repeat changed the work of the same algorithm")
        ns = int(row["latency_ns"])
        if ns <= 0 or amount[0] <= 0 or amount[1] <= 0:
            raise ValueError("Invalid elapsed time or work count")
        row["stratum"] = pair.stratum
        row["origin"] = pair.origin
        latency[pair.query, group].append(ns / 1e6)

    first_pairs = [pair for r, pair, _ in plan if r == 1]
    stats = {}
    for stratum in (*STRATA, "all"):
        ids = [p.query for p in first_pairs if stratum == "all" or p.stratum == stratum]
        groups = {}
        for group in GROUPS:
            values = [value for qid in ids for value in latency[qid, group]]
            p50, p95 = quantiles(values)
            round_quantiles = [quantiles([latency[qid, group][r] for qid in ids]) for r in range(ROUNDS)]
            counts = [work[qid, "single" if group in "AC" else "bidirectional"] for qid in ids]
            groups[group] = {
                "unique_pairs": len(ids), "timings": len(values), "p50_ms": p50, "p95_ms": p95,
                "median_settled": statistics.median(count[0] for count in counts),
                "median_arcs": statistics.median(count[1] for count in counts),
                "round_quantiles": [{"round": r + 1, "p50_ms": a, "p95_ms": b}
                                    for r, (a, b) in enumerate(round_quantiles)],
            }
        comparisons = {}
        for before, after in COMPARISONS:
            wins = sum(statistics.median(latency[qid, after]) < statistics.median(latency[qid, before]) for qid in ids)
            round_ratios = [a["p95_ms"] / b["p95_ms"] for a, b in zip(groups[before]["round_quantiles"],
                                                                      groups[after]["round_quantiles"], strict=True)]
            comparisons[before + after] = {
                "p50_speedup": groups[before]["p50_ms"] / groups[after]["p50_ms"],
                "p95_speedup": groups[before]["p95_ms"] / groups[after]["p95_ms"],
                "p95_reduction_pct": 100 * (1 - groups[after]["p95_ms"] / groups[before]["p95_ms"]),
                "median_arc_reduction_pct": 100 * (1 - groups[after]["median_arcs"] / groups[before]["median_arcs"]),
                "p95_speedup_each_round": round_ratios,
                "p95_speedup_round_min": min(round_ratios), "p95_speedup_round_max": max(round_ratios),
                "pairs_with_lower_median_latency": wins,
            }
        stats[stratum] = {"groups": groups, "comparisons": comparisons}
    return rows, stats


def relative(path):
    return str(path.relative_to(ROOT).as_posix())


def run(args, output):
    # Keep GCC and C++ input paths ASCII relative to the project root on Windows.
    binary = ROOT / "build" / output.name / "route_formal.exe"
    binary.parent.mkdir(parents=True)
    graph = binary.parent / "road-ny.gr"
    identity = prepare_graph(args.source, graph)
    subprocess.run(["g++", *BUILD_FLAGS, "route_bench.cpp", "-o", relative(binary)], cwd=ROOT, check=True)
    fixture = subprocess.check_output([relative(binary), "--self-test"], cwd=ROOT, text=True, encoding="ascii").strip()
    compiler = subprocess.check_output(["g++", "--version"], cwd=ROOT, text=True).splitlines()[0]
    adjacency = load_adjacency(graph)
    sample = candidates(adjacency)
    candidate_path = output / "candidate_points.txt"
    candidate_path.write_text("".join(f"{p.query} {p.source} {p.target}\n" for p in sample), encoding="ascii")
    print(f"Classifying {len(sample)} candidate pairs outside the timers", flush=True)
    labels = subprocess.check_output([relative(binary), "--classify", relative(graph), relative(candidate_path)],
                                     cwd=ROOT, text=True, encoding="ascii")
    main, warmup, bins, classified = select_cohort(sample, labels)
    checks = reference_answers(main, adjacency)
    del adjacency
    write_csv(output / "candidates.csv", classified)
    write_csv(output / "cohort.csv", [asdict(pair) for pair in main])
    write_csv(output / "warmup.csv", [asdict(pair) for pair in warmup])
    write_json(output / "correctness_checks.json", {"fixtures": fixture.splitlines(), "independent_solver_pairs": checks})
    rng = random.Random(ORDER_SEED)
    plan = list(plan_for(main, rng, range(1, ROUNDS + 1), shuffle_pairs=True))
    warmup_plan = list(plan_for(warmup, rng, (0,), shuffle_pairs=True))
    schedule_file, warmup_file = output / "schedule.txt", output / "warmup_schedule.txt"
    save_plan(schedule_file, plan)
    save_plan(warmup_file, warmup_plan)
    before = environment()
    write_json(output / "environment_before.json", before)
    source_names = ("route_bench.cpp", "pilot.py", "formal.py")
    frozen = output / "source"
    frozen.mkdir()
    for name in source_names:
        shutil.copy2(ROOT / name, frozen / name)
    protocol = {
        "batch": args.kind, "frozen_at": now(), "graph": identity, "compiler": compiler, "build_flags": BUILD_FLAGS,
        "source_sha256": {name: sha256((ROOT / name).read_bytes()) for name in source_names},
        "binary_sha256": sha256(binary.read_bytes()),
        "input_sha256": {name: sha256((output / name).read_bytes()) for name in (
            "candidate_points.txt", "candidates.csv", "cohort.csv", "warmup.csv", "schedule.txt", "warmup_schedule.txt",
        )},
        "seeds": {"candidates": CANDIDATE_SEED, "cohort": COHORT_SEED, "order": ORDER_SEED},
        "sampling": "800 uniform distinct pairs; 400 distinct pairs generated by directed 2–16 step walks; exclude self pairs. "
                    "Sort all reachable by (baseline distance, candidate ID), split into rank thirds, "
                    "sample 100 measured and 5 separate warmup pairs per third.",
        "candidate_count": len(sample), "unreachable_candidates": sum(p["distance"] is None for p in classified),
        "strata": bins, "rounds": ROUNDS, "configurations": GROUPS,
        "measurement_count": len(plan) * len(GROUPS),
        "warmup_count": len(warmup_plan) * len(GROUPS),
        "boundary": "steady_clock around each solver call, including per-query label/heap allocation and teardown; "
                    "graph construction, distance verification, and output are outside the timers.",
        "parallelism": "One measurement process and one query at a time; no manual CPU affinity.",
        "quantiles": "P50 sample median and P95 nearest rank over all five rounds, with per-round values retained. "
                     "Repeated timings of a pair are not distinct routes. Compare primary vs clean repeat separately.",
    }
    write_json(output / "protocol.json", protocol)
    print(f"Frozen protocol. Measuring {len(plan) * len(GROUPS)} queries in one process", flush=True)
    began_at = now()
    proc = subprocess.run([relative(binary), "--formal", relative(graph), relative(warmup_file),
                           relative(schedule_file)], cwd=ROOT, capture_output=True, text=True, encoding="ascii")
    ended_at = now()
    after = environment()
    write_json(output / "environment_after.json", after)
    (output / "benchmark_stderr.txt").write_text(proc.stderr, encoding="ascii")
    proc.check_returncode()
    raw_path = output / "measurements.csv"
    raw_path.write_text(proc.stdout, encoding="ascii", newline="\n")
    for name, digest in protocol["input_sha256"].items():
        if sha256((output / name).read_bytes()) != digest:
            raise ValueError(f"Frozen input changed during measurement: {name}")
    for name, digest in protocol["source_sha256"].items():
        if sha256((ROOT / name).read_bytes()) != digest or sha256((frozen / name).read_bytes()) != digest:
            raise ValueError(f"Frozen source changed during measurement: {name}")
    nodes, arcs, *telemetry = (int(n) for n in proc.stderr.strip().split(","))
    if (nodes, arcs) != (NODES, ARCS) or telemetry[5] != protocol["warmup_count"]:
        raise ValueError("Benchmark input or warmup count mismatch")
    capacity = dict(zip(LAYOUTS, telemetry[:4], strict=True))
    build_ms = dict(zip(LAYOUTS, (ns / 1e6 for ns in telemetry[6:]), strict=True))
    _, statistics_by_stratum = summarize(proc.stdout, plan)
    summary = {
        "batch": args.kind, "query_pairs": len(main), "formal_records": len(plan) * len(GROUPS),
        "measurement_process_started": began_at, "measurement_process_ended": ended_at,
        "raw_sha256": sha256(raw_path.read_bytes()), "protocol_sha256": sha256((output / "protocol.json").read_bytes()),
        "verified_exact_distances": True, "verified_equal_work_for_same_algorithm": True,
        "graph_capacity_bytes": {
            "A": capacity["forward_list"], "B": capacity["forward_list"] + capacity["reverse_list"],
            "C": capacity["forward_csr"], "D": capacity["forward_csr"] + capacity["reverse_csr"],
        },
        "adjacency_capacity_bytes": capacity, "build_ms": build_ms,
        "distance_array_payload_bytes_per_query": {
            "A": telemetry[4], "B": 2 * telemetry[4], "C": telemetry[4], "D": 2 * telemetry[4],
        },
        "results": statistics_by_stratum,
    }
    write_json(output / "summary.json", summary)
    print(f"Verified {summary['formal_records']} observations against frozen answers and group order", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT / "data" / "road-ny.gsnp.gz")
    parser.add_argument("--kind", choices=("first", "clean_repeat"), default="first")
    args = parser.parse_args()
    args.source = args.source.resolve()
    output = ROOT / "results" / datetime.now(CHINA_TIME).strftime("formal_%Y%m%dT%H%M%S%f%z")
    output.mkdir(parents=True)
    state = {"status": "running", "started_at": now(), "batch": args.kind}
    write_json(output / "status.json", state)
    print(output, flush=True)
    try:
        run(args, output)
        write_json(output / "status.json", {**state, "status": "passed", "finished_at": now()})
    except Exception as exc:
        (output / "error.txt").write_text(traceback.format_exc(), encoding="utf-8")
        write_json(output / "status.json", {**state, "status": "failed", "error": str(exc), "finished_at": now()})
        raise


if __name__ == "__main__":
    main()
