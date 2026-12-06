# RAM compression benchmark

Measures how Linux compressed swap (zRAM, zswap) compares with disk swap and no swap,
under controlled memory pressure. Supports the paper "RAM Compression in Practice".

Three files, no dependencies beyond Python 3 + numpy (run) and pandas + matplotlib (analysis):

| File | What it does |
|---|---|
| `workload.py` | Allocates a footprint, touches pages (seq / rand / zipf, low / mid / high entropy), prints throughput and p50/p95/p99 latency as JSON |
| `run.py` | For every scenario x footprint ratio x condition x repetition (random order): sets the swap condition, puts the workload in a cgroup v2 memory limit, collects counters, appends a row to `results/results.csv` |
| `analyze.py` | Medians with 95% bootstrap CIs -> `results/summary.csv` and four figures |

## Run it

Needs Linux with cgroup v2, root, and a machine you do not mind reconfiguring
(it runs `swapoff -a`, creates `/swapfile-ramc` of 8 GB, and sets zRAM/zswap/swappiness).
Prefer a dedicated machine or VM that you can reboot afterwards.

```
pip install numpy pandas matplotlib
sudo python3 run.py --quick        # smoke test, a few minutes
sudo python3 run.py                # full run: 3 scenarios x 4 ratios x 6 conditions x 10 reps = 720 runs
python3 analyze.py
```

The run is resumable: if it stops, start it again and it continues where it left off.
Delete `results/` to start over. `run.py` also writes `results/meta.json`
(kernel, CPU, RAM, governor, settings) for Section 3.2 and Appendix A.

## How it maps to the paper

* **Memory limit and ratio.** The cgroup limit is `--budget-mb` (default 1024). Footprint = ratio x limit,
  so ratio 0.8 fits and 2.0 needs the other half in swap. This replaces "footprint-to-RAM ratio" in 3.4.
* **Conditions (3.3).** `nodisk`, `disk`, `zram-lzo-rle`, `zram-lz4`, `zram-zstd`, `zswap-lz4`.
  `nodisk` runs end as `status=oom` above ratio 1.0; that is the expected result, not an error.
* **Scenarios (3.4).** Defaults are synthetic (Scenario C style, with a skewed one close to A):
  `zipf-mid`, `rand-low`, `rand-high`. For real programs (a key-value store, a build), add an entry
  with `{"name": ..., "cmd": "..."}` in `SCENARIOS` at the top of `run.py`; only wall time is measured for those.
* **Metrics (3.5).** Latency and throughput from the workload; swap and fault counters from `/proc/vmstat`;
  memory pressure from the cgroup's `memory.pressure`; compression ratio from zRAM `mm_stat`
  (`zram_ratio_incl_meta` includes allocator overhead); system-wide CPU busy time from `/proc/stat`
  (includes kernel compression work done by kswapd, which a per-process counter would miss).
* **Protocol (3.6).** Caches dropped before each run, order shuffled with a fixed seed, first 10% of
  operations discarded as warm-up, runs never discarded for being extreme (non-ok runs are kept and counted).

## Things to know before trusting results

1. Settings at the top of `run.py` (swappiness, swap size, zswap pool, ratios) are **defaults, not decisions**.
   Fix them after a pilot run and list them in Appendix A.
2. Latency is measured in Python, so it includes about 0.3 us of interpreter overhead per operation.
   This is negligible against swap faults but visible when everything fits in RAM.
3. zswap's compressor is set to LZ4 only; zstd compression level is not tunable here.
4. `zswpin`/`zswpout` are 0 if the kernel does not expose them. zRAM columns are empty for non-zRAM conditions.
5. This code has been tested for syntax and the workload/analysis scripts only. `run.py` needs a real Linux
   machine with root; run `--quick` first and check that `results/results.csv` looks sensible
   (non-zero `pswpout` for ratio >= 1.5, `zram_ratio` around 1 for `rand-high`, larger for `rand-low`).
6. Field names in `/sys/block/zram0/mm_stat` and zswap sysfs paths vary slightly between kernel versions; check them on your kernel.
