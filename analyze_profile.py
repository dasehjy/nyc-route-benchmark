"""Resolve sampled stacks, verify saved data, and render a comparative flame graph."""

import argparse
import gzip
import json
import re
import struct
import subprocess
from collections import Counter
from pathlib import Path

from formal import write_json
from pilot import ROOT, sha256


def load_stacks(batch, protocol):
    by_window = {}
    for window in protocol["windows"]:
        key = window["key"]
        with gzip.open(batch / f"{key}.stacks.gz", "rb") as file:
            raw = file.read()
        stacks = [line.split(";") for line in raw.decode("ascii").splitlines()]
        if sha256(raw) != window["raw_text_sha256"] or len(stacks) != window["samples"]:
            raise ValueError(f"Raw stack hash or count mismatch: {key}")
        by_window[key] = stacks
    return by_window


def symbols_for(batch, protocol, stacks):
    output = batch / "symbols.json.gz"
    addresses = {frame for rows in stacks.values() for stack in rows for frame in stack
                 if frame.startswith("exe+")}
    if output.exists():
        with gzip.open(output, "rt", encoding="utf-8") as file:
            stored = json.load(file)
        if stored["binary_sha256"] != protocol["binary_sha256"] or set(stored["symbols"]) != addresses:
            raise ValueError("Saved symbols do not match the captured binary and frames")
        return stored["symbols"]

    binary = ROOT / protocol["binary"]
    data = binary.read_bytes()
    if sha256(data) != protocol["binary_sha256"]:
        raise ValueError("Binary differs from the captured binary")
    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe_offset:pe_offset + 4] != b"PE\x00\x00" or struct.unpack_from("<H", data, pe_offset + 24)[0] != 0x20B:
        raise ValueError("Expected a PE32+ binary")
    image_base = struct.unpack_from("<Q", data, pe_offset + 48)[0]
    pcs = sorted(image_base + int(frame.split("+")[1], 16) for frame in addresses)
    result = subprocess.check_output(
        ["addr2line", "-a", "-f", "-i", "-C", "-e", str(binary.relative_to(ROOT))], cwd=ROOT,
        input="".join(f"{pc:#x}\n" for pc in pcs), encoding="utf-8", errors="replace",
    )
    blocks = re.split(r"(?m)^0x([0-9a-fA-F]+)\n", result)
    symbols = {}
    for pc, block in zip(blocks[1::2], blocks[2::2]):
        lines = block.splitlines()
        if len(lines) % 2:
            raise ValueError(f"Unexpected addr2line output for {pc}")
        symbols[f"exe+{int(pc, 16) - image_base:x}"] = [
            (name, re.split(r"[/\\]", file)[-1].split(" (discriminator")[0])
            for name, file in zip(lines[::2], lines[1::2])
        ]
    if set(symbols) != addresses:
        raise ValueError("addr2line returned an incomplete mapping")
    metadata = {"binary_sha256": protocol["binary_sha256"],
                "addr2line": subprocess.check_output(["addr2line", "--version"], text=True).splitlines()[0],
                "symbols": symbols}
    with gzip.open(output, "wt", encoding="utf-8", newline="\n") as file:
        json.dump(metadata, file, ensure_ascii=False)
    return symbols


def frames(raw, symbols):
    return [pair for frame in raw for pair in symbols.get(frame, [(frame.split("+")[0], "")])]


def solver_frame(name):
    for prefix, label in (("Answer dijkstra<", "Dijkstra"), ("Answer bidirectional<", "Bidirectional")):
        if name.startswith(prefix):
            return label
    return None


def category(stack):
    names = [name for name, _ in stack]
    if not any(solver_frame(name) for name in names):
        return "outside_solver"
    frontier = any(name.startswith("Frontier::Frontier(") for name in names)
    label_vector = any("std::vector<unsigned long long," in name or
                       "std::_Vector_base<unsigned long long," in name for name in names)
    if frontier and label_vector:
        if any("allocate(" in name or "_M_allocate(" in name for name in names):
            return "distance_allocate"
        return "distance_fill"
    if any("Frontier::~Frontier(" in name for name in names):
        return "frontier_release"
    if any("std::priority_queue<" in name or re.search(r"std::\w*(?:pop|push|adjust)_heap", name)
           for name in names):
        return "priority_queue"
    if frontier:
        return "frontier_other"
    return "search_other"


def readable_frame(name):
    if solver_frame(name):
        return solver_frame(name)
    if name.startswith("Frontier::improve("):
        return "Relaxation"
    if name.startswith("Frontier::"):
        return name.partition("(")[0].replace("Frontier::Frontier", "Frontier setup").replace(
            "Frontier::~Frontier", "Frontier free")
    if "::{lambda" in name or "::operator()(Frontier&" in name:
        return "expand"
    if name.lower().endswith(".dll"):
        return name.lower()
    if "_M_fill_initialize" in name or "uninit_fill" in name or "uninitialized_fill" in name:
        return "Distance fill"
    if "deallocate(" in name or "_M_deallocate(" in name:
        return "Deallocation"
    if "allocate(" in name or "_M_allocate(" in name:
        return "Allocation"
    if "priority_queue<" in name:
        return "Priority queue"
    if re.search(r"std::\w*(?:pop|push|adjust)_heap", name):
        return "Heap sift"
    if name.startswith(("Lists::neighbors(", "Csr::neighbors(")):
        return name.partition("(")[0]
    return None


def display_stack(stack):
    labels = []
    for name, _ in reversed(stack):
        label = readable_frame(name)
        if not labels and not solver_frame(name):
            continue
        if label and (not labels or label != labels[-1]):
            labels.append(label)
    return tuple(labels) if labels else ("Outside solver",)


def summarize(batch, protocol, data, symbols):
    stats, folded = {}, {}
    for window in protocol["windows"]:
        key = window["key"]
        stack_counts, counts = Counter(), Counter()
        neighbor_view = 0
        for raw in data[key]:
            stack = frames(raw, symbols)
            counts[category(stack)] += 1
            neighbor_view += any(name.startswith(("Lists::neighbors(", "Csr::neighbors(")) for name, _ in stack)
            stack_counts[display_stack(stack)] += 1
        stats[key] = {
            "samples": len(data[key]), "counts": dict(counts), "neighbor_view_samples": neighbor_view,
            "thread_cpu_wall_ratio": window["thread_cpu_s"] / window["elapsed_s"],
            "suspend_capture_wall_ratio": window["suspend_capture_s"] / window["elapsed_s"],
        }
        case = f"{window['stratum']}_{window['group']}"
        folded.setdefault(case, Counter()).update(stack_counts)
    totals = {}
    for case in folded:
        combined = Counter()
        neighbor_view = 0
        for key, value in stats.items():
            if key.rsplit("_", 1)[0] == case:
                combined.update(value["counts"])
                neighbor_view += value["neighbor_view_samples"]
        totals[case] = {"samples": combined.total(), "counts": dict(combined), "neighbor_view_samples": neighbor_view,
                        "percent": {name: count * 100 / combined.total() for name, count in combined.items()}}
        (batch / f"{case}.folded.txt").write_text(
            "".join(f"{';'.join(stack)} {count}\n" for stack, count in sorted(folded[case].items())),
            encoding="ascii", newline="\n")
    write_json(batch / "summary.json", {"windows": stats, "combined": totals})
    return folded


def draw_flames(folded, output):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle
    from matplotlib.ticker import PercentFormatter

    colors = {
        "Dijkstra": "#253c58", "Bidirectional": "#253c58", "expand": "#6382a6",
        "Frontier setup": "#ad5232", "Distance fill": "#e79b63", "Allocation": "#c87847",
        "Frontier free": "#725684", "Deallocation": "#ad87bc", "Priority queue": "#2d776d",
        "Heap sift": "#5aa795", "Outside solver": "#687584",
    }

    panels = (
        ("short_A", "Short routes / A: Dijkstra + lists"),
        ("short_B", "Short routes / B: bidirectional + lists"),
        ("long_A", "Long routes / A: Dijkstra + lists"),
        ("long_C", "Long routes / C: Dijkstra + CSR"),
    )
    levels = max(len(stack) for case, _ in panels for stack in folded[case])
    fig, axes = plt.subplots(2, 2, figsize=(12, 5.4), layout="constrained")
    for ax, (case, title) in zip(axes.flat, panels):
        stacks = folded[case]
        total = stacks.total()
        widths = Counter()
        for stack, count in stacks.items():
            for depth in range(1, len(stack) + 1):
                widths[stack[:depth]] += count
        positions = Counter()
        for key in sorted(widths):
            y, parent, name = len(key) - 1, key[:-1], key[-1]
            positions[key] = positions[parent]
            positions[parent] += widths[key]
            x = positions[key] / total
            width = widths[key] / total
            color = colors.get(name, "#8495a6")
            rect = Rectangle((x, y), width, 0.9, color=color, linewidth=0)
            ax.add_patch(rect)
            if width >= 0.13:
                label = ax.text(x + .008, y + .45, name, va="center", color="white" if color not in
                                ("#e79b63", "#5aa795", "#ad87bc", "#8495a6") else "#18283a",
                                fontsize=8, clip_on=True)
                label.set_clip_path(rect)
        ax.set(xlim=(0, 1), ylim=(0, levels), yticks=[])
        ax.set_title(f"{title}  |  {total:,} samples", loc="left", fontsize=11, pad=9)
        ax.xaxis.set_major_formatter(PercentFormatter(1, decimals=0))
        for location in ("top", "right", "left"):
            ax.spines[location].set_visible(False)
        ax.spines["bottom"].set_color("#8793a1")
        ax.tick_params(axis="x", labelsize=8, colors="#42536a")
    fig.suptitle("Sampled call stacks in shortest-path queries", fontsize=15)
    fig.supxlabel("Share of samples within each case", fontsize=10)
    output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output, dpi=180, facecolor="white")
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("--figure", type=Path, help="Optional PNG output (requires Matplotlib)")
    args = parser.parse_args()
    protocol = json.loads((args.batch / "protocol.json").read_text(encoding="utf-8"))
    if protocol["status"] != "passed":
        raise ValueError("Profile batch is incomplete")
    data = load_stacks(args.batch, protocol)
    symbols = symbols_for(args.batch, protocol, data)
    folded = summarize(args.batch, protocol, data, symbols)
    if args.figure:
        draw_flames(folded, args.figure)
    print(f"Verified and summarized {sum(len(rows) for rows in data.values())} captured stacks")


if __name__ == "__main__":
    main()
