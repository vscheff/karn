from base64 import b64encode
from datetime import datetime, timezone
from io import BytesIO
from json import dumps
from pathlib import PurePosixPath
from re import fullmatch
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession
from discord import ChannelType, Object
from discord.utils import parse_time, time_snowflake
from openai import APIError
from PIL import Image
from yarl import URL

from src.LLM.discord_access import DiscordReadError, MESSAGE_TYPES, unavailable
from src.LLM.discord_search import MAX_SEARCH_CHANNELS, MAX_SEARCH_OFFSET, MAX_SEARCH_RESULTS, search_page
from src.LLM.native_tools import DISCORD_ATTACHMENT_HOSTS, INPUT_FILE_TYPES, MAX_INPUT_FILE_BYTES, MAX_INPUT_FILES, file_name
from src.LLM.response_text import public_url


DEFAULT_HISTORY_LIMIT = 25
MAX_HISTORY_LIMIT = 100
MAX_PINS_LIMIT = 50
IMAGE_FILE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
TEXT_FILE_TYPES = {".txt", ".csv", ".tsv", ".md", ".json", ".xml", ".html", ".yml", ".yaml",
                   ".py", ".js", ".ts", ".cs", ".sql", ".c", ".cpp", ".h", ".java", ".rs", ".go", ".sh"}
DOCUMENT_FILE_TYPES = INPUT_FILE_TYPES - TEXT_FILE_TYPES
MESSAGE_LINK = r"https://(?:(?:canary|ptb)\.)?(?:discord\.com|discordapp\.com)/channels/(\d{1,20}|@me)/(\d{1,20})/(\d{1,20})/?"


def snowflake(value):
    if type(value) is int and 0 < value < 1 << 64:
        return value
    if isinstance(value, str) and fullmatch(r"[0-9]{1,20}", value) and 0 < int(value) < 1 << 64:
        return int(value)
    raise DiscordReadError("INVALID_ARGUMENT", "Discord IDs must be positive snowflake IDs.")


def message_target(scope, channel_id, message_id, message_link=None):
    if message_link:
        if channel_id is not None or message_id is not None:
            raise DiscordReadError("INVALID_ARGUMENT", "Supply a message link or IDs.")
        match = fullmatch(MESSAGE_LINK, message_link)
        if not match:
            raise DiscordReadError("INVALID_ARGUMENT", "Supply a Discord message link.")
        guild, channel_id, message_id = match.groups()
        if guild != (str(scope.guild_id) if scope.guild_id is not None else "@me"):
            raise unavailable()
    else:
        if message_id is None:
            raise DiscordReadError("INVALID_ARGUMENT", "Supply a message ID or Discord message link.")
        channel_id = channel_id if channel_id is not None else scope.origin.id

    channel_id, message_id = snowflake(channel_id), snowflake(message_id)
    if message_id >= scope.cutoff(channel_id):
        raise unavailable()
    return channel_id, message_id


def message_limit(scope, limit, maximum):
    if not scope.remaining_messages:
        raise DiscordReadError("RETRIEVAL_LIMIT", "The historical message allowance has been used.")
    return min(limit or DEFAULT_HISTORY_LIMIT, maximum, scope.remaining_messages)


def jump_url(scope, channel_id, message_id):
    return f"https://discord.com/channels/{scope.guild_id if scope.guild_id is not None else '@me'}/{channel_id}/{message_id}"


def attachment_metadata(attachment_id, name, size, mime_type, width, height):
    return {"id": str(attachment_id), "filename": name[:240], "size": size, "content_type": mime_type,
            "width": width, "height": height}


def message_record(scope, channel_id, message_id, author_id, author_name, content, created_at, edited_at, attachments, reply_to):
    return {"id": str(message_id), "channel_id": str(channel_id), "author_id": str(author_id),
            "author_display_name": author_name[:100], "created_at": created_at.isoformat(),
            "edited_at": edited_at.isoformat() if edited_at else None, "content": content[:2000],
            "content_truncated": len(content) > 2000, "reply_to_message_id": str(reply_to) if reply_to else None,
            "content_may_be_redacted": scope.guild_id is not None and not scope.bot.intents.message_content,
            "attachments": attachments[:10], "attachments_truncated": len(attachments) > 10,
            "jump_url": jump_url(scope, channel_id, message_id), "triggering_request": False, "historical": True}


def valid_message(scope, channel_id, message):
    return (message.channel.id == channel_id and getattr(message.guild, "id", None) == scope.guild_id
            and 0 < message.id < scope.cutoff(channel_id)
            and (message.edited_at is None or message.edited_at <= scope.trigger_time))


def serialize_message(scope, message):
    channel_id = message.channel.id
    reference = message.reference
    reply_to = None
    if reference and reference.channel_id == channel_id and reference.message_id and reference.message_id < scope.cutoff(channel_id):
        reply_to = reference.message_id
    attachments = [attachment_metadata(a.id, a.filename, a.size, a.content_type, a.width, a.height)
                   for a in message.attachments]
    return message_record(scope, channel_id, message.id, message.author.id, message.author.display_name,
                          message.content, message.created_at, message.edited_at, attachments, reply_to)


async def collect_messages(iterator, limit):
    messages = []
    async for message in iterator:
        messages.append(message)
        if len(messages) >= limit:
            break
    return messages


async def get_message_history(session, _execution, channel_id, limit, before, after, around):
    scope = session.discord
    if sum(value is not None for value in (before, after, around)) > 1:
        raise DiscordReadError("INVALID_ARGUMENT", "Supply at most one of before, after, or around.")
    count = message_limit(scope, limit, MAX_HISTORY_LIMIT)
    channel = await scope.require_channel(snowflake(channel_id) if channel_id else None, history=True)
    cutoff = scope.cutoff(channel.id)
    value = snowflake(after or around or before) if after or around or before else cutoff
    if (after or around) and value >= cutoff:
        raise unavailable()
    direction = "after" if after else "around" if around else "before"
    cursor = Object(id=min(value, cutoff))
    fetch_count = count if around else min(count + 1, MAX_HISTORY_LIMIT)
    messages = await scope.request("history", collect_messages,
                                   channel.history(limit=fetch_count, oldest_first=bool(after), **{direction: cursor}), fetch_count)
    await scope.verify_origin()
    scope.recheck_channel(channel, history=True)
    valid = [m for m in messages if valid_message(scope, channel.id, m)
             and (direction == "around" or (m.id > cursor.id if after else m.id < cursor.id))]
    valid.sort(key=lambda m: m.id, reverse=not bool(after))
    data = scope.page("messages", [serialize_message(scope, m) for m in valid], count)
    rows = data["messages"]
    has_more = data["truncated"] or (len(messages) == fetch_count and len(valid) == len(messages))
    if around:
        # Discord's around window is a single page, not a persistent cursor.
        data.update(has_more=None, next_before=None, next_after=None)
    else:
        next_id = rows[-1]["id"] if rows and has_more else None
        data.update(has_more=has_more, next_before=None if after else next_id, next_after=next_id if after else None)
    rows.sort(key=lambda row: int(row["id"]))
    scope.note_channel(channel, history=True)
    return data


async def fetch_message(scope, channel_id, message_id):
    channel = await scope.require_channel(channel_id, history=True)
    message = await scope.request("message", channel.fetch_message, message_id)
    await scope.verify_origin()
    scope.recheck_channel(channel, history=True)
    if message.id != message_id or not valid_message(scope, channel.id, message):
        raise unavailable()
    return channel, message


async def get_message(session, _execution, channel_id, message_id, message_link):
    scope = session.discord
    message_limit(scope, 1, 1)
    channel, message = await fetch_message(scope, *message_target(scope, channel_id, message_id, message_link))
    scope.note_channel(channel, history=True)
    return {"message": serialize_message(scope, message)}


async def get_pinned_messages(session, _execution, channel_id, limit, before):
    scope = session.discord
    count = message_limit(scope, limit, MAX_PINS_LIMIT)
    channel = await scope.require_channel(snowflake(channel_id) if channel_id else None, history=True)
    cursor = min(snowflake(before), scope.cutoff(channel.id)) if before else scope.cutoff(channel.id)
    fetch_count = min(count + 1, MAX_PINS_LIMIT)
    messages = await scope.request("pins", collect_messages,
                                   channel.pins(limit=fetch_count, before=Object(id=cursor)), fetch_count)
    await scope.verify_origin()
    scope.recheck_channel(channel, history=True)
    rows = []
    for message in messages:
        pinned_at = getattr(message, "pinned_at", None)
        if valid_message(scope, channel.id, message) and pinned_at and time_snowflake(pinned_at) < cursor:
            row = serialize_message(scope, message)
            row["pinned_at"] = pinned_at.isoformat()
            rows.append(row)
    rows.sort(key=lambda row: row["pinned_at"], reverse=True)
    data = scope.page("messages", rows, count)
    has_more = data["truncated"] or len(messages) == fetch_count
    last = data["messages"][-1] if data["messages"] else None
    data.update(has_more=has_more,
                next_before=str(time_snowflake(datetime.fromisoformat(last["pinned_at"]))) if has_more and last else None)
    scope.note_channel(channel, history=True)
    return data


def search_boundary(value, *, after=False):
    if value is None:
        return None
    if value.isascii() and value.isdecimal():
        return snowflake(value)
    try:
        timestamp = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        return snowflake(time_snowflake(timestamp, high=after))
    except (ValueError, OverflowError):
        raise DiscordReadError("INVALID_ARGUMENT", "Search time bounds must be snowflakes or ISO 8601 dates.") from None


def search_record(scope, raw, channels, lower, upper, author_filter, has_attachment):
    if not isinstance(raw, dict):
        return None
    try:
        channel, identifier = snowflake(raw["channel_id"]), snowflake(raw["id"])
        if (channel not in channels or not scope.authorized(scope.current_channel(channel), history=True)
                or not lower < identifier < min(upper, scope.cutoff(channel))
                or ("guild_id" in raw and snowflake(raw["guild_id"]) != scope.guild_id)):
            return None
        author = raw["author"]
        author_id = snowflake(author["id"])
        if author_filter and author_id != author_filter:
            return None
        content, attachments = raw.get("content", ""), raw.get("attachments", [])
        if not isinstance(content, str) or not isinstance(attachments, list):
            return None
        if has_attachment is not None and bool(attachments) != has_attachment:
            return None
        date, edited = parse_time(raw["timestamp"]), parse_time(raw.get("edited_timestamp"))
        if date is None or date >= scope.trigger_time or (edited and edited > scope.trigger_time):
            return None
        author_name = (raw.get("member") or {}).get("nick") or author.get("global_name") or author["username"]
        files = [attachment_metadata(snowflake(a["id"]), a["filename"], a["size"], a.get("content_type"),
                                     a.get("width"), a.get("height")) for a in attachments[:11]]
        return message_record(scope, channel, identifier, author_id, author_name, content[:1000], date, edited, files, None) | {
            "content_truncated": len(content) > 1000}
    except (KeyError, ValueError, TypeError, AttributeError, DiscordReadError):
        return None


async def search_messages(session, _execution, query, channel_id, author_id, before, after, has_attachment,
                          attachment_extension, limit, offset):
    scope = session.discord
    guild = scope.guild
    if not scope.settings.search or guild is None or not scope.bot.intents.message_content:
        raise DiscordReadError("SEARCH_UNAVAILABLE", "Guild message search requires an enabled Message Content intent.")
    if not any((query, author_id, before, after, has_attachment is not None, attachment_extension)):
        raise DiscordReadError("INVALID_ARGUMENT", "Supply a content, author, date, or attachment filter.")
    extension = attachment_extension.lstrip('.').casefold() if attachment_extension else None
    if attachment_extension and not fullmatch(r"[a-z0-9]{1,12}", extension):
        raise DiscordReadError("INVALID_ARGUMENT", "Supply a filename extension such as csv or pdf.")
    count = message_limit(scope, limit, MAX_SEARCH_RESULTS)
    offset = offset or 0
    author = snowflake(author_id) if author_id else None
    lower = search_boundary(after, after=True) or 0
    upper = search_boundary(before) or scope.cutoff(scope.origin.id)
    if lower >= upper:
        raise DiscordReadError("INVALID_ARGUMENT", "The search time range is empty.")
    if channel_id:
        channel = await scope.require_channel(snowflake(channel_id), history=True)
        channels = {channel.id: channel}
        scope_limited = False
    else:
        candidates = [*guild.channels, *guild.threads]
        candidates.sort(key=lambda c: (c.id != scope.origin.id, c.id))
        authorized = [c for c in candidates if c.type in MESSAGE_TYPES and scope.authorized(c, history=True)]
        channels = {c.id: c for c in authorized[:MAX_SEARCH_CHANNELS]}
        scope_limited = len(authorized) > MAX_SEARCH_CHANNELS
    if not channels:
        raise unavailable()

    upper = min(upper, max(scope.cutoff(channel) for channel in channels))
    if lower >= upper:
        raise DiscordReadError("INVALID_ARGUMENT", "The search range is outside this invocation's history.")
    params = [("channel_id", str(channel)) for channel in channels]
    params.extend((("limit", str(count)), ("offset", str(offset)), ("max_id", str(upper)), ("sort_by", "timestamp")))
    if any(scope.permission_channel(c).is_nsfw() for c in channels.values()):
        # Only an age-restricted origin can pass authorization.
        params.append(("include_nsfw", "true"))
    params.extend((key, str(value)) for key, value in (("content", query), ("author_id", author), ("min_id", lower or None),
                  ("has", "file" if has_attachment is True else "-file" if has_attachment is False else None),
                  ("attachment_extension", extension)) if value is not None)
    found = await search_page(scope, session, params)
    await scope.verify_origin()
    accepted = {}
    for group in found["messages"][:MAX_SEARCH_RESULTS]:
        for raw in group[:MAX_SEARCH_RESULTS] if isinstance(group, list) else (group,):
            row = search_record(scope, raw, channels, lower, upper, author, has_attachment)
            if row:
                if extension and not any(a["filename"].casefold().endswith('.' + extension)
                                                    for a in row["attachments"]):
                    continue
                accepted[(row["channel_id"], row["id"])] = row
    rows = sorted(accepted.values(), key=lambda row: int(row["id"]), reverse=True)
    data = scope.page("messages", rows, count)
    # Never emit Discord's total_results, even when all returned records passed authorization.
    # A further page may exist after a short indexed page.
    next_offset = offset + min(count, len(data["messages"])) if data["truncated"] else offset + count
    data.update(complete=False, indexing=found.get("doing_deep_historical_index") is True,
                channel_scope_limited=scope_limited,
                next_offset=next_offset if data["messages"] and next_offset <= MAX_SEARCH_OFFSET else None)
    for row in data["messages"]:
        scope.note_channel(channels[int(row["channel_id"])], history=True)
    return data


def attachment_url(channel_id, attachment):
    url = public_url(attachment.url)
    if url:
        parts = urlsplit(url)
        segments = parts.path.split('/')
        if (parts.scheme == "https" and parts.hostname in DISCORD_ATTACHMENT_HOSTS and parts.port in (None, 443)
                and not parts.fragment and len(segments) == 5 and segments[1] == "attachments"
                and segments[2] == str(channel_id) and segments[3] == str(attachment.id)):
            return url
    raise unavailable()


async def download_attachment(scope, url, expected_size):
    try:
        async with ClientSession(auto_decompress=False, headers={"Accept-Encoding": "identity"}) as client:
            async with client.get(URL(url, encoded=True), allow_redirects=False) as response:
                if response.status == 429:
                    raise DiscordReadError("RATE_LIMITED", "Discord is rate limiting the attachment download.")
                if response.status != 200 or response.headers.get("Content-Encoding") not in (None, "identity"):
                    raise unavailable()
                if response.content_length is not None and response.content_length != expected_size:
                    raise DiscordReadError("ATTACHMENT_SIZE_CHANGED", "Discord reported a different attachment size.")
                data = bytearray()
                while chunk := await response.content.read(min(65536, expected_size - len(data) + 1)):
                    scope.attachment_bytes += len(chunk)
                    data.extend(chunk)
                    if len(data) > expected_size:
                        raise DiscordReadError("ATTACHMENT_SIZE_CHANGED", "Discord returned more data than expected.")
                if len(data) != expected_size:
                    raise unavailable()
                return bytes(data)
    except ClientError:
        raise unavailable() from None


def image_mime_type(data):
    try:
        with Image.open(BytesIO(data), formats=["PNG", "JPEG", "WEBP", "GIF"]) as image:
            if getattr(image, "is_animated", False):
                raise ValueError("Animated image")
            mime_type = Image.MIME[image.format]
            image.verify()
    except (OSError, ValueError, KeyError, Image.DecompressionBombError):
        raise DiscordReadError("UNSUPPORTED_FILE", "The attachment is not a supported static image.") from None
    return mime_type


def read_text(data):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise DiscordReadError("UNSUPPORTED_FILE", "The attachment is not UTF-8 text.") from None
    if '\0' in text:
        raise DiscordReadError("UNSUPPORTED_FILE", "The attachment is not a supported text file.")
    return text


async def read_attachment(session, execution, channel_id, message_id, attachment_id, for_analysis):
    scope = session.discord
    if scope.attachment_attempts >= scope.settings.max_attachments:
        raise DiscordReadError("RETRIEVAL_LIMIT", "The historical attachment allowance has been used.")
    channel, message = await fetch_message(scope, *message_target(scope, channel_id, message_id))
    identifier = snowflake(attachment_id)
    attachment = next((item for item in message.attachments if item.id == identifier), None)
    if attachment is None or getattr(attachment, "ephemeral", False):
        raise unavailable()
    key = (channel.id, message.id, identifier)
    if key in scope.attachments:
        raise DiscordReadError("ATTACHMENT_ALREADY_READ", "The attachment is already in this invocation's context.")
    name = file_name(attachment.filename)
    extension = PurePosixPath(name).suffix.lower()
    if extension not in IMAGE_FILE_TYPES | TEXT_FILE_TYPES | DOCUMENT_FILE_TYPES:
        raise DiscordReadError("UNSUPPORTED_FILE", "This attachment format is unsupported.")
    byte_limit = min(scope.settings.attachment_bytes, MAX_INPUT_FILE_BYTES,
                     scope.settings.total_attachment_bytes - scope.attachment_bytes)
    if type(attachment.size) is not int or not 0 < attachment.size <= byte_limit:
        raise DiscordReadError("ATTACHMENT_TOO_LARGE", "The attachment exceeds the remaining download allowance.")
    native = session.native
    if (for_analysis and (not native or not native.settings.code_interpreter or not native.remaining_calls)):
        raise DiscordReadError("INTERPRETER_UNAVAILABLE", "Code Interpreter is unavailable for this request.")
    if for_analysis or extension in DOCUMENT_FILE_TYPES:
        if not native or len(native.uploaded_files) >= MAX_INPUT_FILES:
            raise DiscordReadError("RETRIEVAL_LIMIT", "The model file upload allowance has been used.")
    url = attachment_url(channel.id, attachment)
    scope.attachment_attempts += 1
    data = await scope.request("attachment_download", download_attachment, scope, url, attachment.size)
    await scope.verify_origin()
    scope.recheck_channel(channel, history=True)
    result = {"filename": name, "size": len(data), "jump_url": jump_url(scope, channel.id, message.id),
              "attachment_id": str(identifier), "historical": True, "triggering_request": False}
    model_input = None
    if extension in IMAGE_FILE_TYPES:
        mime = image_mime_type(data)
        if not for_analysis:
            model_input = {"type": "input_image", "image_url": f"data:{mime};base64,{b64encode(data).decode('ascii')}", "detail": "low"}
    elif extension in TEXT_FILE_TYPES:
        content = read_text(data)
        # A character may occupy up to 12 escaped JSON bytes (a Unicode surrogate pair).
        budget = min(12_000, max(0, scope.result_limit - 512))
        end = min(len(content), budget)
        while len(dumps(content[:end])) > budget and end:
            end //= 2
        result.update(content=content[:end], content_truncated=end < len(content))
    if for_analysis or extension in DOCUMENT_FILE_TYPES:
        try:
            filename = f"{identifier}-{name}"
            file_id = await native.upload_file(execution.sdk, session, filename, data)
        except (APIError, ValueError):
            raise DiscordReadError("ATTACHMENT_UPLOAD_FAILED", "The model could not load the attachment.") from None
        await scope.verify_origin()
        scope.recheck_channel(channel, history=True)
        if for_analysis:
            scope.pending_interpreter_files.append(file_id)
            result["interpreter_filename"] = filename
        else:
            model_input = {"type": "input_file", "file_id": file_id}
    if model_input:
        execution.result.content = (model_input,)
        result["attached_to_model"] = True
    scope.attachments.add(key)
    scope.note_channel(channel, history=True)
    return result
