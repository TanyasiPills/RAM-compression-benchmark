#!/usr/bin/env python3
"""Synthetic memory workload. Allocates a footprint, then touches pages in a chosen
pattern and records per-operation latency. Prints ONE JSON line on success.

Entropy = share of each 4 KB page filled with random bytes (rest is zeros):
  low 10%  (compresses very well), mid 50% (about 2:1), high 100% (incompressible).
"""
import argparse, json, os, resource, time
import numpy as np

PAGE = 4096
RANDOM_FRAC = {"low": 0.1, "mid": 0.5, "high": 1.0}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--footprint-mb", type=int, required=True)
    ap.add_argument("--pattern", choices=["seq", "rand", "zipf"], required=True)
    ap.add_argument("--entropy", choices=list(RANDOM_FRAC), required=True)
    ap.add_argument("--ops", type=int, default=200_000)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--cgroup", default=None, help="cgroup dir to join before allocating")
    a = ap.parse_args()

    if a.cgroup:  # join the memory-limited cgroup BEFORE allocating anything
        with open(os.path.join(a.cgroup, "cgroup.procs"), "w") as f:
            f.write(str(os.getpid()))

    rng = np.random.default_rng(a.seed)
    n = a.footprint_mb * 1024 * 1024 // PAGE

    # Build a pool of 1024 pages with the requested entropy, then tile it over the arena.
    pool = np.zeros((1024, PAGE), dtype=np.uint8)
    k = int(PAGE * RANDOM_FRAC[a.entropy])
    pool[:, :k] = rng.integers(0, 256, size=(1024, k), dtype=np.uint8)
    t0 = time.perf_counter()
    arena = np.empty((n, PAGE), dtype=np.uint8)
    for s in range(0, n, 1024):
        e = min(s + 1024, n)
        arena[s:e] = pool[: e - s]
    fill_s = time.perf_counter() - t0

    # Page access sequence
    if a.pattern == "seq":
        idx = np.arange(a.ops) % n
    elif a.pattern == "rand":
        idx = rng.integers(0, n, a.ops)
    else:  # zipf: a few hot pages, long cold tail
        perm = rng.permutation(n)
        idx = perm[(rng.zipf(1.2, a.ops) - 1) % n]
    idx = idx.tolist()

    lat = np.empty(a.ops, dtype=np.int64)
    clock = time.perf_counter_ns
    start = time.perf_counter()
    for i, p in enumerate(idx):
        t = clock()
        _ = arena[p, 0]            # read
        arena[p, 1] = i & 255      # write (keeps the page dirty)
        lat[i] = clock() - t
    elapsed = time.perf_counter() - start

    warm = a.ops // 10             # discard first 10% as warm-up
    m = lat[warm:] / 1000.0        # microseconds
    ru = resource.getrusage(resource.RUSAGE_SELF)
    print(json.dumps({
        "fill_s": round(fill_s, 3), "elapsed_s": round(elapsed, 3),
        "throughput_ops_s": round((a.ops - warm) / (m.sum() / 1e6), 1),
        "p50_us": float(np.percentile(m, 50)), "p95_us": float(np.percentile(m, 95)),
        "p99_us": float(np.percentile(m, 99)),
        "user_s": ru.ru_utime, "sys_s": ru.ru_stime, "majflt": ru.ru_majflt,
    }))


if __name__ == "__main__":
    main()
