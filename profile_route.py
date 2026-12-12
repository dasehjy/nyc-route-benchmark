"""Collect independent Win64 stack-sampling windows for frozen road queries."""

import argparse
import csv
import gzip
import json
import os
import random
import subprocess
from pathlib import Path

from formal import environment, now, write_json
from pilot import BUILD_FLAGS, ROOT, prepare_graph, sha256


STRATA = ("short", "long")
GROUPS = "ABCD"
BUILD = [*BUILD_FLAGS, "-g"]


def frozen_work(batch, output):
    protocol = json.loads((batch / "protocol.json").read_text(encoding="utf-8"))
    inputs = {}
    for name in ("cohort.csv", "schedule.txt"):
        inputs[name] = (batch / name).read_bytes()
        if sha256(inputs[name]) != protocol["input_sha256"][name]:
            raise ValueError(f"Frozen input mismatch: {name}")
    rows = {int(row["query"]): row for row in csv.DictReader(inputs["cohort.csv"].decode("ascii").splitlines())}
    plan = {band: [] for band in STRATA}
    for line in inputs["schedule.txt"].decode("ascii").splitlines():
        round_number, query, source, target, cost, _ = line.split()
        if round_number != "1":
            continue
        row = rows[int(query)]
        if (source, target, cost) != (row["source"], row["target"], row["distance"]):
            raise ValueError("Frozen point pair mismatch")
        if row["stratum"] in plan:
            plan[row["stratum"]].append(f"1 {query} {source} {target} {cost} ABCD\n")
    for band, lines in plan.items():
        if len(lines) != 100 or len(set(lines)) != 100:
            raise ValueError(f"Expected 100 distinct queries in {band}")
        (output / f"{band}.txt").write_bytes("".join(lines).encode("ascii"))
    return protocol


def collect(args):
    stamp = now().replace("-", "").replace(":", "").replace(".", "")
    output = ROOT / "results" / f"profile_{stamp}"
    build = ROOT / "build" / output.name
    output.mkdir(parents=True)
    build.mkdir(parents=True)
    output, build = output.relative_to(ROOT), build.relative_to(ROOT)
    print(output.as_posix(), flush=True)
    protocol = frozen_work(args.batch, output)
    sources = {name: sha256((ROOT / name).read_bytes()) for name in
               ("route_bench.cpp", "profile_route.cpp", "profile_route.py")}
    if sources["route_bench.cpp"] != protocol["source_sha256"]["route_bench.cpp"]:
        raise ValueError("Solver differs from the frozen formal source")
    graph = Path("data/road-ny.gr")
    if not graph.exists() or sha256(graph.read_bytes()) != protocol["graph"]["graph_sha256"]:
        graph = build / "road-ny.gr"
        prepare_graph(args.source, graph)
    graph_hash = sha256(graph.read_bytes())
    if graph_hash != protocol["graph"]["graph_sha256"]:
        raise ValueError("Road graph differs from the frozen graph")

    binary = build / "route_profile.exe"
    command = ["g++", *BUILD, "profile_route.cpp", "-o", str(binary), "-lntdll"]
    subprocess.run(command, check=True)
    seed = 2026121201
    rng = random.Random(seed)
    windows = []
    for repeat in range(1, args.repeats + 1):
        order = [(band, group) for band in STRATA for group in GROUPS]
        rng.shuffle(order)
        for band, group in order:
            windows.append({"repeat": repeat, "stratum": band, "group": group,
                            "timer_seed": rng.randrange(2**32), "key": f"{band}_{group}_{repeat}"})
    metadata = {
        "status": "running", "formal_batch": args.batch.name, "graph_sha256": graph_hash,
        "input_sha256": {**{name: protocol["input_sha256"][name] for name in ("cohort.csv", "schedule.txt")},
                         **{f"{band}.txt": sha256((output / f"{band}.txt").read_bytes()) for band in STRATA}},
        "source_sha256": sources, "binary_sha256": sha256(binary.read_bytes()), "binary": binary.as_posix(),
        "compiler": subprocess.check_output(["g++", "--version"], text=True).splitlines()[0],
        "command": command, "order_seed": seed, "minimum_window_s": args.seconds,
        "timer_interval_us": [2000, 4000], "environment_before": environment(), "windows": windows,
    }
    write_json(output / "protocol.json", metadata)
    for window in windows:
        proc = subprocess.run([str(binary), str(graph), str(output / f"{window['stratum']}.txt"),
                               window["group"], str(args.seconds), str(window["timer_seed"])],
                              text=True, encoding="ascii", capture_output=True, check=True, timeout=180)
        header, *stacks = proc.stdout.splitlines()
        queries, elapsed, cpu, suspended, failures = header.split(",")
        if int(queries) % 100 or not stacks or any(not s for s in stacks):
            raise ValueError(f"Incomplete profile window: {window['key']}")
        raw = "\n".join(stacks) + "\n"
        with gzip.open(output / f"{window['key']}.stacks.gz", "wt", encoding="ascii", newline="\n") as file:
            file.write(raw)
        window.update(queries=int(queries), elapsed_s=float(elapsed), thread_cpu_s=float(cpu),
                      suspend_capture_s=float(suspended), capture_failures=int(failures),
                      samples=len(stacks), raw_text_sha256=sha256(raw.encode("ascii")))
        write_json(output / "protocol.json", metadata)
        print(f"{window['key']}: {len(stacks)} stacks, {queries} checked queries", flush=True)
    metadata.update(status="passed", environment_after=environment())
    write_json(output / "protocol.json", metadata)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=lambda path: Path(path).resolve(), help="Frozen formal batch directory")
    parser.add_argument("--source", type=lambda path: Path(path).resolve(), default=ROOT / "data/road-ny.gsnp.gz")
    parser.add_argument("--seconds", type=float, default=4.0, help="Minimum seconds per window")
    parser.add_argument("--repeats", type=int, default=2)
    args = parser.parse_args()
    if os.name != "nt" or not 0.1 <= args.seconds <= 120 or args.repeats < 1:
        parser.error("Use x64 Windows, 0.1–120 seconds, and at least one repeat")
    os.chdir(ROOT)
    collect(args)


if __name__ == "__main__":
    main()
