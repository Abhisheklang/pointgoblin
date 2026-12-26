"""Load test for PointGoblin WebSocket rooms.

Usage:
    python load_test.py --clients 300 --base http://localhost:8000

Prerequisites:
- Dependencies: pip install -r loadtest/requirements.txt
  (or the backend dev requirements, which include the same packages).
- The stack under test must run with RATE_LIMIT_ENABLED=false. Every
  client joins from one IP address, and the normal join rate limit
  (20 per minute per IP) stops the run at client 21 with HTTP 429.
  That setting is for a local test stack only; never deploy with it.
- --base is the API address. For the no-Docker run that is
  http://localhost:8000. For the Compose stack the API ports are not
  published, so use http://localhost:8080 and let nginx proxy it, with
  RATE_LIMIT_ENABLED=false set in .env for that run.
- --clients is capped at 300, the room participant limit. The host
  account created for the run is left behind in the database.

Phases, all measured and printed as JSON:
1. Connect: every client opens a WebSocket to the same room.
2. Single vote broadcast: one client votes and we time how long the
   update takes to reach every other client.
3. Everyone votes: all clients send a vote in one gathered burst and we
   time full convergence, meaning every client has seen every vote, and
   count messages per second.
"""

import argparse
import asyncio
import json
import secrets
import statistics
import sys
import time
from urllib.parse import urlparse

import httpx
import websockets

MAX_CLIENTS = 300  # room participant limit in backend/app/config.py
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(len(ordered) * fraction))], 1)


def check(response: httpx.Response, step: str) -> dict:
    """Return the JSON body, or stop with the status and body shown."""
    if response.status_code >= 400:
        hint = ""
        if response.status_code == 429:
            hint = (
                " Rate limited: restart the stack under test with "
                "RATE_LIMIT_ENABLED=false (local test stacks only)."
            )
        raise SystemExit(
            f"{step} failed with HTTP {response.status_code}: " f"{response.text[:500]}{hint}"
        )
    return response.json()


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--clients", type=int, default=200)
    parser.add_argument("--base", default="http://localhost:8000")
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow a non-localhost --base (creates accounts and load there)",
    )
    args = parser.parse_args()
    if not 1 <= args.clients <= MAX_CLIENTS:
        parser.error(f"--clients must be between 1 and {MAX_CLIENTS} (room cap)")
    host = urlparse(args.base).hostname or ""
    if host not in LOCAL_HOSTS and not args.allow_remote:
        parser.error(
            f"--base host {host!r} is not localhost; pass --allow-remote "
            "only for a stack you own and mean to load"
        )
    ws_base = args.base.replace("http://", "ws://").replace("https://", "wss://")
    total = args.clients

    async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
        stamp = int(time.time())
        reg = check(
            await client.post(
                f"{args.base}/api/auth/register",
                json={
                    "email": f"load{stamp}-{secrets.token_hex(4)}@example.com",
                    "name": "Load Host",
                    "password": secrets.token_urlsafe(24),
                },
            ),
            "register host",
        )
        host_token = reg["access_token"]
        room = check(
            await client.post(
                f"{args.base}/api/rooms",
                json={"name": "Load test room"},
                headers={"Authorization": f"Bearer {host_token}"},
            ),
            "create room",
        )
        code = room["room"]["code"]
        check(
            await client.post(
                f"{args.base}/api/rooms/{code}/stories",
                json={"title": "Load test story"},
                headers={"Authorization": f"Bearer {host_token}"},
            ),
            "create story",
        )
        guest_tokens: list[str] = []
        for index in range(total):
            joined = check(
                await client.post(
                    f"{args.base}/api/rooms/join",
                    json={"code": code, "name": f"Load Guest {index}"},
                ),
                f"join guest {index}",
            )
            guest_tokens.append(joined["access_token"])

        # Sockets take a short lived single use ticket, never the bearer
        # token in the URL.
        guest_tickets: list[str] = []
        for index, token in enumerate(guest_tokens):
            ticket = check(
                await client.post(
                    f"{args.base}/api/auth/ws-ticket",
                    json={"room_code": code},
                    headers={"Authorization": f"Bearer {token}"},
                ),
                f"ws ticket guest {index}",
            )
            guest_tickets.append(ticket["ticket"])

    sockets: list[websockets.WebSocketClientProtocol] = []
    connect_ms: list[float] = []
    messages_received = 0
    latest_count: dict[int, int] = {}
    count_seen_at: dict[int, float] = {}

    async def connect_one(index: int, token: str) -> None:
        started = time.perf_counter()
        socket = await websockets.connect(
            f"{ws_base}/ws/rooms/{code}?ticket={token}", max_size=2**24
        )
        connect_ms.append((time.perf_counter() - started) * 1000)
        sockets.append(socket)

        async def reader() -> None:
            nonlocal messages_received
            try:
                async for raw in socket:
                    messages_received += 1
                    message = json.loads(raw)
                    if message.get("type") == "state" and message.get("round"):
                        count = int(message["round"]["vote_count"])
                        if count > latest_count.get(index, -1):
                            latest_count[index] = count
                            count_seen_at[count] = time.perf_counter()
            except websockets.ConnectionClosed:
                pass

        asyncio.create_task(reader())

    connect_started = time.perf_counter()
    results = await asyncio.gather(
        *(connect_one(i, ticket) for i, ticket in enumerate(guest_tickets)),
        return_exceptions=True,
    )
    connect_wall = time.perf_counter() - connect_started
    connected = len(sockets)
    failures = [r for r in results if isinstance(r, BaseException)]
    if connected == 0:
        first = failures[0] if failures else "no sockets connected"
        raise SystemExit(f"no client could connect: {first!r}")
    if failures:
        print(
            f"warning: {len(failures)} of {total} connects failed, " f"continuing with {connected}",
            file=sys.stderr,
        )

    async def wait_for_count(target: int, timeout: float) -> float | None:
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            reached = sum(1 for value in latest_count.values() if value >= target)
            if reached >= connected:
                return time.perf_counter()
            await asyncio.sleep(0.05)
        return None

    await wait_for_count(0, 30)

    single_started = time.perf_counter()
    await sockets[0].send(json.dumps({"action": "vote", "value": "5"}))
    single_done = await wait_for_count(1, 60)
    single_ms = None if single_done is None else round((single_done - single_started) * 1000, 1)

    phase_started = time.perf_counter()
    messages_before = messages_received
    await asyncio.gather(
        *(socket.send(json.dumps({"action": "vote", "value": "8"})) for socket in sockets),
        return_exceptions=True,
    )
    # Convergence target is the number of connected clients, since a
    # failed connect cannot vote.
    full_done = await wait_for_count(connected, 90)
    phase_seconds = (full_done or time.perf_counter()) - phase_started
    phase_messages = messages_received - messages_before

    for socket in sockets:
        await socket.close()

    report = {
        "clients_requested": total,
        "clients_connected": connected,
        "connect_wall_seconds": round(connect_wall, 2),
        "connect_ms_median": round(statistics.median(connect_ms), 1) if connect_ms else None,
        "connect_ms_p95": percentile(connect_ms, 0.95),
        "single_vote_reached_all_ms": single_ms,
        "all_votes_converged": full_done is not None,
        "convergence_seconds": round(phase_seconds, 2),
        "messages_in_convergence_phase": phase_messages,
        "messages_per_second": round(phase_messages / phase_seconds, 1) if phase_seconds else None,
        "total_messages_received": messages_received,
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
