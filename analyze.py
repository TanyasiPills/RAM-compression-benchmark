#!/usr/bin/env python3
"""Turns results/results.csv into summary.csv (medians + 95% bootstrap CIs) and figures.
Usage: python3 analyze.py [results_dir]"""
import os, sys
import numpy as np, pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

d = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "results")
df = pd.read_csv(os.path.join(d, "results.csv"))
METRICS = ["throughput_ops_s", "p50_us", "p95_us", "p99_us", "cpu_busy_s", "pgmajfault",
           "pswpin", "pswpout", "psi_some_us", "zram_ratio", "zram_ratio_incl_meta", "wall_s"]
rng = np.random.default_rng(0)


def median_ci(x):
    x = x.dropna().to_numpy(float)
    if len(x) == 0:
        return (np.nan,) * 3
    boot = np.median(rng.choice(x, (2000, len(x))), axis=1)
    return np.percentile(boot, 2.5), np.median(x), np.percentile(boot, 97.5)


rows = []
for key, g in df.groupby(["scenario", "ratio", "condition"]):
    r = dict(zip(["scenario", "ratio", "condition"], key))
    r["runs"], r["ok"] = len(g), int((g.status == "ok").sum())
    r["oom"] = int((g.status == "oom").sum())
    ok = g[g.status == "ok"]
    for m in METRICS:
        if m in ok:
            r[m + "_lo"], r[m], r[m + "_hi"] = median_ci(ok[m])
    rows.append(r)
s = pd.DataFrame(rows)
s.to_csv(os.path.join(d, "summary.csv"), index=False)
print(f"wrote summary.csv ({len(s)} groups)")


def lines(metric, ylabel, fname, logy=False):
    scs = sorted(s.scenario.unique())
    fig, axes = plt.subplots(1, len(scs), figsize=(5 * len(scs), 4), squeeze=False)
    for ax, sc in zip(axes[0], scs):
        for cond, g in s[s.scenario == sc].groupby("condition"):
            g = g.sort_values("ratio")
            ax.errorbar(g.ratio, g[metric], yerr=[g[metric] - g[metric + "_lo"], g[metric + "_hi"] - g[metric]],
                        marker="o", capsize=3, label=cond)
        ax.set(title=sc, xlabel="footprint / memory limit", ylabel=ylabel)
        if logy:
            ax.set_yscale("log")
    axes[0][0].legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(os.path.join(d, fname), dpi=150)
    plt.close(fig)


lines("throughput_ops_s", "throughput (ops/s)", "fig_throughput.png", logy=True)
lines("p99_us", "p99 latency (µs)", "fig_p99.png", logy=True)
lines("cpu_busy_s", "system CPU busy time (s)", "fig_cpu.png")

z = s[s.condition.str.startswith("zram") & (s.ratio > 1)].dropna(subset=["zram_ratio"])
if len(z):
    p = z.pivot_table(index="scenario", columns="condition", values="zram_ratio_incl_meta")
    ax = p.plot.bar(figsize=(6, 4), rot=0)
    ax.set(ylabel="compression ratio incl. metadata", xlabel="")
    ax.figure.tight_layout()
    ax.figure.savefig(os.path.join(d, "fig_compression_ratio.png"), dpi=150)
print("figures written to", d)
