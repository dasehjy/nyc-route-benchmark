"""Reproduce the four-way routing pilot on the pinned New York graph."""

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
import platform
import statistics
import struct
import subprocess
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent
URL = "https://graphty.app/data/graph-samples/v1/road-ny.gsnp.gz"
SHA = "a5703c970f993a33bd623846e0fdf2296fc833443ee1fcd3e301743d1cd7c979"
NODES, ARCS = 264346, 733846
BUILD_FLAGS = ["-std=c++20", "-O3", "-Wall", "-Wextra", "-Wpedantic", "-Werror"]


def sha256(content):
    return hashlib.sha256(content).hexdigest()


def prepare_graph(source, target):
    if not source.exists():
        source.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(URL, timeout=45) as response:
            compressed = response.read(10_000_001)
        if sha256(compressed) != SHA:
            raise ValueError("Downloaded graph SHA-256 mismatch")
        source.write_bytes(compressed)
    compressed = source.read_bytes()
    if sha256(compressed) != SHA:
        raise ValueError("Source must match the pinned road-ny snapshot SHA-256")
    blob = gzip.decompress(compressed)
    magic, major, minor, endian, header_bytes = struct.unpack_from("<4sHHII", blob)
    if (magic, major, minor, endian) != (b"GSNP", 1, 0, 0x01020304):
        raise ValueError("Unexpected snapshot wire header")
    header_end = 16 + header_bytes
    header = json.loads(blob[16:header_end])
    counts = header["counts"]
    if not header["directed"] or (counts["nodes"], counts["edges"], counts["arcs"]) != (NODES, ARCS, ARCS):
        raise ValueError("Unexpected graph shape")
    if any(col["meta"].get("role") == "weight" for col in header["edgeColumns"]):
        raise ValueError("Snapshot uses a separate precision-preserving edge-weight column")
    # The pinned v1 snapshot has one arena beginning on a 256-byte boundary.
    arena_start = (header_end + 255) & ~255

    def array(name, dtype, spec, count):
        data = header["core"][name]
        start = arena_start + data["byteOffset"]
        size = data["byteLength"]
        if (data["buffer"], data["dtype"], data["length"], size) != (0, dtype, count, count * 4):
            raise ValueError(f"Unexpected type or length for {name}")
        if start < arena_start or start + size > len(blob):
            raise ValueError(f"Out-of-bounds data for {name}")
        return [row[0] for row in struct.iter_unpack(spec, memoryview(blob)[start:start + size])]

    offsets = array("rowPtr", "u32", "<I", NODES + 1)
    neighbors = array("colIdx", "u32", "<I", ARCS)
    weights = array("weights", "f32", "<f", ARCS)
    if offsets[0] != 0 or offsets[-1] != ARCS or any(a > b for a, b in zip(offsets, offsets[1:])):
        raise ValueError("Invalid CSR offsets")
    if max(neighbors) >= NODES or any(not w.is_integer() or w < 0 or w > 2**24 for w in weights):
        raise ValueError("Invalid endpoint or loss-prone edge weight")
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".part")
    with partial.open("w", encoding="ascii", newline="\n") as graph:
        graph.write(f"p sp {NODES} {ARCS}\n")
        for source_id in range(NODES):
            for i in range(offsets[source_id], offsets[source_id + 1]):
                graph.write(f"a {source_id + 1} {neighbors[i] + 1} {int(weights[i])}\n")
    partial.replace(target)
    return {"source_url": URL, "source_sha256": SHA, "graph_sha256": sha256(target.read_bytes()),
            "nodes": NODES, "directed_arcs": ARCS, "minimum_weight": int(min(weights)),
            "maximum_weight": int(max(weights)), "weight_unit": "DIMACS integer distance unit"}


def summarize(raw, count):
    by_query = defaultdict(list)
    by_group = defaultdict(list)
    for row in csv.DictReader(io.StringIO(raw)):
        by_query[row["query"]].append(row)
        by_group[row["group"]].append(row)
    if len(by_query) != count or set(by_group) != set("ABCD"):
        raise ValueError("Incomplete pilot")
    for rows in by_query.values():
        if sorted(r["group"] for r in rows) != list("ABCD"):
            raise ValueError("A query lacks a configuration")
        if len({(r["source"], r["target"], r["distance"]) for r in rows}) != 1:
            raise ValueError("A query has differing endpoints or distances")
        by_label = {r["group"]: r for r in rows}
        for a, b in ("AC", "BD"):
            for key in ("settled", "scanned_arcs"):
                if by_label[a][key] != by_label[b][key]:
                    raise ValueError("Changing only layout changed the amount of search work")
    groups = {}
    for group, rows in sorted(by_group.items()):
        values = sorted(int(row["latency_ns"]) / 1e6 for row in rows)
        groups[group] = {
            "queries": len(rows),
            "p50_ms": statistics.median(values),
            "p95_ms": values[math.ceil(0.95 * len(values)) - 1],
            "median_settled": statistics.median(int(r["settled"]) for r in rows),
            "median_scanned_arcs": statistics.median(int(r["scanned_arcs"]) for r in rows),
        }
    return {"formal_measurements": False, "queries_verified": len(by_query),
            "variants_verified": 4, "groups": groups}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queries", type=int, default=64)
    parser.add_argument("--source", type=Path, default=ROOT / "data" / "road-ny.gsnp.gz")
    args = parser.parse_args()
    if not 1 <= args.queries <= 5000:
        parser.error("--queries must be between 1 and 5000")
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    binary = Path("build", "route_bench.exe")
    # Keep the arguments ASCII for the Windows GCC linker and C++ stream APIs.
    command = ["g++", *BUILD_FLAGS, "route_bench.cpp", "-o", str(binary)]
    subprocess.run(command, cwd=ROOT, check=True)
    fixture = subprocess.check_output([str(ROOT / binary), "--self-test"], cwd=ROOT, text=True).strip()
    graph = ROOT / "data" / "road-ny.gr"
    identity = prepare_graph(args.source, graph)
    run = subprocess.run(
        [str(ROOT / binary), str(graph.relative_to(ROOT)), str(args.queries)],
        cwd=ROOT, check=True, capture_output=True, text=True,
    )
    observed = [int(value) for value in run.stderr.strip().split(",")]
    if observed[:2] != [NODES, ARCS]:
        raise RuntimeError("Unexpected benchmark input size")
    report = summarize(run.stdout, args.queries)
    report.update({"fixture": fixture, "graph": identity, "os": platform.platform(),
                   "compiler": subprocess.check_output(["g++", "--version"], text=True).splitlines()[0],
                   "flags": BUILD_FLAGS, "seed": 20261206,
                   "route_bench_cpp_sha256": sha256((ROOT / "route_bench.cpp").read_bytes()),
                   "layout_capacity_bytes": dict(zip(
                       ("forward_list", "reverse_list", "forward_csr", "reverse_csr"), observed[2:], strict=True))})
    tz = timezone(timedelta(hours=8))
    output = ROOT / "results" / datetime.now(tz).strftime("pilot_%Y%m%dT%H%M%S%f%z")
    output.mkdir(parents=True)
    (output / "queries.csv").write_text(run.stdout, encoding="ascii")
    (output / "summary.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(output)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
