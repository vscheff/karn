from asyncio import TimeoutError, wait_for
from collections import Counter
from dataclasses import dataclass, field
from json import dumps
from os import getenv
from typing import Optional

from discord import ChannelType, ClientException, HTTPException, RateLimited
from discord.utils import time_snowflake

from src.LLM.native_tools import MIB, env_enabled


THREAD_TYPES = frozenset((ChannelType.news_thread, ChannelType.public_thread, ChannelType.private_thread))
VOICE_TYPES = frozenset((ChannelType.voice, ChannelType.stage_voice))
SCHEDULED_DESTINATIONS = frozenset((ChannelType.text, ChannelType.news, ChannelType.private)) | THREAD_TYPES
MESSAGE_TYPES = frozenset((ChannelType.text, ChannelType.news)) | THREAD_TYPES | VOICE_TYPES
GUILD_CHANNEL_TYPES = MESSAGE_TYPES | frozenset((ChannelType.category, ChannelType.forum, ChannelType.media))


class DiscordReadError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def unavailable():
    return DiscordReadError("RESOURCE_UNAVAILABLE", "This resource is unavailable in the current conversation.")


@dataclass(frozen=True)
class DiscordReadSettings:
    enabled: bool = True
    search: bool = True
    max_api_requests: int = 40
    max_messages: int = 250
    max_attachments: int = 5
    attachment_bytes: int = 10 * MIB
    total_attachment_bytes: int = 25 * MIB
    result_bytes: int = 32 * 1024
    total_result_bytes: int = 128 * 1024

    def __post_init__(self):
        if min(self.max_api_requests, self.max_messages, self.max_attachments,
               self.attachment_bytes, self.total_attachment_bytes) < 1:
            raise ValueError("Discord retrieval limits must be positive")
        if not 1024 <= self.result_bytes <= 32 * 1024 or self.total_result_bytes < self.result_bytes:
            raise ValueError("Discord result size must be 1 to 32 KiB and fit within the invocation limit")

    @classmethod
    def from_env(cls):
        defaults = cls()
        return cls(enabled=env_enabled("AGENT_DISCORD_AWARENESS"), search=env_enabled("AGENT_DISCORD_SEARCH"),
                   max_api_requests=int(getenv("AGENT_MAX_DISCORD_REQUESTS") or defaults.max_api_requests),
                   max_messages=int(getenv("AGENT_MAX_DISCORD_MESSAGES") or defaults.max_messages),
                   max_attachments=int(getenv("AGENT_MAX_DISCORD_ATTACHMENTS") or defaults.max_attachments),
                   attachment_bytes=int(getenv("AGENT_MAX_DISCORD_ATTACHMENT_MIB") or defaults.attachment_bytes // MIB) * MIB,
                   total_attachment_bytes=int(getenv("AGENT_MAX_DISCORD_ATTACHMENT_TOTAL_MIB")
                                              or defaults.total_attachment_bytes // MIB) * MIB,
                   result_bytes=int(getenv("AGENT_MAX_DISCORD_RESULT_KIB") or defaults.result_bytes // 1024) * 1024,
                   total_result_bytes=int(getenv("AGENT_MAX_DISCORD_RESULT_TOTAL_KIB")
                                          or defaults.total_result_bytes // 1024) * 1024)


@dataclass
class DiscordInvocation:
    settings: DiscordReadSettings
    bot: object = field(repr=False)
    origin: object = field(repr=False)
    guild_id: Optional[int]
    user_id: int
    trigger_id: Optional[int]
    trigger_time: object
    prompted: bool
    author_is_bot: bool
    dm_sender: object = field(default=None, repr=False)
    # Previous observation sources must pass the same checks as newly read channels.
    sources: dict = field(default_factory=dict, repr=False)
    public_audience_sources: set = field(default_factory=set, repr=False)
    archives: dict = field(default_factory=dict, repr=False)
    private_members: set = field(default_factory=set, repr=False)
    pending_interpreter_files: list = field(default_factory=list, repr=False)
    discord_requests: Counter = field(default_factory=Counter)
    outcomes: Counter = field(default_factory=Counter)
    returned_messages: int = 0
    returned_bytes: int = 0
    result_tokens: int = 0
    attachment_attempts: int = 0
    attachment_bytes: int = 0
    attachments: set = field(default_factory=set, repr=False)
    used: bool = False
    retrieved_data: bool = False
    restricted_history: bool = False
    scheduled_channels: dict = field(default_factory=dict, repr=False)
    scheduled_members: tuple = field(default=(), repr=False)

    @classmethod
    def from_context(cls, settings, ctx, trigger, prompted):
        guild_id = getattr(ctx.guild, "id", None)
        if (ctx.channel.id != trigger.channel.id or ctx.author.id != trigger.author.id
                or trigger.author.id == getattr(ctx.bot.user, "id", None)
                or guild_id != getattr(trigger.guild, "id", None)):
            return None
        dm_sender = None
        if guild_id is None and ctx.channel.type == ChannelType.private:
            interaction = getattr(ctx, "interaction", None)
            if interaction is not None and not interaction.context.dm_channel:
                return None
            # The gateway identifies the sender even when the DM channel has no recipient metadata.
            dm_sender = trigger.author
        return cls(settings, ctx.bot, ctx.channel, guild_id, ctx.author.id, trigger.id, trigger.created_at, prompted,
                   author_is_bot=trigger.author.bot, dm_sender=dm_sender)

    @classmethod
    async def from_scheduled_task(cls, settings, bot, *, owner_id, guild_id, channel_id, started_at, sources=None):
        scope = cls(settings, bot, None, guild_id, owner_id, None, started_at, prompted=False, author_is_bot=False)
        await scope.refresh_scheduled_destination(channel_id, sources=sources)
        return scope

    @property
    def scheduled(self):
        return self.trigger_id is None

    @property
    def can_manage_tasks(self):
        return (self.prompted and not self.scheduled and not self.author_is_bot and self.origin.type in SCHEDULED_DESTINATIONS
                and (self.origin.type == ChannelType.private) == (self.guild_id is None))

    async def refresh_scheduled_destination(self, channel_id, *, sources=None):
        if not self.scheduled or (self.origin is not None and self.origin.id != channel_id):
            raise unavailable()
        cached_guild = self.bot.get_guild(self.guild_id) if self.guild_id is not None else None
        if not self.bot.is_ready() or (cached_guild is not None and cached_guild.unavailable):
            raise DiscordReadError("DISCORD_UNAVAILABLE", "Discord is temporarily unavailable for this task.")
        guild = self.guild
        if self.guild_id is not None and (guild is None or not self.bot.intents.members):
            raise unavailable()
        channel = await self.request("task_destination", self.bot.fetch_channel, channel_id)
        if (channel.id != channel_id or channel.type not in SCHEDULED_DESTINATIONS
                or getattr(getattr(channel, "guild", None), "id", None) != self.guild_id
                or (channel.type == ChannelType.private) != (guild is None)):
            raise unavailable()

        self.origin = channel
        self.scheduled_channels = {channel_id: channel}
        try:
            if guild is not None:
                bot = await self.request("task_bot_member", guild.fetch_member, self.bot.user.id)
                owner = await self.request("task_owner", guild.fetch_member, self.user_id)
                self.scheduled_members = (bot, owner)
                if channel.type in THREAD_TYPES:
                    parent = await self.request("task_thread_parent", self.bot.fetch_channel, channel.parent_id)
                    if parent.id != channel.parent_id or getattr(getattr(parent, "guild", None), "id", None) != guild.id:
                        raise unavailable()
                    self.scheduled_channels[parent.id] = parent
            if self.sources or self.retrieved_data:
                await self.verify_sources()
            else:
                await self.verify_origin()
            self.require_scheduled_posting()
            if sources:
                await self.restore_sources(sources)
        finally:
            # Retrieval uses the same live gateway state as conversation between explicit remote checks.
            self.scheduled_channels.clear()
            self.scheduled_members = ()

    def require_scheduled_posting(self):
        if self.guild_id is not None:
            principals = self.principals(self.guild) if self.guild else ()
            if not principals:
                raise unavailable()
            channel = self.cached_channel(self.origin.id)
            if channel is None:
                raise unavailable()
            permissions = channel.permissions_for(principals[0])
            if channel.type in THREAD_TYPES:
                if channel.archived or not permissions.send_messages_in_threads:
                    raise unavailable()
            elif not permissions.send_messages:
                raise unavailable()

    @property
    def dm_participant(self):
        recipient = getattr(self.origin, "recipient", None)
        return self.dm_sender if recipient is None else recipient

    @property
    def enabled(self):
        return self.settings.enabled and (self.prompted or self.scheduled)

    @property
    def guild(self):
        if self.guild_id is None or not self.bot.is_ready() or not self.bot.intents.guilds:
            return None
        guild = self.bot.get_guild(self.guild_id)
        return guild if guild is not None and not guild.unavailable else None

    @property
    def remaining_requests(self):
        return max(0, self.settings.max_api_requests - sum(self.discord_requests.values()))

    @property
    def remaining_messages(self):
        return max(0, self.settings.max_messages - self.returned_messages)

    @property
    def result_limit(self):
        return min(self.settings.result_bytes, self.settings.total_result_bytes - self.returned_bytes)

    def page(self, key, rows, limit):
        items = []
        room = self.result_limit - 512  # Leave space for the envelope and pagination.
        for row in rows[:limit]:
            room -= len(dumps(row)) + 2
            if room < 0:
                if not items:
                    raise DiscordReadError("RETRIEVAL_LIMIT", "A Discord result does not fit in the remaining output budget.")
                break
            items.append(row)
        return {key: items, "returned_count": len(items), "truncated": len(items) < len(rows)}

    def cutoff(self, channel_id):
        if self.scheduled:
            return time_snowflake(self.trigger_time)
        # Across channels, exclude the triggering millisecond as worker IDs need not be ordered.
        return self.trigger_id if channel_id == self.origin.id else self.trigger_id & ~((1 << 22) - 1)

    async def request(self, operation, call, *args, **kwargs):
        if not self.remaining_requests:
            raise DiscordReadError("RETRIEVAL_LIMIT", "The Discord request allowance has been used.")
        self.discord_requests[operation] += 1
        try:
            return await wait_for(call(*args, **kwargs), timeout=10)
        except (RateLimited, HTTPException) as error:
            status = getattr(error, "status", 429)
            self.outcomes[f"http_{status}"] += 1
            if status == 429:
                raise DiscordReadError("RATE_LIMITED", "Discord is rate limiting this request.") from None
            if status in (403, 404) and operation != "search":
                raise unavailable() from None
            if operation == "search" and status in (400, 401, 403, 404, 405, 501):
                raise DiscordReadError("SEARCH_UNAVAILABLE", "Discord message search is unavailable for this request.") from None
            raise DiscordReadError("DISCORD_API_ERROR", "The Discord request could not complete.") from None
        except TimeoutError:
            self.outcomes["request_timeout"] += 1
            raise DiscordReadError("DISCORD_TIMEOUT", "The Discord request timed out.") from None
        except ClientException:
            raise unavailable() from None

    def cached_channel(self, channel_id):
        if self.guild_id is None:
            return self.origin if channel_id == self.origin.id else None
        guild = self.guild
        return (self.scheduled_channels.get(channel_id) or guild.get_channel_or_thread(channel_id)) if guild else None

    def current_channel(self, channel_id):
        return self.cached_channel(channel_id) or self.archives.get(channel_id)

    def principals(self, guild):
        bot_id = getattr(self.bot.user, "id", None)
        if not bot_id or not self.bot.intents.members:
            return ()
        if self.scheduled_members:
            bot, requester = self.scheduled_members
        else:
            bot, requester = guild.get_member(bot_id), guild.get_member(self.user_id)
        if (bot is None or requester is None or not bot.bot or requester.bot != self.author_is_bot
                or bot.id != bot_id or requester.id != self.user_id
                or bot.guild.id != guild.id or requester.guild.id != guild.id):
            return ()
        return bot, requester

    def permission_channel(self, channel):
        if channel.type in THREAD_TYPES:
            return self.cached_channel(channel.parent_id)
        return channel

    @staticmethod
    def audience_has(guild, channel, permissions):
        # The SDK's public overwrites property includes overwrites for uncached members.
        # Resolve raw history/connect grants even when @everyone is denied channel view.
        default = guild.default_role
        if default is None:
            return False
        base = default.permissions
        for target, overwrite in channel.overwrites.items():
            allow, deny = overwrite.pair()
            if target.id == guild.id:
                base.handle_overwrite(allow.value, deny.value)
            elif any(getattr(deny, name) for name in permissions):
                return False
        return all(getattr(base, name) for name in permissions)

    def globally_readable(self, channel, *, history=False):
        if self.guild_id is None or channel.type == ChannelType.private_thread:
            return False
        parent = self.permission_channel(channel)
        if parent is None or parent.is_nsfw():
            return False
        required = ["view_channel"]
        if history:
            required.append("read_message_history")
        if channel.type in VOICE_TYPES:
            required.append("connect")
        return self.audience_has(self.guild, parent, required)

    def authorized(self, channel, *, history=False, check_private_members=True):
        if channel is None:
            return False
        if self.guild_id is None:
            participant = self.dm_participant
            return (channel is self.origin and channel.type == ChannelType.private
                    and getattr(participant, "id", None) == self.user_id and participant.bot == self.author_is_bot)
        guild = self.guild
        if (guild is None or getattr(getattr(channel, "guild", None), "id", None) != guild.id
                or channel.type not in GUILD_CHANNEL_TYPES):
            return False

        same_channel = channel.id == self.origin.id
        if channel.type == ChannelType.private_thread and not same_channel:
            return False
        try:
            parent = self.permission_channel(channel)
            if parent is None or parent.guild.id != guild.id or guild.default_role is None:
                return False
            principals = self.principals(guild)
            if not principals:
                return False
            required = ["read_message_history"] if history else []
            if channel.type in VOICE_TYPES:
                required.append("connect")

            for member in principals:
                permissions = channel.permissions_for(member)
                if not permissions.view_channel or not all(getattr(permissions, name) for name in required):
                    return False
                if (check_private_members and channel.type == ChannelType.private_thread
                        and not permissions.manage_threads and member.id not in self.private_members):
                    return False

            if same_channel:
                return not required or self.audience_has(guild, parent, required)
            return self.globally_readable(channel, history=history)
        except (AttributeError, TypeError, ClientException):
            # Missing parent, permissions, or principals must never grant access.
            return False

    async def verify_origin(self):
        origin = self.cached_channel(self.origin.id)
        self.private_members.clear()
        if not self.authorized(origin, check_private_members=False):
            raise unavailable()
        if origin.type == ChannelType.private_thread:
            for principal in self.principals(self.guild):
                if not origin.permissions_for(principal).manage_threads:
                    member = await self.request("thread_membership", origin.fetch_member, principal.id)
                    if member.id != principal.id or member.thread_id != origin.id:
                        raise unavailable()
                    self.private_members.add(member.id)
        if not self.authorized(self.cached_channel(origin.id)):
            raise unavailable()

    async def fetch_archive(self, channel_id):
        guild = self.guild
        if guild is None:
            raise unavailable()
        known = self.bot.get_channel(channel_id)
        if known is not None and getattr(getattr(known, "guild", None), "id", None) != guild.id:
            raise unavailable()
        # Fetch only metadata for a directly identified, uncached channel. The SDK checks the guild ID.
        channel = await self.request("channel_metadata", guild.fetch_channel, channel_id)
        if not self.authorized(channel) or channel.type not in THREAD_TYPES or not channel.archived:
            raise unavailable()
        self.archives[channel_id] = channel
        return channel

    async def require_channel(self, channel_id=None, *, history=False):
        channel_id = channel_id if channel_id is not None else self.origin.id
        channel = self.cached_channel(channel_id)
        if channel is None and self.guild_id is not None and channel_id != self.origin.id:
            channel = await self.fetch_archive(channel_id)
        if not self.authorized(channel, history=history):
            raise unavailable()
        if history and channel.type not in MESSAGE_TYPES and channel.type != ChannelType.private:
            raise DiscordReadError("UNSUPPORTED_CHANNEL_TYPE", "This channel does not have a message timeline.")
        return channel

    def note_channel(self, channel, *, history=False, public_audience=False):
        self.sources[channel.id] = history or self.sources.get(channel.id, False)
        if public_audience:
            self.public_audience_sources.add(channel.id)

    async def restore_sources(self, sources):
        # A saved observation may still depend on any of the channels read to produce it.
        if sources and not self.enabled:
            raise unavailable()
        for channel_id, history in sources.items():
            channel = await self.require_channel(channel_id, history=history)
            self.note_channel(channel, history=history)

    def recheck_channel(self, channel, *, history=False):
        current = self.current_channel(channel.id)
        if not self.authorized(current, history=history):
            raise unavailable()
        return current

    async def verify_sources(self):
        if not self.sources and not self.retrieved_data:
            return
        for channel_id in self.sources:
            if channel_id in self.archives and self.cached_channel(channel_id) is None:
                await self.fetch_archive(channel_id)
        await self.verify_origin()
        for channel_id, history in self.sources.items():
            channel = self.current_channel(channel_id)
            if (not self.authorized(channel, history=history)
                    or (channel_id in self.public_audience_sources and not self.globally_readable(channel, history=history))):
                raise unavailable()

    def summary(self):
        return {"api_requests": dict(self.discord_requests), "outcomes": dict(self.outcomes),
                "messages": self.returned_messages, "result_bytes": self.returned_bytes,
                "attachment_attempts": self.attachment_attempts, "attachment_bytes": self.attachment_bytes,
                "retrieved_data": self.retrieved_data}
