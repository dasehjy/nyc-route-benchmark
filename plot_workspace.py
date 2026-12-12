"""Plot the short-query ablation and the scan-work sweep from the audited summary."""

import argparse
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter, LogLocator, NullFormatter


def plot(summary, output):
    fig, (short_ax, sweep_ax) = plt.subplots(1, 2, figsize=(12, 4.5), layout="constrained")
    palette = {"AB": "#245a86", "AC": "#b25b35"}
    configs = "ABCD"
    short = summary["workspace"]["bands"]["short"]["latency"]
    for mode, width, shift, color in (("fresh", 0.33, -0.18, "#72849a"), ("reuse", 0.33, 0.18, "#226c62")):
        values = [short[g][mode]["p95_us"] for g in configs]
        bars = short_ax.bar([i + shift for i in range(len(configs))], [v - 1 for v in values], width, bottom=1,
                            color=color, label="New each query" if mode == "fresh" else "Reused")
        short_ax.bar_label(bars, labels=[f"{v:.1f}" for v in values], padding=4, fontsize=8, color="#25374a")
    short_ax.set(yscale="log", ylim=(1, 1800), ylabel="P95 latency (µs)", xticks=range(4), xticklabels=list(configs))
    short_ax.set_title("Workspace ablation on short routes", loc="left", fontsize=12, pad=14)
    short_ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.065), ncol=2, frameon=False)

    bands = sorted(summary["work_sweep"]["bands"].values(), key=lambda b: b["baseline_scans_median"])
    xs = [b["baseline_scans_median"] for b in bands]
    for pair, name in (("AB", "Bidirectional vs single"), ("AC", "CSR vs lists")):
        for mode, style, label in (("fresh", "--", "new"), ("reuse", "-", "reused")):
            ys = [b["comparisons"][mode][pair]["per_pair_speedup_median"] for b in bands]
            sweep_ax.plot(xs, ys, style, marker="o", ms=5, color=palette[pair], label=f"{name}, {label}")
    sweep_ax.axhline(1, color="#99a6b1", linewidth=1)
    sweep_ax.set(xscale="log", ylim=(0.43, 1.85), xlabel="Median baseline arcs scanned per bucket (log scale)",
                 ylabel="Median paired speedup")
    sweep_ax.xaxis.set_major_locator(LogLocator(base=10))
    sweep_ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v / 1000:g}k" if v >= 1000 else f"{v:g}"))
    sweep_ax.xaxis.set_minor_formatter(NullFormatter())
    sweep_ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}×"))
    sweep_ax.set_title("Speedup across five scan-work buckets", loc="left", fontsize=12, pad=14)
    sweep_ax.legend(loc="upper left", frameon=False, fontsize=8)

    for ax in (short_ax, sweep_ax):
        ax.grid(axis="y", color="#e4ebf0", linewidth=0.8)
        ax.set_axisbelow(True)
        ax.spines[["top", "right"]].set_visible(False)
    output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output, dpi=180, facecolor="white")
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    plot(json.loads((args.batch / "summary.json").read_text(encoding="utf-8")), args.output)


if __name__ == "__main__":
    main()
