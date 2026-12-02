from asyncio import sleep
from math import isfinite

from discord.http import Route

from src.LLM.discord_access import DiscordReadError


MAX_SEARCH_CHANNELS = 500
MAX_SEARCH_RESULTS = 25
MAX_SEARCH_OFFSET = 9975
INDEX_NOT_READY = 110000


async def search_page(scope, session, params):
    # discord.py 2.7 has no search wrapper. Its HTTP client supplies bot authentication,
    # route buckets, and global rate limiting for the documented REST endpoint.
    route = Route("GET", "/guilds/{guild_id}/messages/search", guild_id=scope.guild_id)
    for attempt in range(2):
        data = await scope.request("search", scope.bot.http.request, route, params=params)
        if isinstance(data, dict) and isinstance(data.get("messages"), list):
            scope.outcomes["search_pages"] += 1
            if data.get("doing_deep_historical_index") is True:
                scope.outcomes["search_index_partial"] += 1
            return data
        if not isinstance(data, dict) or data.get("code") != INDEX_NOT_READY:
            raise DiscordReadError("SEARCH_UNAVAILABLE", "Discord did not return a message search page.")

        scope.outcomes["search_index_not_ready"] += 1
        delay = data.get("retry_after")
        if (attempt or not scope.remaining_requests or type(delay) not in (int, float)
                or not 0 <= delay <= 3 or not isfinite(delay) or max(0.25, delay) + 1 >= session.remaining_seconds):
            break
        await sleep(max(0.25, delay))
        # The authorization policy can change while we wait for indexing.
        await scope.verify_origin()
        if any(not scope.authorized(scope.current_channel(int(value)), history=True) for key, value in params
               if key == "channel_id"):
            raise DiscordReadError("RESOURCE_UNAVAILABLE", "The search scope is unavailable in the current conversation.")

    raise DiscordReadError("SEARCH_INDEX_UNAVAILABLE", "Discord's message index is not ready. Try again later.")
