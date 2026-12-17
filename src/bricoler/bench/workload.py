#
# Copyright (c) Bojan Novković <bnovkov@FreeBSD.org>
#
# SPDX-License-Identifier: BSD-2-Clause
#

import logging as log
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List

from multiprocessing import Process, Semaphore

from .metric import MetricRegistry


def _parse_time_output(path) -> Dict[str, float]:
    """
    Parse the output of "time -p" into a dict of real/user/sys times.
    """
    stats: Dict[str, float] = {}
    try:
        with open(path, "r") as f:
            for line in f:
                kind, _, value = line.strip().partition(" ")
                if kind in ("real", "user", "sys"):
                    try:
                        stats[kind] = float(value)
                    except ValueError:
                        pass
    except FileNotFoundError:
        pass
    return stats


def run_workloads(
    workloads: Dict[str, List[str]],
    cwd: Path,
    iterations: int,
    verbose: bool = False,
) -> Dict:
    """
    Run each workload 'iterations' times.  Return a dict of
    per-workload, per-iteration results.
    """
    logs_dir = Path("./logs")
    logs_dir.mkdir(parents=True, exist_ok=True)

    # time(1) is used to record the real/user/sys CPU time of each
    # benchmark in addition to the wall-clock time measured here.
    time_cmd = shutil.which("time")
    if time_cmd is None:
        raise ValueError("time(1) was not found in PATH")

    results: Dict = {}
    for name, argv in workloads.items():
        run_results: Dict = {}
        for i in range(iterations):
            log.info(f"Running '{name}', iteration {i + 1} of {iterations}")
            sema = Semaphore(0)

            fd, timefile = tempfile.mkstemp()
            os.close(fd)
            logfile = logs_dir / f"{name.replace(':', '-')}-{i}.log"

            with logfile.open("wb") as out:
                try:
                    def paused_proc():
                        sema.acquire()
                        result = subprocess.run(
                            [time_cmd, "-p", "-o", timefile, "--", *argv],
                            cwd=cwd,
                            stdout=out,
                            stderr=subprocess.STDOUT,
                        )
                        sys.exit(result.returncode)
                    proc = Process(
                        target=paused_proc,
                    )
                    proc.start()
                    try:
                        MetricRegistry.target_pid = proc.pid
                        MetricRegistry.start_sampling_threads()
                        # Sample diff metrics before resuming the benchmark process.
                        MetricRegistry.sample_diff_metrics()
                    except Exception:
                        proc.terminate()
                        proc.join()
                        raise
                    start_ts = time.perf_counter()
                    sema.release()
                    proc.join()
                    end_ts = time.perf_counter()
                finally:
                    MetricRegistry.stop_sampling_threads()
                    MetricRegistry.target_pid = None
                    # Sample diff metrics now that the benchmark finished.
                    MetricRegistry.sample_diff_metrics()

            if proc is None or proc.exitcode != 0:
                raise ValueError(
                    f"Benchmark '{name}' failed with exit code "
                    f"{proc.exitcode}; see {logfile}"
                )
            if verbose:
                log.info("Benchmark output:\n%s", logfile.read_text(errors="replace"))

            run_results[i] = {
                "time": end_ts - start_ts,
                "cpu_time": _parse_time_output(timefile),
                "metrics": MetricRegistry.fetch_results(),
            }
            os.unlink(timefile)

        results[name] = run_results

    return results
