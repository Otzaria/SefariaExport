#!/usr/bin/env python3
"""Permanent performance accounting for the export pipeline (issue #8, E02).

Before this, the only per-stage numbers were whatever each script happened to
print, so "where did 40 minutes go" meant reading timestamps out of a 5,000-line
job log by hand, and nothing said whether a stage was burning CPU or waiting on
disk or the network.  This module records that for every numbered step, the
same way, on every run, and keeps it next to the release rather than in it.

Subcommands (stdlib only — it runs before `pip install`, on the runner host,
and on a developer's Mac):

  step --name N -- CMD...   Run CMD and append one record to steps.jsonl: wall
                            time, user/sys CPU and peak RSS of the whole child
                            tree (os.wait4), bytes read/written (the wrapper's
                            /proc/self/io delta — Linux folds every reaped
                            descendant's I/O counters into its parent), and the
                            container cgroup's CPU/IO deltas.  Exits with CMD's
                            status.  Without PERF_DIR it simply execs CMD.
  mark begin|end STAGE      Append a sub-stage boundary to marks.jsonl, so a
                            script can split itself (download vs extract, links
                            vs schemas).  A no-op without PERF_DIR; never fails.
  sample                    Loop until SIGTERM, appending one line every
                            --interval seconds: disk used/free per path, cgroup
                            and host memory, cgroup CPU.  Gives the peaks a
                            final `df` cannot (E10: "df after drop is not a
                            peak").
  finalize                  Fold the three files into performance_report.json.
                            Called from the entrypoint's EXIT trap, so a failed
                            run still leaves a report naming the failed step.
  summary                   Render the report (plus the job's own host-side
                            step timings, if given) as Markdown for
                            $GITHUB_STEP_SUMMARY.

Everything lands in $PERF_DIR (output/performance in the container).  It is
refused anywhere under the exports tree: exports/ is hashed into manifest.txt
and packed into the archive, and per-run timings there would churn both every
week.
"""
from __future__ import annotations

import json
import os
import resource
import signal
import subprocess
import sys
import time
from pathlib import Path

SCHEMA = "sefaria-export-performance/1"
STEPS_FILE = "steps.jsonl"
MARKS_FILE = "marks.jsonl"
SAMPLES_FILE = "samples.jsonl"
REPORT_FILE = "performance_report.json"
CGROUP_ROOT = Path(os.environ.get("PERF_CGROUP_ROOT", "/sys/fs/cgroup"))


# --------------------------------------------------------------------------
# Locations


def _export_roots() -> list[Path]:
    roots = []
    for name in ("SEFARIA_EXPORT_PATH", "SEFARIA_EXPORT_BASE"):
        value = os.environ.get(name)
        if value:
            roots.append(Path(value))
    roots.append(Path(os.environ.get("GITHUB_WORKSPACE") or os.getcwd()) / "exports")
    return roots


def is_under_exports(path: Path) -> bool:
    target = Path(os.path.realpath(path))
    for root in _export_roots():
        real_root = Path(os.path.realpath(root))
        if target == real_root or real_root in target.parents:
            return True
    return False


def perf_dir(required: bool = False) -> Path | None:
    value = os.environ.get("PERF_DIR")
    if not value:
        if required:
            raise SystemExit("PERF_DIR is not set")
        return None
    path = Path(value)
    if is_under_exports(path):
        # Hard failure on purpose: a report inside exports/ would be hashed
        # into the manifest and change the archive every single week.
        raise SystemExit(f"refusing PERF_DIR={path}: it is inside the exports tree")
    return path


def _append(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line)


def _read_jsonl(path: Path) -> list[dict]:
    records = []
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except ValueError:
                    # A line cut short by a SIGKILL must not cost the rest.
                    continue
    except FileNotFoundError:
        pass
    return records


# --------------------------------------------------------------------------
# Probes.  Each returns None where the platform has no such counter (macOS,
# cgroup v1), so the same code runs everywhere and the report says "unknown"
# instead of inventing a zero.


def read_proc_io(pid: str = "self") -> dict | None:
    try:
        text = Path(f"/proc/{pid}/io").read_text()
    except OSError:
        return None
    out = {}
    for line in text.splitlines():
        key, _, value = line.partition(":")
        try:
            out[key.strip()] = int(value)
        except ValueError:
            pass
    return out


def _read_kv(path: Path) -> dict | None:
    try:
        text = path.read_text()
    except OSError:
        return None
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                pass
    return out


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def read_cgroup() -> dict | None:
    """Container-wide counters (cgroup v2, the container's own namespace)."""
    cpu = _read_kv(CGROUP_ROOT / "cpu.stat")
    if cpu is None:
        return None
    out = {
        "cpu_usage_usec": cpu.get("usage_usec"),
        "cpu_user_usec": cpu.get("user_usec"),
        "cpu_system_usec": cpu.get("system_usec"),
        "memory_current": _read_int(CGROUP_ROOT / "memory.current"),
        "memory_peak": _read_int(CGROUP_ROOT / "memory.peak"),
    }
    try:
        rbytes = wbytes = rios = wios = 0
        for line in (CGROUP_ROOT / "io.stat").read_text().splitlines():
            for field in line.split()[1:]:
                key, _, value = field.partition("=")
                if key == "rbytes":
                    rbytes += int(value)
                elif key == "wbytes":
                    wbytes += int(value)
                elif key == "rios":
                    rios += int(value)
                elif key == "wios":
                    wios += int(value)
        out.update(io_rbytes=rbytes, io_wbytes=wbytes, io_rios=rios, io_wios=wios)
    except (OSError, ValueError):
        pass
    return out


def read_meminfo() -> dict | None:
    """Host-wide unless lxcfs is mounted: includes mongod's container too."""
    try:
        text = Path("/proc/meminfo").read_text()
    except OSError:
        return None
    values = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            try:
                values[key] = int(parts[0]) * 1024
            except ValueError:
                pass
    total, available = values.get("MemTotal"), values.get("MemAvailable")
    if total is None or available is None:
        return None
    return {"total": total, "available": available, "used": total - available}


def disk_usage(paths: list[str]) -> dict:
    out = {}
    for path in paths:
        try:
            stats = os.statvfs(path)
            device = os.stat(path).st_dev
        except OSError:
            continue
        total = stats.f_frsize * stats.f_blocks
        avail = stats.f_frsize * stats.f_bavail
        used = stats.f_frsize * (stats.f_blocks - stats.f_bfree)
        out[path] = {"dev": device, "total": total, "used": used, "avail": avail}
    return out


def _delta(after: dict | None, before: dict | None) -> dict | None:
    if not after or not before:
        return None
    out = {}
    for key, value in after.items():
        prior = before.get(key)
        if isinstance(value, int) and isinstance(prior, int) and key not in ("memory_current", "memory_peak"):
            out[key] = value - prior
    return out


def _maxrss_bytes(ru_maxrss: int) -> int:
    # Linux reports KiB, macOS bytes.
    return ru_maxrss if sys.platform == "darwin" else ru_maxrss * 1024


# --------------------------------------------------------------------------
# step


def cmd_step(name: str, argv: list[str], disk_paths: list[str]) -> int:
    if not argv:
        print("perf_report step: no command given", file=sys.stderr)
        return 2
    directory = perf_dir()
    if directory is None:
        os.execvp(argv[0], argv)  # no accounting requested: be the command

    outer_t0 = None
    try:
        outer_t0 = float(os.environ.get("PERF_OUTER_T0", "") or "nan")
        if outer_t0 != outer_t0:  # NaN: EPOCHREALTIME unavailable (bash < 5)
            outer_t0 = None
    except ValueError:
        outer_t0 = None

    io_before = read_proc_io()
    cg_before = read_cgroup()
    disk_before = disk_usage(disk_paths)
    start = time.time()
    start_mono = time.monotonic()
    child = None
    pending_signal = None

    def forward(signum, _frame):
        nonlocal pending_signal
        if child is None:
            pending_signal = signum
        else:
            try:
                child.send_signal(signum)
            except OSError:
                pass

    # The command can start before Popen returns. Install handlers first so
    # cancellation in that window still reaps it and records its exit status.
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, forward)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        child = subprocess.Popen(argv)
    except OSError as error:
        print(f"perf_report step {name}: cannot start {argv[0]}: {error}", file=sys.stderr)
        status, rusage = 127 << 8, None
    else:
        if pending_signal is not None:
            forward(pending_signal, None)
        while True:
            try:
                _, status, rusage = os.wait4(child.pid, 0)
                break
            except InterruptedError:
                continue
        child.returncode = 0  # reaped by wait4; stop Popen from waiting again
    end_mono = time.monotonic()
    end = time.time()

    code = os.waitstatus_to_exitcode(status)
    exit_status = 128 - code if code < 0 else code  # shell convention for signals

    try:
        record = {
            "name": name,
            "argv": argv,
            "start": round(start, 3),
            "end": round(end, 3),
            "wall_s": round(end_mono - start_mono, 3),
            "exit_status": exit_status,
            "signal": -code if code < 0 else None,
        }
        if rusage is not None:
            record.update(
                user_s=round(rusage.ru_utime, 3),
                sys_s=round(rusage.ru_stime, 3),
                max_rss_bytes=_maxrss_bytes(rusage.ru_maxrss),
                inblock=rusage.ru_inblock,
                oublock=rusage.ru_oublock,
                majflt=rusage.ru_majflt,
                nvcsw=rusage.ru_nvcsw,
                nivcsw=rusage.ru_nivcsw,
            )
        record["io"] = _delta(read_proc_io(), io_before)
        record["cgroup"] = _delta(read_cgroup(), cg_before)
        record["disk_before"] = disk_before
        record["disk_after"] = disk_usage(disk_paths)
        if outer_t0 is not None:
            # Everything the wrapper itself cost around the child: interpreter
            # start-up, the probes above and this write, minus the child's wall.
            record["wrapper_overhead_s"] = round(max(0.0, time.time() - outer_t0 - record["wall_s"]), 4)
        _append(directory / STEPS_FILE, record)
    except Exception as error:  # accounting must never change the outcome
        print(f"perf_report step {name}: could not record ({error})", file=sys.stderr)
    return exit_status


# --------------------------------------------------------------------------
# mark


def mark(event: str, stage: str, **extra) -> None:
    """Library entry point: `perf_report.mark("begin", "links")`.

    Container-wide counters are taken at each boundary, so begin/end pairs
    give per-stage CPU and I/O while the pipeline runs one thing at a time.
    """
    try:
        directory = perf_dir()
        if directory is None:
            return
        record = {"t": round(time.time(), 3), "event": event, "stage": stage, "pid": os.getpid(),
                  "cgroup": read_cgroup(), "mem": read_meminfo()}
        if extra:
            record["extra"] = extra
        _append(directory / MARKS_FILE, record)
    except BaseException as error:  # never let a marker fail the caller
        print(f"perf_report mark {event} {stage}: not recorded ({error})", file=sys.stderr)


class stage:
    """`with perf_report.stage("links"): ...` — marks begin and end."""

    def __init__(self, name: str):
        self.name = name

    def __enter__(self):
        mark("begin", self.name)
        return self

    def __exit__(self, exc_type, _exc, _tb):
        mark("end", self.name, failed=exc_type is not None)
        return False


# --------------------------------------------------------------------------
# sample


def take_sample(paths: list[str]) -> dict:
    cgroup = read_cgroup() or {}
    mem = read_meminfo() or {}
    sample = {"t": round(time.time(), 3)}
    disks = disk_usage(paths)
    if disks:
        sample["disk"] = {path: [info["used"], info["avail"]] for path, info in disks.items()}
    if cgroup.get("memory_current") is not None:
        sample["cg_mem"] = cgroup["memory_current"]
    if cgroup.get("cpu_usage_usec") is not None:
        sample["cg_cpu_usec"] = cgroup["cpu_usage_usec"]
    if mem.get("used") is not None:
        sample["host_mem_used"] = mem["used"]
    try:
        sample["load1"] = round(os.getloadavg()[0], 2)
    except OSError:
        pass
    return sample


def cmd_sample(paths: list[str], interval: float, out: Path | None) -> int:
    directory = perf_dir()
    target = out or (directory / SAMPLES_FILE if directory else None)
    if target is None:
        return 0

    # A flag, not an exception: raising from the handler could cut a line in
    # half mid-write.  The loop polls it in short slices, so SIGTERM still
    # ends the sampler within ~0.2 s.
    stopping = []

    def stop(_signum, _frame):
        stopping.append(True)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    meta = {"meta": True, "interval_s": interval, "paths": paths, "pid": os.getpid(),
            "devices": {p: d["dev"] for p, d in disk_usage(paths).items()}}
    _append(target, meta)
    next_at = time.monotonic()
    while not stopping:
        now = time.monotonic()
        if now >= next_at:
            try:
                _append(target, take_sample(paths))
            except OSError as error:
                print(f"perf_report sample: {error}", file=sys.stderr)
            next_at = now + interval
        time.sleep(max(0.0, min(0.2, next_at - time.monotonic())))
    try:
        final = take_sample(paths)
        usage = resource.getrusage(resource.RUSAGE_SELF)
        final["sampler_cpu_s"] = round(usage.ru_utime + usage.ru_stime, 4)
        final["final"] = True
        _append(target, final)
    except Exception:
        pass
    return 0


# --------------------------------------------------------------------------
# finalize


def _window_peaks(samples: list[dict], start: float, end: float) -> dict:
    window = [s for s in samples if start <= s.get("t", -1) <= end]
    peaks: dict = {}
    if not window:
        return peaks
    for key in ("cg_mem", "host_mem_used"):
        values = [s[key] for s in window if key in s]
        if values:
            peaks[f"{key}_max"] = max(values)
    disk_max: dict = {}
    for sample in window:
        for path, (used, avail) in sample.get("disk", {}).items():
            current = disk_max.setdefault(path, {"used_max": used, "avail_min": avail})
            current["used_max"] = max(current["used_max"], used)
            current["avail_min"] = min(current["avail_min"], avail)
    if disk_max:
        peaks["disk"] = disk_max
    peaks["samples"] = len(window)
    return peaks


def _pair_marks(marks: list[dict]) -> list[dict]:
    open_marks: dict[str, list[dict]] = {}
    stages = []
    for record in sorted(marks, key=lambda m: m.get("t", 0)):
        name = record.get("stage")
        if record.get("event") == "begin":
            open_marks.setdefault(name, []).append(record)
        elif record.get("event") == "end" and open_marks.get(name):
            begin = open_marks[name].pop()
            item = {"stage": name, "start": begin["t"], "end": record["t"],
                    "wall_s": round(record["t"] - begin["t"], 3)}
            cg = _delta(record.get("cgroup"), begin.get("cgroup"))
            if cg:
                item["cgroup"] = cg
            if (record.get("extra") or {}).get("failed"):
                item["failed"] = True
            stages.append(item)
    for name, pending in open_marks.items():
        for begin in pending:
            stages.append({"stage": name, "start": begin["t"], "end": None, "wall_s": None,
                           "unfinished": True})
    return sorted(stages, key=lambda s: s["start"])


def _derive(item: dict) -> None:
    user, system, wall = item.get("user_s"), item.get("sys_s"), item.get("wall_s")
    if user is not None and system is not None:
        item["cpu_s"] = round(user + system, 3)
        if wall:
            # >1 means several cores were busy; well under 1 means the step
            # mostly waited (network, disk, or another container — mongod).
            item["cpu_per_wall"] = round((user + system) / wall, 3)
    cg = item.get("cgroup") or {}
    if cg.get("cpu_usage_usec") is not None and wall:
        item["container_cpu_per_wall"] = round(cg["cpu_usage_usec"] / 1e6 / wall, 3)
    io = item.get("io") or {}
    if wall:
        # rchar/wchar count every read()/write() byte, sockets included (the
        # dump download shows up here); read_bytes/write_bytes are what reached
        # the block layer.
        for key, out in (("rchar", "read_rate_bps"), ("wchar", "write_rate_bps"),
                         ("read_bytes", "disk_read_rate_bps"), ("write_bytes", "disk_write_rate_bps")):
            if io.get(key) is not None:
                item[out] = round(io[key] / wall)


def build_report(directory: Path, exit_status: int | None) -> dict:
    steps = _read_jsonl(directory / STEPS_FILE)
    marks = _read_jsonl(directory / MARKS_FILE)
    raw_samples = _read_jsonl(directory / SAMPLES_FILE)
    meta = next((s for s in raw_samples if s.get("meta")), {})
    samples = [s for s in raw_samples if not s.get("meta")]
    final = next((s for s in reversed(samples) if s.get("final")), {})

    for item in steps:
        _derive(item)
        item["sampled"] = _window_peaks(samples, item["start"], item["end"])
    stages = _pair_marks(marks)
    for item in stages:
        if item.get("end"):
            item["sampled"] = _window_peaks(samples, item["start"], item["end"])
            cg = item.get("cgroup") or {}
            if cg.get("cpu_usage_usec") is not None and item["wall_s"]:
                item["container_cpu_per_wall"] = round(cg["cpu_usage_usec"] / 1e6 / item["wall_s"], 3)

    overall = _window_peaks(samples, float("-inf"), float("inf"))
    cgroup_now = read_cgroup() or {}
    failed = [s["name"] for s in steps if s.get("exit_status")]
    overheads = [s["wrapper_overhead_s"] for s in steps if s.get("wrapper_overhead_s") is not None]
    first_start = min((s["start"] for s in steps), default=None)
    last_end = max((s["end"] for s in steps), default=None)
    report = {
        "schema": SCHEMA,
        "generated": round(time.time(), 3),
        "exit_status": exit_status,
        "complete": exit_status == 0,
        "failed_steps": failed,
        "host": {
            "nproc": os.cpu_count(),
            "platform": __import__("platform").platform(),
            "memory_total": (read_meminfo() or {}).get("total"),
            "cgroup_v2": read_cgroup() is not None,
            "sample_paths": meta.get("paths"),
            "sample_devices": meta.get("devices"),
        },
        "totals": {
            "steps": len(steps),
            "steps_wall_s": round(sum(s.get("wall_s") or 0 for s in steps), 3),
            "steps_cpu_s": round(sum(s.get("cpu_s") or 0 for s in steps), 3),
            # Summed step wall time double-counts overlapping archive/export
            # work. Keep that statistic, but show the actual pipeline span.
            "elapsed_wall_s": round(last_end - first_start, 3) if steps else 0,
            "first_start": first_start,
            "last_end": last_end,
        },
        "peaks": {
            "disk": overall.get("disk"),
            "container_memory_max_sampled": overall.get("cg_mem_max"),
            "container_memory_peak": cgroup_now.get("memory_peak"),
            "host_memory_used_max_sampled": overall.get("host_mem_used_max"),
            "samples": overall.get("samples", 0),
            "interval_s": meta.get("interval_s"),
        },
        "overhead": {
            "wrapper_s_total": round(sum(overheads), 4) if overheads else None,
            "wrapper_s_max": max(overheads) if overheads else None,
            "sampler_cpu_s": final.get("sampler_cpu_s"),
        },
        "steps": steps,
        "stages": stages,
    }
    return report


def cmd_finalize(exit_status: int | None) -> int:
    directory = perf_dir()
    if directory is None:
        return 0
    try:
        report = build_report(directory, exit_status)
        directory.mkdir(parents=True, exist_ok=True)
        tmp = directory / (REPORT_FILE + ".tmp")
        tmp.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, directory / REPORT_FILE)
        print(f"📈 performance report: {directory / REPORT_FILE} "
              f"({report['totals']['steps']} steps, exit {exit_status})")
    except Exception as error:
        print(f"⚠️  performance report not written: {error}", file=sys.stderr)
    return 0


# --------------------------------------------------------------------------
# summary


def _gib(value) -> str:
    if value is None:
        return "–"
    value = float(value)
    for unit, scale in (("GiB", 2**30), ("MiB", 2**20), ("KiB", 2**10)):
        if abs(value) >= scale:
            return f"{value / scale:.1f} {unit}"
    return f"{int(value)} B"


def _dur(seconds) -> str:
    if seconds is None:
        return "–"
    seconds = float(seconds)
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, rest = divmod(int(round(seconds)), 60)
    return f"{minutes}:{rest:02d}"


def _num(value) -> str:
    return "–" if value is None else f"{value:g}"


def _parse_ts(value: str | None) -> float | None:
    if not value:
        return None
    from datetime import datetime
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def host_steps(jobs: dict, job_name: str | None) -> list[dict]:
    candidates = jobs.get("jobs") or []
    job = next((j for j in candidates if j.get("name") == job_name), None)
    if job is None and len(candidates) == 1:
        job = candidates[0]
    if job is None:
        return []
    rows = []
    for step in job.get("steps") or []:
        start, end = _parse_ts(step.get("started_at")), _parse_ts(step.get("completed_at"))
        rows.append({"name": step.get("name"), "conclusion": step.get("conclusion") or step.get("status"),
                     "seconds": (end - start) if start is not None and end is not None else None})
    return rows


def render_summary(report: dict | None, jobs: dict | None, job_name: str | None,
                   image_build: dict | None = None) -> str:
    lines = ["## Export performance", ""]
    if report is None:
        lines.append("No container performance report was produced "
                     "(the export container never reached its first step).")
    else:
        status = "complete" if report.get("complete") else f"FAILED (exit {report.get('exit_status')})"
        totals = report.get("totals", {})
        lines.append(f"Container pipeline: **{status}** — {totals.get('steps')} steps, "
                     f"{_dur(totals.get('elapsed_wall_s', totals.get('steps_wall_s')))} wall, "
                     f"{_dur(totals.get('steps_cpu_s'))} CPU "
                     f"on {report.get('host', {}).get('nproc')} CPUs.")
        if report.get("failed_steps"):
            lines.append(f"Failed step(s): `{'`, `'.join(report['failed_steps'])}`")
        lines += ["", "CPU/wall above 1 means several cores busy, well below 1 means waiting "
                      "(network, disk, mongod).  Read/Written count every read()/write() byte, "
                      "network included; Disk R/W is what reached the block device.",
                  "", "| Step | Wall | CPU | CPU/wall | Peak RSS | Read | Written | Disk R | Disk W | Exit |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for step in report.get("steps", []):
            io = step.get("io") or {}
            lines.append(
                f"| `{step.get('name')}` | {_dur(step.get('wall_s'))} | {_dur(step.get('cpu_s'))} | "
                f"{_num(step.get('cpu_per_wall'))} | {_gib(step.get('max_rss_bytes'))} | "
                f"{_gib(io.get('rchar'))} | {_gib(io.get('wchar'))} | {_gib(io.get('read_bytes'))} | "
                f"{_gib(io.get('write_bytes'))} | {step.get('exit_status')} |")
        stages = report.get("stages") or []
        if stages:
            lines += ["", "| Stage | Wall | Container CPU/wall | Disk read | Disk written |",
                      "|---|---:|---:|---:|---:|"]
            for item in stages:
                cg = item.get("cgroup") or {}
                lines.append(f"| {item.get('stage')} | {_dur(item.get('wall_s'))} | "
                             f"{_num(item.get('container_cpu_per_wall'))} | {_gib(cg.get('io_rbytes'))} | "
                             f"{_gib(cg.get('io_wbytes'))} |")
        peaks = report.get("peaks") or {}
        lines.append("")
        for path, disk in sorted((peaks.get("disk") or {}).items()):
            lines.append(f"- Disk `{path}`: peak used {_gib(disk.get('used_max'))}, "
                         f"lowest free {_gib(disk.get('avail_min'))}")
        lines.append(f"- Exporter container memory: peak {_gib(peaks.get('container_memory_peak'))} "
                     f"(max sampled {_gib(peaks.get('container_memory_max_sampled'))}); host memory "
                     f"in use, max sampled: {_gib(peaks.get('host_memory_used_max_sampled'))}")
        overhead = report.get("overhead") or {}
        lines.append(f"- Measurement overhead: wrapper {_num(overhead.get('wrapper_s_total'))} s total "
                     f"over all steps (max {_num(overhead.get('wrapper_s_max'))} s per step), sampler "
                     f"{_num(overhead.get('sampler_cpu_s'))} s CPU ({peaks.get('samples', 0)} samples "
                     f"every {_num(peaks.get('interval_s'))} s)")
    if image_build:
        cached, total = image_build.get("NumCachedSteps"), image_build.get("NumTotalSteps")
        if cached is not None and total is not None:
            lines.append(f"- Image build: {cached}/{total} steps CACHED")
    rows = host_steps(jobs, job_name) if jobs else []
    if rows:
        lines += ["", "| Job step | Duration | Result |", "|---|---:|---|"]
        for row in rows:
            lines.append(f"| {row['name']} | {_dur(row['seconds'])} | {row['conclusion']} |")
    lines.append("")
    return "\n".join(lines)


def _load_json(path: str | None):
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def cmd_summary(report_path: str, jobs_path: str | None, job_name: str | None,
                image_build_path: str | None) -> int:
    text = render_summary(_load_json(report_path), _load_json(jobs_path), job_name,
                          _load_json(image_build_path))
    sys.stdout.write(text)
    return 0


# --------------------------------------------------------------------------


def _fast_path(argv: list[str]) -> int | None:
    """`step` and `mark` run ~20 times per export; skip argparse for them
    (it is most of the wrapper's own start-up cost on Python 3.14)."""
    if len(argv) >= 4 and argv[0] == "step" and argv[1] == "--name" and argv[3] == "--":
        return cmd_step(argv[2], argv[4:], [])
    if len(argv) == 3 and argv[0] == "mark" and argv[1] in ("begin", "end"):
        mark(argv[1], argv[2])
        return 0
    return None


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    fast = _fast_path(argv)
    if fast is not None:
        return fast
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    step = sub.add_parser("step", help="run and account one pipeline step")
    step.add_argument("--name", required=True)
    step.add_argument("--disk-path", action="append", default=[])
    step.add_argument("cmd", nargs=argparse.REMAINDER)

    mark_parser = sub.add_parser("mark", help="record a sub-stage boundary")
    mark_parser.add_argument("event", choices=("begin", "end"))
    mark_parser.add_argument("stage")

    sample = sub.add_parser("sample", help="background resource sampler")
    sample.add_argument("--path", action="append", default=[])
    sample.add_argument("--interval", type=float, default=float(os.environ.get("PERF_SAMPLE_INTERVAL", "5")))
    sample.add_argument("--out")

    finalize = sub.add_parser("finalize", help="write performance_report.json")
    finalize.add_argument("--exit-status", type=int)

    summary = sub.add_parser("summary", help="render Markdown for the job summary")
    summary.add_argument("--report", required=True)
    summary.add_argument("--jobs")
    summary.add_argument("--job-name")
    summary.add_argument("--image-build")

    args = parser.parse_args(argv)
    if args.command == "step":
        cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
        return cmd_step(args.name, cmd, args.disk_path)
    if args.command == "mark":
        mark(args.event, args.stage)
        return 0
    if args.command == "sample":
        return cmd_sample(args.path, args.interval, Path(args.out) if args.out else None)
    if args.command == "finalize":
        return cmd_finalize(args.exit_status)
    return cmd_summary(args.report, args.jobs, args.job_name, args.image_build)


if __name__ == "__main__":
    sys.exit(main())
