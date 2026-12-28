"""Paired, loopback-only MySQL benchmark for the instrumented test branch."""
from contextlib import closing, ExitStack
import http.client
import json
import math
import multiprocessing
import os
from pathlib import Path
import resource
import socket
import statistics
import sys
from time import perf_counter as now, sleep

from gpcm_load_test import check, admin
from gpcm_pool_test import independent_client, run_trial, ROUNDS, PLAYERS


# Each runner uses both modes for each pool, reversing the order across machines.
CONFIGS = ((8, 6), (32, 28))
SERVERS = 32
SAMPLES = 40
# Same request structure as the SDK fixture in session_test.cpp, no push option.
LIST = (bytes([0, 1, 3, 1, 0, 0, 0]) + b"gmtest\0gmtest\0" + b"12345678\0"
        + b"\\hostname\0" + bytes(4))
LIST = (len(LIST) + 2).to_bytes(2, "big") + LIST


def populate(port):
    for i in range(SERVERS):
        with closing(http.client.HTTPConnection("::1", port, timeout=5)) as conn:
            conn.request("POST", "/api/server?game=gmtest&ip=127.0.0.1"
                         f"&port={11000 + i}&hostname=fixture{i:02d}")
            response = conn.getresponse()
            check(response.status == 200 and json.loads(response.read())["status"] == "success",
                  "directory insert failed")
    with closing(http.client.HTTPConnection("::1", port, timeout=5)) as conn:
        conn.request("GET", "/api/servers?game=gmtest&fields=hostname")
        check(sorted(s["hostname"] for s in json.loads(conn.getresponse().read())) ==
              [f"fixture{i:02d}" for i in range(SERVERS)], "bad directory fixture")


def browser():
    with socket.create_connection(("127.0.0.1", 28910), timeout=5) as client:
        client.sendall(LIST)
        # A half-close lets the server finish the list and close the response.
        client.shutdown(socket.SHUT_WR)
        data = bytearray()
        while chunk := client.recv(8192):
            data.extend(chunk)
        check(len(data) > SERVERS * 12 and (data[0] ^ 0xEC) == 10 and
              (data[11] ^ 0xEA) == 25, "incomplete server browser response")
        return len(data)


def directory_worker(channel, service, port):
    # Separate processes prevent slow responses in one service or a busy client
    # loop issuing 10k writes from serializing the other latency measurements.
    with channel, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.settimeout(5)
        udp.connect(("127.0.0.1", 27900))

        def query():
            if service == "browser":
                return browser()
            if service == "admin":
                check(admin(port) == "HTTP 200", "admin request failed")
            else:
                udp.send(b"\x09\0\0\0\0gmtest\0")
                check(udp.recv(128) == b"\xfe\xfd\x09\0\0\0\0", "bad master reply")

        expected = query()
        channel.send("ready")
        while (start := channel.recv()) is not None:
            latencies = []
            for i in range(SAMPLES):
                # Sample exactly the same first second of each burst.
                target = start + .010 + i * .025
                sleep(max(0, target - now()))
                begin = now()
                result = query()
                end = now()
                check(result == expected, f"{service} response size changed")
                latencies.append((round((begin - start) * 1e6), round((end - begin) * 1e6)))
            channel.send(latencies)


def stop_worker(channel, process):
    try:
        if process.is_alive():
            channel.send(None)
            process.join(5)
    finally:
        channel.close()
        if process.is_alive():
            process.terminate()
        process.join()
    check(process.exitcode == 0, "directory worker failed")


class Monitor(ExitStack):
    rounds = 2 * ROUNDS

    def __init__(self, threads, mixed_first):
        super().__init__()
        self.threads = threads
        self.mixed_first = mixed_first
        self.channels = {}
        self.bursts = []

    def setup(self, port, proc):
        populate(port)
        self.stat = proc / "stat"
        ctx = multiprocessing.get_context("spawn")
        for service in ("admin", "udp", "browser"):
            channel, child = ctx.Pipe()
            process = ctx.Process(target=directory_worker, args=(child, service, port), daemon=True)
            process.start()
            child.close()
            self.callback(stop_worker, channel, process)
            self.channels[service] = channel
        for channel in self.channels.values():
            check(channel.poll(15) and channel.recv() == "ready", "directory probe did not start")

    def cpu(self):
        return sum(map(int, self.stat.read_text().split()[13:15])) / os.sysconf("SC_CLK_TCK")

    def mixed(self, number):
        # Invert every second pair as well as across runners. Both kinds of
        # load get equal numbers of odd and even profile values.
        return (number % 4 in (1, 0)) == self.mixed_first

    def start(self, first, number):
        self.initial_cpu = self.cpu()
        if self.mixed(number):
            for channel in self.channels.values():
                channel.send(first)

    def finish(self, number):
        row = dict(burst=number, cpu_ms=round((self.cpu() - self.initial_cpu) * 1000))
        if not self.mixed(number):
            self.bursts.append(row)
            return
        for service, channel in self.channels.items():
            check(channel.poll(20), f"{service} probe timed out")
            records = channel.recv()
            check(len(records) == SAMPLES, "missing directory probes")
            # Retain actual send offsets to check overlap and scheduling jitter.
            row[service] = records
        self.bursts.append(row)


def p95(values):
    return sorted(values)[math.ceil(.95 * len(values)) - 1]


def main():
    executable = Path(sys.argv[1]).resolve(strict=True)
    runner = sys.argv[2]
    check(runner in ("A", "B", "C", "D"), "unknown runner")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < 20000:
        resource.setrlimit(resource.RLIMIT_NOFILE, (20000, hard))
    summary = []
    with independent_client() as early, independent_client() as late:
        for position, (pool, cap) in enumerate(CONFIGS if runner in "AB" else reversed(CONFIGS)):
            for threads in ((1, 2) if (runner in "AC") != bool(position) else (2, 1)):
                print(f"\n### Runner {runner}, pool {pool}, cap {cap}, threads {threads}\n")
                with Monitor(threads, runner in "AD") as monitor:
                    rows = run_trial(executable, f"gpcmbench{pool}t{threads}", pool, cap,
                                     (early, late), True, monitor)
                check(len(monitor.bursts) == monitor.rounds, "wrong burst count")
                meta = dict(runner=runner, pool=pool, cap=cap, threads=threads)
                for row in monitor.bursts:
                    logins = {x["phase"]: x for x in rows if x["writers"] == PLAYERS
                              and x["burst"] == row["burst"]}
                    check(set(logins) == {"start", "queued"}, "missing login probe")
                    row.update(meta, logins=logins, load="mixed" if "browser" in row else "players")
                    print("THREAD_DATA", json.dumps(row, separators=(",", ":")))
                for load in ("players", "mixed"):
                    group = [r for r in monitor.bursts if r["load"] == load]
                    check(len(group) == ROUNDS, "unbalanced load groups")
                    values = [statistics.median(r["logins"]["start"]["duration"] for r in group)]
                    for phase in ("start", "queued"):
                        values.append(p95([r["logins"][phase]["login"] for r in group]))
                    for service in monitor.channels:
                        if load == "mixed":
                            samples = [us / 1000 for r in group for offset, us in r[service]
                                       if offset / 1000 < r["logins"]["start"]["duration"]]
                            values.append(p95(samples))
                    summary.append(f"| {pool} | {cap} | {threads} | {load} | "
                                   + " | ".join(f"{x:.3f}" for x in values)
                                   + (" |" if load == "mixed" else " | – | – | – |"))
    print(f"\n### {PLAYERS:,} MySQL players, {ROUNDS} bursts per case, milliseconds\n")
    print("Login probes start 50 ms after the first and last sends. "
          "Directory probes start in the first second. Login p95 for one runner is the maximum.\n")
    print("| Pool | Cap | Threads | Load | Burst median | Early p95 | Late p95 | Admin p95 | UDP p95 | Browser p95 |")
    print("|---:|---:|---:|:---|---:|---:|---:|---:|---:|---:|")
    print(*summary, sep="\n")


if __name__ == "__main__":
    main()
