"""Take the typing notices that were left behind out of the room.

A notice is an embed that starts with the typing frame and was posted by one of the cast
webhooks. Nothing else is touched: the scan only deletes messages that are exactly that,
so real replies and people's messages stay where they are.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
API = "https://discord.com/api/v10"
TYPING = "💬 กำลังพิมพ์"
PAGE = 100


def _token() -> str:
    token = os.environ.get("AIRA_DISCORD_TOKEN", "").strip()
    if token:
        return token
    return (ROOT / ".aira" / "discord.token").read_text("utf-8").strip()


def _channel(args) -> str:
    if args.channel:
        return str(args.channel)
    config = json.loads((ROOT / ".aira" / "discord-config.json").read_text("utf-8"))
    return str(config["responseChannelId"])


def _is_notice(message: dict) -> bool:
    if not message.get("webhook_id"):
        return False
    for embed in message.get("embeds") or []:
        for field in ("description", "title"):
            text = str(embed.get(field) or "")
            if text.strip().startswith(TYPING):
                return True
    return False


async def _wait(response: aiohttp.ClientResponse) -> float:
    try:
        body = await response.json()
    except (aiohttp.ContentTypeError, ValueError):
        return 2.0
    return float(body.get("retry_after") or 2.0)


async def sweep(channel_id: str, limit: int, apply: bool) -> int:
    headers = {"Authorization": f"Bot {_token()}"}
    deleted = 0
    seen = 0
    before = None
    async with aiohttp.ClientSession(headers=headers) as session:
        while seen < limit:
            params = {"limit": PAGE}
            if before:
                params["before"] = before
            async with session.get(f"{API}/channels/{channel_id}/messages", params=params) as reply:
                if reply.status == 429:
                    await asyncio.sleep(await _wait(reply))
                    continue
                reply.raise_for_status()
                page = await reply.json()
            if not page:
                break
            for message in page:
                seen += 1
                before = message["id"]
                if not _is_notice(message):
                    continue
                author = (message.get("author") or {}).get("username") or "?"
                snippet = ""
                for embed in message.get("embeds") or []:
                    snippet = str(embed.get("description") or "")[:16]
                    break
                print(f"{'deleting' if apply else 'would delete'} {message['id']} "
                      f"from {author}: {snippet}")
                if not apply:
                    deleted += 1
                    continue
                async with session.delete(
                        f"{API}/channels/{channel_id}/messages/{message['id']}") as gone:
                    if gone.status == 429:
                        await asyncio.sleep(await _wait(gone))
                        continue
                    if gone.status in (200, 204):
                        deleted += 1
                    else:
                        print(f"  could not delete {message['id']}: HTTP {gone.status}")
                        await gone.text()
                await asyncio.sleep(0.4)
    print(f"scanned {seen} messages · {'deleted' if apply else 'found'} {deleted} notices")
    return deleted


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--channel", default="")
    parser.add_argument("--limit", type=int, default=2000)
    parser.add_argument("--apply", action="store_true", help="really delete; without it, only list")
    args = parser.parse_args()
    asyncio.run(sweep(_channel(args), args.limit, args.apply))


if __name__ == "__main__":
    main()
