"""Cross instance proof.

A host connects to API instance one and a guest connects to API instance
two. The guest votes on instance two. The host must receive the updated
state on instance one, which only works if events travel through Redis.

Prerequisites: two API processes sharing one PostgreSQL and one Redis,
with EVENT_BUS=redis on both. The Compose stack cannot provide this as
shipped because its API ports are not published, so start two processes
by hand (see the Load test section of the README for the commands), or
point --api-one and --api-two at two instances you control.

Dependencies: pip install -r loadtest/requirements.txt
The host account created for the run is left behind in the database.
"""

import argparse
import asyncio
import json
import secrets
import sys
import time
from urllib.parse import urlparse

import httpx
import websockets

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def check(response: httpx.Response, step: str) -> dict:
    """Return the JSON body, or stop with the status and body shown."""
    if response.status_code >= 400:
        raise SystemExit(f"{step} failed with HTTP {response.status_code}: {response.text[:500]}")
    return response.json()


def ws_url(base: str) -> str:
    return base.replace("http://", "ws://").replace("https://", "wss://")


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-one", default="http://localhost:8000")
    parser.add_argument("--api-two", default="http://localhost:8001")
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow non-localhost API addresses (creates an account there)",
    )
    args = parser.parse_args()
    for base in (args.api_one, args.api_two):
        host = urlparse(base).hostname or ""
        if host not in LOCAL_HOSTS and not args.allow_remote:
            parser.error(
                f"host {host!r} is not localhost; pass --allow-remote " "only for a stack you own"
            )
    if args.api_one == args.api_two:
        parser.error("--api-one and --api-two must be different instances")

    async with httpx.AsyncClient(trust_env=False) as client:
        reg = check(
            await client.post(
                f"{args.api_one}/api/auth/register",
                json={
                    "email": f"cross{int(time.time())}-{secrets.token_hex(4)}@example.com",
                    "name": "Cross Host",
                    "password": secrets.token_urlsafe(24),
                },
            ),
            "register host",
        )
        host_token = reg["access_token"]
        room = check(
            await client.post(
                f"{args.api_one}/api/rooms",
                json={"name": "Cross instance room"},
                headers={"Authorization": f"Bearer {host_token}"},
            ),
            "create room",
        )
        code = room["room"]["code"]
        check(
            await client.post(
                f"{args.api_one}/api/rooms/{code}/stories",
                json={"title": "Cross instance story"},
                headers={"Authorization": f"Bearer {host_token}"},
            ),
            "create story",
        )
        guest = check(
            await client.post(
                f"{args.api_two}/api/rooms/join",
                json={"code": code, "name": "Cross Guest"},
            ),
            "join guest on instance two",
        )
        guest_token = guest["access_token"]

        async def ticket(base: str, token: str) -> str:
            body = check(
                await client.post(
                    f"{base}/api/auth/ws-ticket",
                    json={"room_code": code},
                    headers={"Authorization": f"Bearer {token}"},
                ),
                "ws ticket",
            )
            return body["ticket"]

        host_ticket = await ticket(args.api_one, host_token)
        guest_ticket = await ticket(args.api_two, guest_token)

    async with (
        websockets.connect(
            f"{ws_url(args.api_one)}/ws/rooms/{code}?ticket={host_ticket}"
        ) as host_socket,
        websockets.connect(
            f"{ws_url(args.api_two)}/ws/rooms/{code}?ticket={guest_ticket}"
        ) as guest_socket,
    ):
        await guest_socket.send(json.dumps({"action": "vote", "value": "8"}))
        deadline = asyncio.get_running_loop().time() + 10
        while asyncio.get_running_loop().time() < deadline:
            message = json.loads(await asyncio.wait_for(host_socket.recv(), timeout=10))
            if (
                message.get("type") == "state"
                and message.get("round")
                and message["round"]["vote_count"] >= 1
            ):
                print(
                    "PASS guest vote on instance two reached host on instance one. "
                    f"vote_count={message['round']['vote_count']} room={code}"
                )
                return 0
    print("FAIL no cross instance broadcast received")
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
