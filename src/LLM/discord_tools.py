from json import dumps

from discord import ChannelType, EntityType, EventStatus
from discord.utils import snowflake_time

from src.LLM.context import get_token_len
from src.LLM.discord_access import DiscordReadError, GUILD_CHANNEL_TYPES, THREAD_TYPES, VOICE_TYPES, unavailable
from src.LLM.discord_messages import MAX_HISTORY_LIMIT, MAX_PINS_LIMIT, get_message, get_message_history, get_pinned_messages, \
                                     read_attachment, search_messages, snowflake
from src.LLM.discord_search import MAX_SEARCH_OFFSET, MAX_SEARCH_RESULTS
from src.LLM.tools import Tool


DISCOVERY_DEFAULT = 25
DISCOVERY_MAX = 100
PRESENCE_STATUSES = ("online", "idle", "dnd", "offline_or_invisible")
PUBLIC_FEATURES = {"ANIMATED_ICON", "BANNER", "COMMUNITY", "DISCOVERABLE", "NEWS", "VANITY_URL"}


def timestamp(value):
    return value.isoformat() if value is not None else None


def channel_summary(channel):
    return {"id": str(channel.id), "name": channel.name, "type": channel.type.name, "mention": f"<#{channel.id}>"}


def channel_info(scope, channel):
    scope.note_channel(channel)
    if channel.type == ChannelType.private:
        return {"id": str(channel.id), "type": "direct_message"}
    info = channel_summary(channel)
    base = scope.permission_channel(channel)
    relation_ids = {"category": getattr(base, "category_id", None)}
    if channel.type in THREAD_TYPES:
        relation_ids["parent"] = channel.parent_id
        info["archived"] = channel.archived
    for relationship, channel_id in relation_ids.items():
        related = scope.cached_channel(channel_id) if channel_id else None
        if scope.authorized(related):
            info[relationship] = channel_summary(related)
            scope.note_channel(related)
    topic = getattr(channel, "topic", None)
    return {**info, "topic": topic[:1024] if topic else None,
            "created_at": timestamp(getattr(channel, "created_at", None) or snowflake_time(channel.id)),
            "slowmode_seconds": getattr(channel, "slowmode_delay", None)}


async def get_server_info(session, _execution):
    scope = session.discord
    guild = scope.guild
    info = {"id": str(guild.id), "name": guild.name, "description": (guild.description or "")[:1024],
            "created_at": timestamp(guild.created_at), "owner_id": str(guild.owner_id) if guild.owner_id else None,
            "member_count": guild.member_count, "approximate_member_count": guild.approximate_member_count,
            "approximate_presence_count": guild.approximate_presence_count,
            "features": sorted(PUBLIC_FEATURES.intersection(guild.features))}
    for key, channel in (("system_channel", guild.system_channel), ("rules_channel", guild.rules_channel)):
        if scope.authorized(channel):
            info[key] = channel_summary(channel)
            scope.note_channel(channel)
    return info


async def list_channels(session, _execution, category_id, channel_type, query, limit):
    scope = session.discord
    category = snowflake(category_id) if category_id else None
    if category:
        target = await scope.require_channel(category)
        if target.type != ChannelType.category:
            raise DiscordReadError("INVALID_ARGUMENT", "category_id must identify a category.")
    candidates = sorted([*scope.guild.channels, *scope.guild.threads], key=lambda c: (getattr(c, "position", 0), c.id))
    count = limit or DISCOVERY_DEFAULT
    rows = []
    for channel in candidates:
        if (not scope.authorized(channel) or (channel_type and channel.type.name != channel_type)
                or (query and query.casefold() not in channel.name.casefold())):
            continue
        base = scope.permission_channel(channel)
        if category and getattr(base, "category_id", None) != category:
            continue
        rows.append(channel_info(scope, channel))
        if len(rows) > count:
            break
    data = scope.page("channels", rows, count)
    data["thread_coverage"] = "gateway_active_threads"
    return data


async def get_channel_info(session, _execution, channel_id):
    scope = session.discord
    channel = await scope.require_channel(snowflake(channel_id) if channel_id else None)
    return channel_info(scope, channel)


def presence_status(scope, member, cached):
    if not cached or not scope.bot.intents.presences:
        return None
    if member.raw_status in PRESENCE_STATUSES[:3]:
        return member.raw_status
    if member.raw_status == "offline" and scope.guild.chunked and not scope.guild.large:
        return "offline_or_invisible"
    return None


def member_identity(member):
    return {"id": str(member.id), "username": member.name, "display_name": member.display_name,
            "nickname": member.nick, "bot": member.bot, "mention": f"<@{member.id}>"}


def matches_name(member, query):
    return not query or any(query.casefold() in name.casefold()
                            for name in (member.name, member.global_name, member.display_name, member.nick) if name)


async def list_members(session, _execution, query, role_id, channel_id, status, include_bots, limit):
    scope = session.discord
    guild = scope.guild
    role = snowflake(role_id) if role_id else None
    if role and guild.get_role(role) is None:
        raise unavailable()
    if status and not scope.bot.intents.presences:
        raise DiscordReadError("INTENT_UNAVAILABLE", "Presence filtering requires the Presence intent.")

    channel = await scope.require_channel(snowflake(channel_id)) if channel_id else None
    voice = channel is not None and channel.type in VOICE_TYPES
    if voice and not scope.bot.intents.voice_states:
        raise DiscordReadError("INTENT_UNAVAILABLE", "Voice occupancy is unavailable without Voice States.")
    if channel and channel.type == ChannelType.private_thread:
        raise DiscordReadError("UNSUPPORTED_CHANNEL_TYPE", "The complete private thread membership is unavailable.")
    if channel and channel.type == ChannelType.category:
        raise DiscordReadError("UNSUPPORTED_CHANNEL_TYPE", "Filter member discovery by a channel inside the category.")

    members = channel.members if voice else guild.members
    complete = len(members) == len(channel.voice_states) if voice else guild.chunked
    count = limit or DISCOVERY_DEFAULT
    rows = []
    for member in sorted(members, key=lambda m: (m.display_name.casefold(), m.id)):
        if (not matches_name(member, query) or (include_bots is False and member.bot)
                or (role and not any(r.id == role for r in member.roles))):
            continue
        if channel and not voice and not channel.permissions_for(member).view_channel:
            continue
        presence = presence_status(scope, member, cached=True)
        if status and presence != status:
            continue
        rows.append({**member_identity(member), "presence": presence})
        if len(rows) > count:
            break
    data = scope.page("members", rows, count)
    if channel:
        scope.note_channel(channel)
    data.update(source="gateway_cache", member_cache_complete=complete,
                presence_source="gateway_cache" if scope.bot.intents.presences else "unavailable",
                presence_complete=scope.bot.intents.presences and guild.chunked and not guild.large,
                complete=complete and not data["truncated"]
                         and (not status or (guild.chunked and not guild.large)))
    if not complete:
        scope.outcomes["member_cache_partial"] += 1
    return data


async def get_member_info(session, _execution, user_id):
    scope = session.discord
    guild = scope.guild
    member_id = snowflake(user_id)
    member = guild.get_member(member_id)
    cached = member is not None
    if member is None:
        member = await scope.request("member", guild.fetch_member, member_id)
        await scope.verify_origin()
    if member.id != member_id or member.guild.id != scope.guild_id:
        raise unavailable()
    roles = [role for role in member.roles if not role.is_default()]
    info = {**member_identity(member), "joined_at": timestamp(member.joined_at),
            "created_at": timestamp(member.created_at), "presence": presence_status(scope, member, cached),
            "presence_source": "gateway_cache" if cached and scope.bot.intents.presences else "unavailable",
            "roles": [{"id": str(role.id), "name": role.name} for role in roles[:20]], "roles_truncated": len(roles) > 20}
    if scope.bot.intents.voice_states:
        voice = member.voice
        channel = scope.cached_channel(voice.channel.id) if voice and voice.channel else None
        if scope.authorized(channel):
            info["voice_channel"] = channel_summary(channel)
            scope.note_channel(channel)
    return info


async def list_roles(session, _execution, limit):
    scope = session.discord
    count = limit or DISCOVERY_DEFAULT
    roles = list(reversed(scope.guild.roles))
    rows = [{"id": str(role.id), "name": role.name, "color": str(role.color), "position": role.position,
             "managed": role.managed} for role in roles[:count + 1]]
    return scope.page("roles", rows, count)


async def list_voice_channels(session, _execution, include_empty, limit):
    scope = session.discord
    if not scope.bot.intents.voice_states:
        raise DiscordReadError("INTENT_UNAVAILABLE", "Voice occupancy is unavailable without Voice States.")
    count = limit or DISCOVERY_DEFAULT
    rows = []
    for channel in scope.guild.channels:
        if channel.type not in VOICE_TYPES or not scope.authorized(channel):
            continue
        occupants = sorted(channel.voice_states)
        if not occupants and not include_empty:
            continue
        users = []
        for user_id in occupants[:25]:
            member = scope.guild.get_member(user_id)
            users.append({"id": str(user_id), "display_name": member.display_name if member else None})
        rows.append({**channel_summary(channel), "occupant_count": len(occupants), "occupants": users,
                     "occupants_truncated": len(occupants) > len(users)})
        scope.note_channel(channel)
        if len(rows) > count:
            break
    data = scope.page("channels", rows, count)
    data["source"] = "gateway_voice_states"
    return data


async def list_events(session, _execution, include_active, limit):
    scope = session.discord
    if not scope.bot.intents.guild_scheduled_events:
        raise DiscordReadError("INTENT_UNAVAILABLE", "Scheduled events are unavailable without the scheduled events intent.")
    count = limit or DISCOVERY_DEFAULT
    rows = []
    for event in sorted(scope.guild.scheduled_events, key=lambda item: item.start_time):
        if (event.guild_id != scope.guild_id or event.status not in (EventStatus.scheduled, EventStatus.active)
                or (include_active is False and event.status == EventStatus.active)):
            continue
        channel = scope.cached_channel(event.channel_id) if event.channel_id else None
        if (event.channel_id or event.entity_type != EntityType.external) and not scope.authorized(channel):
            continue
        rows.append({"id": str(event.id), "name": event.name, "description": (event.description or "")[:1024],
                     "start": timestamp(event.start_time), "end": timestamp(event.end_time), "status": event.status.name,
                     "channel": channel_summary(channel) if channel else None, "location": event.location,
                     "url": event.url})
        if channel:
            scope.note_channel(channel)
        if len(rows) > count:
            break
    return scope.page("events", rows, count)


async def list_emojis(session, _execution, query, limit):
    scope = session.discord
    if not scope.bot.intents.emojis_and_stickers:
        raise DiscordReadError("INTENT_UNAVAILABLE", "Custom emojis are unavailable without the emoji intent.")
    count = limit or DISCOVERY_DEFAULT
    rows = []
    for emoji in scope.guild.emojis:
        # Emoji.roles can omit uncached roles. Check discord.py's stored role IDs.
        if (emoji.guild_id != scope.guild_id or not emoji.available or emoji._roles
                or (query and query.casefold() not in emoji.name.casefold())):
            continue
        rows.append({"id": str(emoji.id), "name": emoji.name, "animated": emoji.animated,
                     "available": emoji.available, "emoji": str(emoji)})
        if len(rows) > count:
            break
    return scope.page("emojis", rows, count)


def discord_tool(name, description, properties, read, *, guild_only=False):
    def available(session, properties):
        scope = session.discord
        if not scope or not scope.enabled or session.chat_completion or (guild_only and scope.guild_id is None):
            return None
        if name == "search_messages" and (not scope.settings.search or not scope.bot.intents.message_content):
            return None
        if name in ("get_message_history", "get_message", "get_pinned_messages", "search_messages") and not scope.remaining_messages:
            return None
        if name == "read_attachment" and scope.attachment_attempts >= scope.settings.max_attachments:
            return None
        if scope.result_limit < 1024:
            return None
        return properties

    async def run(session, execution, *, can_continue, **arguments):
        result = execution.result
        scope = session.discord
        if not scope or not scope.enabled or session.chat_completion or (guild_only and scope.guild_id is None):
            return result.fail("RESOURCE_UNAVAILABLE", "This tool is unavailable in the current conversation.")
        scope.used = True
        if not can_continue or scope.result_limit < 1024:
            scope.outcomes["RETRIEVAL_LIMIT"] += 1
            return result.fail("RETRIEVAL_LIMIT", "The remaining invocation budget cannot accommodate this result.")
        if guild_only and scope.guild is None:
            return result.fail("RESOURCE_UNAVAILABLE", "The server is unavailable in the current conversation.")
        if scope.guild_id is not None and not scope.bot.intents.members:
            scope.outcomes["INTENT_UNAVAILABLE"] += 1
            return result.fail("INTENT_UNAVAILABLE", "Guild permission checks require the Server Members intent.")
        previous_sources = scope.sources.copy()
        interpreter_count = len(scope.pending_interpreter_files)
        try:
            await scope.verify_origin()
            data = await read(session, execution, **arguments)
            data["untrusted_discord_data"] = True
            encoded = dumps(data)
            size = len(encoded) + 256
            if size > scope.result_limit:
                raise DiscordReadError("RETRIEVAL_LIMIT", "The Discord result exceeds the remaining output budget.")
        except DiscordReadError as error:
            scope.sources = previous_sources
            result.content = ()
            del scope.pending_interpreter_files[interpreter_count:]
            scope.outcomes[error.code] += 1
            return result.fail(error.code, str(error))
        result.data = data
        messages = len(data["messages"]) if "messages" in data else int("message" in data)
        scope.returned_messages += messages
        scope.returned_bytes += size
        scope.result_tokens += get_token_len({"output": encoded})
        scope.outcomes["resources_returned"] += data.get("returned_count", 1)
        scope.retrieved_data = True

    return Tool(name, description, properties, run, uses_session=True, available_properties=available, deduplicate=False)


def text(description, maximum=100, *, required=False, choices=None):
    schema = {"type": "string" if required else ["string", "null"], "description": description, "maxLength": maximum}
    if choices is not None:
        schema["enum"] = list(choices) if required else [*choices, None]
    return schema


def integer(description, maximum, minimum=1):
    return {"type": ["integer", "null"], "description": description, "minimum": minimum, "maximum": maximum}


def boolean(description):
    return {"type": ["boolean", "null"], "description": description}


CHANNEL = text("Channel ID, or null to use the channel described by this tool", 20)
MESSAGE = text("Message ID", 20, required=True)
USER = text("Guild member ID", 20, required=True)
PAGE_LIMIT = integer("Maximum number of returned records, or null for 25", DISCOVERY_MAX)


DISCORD_TOOLS = (
    discord_tool("get_server_info", "Read general information about the current Discord server.", {}, get_server_info, guild_only=True),
    discord_tool("list_channels", "Discover visible channels and active threads in the current server.",
                 {"category_id": text("Filter by parent category ID", 20),
                  "channel_type": text("Filter by Discord channel type", 24,
                                       choices=sorted(channel_type.name for channel_type in GUILD_CHANNEL_TYPES)),
                  "query": text("Case-insensitive partial channel name"), "limit": PAGE_LIMIT}, list_channels, guild_only=True),
    discord_tool("get_channel_info", "Read authorized channel metadata. Null channel_id uses the origin.",
                 {"channel_id": CHANNEL}, get_channel_info),
    discord_tool("list_members", "Find cached guild members. A text-channel filter means permission to view. A voice or stage filter means connected.",
                 {"query": text("Partial username, display name, or nickname"), "role_id": text("Filter by role ID", 20),
                  "channel_id": CHANNEL, "status": text("Filter cached presence", 24, choices=PRESENCE_STATUSES),
                  "include_bots": boolean("Set to false to exclude bots"), "limit": PAGE_LIMIT}, list_members, guild_only=True),
    discord_tool("get_member_info", "Read a guild member's profile by ID. Presence and voice details may be unavailable.",
                 {"user_id": USER}, get_member_info, guild_only=True),
    discord_tool("list_roles", "List the current server's roles.", {"limit": PAGE_LIMIT}, list_roles, guild_only=True),
    discord_tool("list_voice_channels", "List authorized voice and stage channels with currently connected members.",
                 {"include_empty": boolean("Include unoccupied channels when true"), "limit": PAGE_LIMIT},
                 list_voice_channels, guild_only=True),
    discord_tool("list_events", "List authorized upcoming or active server events.",
                 {"include_active": boolean("Set to false to exclude active events"), "limit": PAGE_LIMIT}, list_events, guild_only=True),
    discord_tool("list_emojis", "List available, unrestricted server emojis.",
                 {"query": text("Partial emoji name"), "limit": PAGE_LIMIT}, list_emojis, guild_only=True),
    discord_tool("get_message_history", "Read authorized historical messages, oldest first within the page. Null channel_id uses the origin.",
                 {"channel_id": CHANNEL, "limit": integer("Number of messages, or null for 25", MAX_HISTORY_LIMIT),
                  "before": text("Read before this message ID", 20), "after": text("Read after this message ID", 20),
                  "around": text("Read around this message ID", 20)}, get_message_history),
    discord_tool("get_message", "Read one historical message. Supply a Discord message link or ID and optional channel ID.",
                 {"channel_id": CHANNEL, "message_id": text("Message ID, or null when using a link", 20),
                  "message_link": text("Discord jump link, or null when using IDs", 160)}, get_message),
    discord_tool("get_pinned_messages", "Read authorized pinned messages, newest pin first. Null channel_id uses the origin.",
                 {"channel_id": CHANNEL, "limit": integer("Number of pins, or null for 25", MAX_PINS_LIMIT),
                  "before": text("Optional pin pagination cursor from the previous result", 20)}, get_pinned_messages),
    discord_tool("search_messages", "Search authorized guild history. Null channel_id searches authorized cached channels and active threads.",
                 {"query": text("Message content query", 1024), "channel_id": CHANNEL, "author_id": text("Filter by author ID", 20),
                  "before": text("Before this snowflake or ISO 8601 time", 40), "after": text("After this snowflake or ISO 8601 time", 40),
                  "has_attachment": boolean("Filter by attachment presence"), "attachment_extension": text("File extension, such as csv", 12),
                  "limit": integer("Number of matches, or null for 25", MAX_SEARCH_RESULTS),
                  "offset": integer("Use next_offset from the previous search page", MAX_SEARCH_OFFSET, 0)}, search_messages, guild_only=True),
    discord_tool("read_attachment", "Read a specific historical file by IDs from its authorized source message.",
                 {"channel_id": text("Source channel ID", 20, required=True), "message_id": MESSAGE,
                  "attachment_id": text("Attachment ID on the source message", 20, required=True),
                  "for_analysis": boolean("Load the full attachment into the invocation's Code Interpreter when true")},
                 read_attachment),
)
