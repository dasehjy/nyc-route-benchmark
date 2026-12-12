"""Draw the report figure from one formal summary. Requires matplotlib."""

import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    data = json.loads((args.run / "summary.json").read_text(encoding="utf-8"))
    panels = [data["results"][name]["groups"] for name in ("short", "medium", "long")]
    labels = ("Short", "Medium", "Long")
    fig, (latency, work) = plt.subplots(1, 2, figsize=(9.2, 3.6), layout="constrained")
    palette = ("#214764", "#287164", "#a76114", "#884061")
    styles = zip("ABCD", (-.21, -.07, .07, .21), palette, ("o", "s", "^", "D"), strict=True)
    for group, shift, color, marker in styles:
        offsets = [i + shift for i in range(len(labels))]
        stats = [p[group] for p in panels]
        values = [s["p95_ms"] for s in stats]
        samples = [[r["p95_ms"] for r in s["round_quantiles"]] for s in stats]
        bounds = ([max(0, x - min(y)) for x, y in zip(values, samples, strict=True)],
                  [max(0, max(y) - x) for x, y in zip(values, samples, strict=True)])
        latency.errorbar(offsets, values, yerr=bounds, fmt=marker, color=color, capsize=3,
                         markersize=5, linewidth=1.1, label=group)
    for group, shift, color, marker, name in (
        ("A", -.10, palette[0], "o", "Single direction (A, C)"),
        ("B", .10, palette[1], "s", "Bidirectional (B, D)"),
    ):
        work.scatter([i + shift for i in range(3)], [p[group]["median_arcs"] for p in panels],
                     color=color, marker=marker, s=28, label=name, zorder=3)
    for axis in (latency, work):
        axis.set_xticks(range(3), labels)
        axis.set_xlabel("Route length stratum")
        axis.set_yscale("log")
        axis.set_xlim(-.42, 2.42)
        axis.grid(axis="y", color="#d9e1e6", linewidth=.7)
        axis.set_axisbelow(True)
        for spine in ("right", "top"):
            axis.spines[spine].set_visible(False)
    latency.set_ylabel("P95 query latency (ms)")
    latency.set_yticks((.3, 1, 3, 10, 30), ("0.3", "1", "3", "10", "30"))
    latency.set_ylim(.30, 45)
    latency.legend(frameon=False, ncols=4, loc="upper left", handletextpad=.35, columnspacing=.9)
    work.set_ylabel("Median directed arcs scanned")
    work.set_ylim(20, 1.1e6)
    work.set_yticks((30, 300, 3000, 30000, 300000))
    work.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{int(value):,}"))
    work.legend(frameon=False, loc="upper left", fontsize=8)
    fig.suptitle("New York routing  |  First formal batch", fontsize=12, fontweight="bold")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(args.output, dpi=200, facecolor="white")
    plt.close(fig)


if __name__ == "__main__":
    main()
