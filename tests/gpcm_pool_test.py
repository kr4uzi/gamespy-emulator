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
# Each pool gets each position once across the two runners. Each runner tests all four.
ORDERS = {
    "A": [(8, 16, 64, 32), (32, 64, 16, 8)],
    "B": [(16, 32, 8, 64), (64, 8, 32, 16)],
}


def probe_account(i):
    p = Player(PLAYERS + i)
    p.nick = f"probe{i:03d}"
    return p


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
    if count:
        check(first <= sent < done, "login did not overlap the update burst")
    return dict(probe=probe_account(index).nick, phase=phase, writers=count, burst=number,
                launch=1000 * (last - first), offset=1000 * (sent - first),
                duration=1000 * (done - first), login=1000 * (end - sent))


def seed(database, players):
    check(mysql_sql(database, "SELECT COUNT(*) FROM player") == ["0"], "nonempty fixture")
    accounts = players + [probe_account(i) for i in range(3 * ROUNDS + 2)]
    values = ",".join(f"({p.pid},'{p.nick}','{p.password}','{p.email}',0)" for p in accounts)
    mysql_sql(database, "INSERT INTO player(id,name,password,email,rank_id) VALUES " + values)
    return ["xx"] * len(accounts)


def verify(database, countries):
    rows = mysql_sql(database, "SELECT id,country FROM player ORDER BY id")
    check(rows == [f"{2900001 + i}\t{c}" for i, c in enumerate(countries)],
          "stored player rows differ from expected values")


async def write_burst(players, number, country, clients, results):
    count = len(players)
    early, late = clients
    index = len(results)
    messages = [p.profile(number, country) for p in players]
    prepare(early, index)
    if count == PLAYERS:
        prepare(late, index + 1)

    # Exactly one small write per connected client. Start reading after all are queued.
    first = now()
    early.send(first + .050)
    for p, message in zip(players, messages):
        p.writer.write(message)
    last = now()
    if count == PLAYERS:
        late.send(last + .050)
    async with asyncio.timeout(60):
        replies = await asyncio.gather(*(p.reader.readuntil(END) for p in players))
    done = now()
    results.append(collect(early, index, "start", count, number, first, last, done))
    if count == PLAYERS:
        results.append(collect(late, index + 1, "queued", count, number, first, last, done))
    for p, reply in zip(players, replies):
        data = parse(reply, "pi")
        check(data["id"] == str(number) and data["profileid"] == p.pid
              and data["countrycode"] == country.upper() and data["sig"] == p.ticket,
              "incorrect updated profile")


async def trial(server, work, port, database, size, clients, full_first):
    proc = Path(f"/proc/{server.pid}")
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
    players = [Player(i) for i in range(PLAYERS)]
    countries = seed(database, players)
    results = []
    table_header()
    try:
        await authenticate(players)
        await profiles(players, 2)
        actual = pool_size(proc)
        print(f"Verified {len(players)} authenticated players and {actual} MySQL connections.")
        check(actual == size, "pool did not reach the configured size")
        for count in ([PLAYERS, SMALL] if full_first else [SMALL, PLAYERS]):
            index = len(results)
            prepare(clients[0], index)
            start = now()
            clients[0].send(start)
            results.append(collect(clients[0], index, "idle", 0, count, start, start, start))
            for number in range(1, ROUNDS + 1):
                country = "ch" if number % 2 else "de"
                check(country.upper() not in countries[:count], "no-op write")
                await write_burst(players[:count], number, country, clients, results)
                countries[:count] = [country.upper()] * count
                verify(database, countries)
            print(f"Verified {ROUNDS} bursts of {count} changes against all {len(countries)} rows.")
        check(not (work / "players.sqlite3").exists(), "unexpected SQLite fallback")
        check(pool_size(proc) == size, "pool size changed during the test")
        await profiles(players, 20)
        await logout(players)
    finally:
        for p in players:
            if p.writer:
                p.writer.close()
    return results


def run_trial(executable, database, size, clients, full_first):
    with tempfile.TemporaryDirectory(prefix="gpcm-pool-") as tmp:
        work = Path(tmp)
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
            sock.bind(("::1", 0))
            port = sock.getsockname()[1]
        command = [executable, f"-admin-port={port}", "-playerdb-host=127.0.0.1",
                   "-playerdb-port=3306", "-playerdb-username=gpcmbench",
                   "-playerdb-password=" + os.environ["GPCM_MYSQL_PASSWORD"],
                   f"-playerdb-database={database}"]
        out, err = work / "stdout", work / "stderr"
        with out.open("wb") as stdout, err.open("wb") as stderr:
            server = subprocess.Popen(command, env={**os.environ, "GPCM_TEST_POOL": str(size)},
                                      cwd=work, stdout=stdout, stderr=stderr)
        try:
            results = asyncio.run(trial(server, work, port, database, size, clients, full_first))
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
        for line in err.read_text().splitlines():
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
    print("\nAll timings in ms. Each probe starts 50 ms after the first or last update send.\n")
    print("| Pool | Writers | From | Samples | Login median | Login p95 | Acquire median | SELECT median | Burst median |")
    print("|---:|---:|:---|---:|---:|---:|---:|---:|---:|")
    for count, phase in [(SMALL, "start"), (PLAYERS, "start"), (PLAYERS, "queued")]:
        for size in (8, 16, 32, 64):
            group = [r for r in rows if (r["pool"], r["writers"], r["phase"]) == (size, count, phase)]
            latencies = sorted(r["login"] for r in group)
            p95 = latencies[math.ceil(.95 * len(group)) - 1]
            medians = [statistics.median(r[k] for r in group) for k in ("wait", "query", "duration")]
            print(f"| {size} | {count} | {phase} | {len(group)} | "
                  f"{statistics.median(latencies):.2f} | {p95:.2f} | "
                  + " | ".join(f"{x:.2f}" for x in medians) + " |")


def main():
    executable = Path(sys.argv[1]).resolve(strict=True)
    runner = sys.argv[2]
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < 20000:
        resource.setrlimit(resource.RLIMIT_NOFILE, (20000, hard))
    rows = []
    with independent_client() as early, independent_client() as late:
        for trial_id, order in enumerate(ORDERS[runner], 1):
            for size in order:
                print(f"\n### Runner {runner} pass {trial_id}, pool {size}\n")
                database = f"gpcmbench{trial_id}p{size}"
                results = run_trial(executable, database, size, (early, late), trial_id == 2)
                for row in results:
                    row.update(runner=runner, trial=trial_id, pool=size)
                    rows.append(row)
                    print("POOL_DATA", json.dumps(row, separators=(",", ":")))
    summary(rows)


if __name__ == "__main__":
    main()
