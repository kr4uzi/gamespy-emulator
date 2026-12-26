"""Python 3.11+, Linux. Run in an isolated runner: python3 tests/gpcm_load_test.py ./emulator

Launch our own emulator with temporary SQLite data. No remote target, external
services, game files or credentials. The standard GameSpy ports must be free.
"""
import asyncio
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import resource
import socket
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing, suppress
from time import perf_counter as now

LOGIN = ("127.0.0.1", 29900)
LIMIT = 4096  # Shared Sessions limit in emulator/sessions.h
END = b"\\final\\"


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def md5(value):
    return hashlib.md5(value.encode(), usedforsecurity=False).hexdigest()


def packet(*fields):
    return ("\\" + "\\".join(map(str, fields))).encode() + END


def parse(data, command):
    check(data.startswith(b"\\") and data.endswith(END), "bad framing")
    parts = data[1:-len(END)].decode().split("\\")
    check(parts[0] == command and len(parts) % 2 == 0, f"unexpected reply to {command}")
    return dict(zip(parts[::2], parts[1::2], strict=True))


class Player:
    writer = None

    def __init__(self, i):
        self.pid = str(2900001 + i)
        self.nick = f"load{i:04d}"
        self.email = self.nick + "@example.invalid"
        self.password = md5(f"disposable-{i}")
        self.client = f"client{i:04d}"

    def proof(self, first, second):
        return md5(self.password + " " * 48 + self.nick + first + second + self.password)

    def login(self):
        return packet("login", "", "uniquenick", self.nick, "challenge", self.client,
                      "response", self.proof(self.client, self.server), "id", 1)

    def profile(self, request_id, update=False):
        first = (packet("updatepro", "", "sesskey", self.key, "countrycode", "ch")
                 if update else packet("ka", ""))
        return first + packet("getprofile", "", "sesskey", self.key,
                              "profileid", self.pid, "id", request_id)

    def logout(self):
        return packet("logout", "", "sesskey", self.key)

    async def exchange(self, request, eof):
        start = now()
        if request is None:
            self.reader, self.writer = await asyncio.open_connection(*LOGIN, limit=2048)
        else:
            self.writer.write(request)
            await self.writer.drain()
        data = await (self.reader.read(1) if eof else self.reader.readuntil(END))
        return start, now(), data


async def burst(players, label, request=None, *, eof=False):
    # One barrier per phase. Prepare every request before timing the first send.
    payloads = [request(p) if request else None for p in players]
    async with asyncio.timeout(60):
        results = await asyncio.gather(*(p.exchange(data, eof) for p, data in
                                        zip(players, payloads)), return_exceptions=True)
    errors = [r for r in results if isinstance(r, Exception)]
    if errors:
        raise RuntimeError(f"{label}: {len(errors)}/{len(players)} transport errors") from errors[0]
    starts, ends, replies = zip(*results)
    elapsed = sorted(1000 * (end - start) for start, end in zip(starts, ends))

    def percentile(q):
        return elapsed[math.ceil(q * len(elapsed)) - 1]

    print(f"| {len(players)} | {label} | {1000 * (max(starts) - min(starts)):.2f} "
          f"| {percentile(.5):.2f} | {percentile(.95):.2f} | {percentile(.99):.2f} "
          f"| {1000 * (max(ends) - min(starts)):.2f} |")
    return replies


async def authenticate(players):
    greetings = await burst(players, "Connect + challenge")
    for p, reply in zip(players, greetings):
        hello = parse(reply, "lc")
        check(hello["lc"] == "1" and hello["challenge"], "bad greeting")
        p.server = hello["challenge"]

    logins = await burst(players, "Login", Player.login)
    for p, reply in zip(players, logins):
        data = parse(reply, "lc")
        check(data["lc"] == "2" and data["uniquenick"] == p.nick
              and data["profileid"] == data["userid"] == p.pid
              and data["proof"] == p.proof(p.server, p.client), f"login mismatch for {p.nick}")
        p.ticket, p.key = data["lt"], data["sesskey"]
    check(len({p.ticket for p in players}) == len(players), "duplicate login ticket")


async def profiles(players, request_id, update=False):
    label = "Update + profile" if update else f"Keepalive + profile {request_id}"
    replies = await burst(players, label, lambda p: p.profile(request_id, update))
    for p, reply in zip(players, replies):
        data = parse(reply, "pi")
        check(data["profileid"] == data["userid"] == p.pid and data["id"] == str(request_id)
              and data["nick"] == data["uniquenick"] == p.nick and data["email"] == p.email
              and data["sig"] == p.ticket and (not update or data["countrycode"] == "CH"),
              f"profile mismatch for {p.nick}")


async def logout(players):
    replies = await burst(players, "Logout", Player.logout, eof=True)
    check(not any(replies), "expected EOF on logout")
    for p in players:
        p.writer.close()
    await asyncio.wait_for(asyncio.gather(*(p.writer.wait_closed() for p in players)), 5)


def admin(port):
    with closing(http.client.HTTPConnection("::1", port, timeout=10)) as conn:
        try:
            conn.request("GET", "/api/games")
            response = conn.getresponse()
            check(response.status == 200 and any(g["name"] == "gmtest" for g in
                  json.loads(response.read())), "unexpected admin response")
            return "HTTP 200"
        except (ConnectionResetError, BrokenPipeError):
            return "closed"


async def update_profiles(players, port):
    # Use a separate thread so the client event loop cannot delay reading HTTP.
    def probe():
        start = now()
        check(admin(port) == "HTTP 200", "admin unavailable during write test")
        return 1000 * (now() - start)

    before = await asyncio.to_thread(probe)
    async with asyncio.TaskGroup() as group:
        updates = group.create_task(profiles(players, 12, update=True))
        await asyncio.sleep(.05)
        pending = not updates.done()
        during = await asyncio.to_thread(probe)
    after = await asyncio.to_thread(probe)
    print(f"\nGET /api/games before / during / after updates (ms): "
          f"{before:.2f} / {during:.2f} / {after:.2f}. "
          f"Update wave still pending at probe start: {pending}.\n")
    table_header()


async def check_capacity(players, port):
    # At capacity one more TCP handshake can succeed even if no session is admitted.
    async with asyncio.timeout(3):
        reader, writer = await asyncio.open_connection(*LOGIN)
        try:
            try:
                check(await reader.read(1) == b"", "extra player got a challenge")
            except ConnectionResetError:
                pass
        finally:
            writer.close()
    full = admin(port)
    await profiles(players, 5)  # Verify existing players still work.
    await logout(players[-1:])
    players.pop()
    freed = admin(port)
    check(freed == "HTTP 200", "admin did not recover after logout")
    print(f"\nAt {LIMIT} players, the extra login closed before its challenge. "
          f"Admin at {LIMIT} was {full}, then {freed} at {LIMIT - 1}.\n")
    replacement = Player(LIMIT)
    players.append(replacement)
    table_header()
    await authenticate([replacement])
    await profiles(players, 6)


def table_header():
    print("| Sessions | Phase | Launch span ms | p50 ms | p95 ms | p99 ms | Whole wave ms |")
    print("|---:|:---|---:|---:|---:|---:|---:|")


def fd_count(proc):
    return len(os.listdir(proc / "fd"))


def memory(proc, key):
    line = next(s for s in (proc / "status").read_text().splitlines() if s.startswith(key + ":"))
    return int(line.split()[1]) / 1024


async def wave(n, proc, port, write=False):
    players = [Player(i) for i in range(n)]
    before = fd_count(proc)
    print(f"\n### {n} session{'s' if n != 1 else ''}" + (" with SQLite updates" if write else "") + "\n")
    table_header()
    try:
        await authenticate(players)
        active = fd_count(proc)
        check(active >= before + n, f"only {active - before} extra emulator descriptors")
        rss = memory(proc, "VmRSS")
        # In the write scenario hold the same sessions through ten spaced rounds.
        for request_id in range(2, 12 if write else 5):
            if write:
                await asyncio.sleep(1)
            await profiles(players, request_id)
        if write:
            await update_profiles(players, port)
        if n == LIMIT:
            await check_capacity(players, port)
        else:
            check(admin(port) == "HTTP 200", "admin unavailable below capacity")
        await logout(players)
    finally:
        for p in players:
            if p.writer:
                p.writer.close()
    async with asyncio.timeout(3):
        while fd_count(proc) > before:
            await asyncio.sleep(.01)
    print(f"\nVerified session count {n}. Emulator RSS after login {rss:.1f} MiB. "
          f"Open descriptors before / active / after: {before} / {active} / {fd_count(proc)}.")
    check(admin(port) == "HTTP 200", "admin unavailable after wave")


async def exercise(server, work, port):
    proc = Path(f"/proc/{server.pid}")
    async with asyncio.timeout(10):
        while True:
            check(server.poll() is None, "emulator exited at startup")
            try:
                if admin(port) == "HTTP 200":
                    break
            except ConnectionRefusedError:
                pass
            await asyncio.sleep(.05)

    # Only open a wave against a listening socket owned by the child we started.
    sockets = set()
    for entry in (proc / "fd").iterdir():
        with suppress(FileNotFoundError):  # A completed admin socket may be closing.
            sockets.add(os.readlink(entry))
    rows = (line.split() for line in (proc / "net/tcp").read_text().splitlines()[1:])
    check(any(row[3] == "0A" and int(row[1].split(":")[1], 16) == LOGIN[1]
              and f"socket:[{row[9]}]" in sockets for row in rows), "wrong login listener")

    db = work / "players.sqlite3"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany("INSERT INTO player(id,name,password,email,rank_id) VALUES (?,?,?,?,0)",
                         ((p.pid, p.nick, p.password, p.email)
                          for p in map(Player, range(LIMIT + 1))))
    print(f"Idle emulator RSS {memory(proc, 'VmRSS'):.1f} MiB. "
          "Login timings exclude the handshake. All timings include client scheduling.")
    for n in (1, 1024, 2048, LIMIT):
        await wave(n, proc, port)
    await wave(1024, proc, port, write=True)
    with closing(sqlite3.connect(db)) as conn:
        updated = conn.execute("SELECT id FROM player WHERE country='CH' ORDER BY id").fetchall()
        check(updated == [(2900001 + i,) for i in range(1024)], "incorrect persisted updates")
        check(conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite failed")
    print(f"\nVerified 1024 persisted changes and SQLite integrity. "
          f"Peak emulator RSS {memory(proc, 'VmHWM'):.1f} MiB.")


def main():
    executable = Path(sys.argv[1]).resolve(strict=True)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < 8192:
        resource.setrlimit(resource.RLIMIT_NOFILE, (8192, hard))
    print(f"Linux loopback, Python {sys.version.split()[0]}, SQLite player database. "
          f"File descriptor soft limit {soft} (test {resource.getrlimit(resource.RLIMIT_NOFILE)[0]}).\n")
    with tempfile.TemporaryDirectory(prefix="gpcm-") as temp:
        work = Path(temp)
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::1", 0))
            port = probe.getsockname()[1]
        log = work / "emulator.log"
        with log.open("wb") as output:
            server = subprocess.Popen([executable, f"-admin-port={port}"], cwd=work,
                                      stdout=output, stderr=subprocess.STDOUT)
        try:
            asyncio.run(exercise(server, work, port))
            check(server.poll() is None, "server exited during load")
            server.terminate()
            check(server.wait(timeout=10) == 0, "unclean shutdown")
            print("Emulator exited cleanly on SIGTERM.")
        except BaseException:
            if server.poll() is None:
                server.kill()
                server.wait()
            print(log.read_text(errors="replace")[-1200:], file=sys.stderr)
            raise


if __name__ == "__main__":
    main()
