"""Linux loopback comparison for the CI build with gpcm_pool.patch applied."""
import asyncio
import json
import math
import multiprocessing
import os
from pathlib import Path
import resource
import socket
import statistics
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from time import perf_counter as now, sleep

from gpcm_load_test import (END, LOGIN, Player, admin, authenticate, check, logout,
                            mysql_sql, parse, pool_size, profiles, table_header, tcp_sockets)

PLAYERS = 10_000
SMALL = 1024
ROUNDS = 8
# Each runner tries every configuration. Reverse the order of control vs
# capped runs on alternate machines and rotate the position of each pool.
ORDERS = {"A": (8, 16, 64, 32), "B": (16, 32, 8, 64),
          "C": (32, 64, 16, 8), "D": (64, 8, 32, 16)}
LIMITS = {8: (0, 6), 16: (0, 12), 32: (0, 28, 24), 64: (0, 56)}


def probe_account(i):
    p = Player(PLAYERS + i)
    p.nick = f"probe{i:03d}"
    return p


def audit_account():
    p = Player(PLAYERS + 4 * ROUNDS + 2)
    p.nick = "audit"
    return p


async def audit_memory():
    # This untimed account triggers a direct SELECT on the emulator's private DB.
    p = audit_account()
    try:
        async with asyncio.timeout(10):
            _, _, hello = await p.exchange(None, False)
            p.server = parse(hello, "lc")["challenge"]
            p.accept_login((await p.exchange(p.login(), False))[2])
            check(not (await p.exchange(p.logout(), True))[2], "audit logout failed")
    finally:
        if p.writer:
            p.writer.close()
            await p.writer.wait_closed()


async def probe_login(channel, index):
    # Wait for the signal only after the challenge and proof are ready.
    p = probe_account(index)
    try:
        async with asyncio.timeout(45):
            _, _, hello = await p.exchange(None, False)
            p.server = parse(hello, "lc")["challenge"]
            request = p.login()
            channel.send(p.nick)
            deadline = channel.recv()
            sleep(max(0, deadline - now()))
            start, end, reply = await p.exchange(request, False)
            p.accept_login(reply)
            check(not (await p.exchange(p.logout(), True))[2], "probe logout failed")
            return start, end
    finally:
        if p.writer:
            p.writer.close()
            await p.writer.wait_closed()


def probe_worker(channel):
    with channel:
        while (index := channel.recv()) is not None:
            channel.send(asyncio.run(probe_login(channel, index)))


@contextmanager
def independent_client():
    # The Python loop issuing thousands of writes must not schedule the probe.
    ctx = multiprocessing.get_context("spawn")
    channel, child = ctx.Pipe()
    process = ctx.Process(target=probe_worker, args=(child,), daemon=True)
    process.start()
    child.close()
    try:
        yield channel
        channel.send(None)
        process.join(5)
        check(process.exitcode == 0, "probe worker did not exit normally")
    finally:
        channel.close()
        if process.is_alive():
            process.terminate()
            process.join()


def prepare(channel, index):
    channel.send(index)
    check(channel.poll(10) and channel.recv() == probe_account(index).nick, "probe not ready")


def collect(channel, index, phase, count, number, first, last, done):
    check(channel.poll(45), "probe timed out")
    sent, end = channel.recv()
    # SQLite can finish a small burst before the scheduled +50 ms probe.
    # Keep those observations and distinguish them from overlapping requests.
    return dict(probe=probe_account(index).nick, phase=phase, writers=count, burst=number,
                launch=1000 * (last - first), offset=1000 * (sent - first),
                duration=1000 * (done - first), login=1000 * (end - sent))


def seed(server, database, players, probes=3 * ROUNDS + 2):
    if database:
        check(mysql_sql(database, "SELECT COUNT(*) FROM player") == ["0"], "nonempty fixture")
        accounts = players + [probe_account(i) for i in range(probes)]
        values = ",".join(f"({p.pid},'{p.nick}','{p.password}','{p.email}',0)" for p in accounts)
        mysql_sql(database, "INSERT INTO player(id,name,password,email,rank_id) VALUES " + values)
    else:
        accounts = players + [probe_account(i) for i in range(4 * ROUNDS + 2)] + [audit_account()]
        with server.stdin as stream:
            for p in accounts:
                stream.write(f"{p.pid} {p.nick} {p.password} {p.email}\n".encode())
    return ["xx"] * len(accounts)


def verify(database, countries):
    rows = mysql_sql(database, "SELECT id,country FROM player ORDER BY id")
    check(rows == [f"{2900001 + i}\t{c}" for i, c in enumerate(countries)],
          "stored player rows differ from expected values")


async def write_burst(players, number, country, clients, results, extra=False, monitor=None):
    count = len(players)
    early, late = clients
    index = len(results)
    messages = [p.profile(number, country) for p in players]
    prepare(early, index)
    if count == PLAYERS:
        prepare(late, index + 1)

    # Exactly one small write per connected client. Start reading after all are queued.
    first = now()
    if monitor:
        monitor.start(first, number)
    early.send(first + (.005 if extra else .050))
    for p, message in zip(players, messages):
        p.writer.write(message)
    last = now()
    if count == PLAYERS:
        late.send(last + .050)
    async with asyncio.timeout(60):
        replies = await asyncio.gather(*(p.reader.readuntil(END) for p in players))
    done = now()
    if monitor:
        monitor.finish(number)
    phase = "start5" if extra else "start"
    results.append(collect(early, index, phase, count, number, first, last, done))
    if count == PLAYERS:
        results.append(collect(late, index + 1, "queued", count, number, first, last, done))
    for p, reply in zip(players, replies):
        data = parse(reply, "pi")
        check(data["id"] == str(number) and data["profileid"] == p.pid
              and data["countrycode"] == country.upper() and data["sig"] == p.ticket,
              "incorrect updated profile")


async def trial(server, work, port, database, size, clients, full_first, audits, monitor=None):
    proc = Path(f"/proc/{server.pid}")
    players = [Player(i) for i in range(PLAYERS)]
    countries = (seed(server, database, players, 1 + 2 * monitor.rounds) if monitor
                 else seed(server, database, players))
    async with asyncio.timeout(15):
        while True:
            check(server.poll() is None, "emulator failed to start")
            try:
                if admin(port) == "HTTP 200":
                    break
            except ConnectionRefusedError:
                pass
            await asyncio.sleep(.05)
    check(any(state == "0A" and local == LOGIN[1] for local, _, state in tcp_sockets(proc)),
          "login listener does not belong to the local emulator")
    results = []
    table_header()
    try:
        await authenticate(players)
        await profiles(players, 2)
        actual = pool_size(proc)
        print(f"Verified {len(players)} authenticated players and {actual} MySQL connections.")
        check(actual == size, "pool did not reach the configured size")
        blocks = [PLAYERS, SMALL] if full_first else [SMALL, PLAYERS]
        if monitor:
            blocks = [PLAYERS]
            monitor.setup(port, proc)
        if not database:
            blocks.append(SMALL)  # An additional +5 ms probe while still sending.
        for block, count in enumerate(blocks):
            index = len(results)
            if block < 2:
                prepare(clients[0], index)
                start = now()
                clients[0].send(start)
                results.append(collect(clients[0], index, "idle", 0, count, start, start, start))
            rounds = monitor.rounds if monitor else ROUNDS
            for number in range(1, rounds + 1):
                country = "ch" if number % 2 else "de"
                check(country.upper() not in countries[:count], "no-op write")
                await write_burst(players[:count], number, country, clients, results, block == 2, monitor)
                countries[:count] = [country.upper()] * count
                if database:
                    verify(database, countries)
                else:
                    await audit_memory()
                    audits.append(f"GPCM_AUDIT {len(countries)} {countries[0]} {countries[SMALL]}")
            print(f"Completed {rounds} bursts of {count} changes.")
        check(not (work / "players.sqlite3").exists(), "unexpected SQLite fallback")
        check(not (work / ":memory:").exists(), "unexpected SQLite file")
        check(pool_size(proc) == size, "pool size changed during the test")
        await profiles(players, 20)
        await logout(players)
    finally:
        for p in players:
            if p.writer:
                p.writer.close()
    return results


def run_trial(executable, database, size, limit, clients, full_first, monitor=None):
    with tempfile.TemporaryDirectory(prefix="gpcm-pool-") as tmp:
        work = Path(tmp)
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
            sock.bind(("::1", 0))
            port = sock.getsockname()[1]
        command = [executable, f"-admin-port={port}"]
        env = os.environ.copy()
        if monitor:
            env["GPCM_IO_THREADS"] = str(monitor.threads)
        if database:
            command.extend(["-playerdb-host=127.0.0.1", "-playerdb-port=3306",
                            "-playerdb-username=gpcmbench",
                            "-playerdb-password=" + os.environ["GPCM_MYSQL_PASSWORD"],
                            f"-playerdb-database={database}"])
            env.update(GPCM_TEST_POOL=str(size), GPCM_WRITE_LIMIT=str(limit))
        else:
            command.append("-playerdb=:memory:")
            env["GPCM_MEMORY_FIXTURE"] = "1"
        audits = []
        out, err = work / "stdout", work / "stderr"
        with out.open("wb") as stdout, err.open("wb") as stderr:
            server = subprocess.Popen(command, env=env, stdin=None if database else subprocess.PIPE,
                                      cwd=work, stdout=stdout, stderr=stderr)
        try:
            results = asyncio.run(trial(server, work, port, database, size, clients, full_first, audits, monitor))
            check(server.poll() is None, "unexpected exit")
            server.terminate()
            check(server.wait(timeout=10) == 0, "unclean emulator shutdown")
        except BaseException:
            if server.poll() is None:
                server.kill()
                server.wait()
            for path in (out, err):
                print(path.read_text(errors="replace")[-1200:], file=sys.stderr)
            raise

        timings = {}
        diagnostics = err.read_text().splitlines()
        if monitor:
            loops = [line.split() for line in diagnostics if line.startswith("GPCM_LOOP ")]
            check(sorted(row[1] for row in loops) == ["directory", "players"] and
                  len({row[2] for row in loops}) == monitor.threads, "incorrect loop placement")
            print(f"Verified placement on {monitor.threads} application thread(s)")
        if database:
            stats, = [line for line in diagnostics if line.startswith("GPCM_WRITES ")]
            actual, peak, active, completed = map(int, stats.split()[1:])
            check(actual == limit and active == 0 and (not limit or peak == limit), stats)
            expected = monitor.rounds * PLAYERS if monitor else ROUNDS * (SMALL + PLAYERS)
            check(completed == expected, "missing writes")
            print(stats)
        else:
            check("GPCM_MEMORY main=anonymous journal=memory" in diagnostics, "not in memory")
            check([line for line in diagnostics if line.startswith("GPCM_AUDIT ")] == audits,
                  "in-memory audit did not match expected player IDs and countries")
            print(f"Verified private SQLite memory DB and {len(audits)} direct audits of all player rows.")
        for line in diagnostics:
            if line.startswith("GPCM_PROBE "):
                _, name, acquire_us, query_us = line.split()
                check(name not in timings, "duplicate timing")
                timings[name] = (float(acquire_us) / 1000, float(query_us) / 1000)
        for row in results:
            row["wait"], row["query"] = timings.pop(row["probe"])
            check(row["wait"] + row["query"] <= row["login"] + .1, "invalid server timing")
        check(not timings, "unmatched server timing")
        return results


def summary(rows):
    print("\nAll timings in ms. Start and queued refer to 50 ms after first and last send.")
    print("The SQLite start5 probe runs 5 ms after first send. Pending counts unfinished client bursts.\n")
    print("| Pool | Write cap | Writers | From | Pending | Login median | Login p95 | Acquire median | SELECT median | Burst median |")
    print("|---:|---:|---:|:---|---:|---:|---:|---:|---:|---:|")
    keys = {(r["pool"], r["cap"], r["writers"], r["phase"]) for r in rows if r["writers"]}
    for size, limit, count, phase in sorted(keys):
        group = [r for r in rows if (r["pool"], r["cap"], r["writers"], r["phase"]) ==
                 (size, limit, count, phase)]
        latencies = sorted(r["login"] for r in group)
        pending = sum(r["offset"] < r["duration"] for r in group)
        p95 = latencies[math.ceil(.95 * len(group)) - 1]
        medians = [statistics.median(r[k] for r in group) for k in ("wait", "query", "duration")]
        print(f"| {size or 'RAM'} | {limit or '–'} | {count} | {phase} | {pending}/{len(group)} | "
              f"{statistics.median(latencies):.2f} | {p95:.2f} | "
              + " | ".join(f"{x:.2f}" for x in medians) + " |")


def configurations(runner, backend):
    if backend == "sqlite":
        yield 0, 0, None
    else:
        for size in ORDERS[runner]:
            caps = LIMITS[size]
            for limit in (caps if runner in "AD" else reversed(caps)):
                yield size, limit, f"gpcmbench{size}w{limit}"


def main():
    executable = Path(sys.argv[1]).resolve(strict=True)
    runner, backend = sys.argv[2:]
    check(runner in ORDERS and backend in ("mysql", "sqlite"), "bad runner or backend")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < 20000:
        resource.setrlimit(resource.RLIMIT_NOFILE, (20000, hard))
    rows = []
    with independent_client() as early, independent_client() as late:
        for size, limit, database in configurations(runner, backend):
            print(f"\n### Runner {runner}, {backend}, pool {size}, write cap {limit}\n")
            results = run_trial(executable, database, size, limit, (early, late), runner in "CD")
            for row in results:
                row.update(runner=runner, pool=size, cap=limit)
                rows.append(row)
                print("POOL_DATA", json.dumps(
                    {k: round(v, 4) if isinstance(v, float) else v for k, v in row.items()},
                    separators=(",", ":")))
    summary(rows)


if __name__ == "__main__":
    main()
