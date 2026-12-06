#!/usr/bin/env python3
"""Runs every (scenario x footprint ratio x condition x repetition) in random order,
inside a cgroup v2 memory limit, and appends one row per run to results/results.csv.
Linux + root only.  Usage:  sudo python3 run.py --quick     (smoke test)
                            sudo python3 run.py             (full run)
"""
import argparse, csv, itertools, json, os, platform, random, re, subprocess, sys, threading, time, errno

HERE = os.path.dirname(os.path.abspath(__file__))
CG = "/sys/fs/cgroup/ramc-bench"
SWAPFILE = "/swapfile-ramc"

# ---------------- settings to fix before the main runs (list them in Appendix A) ----------------
SWAPPINESS = 100          # vm.swappiness
SWAP_SIZE_GB = 8          # size of disk swap file and zram disksize (must exceed footprint - limit)
ZSWAP_POOL_PCT = 20       # zswap max_pool_percent
CONDITIONS = ["nodisk", "disk", "zram-lzo-rle", "zram-lz4", "zram-zstd", "zswap-lz4"]
RATIOS = [0.8, 1.0, 1.5, 2.0]            # footprint / memory limit
SCENARIOS = [                              # name, workload args  (or {"cmd": "..."} for a real program)
    {"name": "zipf-mid",  "pattern": "zipf", "entropy": "mid"},
    {"name": "rand-low",  "pattern": "rand", "entropy": "low"},
    {"name": "rand-high", "pattern": "rand", "entropy": "high"},
    # Real program, e.g. a build.  Its wall time is measured; it must fit the same cgroup limit:
    # {"name": "build", "cmd": "make -C /path/to/src -j4"},
]
TIMEOUT_S = 1800
# ------------------------------------------------------------------------------------------------

FIELDS = ["scenario", "ratio", "condition", "rep", "status", "wall_s", "fill_s", "elapsed_s",
          "throughput_ops_s", "p50_us", "p95_us", "p99_us", "user_s", "sys_s", "majflt",
          "cpu_busy_s", "cgroup_cpu_s", "pswpin", "pswpout", "pgmajfault", "zswpin", "zswpout",
          "psi_some_us", "psi_full_us", "oom_kill", "zram_orig_mb", "zram_compr_mb",
          "zram_used_mb", "zram_same_pages", "zram_ratio", "zram_ratio_incl_meta"]


def is_swap_active(dev="/dev/zram0"):
    with open("/proc/swaps", "r") as f:
        return any(line.startswith(dev + " ") or line.startswith(dev + "\t") for line in f.readlines()[1:])

def is_mounted(dev="/dev/zram0"):
    with open("/proc/mounts", "r") as f:
        return any(line.startswith(dev + " ") for line in f)

def release_zram(dev="/dev/zram0", reset_path="/sys/block/zram0/reset"):
    if not os.path.exists(reset_path):
        return
    if is_mounted(dev):
        subprocess.run(["umount", "-f", dev], check=False)
    if is_swap_active(dev):
        subprocess.run(["swapoff", dev], check=False)

    for attempt in range(10):
        try:
            wr(reset_path, 1)
            return
        except OSError as e:
            if e.errno != errno.EBUSY or attempt == 9:
                if e.errno == errno.EBUSY:
                    # Last resort: kill any process still holding /dev/zram0 open, then retry once
                    subprocess.run(["fuser", "-km", dev], check=False)
                    time.sleep(0.3)
                    wr(reset_path, 1)
                    return
                raise
            time.sleep(0.2)

def sh(cmd, check=True):
    return subprocess.run(cmd, shell=True, check=check, capture_output=True, text=True).stdout

def wr(path, val):
    with open(path, "w") as f:
        f.write(str(val))


def rd(path):
    with open(path) as f:
        return f.read()


# ---------------- conditions ----------------
def zswap(enabled, comp="lz4"):
    p = "/sys/module/zswap/parameters/"
    if not os.path.exists(p):
        if enabled:
            sys.exit("zswap not available in this kernel")
        return
    if enabled:
        wr(p + "compressor", comp)
        wr(p + "max_pool_percent", ZSWAP_POOL_PCT)
    wr(p + "enabled", "Y" if enabled else "N")


def set_condition(cond):
    release_zram("/dev/zram0", "/sys/block/zram0/reset")
    sh("swapoff -a")
    wr("/proc/sys/vm/swappiness", SWAPPINESS)
    zswap(cond.startswith("zswap"), cond.split("-", 1)[-1])
    if cond == "nodisk":
        return
    if cond in ("disk",) or cond.startswith("zswap"):
        if not os.path.exists(SWAPFILE):
            sh(f"fallocate -l {SWAP_SIZE_GB}G {SWAPFILE} && chmod 600 {SWAPFILE} && mkswap {SWAPFILE}")
        sh(f"swapon {SWAPFILE}")
    elif cond.startswith("zram-"):
        algo = cond[len("zram-"):]
        sh("modprobe zram", check=False)
        if not os.path.exists("/sys/block/zram0"):
            rd("/sys/class/zram-control/hot_add")
        wr("/sys/block/zram0/reset", 1)
        wr("/sys/block/zram0/comp_algorithm", algo)
        wr("/sys/block/zram0/disksize", f"{SWAP_SIZE_GB}G")
        sh("mkswap /dev/zram0 && swapon -p 100 /dev/zram0")
    else:
        sys.exit(f"unknown condition {cond}")


# ---------------- measurement helpers ----------------
def vmstat():
    d = {}
    for line in rd("/proc/vmstat").splitlines():
        k, v = line.split()
        d[k] = int(v)
    return d


def busy_seconds():  # system-wide non-idle CPU time (includes kswapd and kernel compression work)
    v = [int(x) for x in rd("/proc/stat").splitlines()[0].split()[1:]]
    return (sum(v) - v[3] - v[4]) / os.sysconf("SC_CLK_TCK")


def psi_total(kind):
    m = re.search(rf"^{kind} .*total=(\d+)", rd(f"{CG}/memory.pressure"), re.M)
    return int(m.group(1)) if m else 0


class ZramSampler(threading.Thread):
    """Samples zram mm_stat twice a second and keeps the sample with the most stored data
    (the workload frees its swap slots when it exits, so we cannot read it afterwards)."""
    def __init__(self):
        super().__init__(daemon=True)
        self.best, self.stop = None, False

    def run(self):
        while not self.stop:
            try:
                f = [int(x) for x in rd("/sys/block/zram0/mm_stat").split()]
                if self.best is None or f[0] > self.best[0]:
                    self.best = f
            except OSError:
                pass
            time.sleep(0.5)


def make_cgroup(limit_mb, allow_swap):
    if os.path.exists(CG):
        os.rmdir(CG)
    os.mkdir(CG)
    wr(f"{CG}/memory.max", limit_mb * 1024 * 1024)
    wr(f"{CG}/memory.swap.max", "max" if allow_swap else 0)


def run_one(sc, ratio, cond, rep, a):
    set_condition(cond)
    sh("sync")
    wr("/proc/sys/vm/drop_caches", 3)
    make_cgroup(a.budget_mb, cond != "nodisk")
    row = {"scenario": sc["name"], "ratio": ratio, "condition": cond, "rep": rep}
    if "cmd" in sc:
        cmd = ["bash", "-c", f"echo $$ > {CG}/cgroup.procs; exec {sc['cmd']}"]
    else:
        cmd = [sys.executable, os.path.join(HERE, "workload.py"),
               "--footprint-mb", str(int(ratio * a.budget_mb)), "--pattern", sc["pattern"],
               "--entropy", sc["entropy"], "--ops", str(a.ops), "--seed", str(rep), "--cgroup", CG]
    v0, c0 = vmstat(), busy_seconds()
    sampler = ZramSampler() if cond.startswith("zram") else None
    if sampler:
        sampler.start()
    t0 = time.time()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S)
        status = "ok" if r.returncode == 0 else "error"
        out = r.stdout.strip().splitlines()
    except subprocess.TimeoutExpired:
        status, out = "timeout", []
    row["wall_s"] = round(time.time() - t0, 3)
    if sampler:
        sampler.stop = True
        sampler.join()
    v1, c1 = vmstat(), busy_seconds()
    ev = dict(l.split() for l in rd(f"{CG}/memory.events").splitlines())
    row["oom_kill"] = int(ev.get("oom_kill", 0))
    if row["oom_kill"] and status != "ok":
        status = "oom"
    if status == "ok" and out and out[-1].startswith("{"):
        row.update(json.loads(out[-1]))
    elif status == "ok" and "cmd" not in sc:
        status = "error"
    row.update(status=status, cpu_busy_s=round(c1 - c0, 3),
               cgroup_cpu_s=round(int(dict(l.split() for l in rd(f"{CG}/cpu.stat").splitlines())["usage_usec"]) / 1e6, 3),
               psi_some_us=psi_total("some"), psi_full_us=psi_total("full"))
    for k in ("pswpin", "pswpout", "pgmajfault", "zswpin", "zswpout"):
        row[k] = v1.get(k, 0) - v0.get(k, 0)
    if sampler and sampler.best:
        orig, compr, used, _, _, same, _, _ = (sampler.best + [0] * 8)[:8]
        row.update(zram_orig_mb=round(orig / 2**20, 1), zram_compr_mb=round(compr / 2**20, 1),
                   zram_used_mb=round(used / 2**20, 1), zram_same_pages=same,
                   zram_ratio=round(orig / compr, 3) if compr else "",
                   zram_ratio_incl_meta=round(orig / used, 3) if used else "")
    os.rmdir(CG)
    return row


def write_meta(path):
    cpu = re.search(r"model name\s*:\s*(.*)", rd("/proc/cpuinfo"))
    gov = "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"
    meta = {"kernel": platform.release(), "cpu": cpu.group(1) if cpu else "?",
            "logical_cpus": os.cpu_count(),
            "mem_total_mb": int(re.search(r"MemTotal:\s+(\d+)", rd("/proc/meminfo")).group(1)) // 1024,
            "governor": rd(gov).strip() if os.path.exists(gov) else "n/a",
            "os": re.search(r'PRETTY_NAME="(.*)"', rd("/etc/os-release")).group(1),
            "storage": sh("lsblk -d -o NAME,ROTA,SIZE,MODEL", check=False),
            "python": platform.python_version(),
            "settings": {"swappiness": SWAPPINESS, "swap_size_gb": SWAP_SIZE_GB,
                         "zswap_pool_pct": ZSWAP_POOL_PCT, "budget_mb": ARGS.budget_mb,
                         "ops": ARGS.ops, "ratios": ARGS.ratios, "reps": ARGS.reps}}
    json.dump(meta, open(path, "w"), indent=2)


def main():
    global ARGS
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=10)
    ap.add_argument("--budget-mb", type=int, default=1024, help="cgroup memory limit")
    ap.add_argument("--ops", type=int, default=200_000)
    ap.add_argument("--ratios", type=float, nargs="+", default=RATIOS)
    ap.add_argument("--conditions", nargs="+", default=CONDITIONS)
    ap.add_argument("--out", default=os.path.join(HERE, "results"))
    ap.add_argument("--quick", action="store_true", help="1 rep, 256 MB limit, 20k ops")
    ARGS = a = ap.parse_args()
    if a.quick:
        a.reps, a.budget_mb, a.ops = 1, 256, 20_000
    if os.geteuid() != 0:
        sys.exit("run as root (sudo)")
    os.makedirs(a.out, exist_ok=True)
    csv_path = os.path.join(a.out, "results.csv")
    write_meta(os.path.join(a.out, "meta.json"))
    wr("/sys/fs/cgroup/cgroup.subtree_control", "+memory")

    plan = [(s, r, c, k) for s in SCENARIOS for r in a.ratios for c in a.conditions for k in range(a.reps)]
    random.Random(42).shuffle(plan)                       # fixed seed -> same order on resume
    done = sum(1 for _ in open(csv_path)) - 1 if os.path.exists(csv_path) else 0
    new = not os.path.exists(csv_path)
    print(f"{len(plan)} runs planned, {done} already done")
    try:
        with open(csv_path, "a", newline="") as f:
            w = csv.DictWriter(f, FIELDS, extrasaction="ignore")
            if new:
                w.writeheader()
            for i, (s, r, c, k) in enumerate(plan[done:], start=done + 1):
                row = run_one(s, r, c, k, a)
                w.writerow(row)
                f.flush()
                print(f"[{i}/{len(plan)}] {s['name']} ratio={r} {c} rep={k}: {row['status']} {row['wall_s']}s")
    finally:
        sh("swapoff -a; swapon -a", check=False)          # restore the system's normal swap
        zswap(False)


if __name__ == "__main__":
    main()
