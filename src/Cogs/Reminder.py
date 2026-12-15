from asyncio import CancelledError
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from dateparser import parse
from datetime import datetime, timedelta, timezone
from discord import AllowedMentions, DMChannel, Object, TextChannel, Thread
from discord.ext.commands import Cog, errors, hybrid_command
from discord.ext.tasks import loop
from logging import getLogger
from mysql.connector import Error
from mysql.connector.errorcode import ER_BAD_FIELD_ERROR
from re import fullmatch, match
from zoneinfo import ZoneInfo

import src.help_messages as hlp
from src.LLM.discord_access import DiscordInvocation, DiscordReadError, DiscordReadSettings
from src.utils import get_cursor


DELIMETER = '/'
DEFAULT_TZ = "America/Detroit"
DEFAULT_REMIND_LIMIT = 50
DEFAULT_LIST_LIMIT = 10
MAX_ID = (1 << 64) - 1
PENDING = "owner_id = %s AND guild_id = %s AND channel_id = %s AND remind_at_utc > UTC_TIMESTAMP(6)"
DELIVERY_FIELDS = "id, guild_id, channel_id, author_id, remind_at_utc, message"
OWNED_FIELDS = DELIVERY_FIELDS + ", owner_id, created_at_utc, updated_at_utc"
logger = getLogger("discord.karn.reminders")


class ReminderOperationError(Exception):
    def __init__(self, code, message, *, uncertain=False):
        super().__init__(message)
        self.code = code
        self.uncertain = uncertain


class ReminderTimeError(ReminderOperationError, ValueError):
    def __init__(self, message):
        super().__init__("INVALID_REMINDER_TIME", message)


def missing_reminder():
    return ReminderOperationError("REMINDER_NOT_FOUND", "No matching pending reminder is available in this conversation.")


def reminder_id(value):
    if not isinstance(value, str) or not fullmatch(r"[0-9]{1,20}", value) or not 1 <= int(value) <= MAX_ID:
        raise ReminderOperationError("INVALID_REMINDER_ID", "Supply a valid reminder or channel ID.")
    return int(value)


def as_utc(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if value is not None:
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


@dataclass
class Reminder:
    id: int
    guild_id: int
    channel_id: int
    author_id: int
    remind_at_utc: datetime
    message: str
    owner_id: int | None = None
    created_at_utc: str | datetime | None = None
    updated_at_utc: datetime | None = None


class Reminders(Cog):
    def __init__(self, bot, conn):
        self.bot = bot
        self.conn = conn

        try:
            self.initialize()
        except Exception:
            self.conn.close()
            raise
        self.dispatch_due.start()

    def initialize(self):
        with self.cursor() as cursor:
            # Existing runtime accounts only need ALTER through the separate migration.
            cursor.execute("SHOW TABLES LIKE 'Reminders'")
            if cursor.fetchone() is None:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS Reminders (
                        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                        guild_id BIGINT UNSIGNED NOT NULL,
                        channel_id BIGINT UNSIGNED NOT NULL,
                        author_id BIGINT UNSIGNED NOT NULL,
                        owner_id BIGINT UNSIGNED DEFAULT NULL,
                        remind_at_utc DATETIME(6) NOT NULL,
                        message TEXT NOT NULL,
                        created_at_utc TEXT NOT NULL,
                        updated_at_utc DATETIME(6) DEFAULT NULL,
                        PRIMARY KEY (id),
                        INDEX idx_remind_at (remind_at_utc),
                        INDEX idx_reminder_owner_destination (owner_id, guild_id, channel_id, remind_at_utc)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;""")
            try:
                cursor.execute("SELECT owner_id, updated_at_utc FROM Reminders LIMIT 0")
                cursor.fetchall()
            except Error as error:
                if error.errno != ER_BAD_FIELD_ERROR:
                    raise
                logger.warning("Reminder ownership requires migration 007_reminder_ownership.sql")

    async def cog_unload(self):
        task = self.dispatch_due.get_task()
        self.dispatch_due.cancel()
        try:
            if task is not None:
                with suppress(CancelledError):
                    await task
        finally:
            self.conn.close()

    @contextmanager
    def cursor(self, *, write=False):
        committing = committed = False
        try:
            with get_cursor(self.conn, dictionary=True) as cursor:
                yield cursor
            committing = write
            self.conn.commit()
            committed = True
        except (Error, OSError) as error:
            if committing:
                raise ReminderOperationError("REMINDER_WRITE_UNCERTAIN", "The database could not confirm the reminder change.",
                                             uncertain=True) from None
            if getattr(error, "errno", None) == ER_BAD_FIELD_ERROR:
                raise ReminderOperationError("REMINDER_SCHEMA_REQUIRED", "Reminder ownership requires migration 007.") from None
            raise ReminderOperationError("REMINDER_STORAGE_ERROR", "The reminder database could not complete the request.") from None
        finally:
            if not committed:
                with suppress(Error, OSError):
                    self.conn.rollback()

    # PLACEHOLDER
    def get_guild_tz(self, guild):
        return DEFAULT_TZ

    def parse_when(self, when_text, tz_name):
        tz = ZoneInfo(tz_name)
        now_local = datetime.now(tz)

        dt = parse(
                when_text,
                settings={"RELATIVE_BASE": now_local, "PREFER_DATES_FROM": "future", "RETURN_AS_TIMEZONE_AWARE": True, "TIMEZONE": tz_name})

        if dt is None:
            return None

        return dt.astimezone(timezone.utc)

    def rescheduled_time(self, current, when, shift_seconds, tz_name):
        if when is None and shift_seconds is None:
            return current
        tz = ZoneInfo(tz_name)
        local = current.astimezone(tz)
        try:
            if shift_seconds is not None:
                scheduled = current + timedelta(seconds=shift_seconds)
            elif fullmatch(r"\d{4}-\d{2}-\d{2}", when):
                day = datetime.fromisoformat(when)
                scheduled = local.replace(year=day.year, month=day.month, day=day.day).astimezone(timezone.utc)
                if scheduled.astimezone(tz).time() != local.time():
                    scheduled = None
            elif fullmatch(r"\d{1,2}:\d{2}", when):
                hour, minute = map(int, when.split(":"))
                scheduled = local.replace(hour=hour, minute=minute, second=0, microsecond=0).astimezone(timezone.utc)
                if (scheduled.astimezone(tz).hour, scheduled.astimezone(tz).minute) != (hour, minute):
                    scheduled = None
            else:
                scheduled = self.parse_when(when, tz_name)
        except (ValueError, OverflowError):
            scheduled = None
        if scheduled is None or scheduled.year < 1000:
            raise ReminderTimeError("I couldn't understand that scheduled time.")
        if scheduled <= datetime.now(timezone.utc):
            raise ReminderTimeError("That time is in the past. Which is bold, but not useful.")
        return scheduled

    def insert_reminder(self, guild_id, channel_id, author_id, owner_id, remind_at_utc, message):
        with self.cursor(write=True) as cursor:
            cursor.execute("INSERT INTO Reminders "
                           "(guild_id, channel_id, author_id, owner_id, remind_at_utc, message, created_at_utc) "
                           "VALUES (%s, %s, %s, %s, %s, %s, UTC_TIMESTAMP(6))",
                           (guild_id, channel_id, author_id, owner_id, remind_at_utc, message))
            return cursor.lastrowid

    def fetch_due(self, limit=DEFAULT_REMIND_LIMIT):
        with self.cursor() as cursor:
            cursor.execute(f"SELECT {DELIVERY_FIELDS} FROM Reminders WHERE remind_at_utc <= UTC_TIMESTAMP(6) "
                           "ORDER BY remind_at_utc, id LIMIT %s", (limit,))
            return [Reminder(**row) for row in cursor.fetchall()]

    def delete_reminder(self, reminder_id, scheduled_at):
        # Completing an old dispatch must leave a concurrently rescheduled occurrence pending.
        with self.cursor(write=True) as cursor:
            cursor.execute("DELETE FROM Reminders WHERE id = %s AND remind_at_utc = %s", (reminder_id, scheduled_at))

    @loop(seconds=10)
    async def dispatch_due(self):
        try:
            due = self.fetch_due()
        except ReminderOperationError as error:
            logger.warning("Reminder dispatch lookup outcome=%s", error.code)
            return

        for reminder in due:
            try:
                channel = self.bot.get_channel(reminder.channel_id) or await self.bot.fetch_channel(reminder.channel_id)
                if reminder.guild_id:
                    valid = isinstance(channel, (TextChannel, Thread)) and channel.guild.id == reminder.guild_id
                else:
                    valid = isinstance(channel, DMChannel) and getattr(channel.recipient, "id", None) == reminder.author_id
                if not valid:
                    logger.warning("Reminder delivery id=%s outcome=destination_unavailable", reminder.id)
                    continue

                author_mention = f"<@{reminder.author_id}>"
                await channel.send(f"Reminder for {author_mention}:\n{reminder.message}",
                                   allowed_mentions=AllowedMentions(everyone=False, roles=False,
                                                                    users=[Object(id=reminder.author_id)],
                                                                    replied_user=False))
            except Exception as error:
                logger.warning("Reminder delivery id=%s outcome=%s", reminder.id, type(error).__name__)
            finally:
                try:
                    self.delete_reminder(reminder.id, reminder.remind_at_utc)
                except ReminderOperationError as error:
                    logger.warning("Reminder dispatch cleanup id=%s outcome=%s", reminder.id, error.code)

    @dispatch_due.before_loop
    async def before_dispatch(self):
        await self.bot.wait_until_ready()

    def fetch_upcoming_for_user(self, owner_id, guild_id, channel_id, *, after=None, before=None, query=None,
                                limit=DEFAULT_LIST_LIMIT, offset=0):
        where = [PENDING]
        args = [owner_id, guild_id, channel_id]
        if after is not None:
            where.append("remind_at_utc >= %s")
            args.append(after)
        if before is not None:
            where.append("remind_at_utc < %s")
            args.append(before)
        if query is not None:
            where.append("message LIKE %s ESCAPE '!'")
            args.append("%" + query.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%")
        with self.cursor() as cursor:
            cursor.execute(f"SELECT {OWNED_FIELDS} FROM Reminders WHERE " + " AND ".join(where)
                           + " ORDER BY remind_at_utc, id LIMIT %s OFFSET %s", (*args, limit, offset))
            return [Reminder(**row) for row in cursor.fetchall()]

    @staticmethod
    def pending_reminder(cursor, identifier, destination, *, lock=False):
        cursor.execute(f"SELECT {OWNED_FIELDS} FROM Reminders WHERE id = %s AND {PENDING}" + (" FOR UPDATE" if lock else ""),
                       (identifier, *destination))
        row = cursor.fetchone()
        if row is None:
            raise missing_reminder()
        return Reminder(**row)

    def get_pending(self, identifier, destination):
        with self.cursor() as cursor:
            return self.pending_reminder(cursor, identifier, destination)

    def update_pending(self, identifier, destination, *, when, shift_seconds, message, tz_name):
        if when is None and shift_seconds is None and message is None:
            raise ReminderOperationError("INVALID_REMINDER_UPDATE", "Supply a new time, an adjustment, or replacement text.")
        if when is not None and shift_seconds is not None:
            raise ReminderOperationError("INVALID_REMINDER_UPDATE", "Supply either a new time or an adjustment.")
        with self.cursor(write=True) as cursor:
            row = self.pending_reminder(cursor, identifier, destination, lock=True)
            current = as_utc(row.remind_at_utc)
            schedule = self.rescheduled_time(current, when, shift_seconds, tz_name)
            message = row.message if message is None else message
            if schedule == current and message == row.message:
                return row, False
            changed_at = datetime.now(timezone.utc)
            cursor.execute("UPDATE Reminders SET remind_at_utc = %s, message = %s, updated_at_utc = %s "
                           f"WHERE id = %s AND {PENDING}", (schedule, message, changed_at, identifier, *destination))
            if not cursor.rowcount:
                raise missing_reminder()
            return replace(row, remind_at_utc=schedule, message=message, updated_at_utc=changed_at), True

    def cancel_pending(self, identifier, destination):
        with self.cursor(write=True) as cursor:
            cursor.execute(f"DELETE FROM Reminders WHERE id = %s AND {PENDING}", (identifier, *destination))
            if not cursor.rowcount:
                raise missing_reminder()

    @hybrid_command(help=hlp.REMIND_FULL.format(delimeter=DELIMETER),
                    brief="Sets a reminder for a given time",
                    aliases=["remindme", "reminder"])
    async def remind(self, ctx, *, args):
        if DELIMETER not in args:
            if "list" in args.lower():
                return await self.remind_list(ctx)

            return await ctx.send(f"You must include a time to remind and a message to remind with, separated by the `{DELIMETER}` character.\n"
                                  f"Example: `$remind tomorrow at noon {DELIMETER} watch fishtank`\n\n"
                                  "Please use `$help remind` for more information.")

        when_text, message = [i.strip() for i in args.split(DELIMETER, 1)]
        
        if not when_text or not message:
            return await ctx.send("You must provide both a time and a message: `$remind <when> DELIMETER <message>`\n\n"
                                  "Please use `$help remind` for more information")

        scope = DiscordInvocation.from_context(DiscordReadSettings(), ctx, ctx.message, prompted=True)
        try:
            _, confirmation = self.create_reminder(scope, when_text, message)
        except ReminderOperationError as error:
            return await ctx.send(str(error))

        await ctx.send(confirmation)

    def create_reminder(self, scope, when_text, message):
        if scope is None or scope.author_is_bot or (scope.guild_id is None and not scope.authorized(scope.origin)):
            raise ReminderOperationError("REMINDER_ACCESS_DENIED", "Reminders are unavailable in this conversation.")

        # Add "today" if user only specified a time
        if match(r"^\s*\d{1,2}:\d{2}\s*$", when_text):
            when_text = f"today {when_text}"

        tz_name = self.get_guild_tz(scope.guild)

        if (remind_at_utc := self.parse_when(when_text, tz_name)) is None:
            raise ReminderTimeError("I couldn't understand that time.\n"
                                    "Try things like:\n"
                                    "* in 45 minutes\n"
                                    "* tomorrow at 9am\n"
                                    "* next friday at 5pm\n"
                                    "* 2026-01-15 14:30")

        if remind_at_utc <= datetime.now(timezone.utc):
            raise ReminderTimeError("That time is in the past. Which is bold, but not useful.")

        try:
            r_id = self.insert_reminder(
                    guild_id=scope.guild_id or 0,
                    channel_id=scope.origin.id,
                    author_id=scope.user_id,
                    owner_id=scope.user_id,
                    remind_at_utc=remind_at_utc,
                    message=message)
        except ReminderOperationError as error:
            logger.warning("Reminder creation outcome=%s", error.code)
            raise
        logger.info("Reminder creation id=%s outcome=created", r_id)

        local = remind_at_utc.astimezone(ZoneInfo(tz_name))

        return r_id, f"Reminder #{r_id} set for **{local:%a, %b %d %Y %I:%M %p} ({tz_name})**"

    @remind.error
    async def remind_error(self, ctx, error):
        if isinstance(error, errors.MissingRequiredArgument):
            await ctx.send(f"Usage: `$remind <when> {DELIMETER} <message>` or `$remind list`\n"
                           "Please use `$help remind` for more information.")
            error.handled = True

    async def remind_list(self, ctx, limit=DEFAULT_LIST_LIMIT):
        tz_name = self.get_guild_tz(ctx.guild)
        tz = ZoneInfo(tz_name)

        scope = DiscordInvocation.from_context(DiscordReadSettings(), ctx, ctx.message, prompted=True)
        try:
            if scope is None:
                raise DiscordReadError("RESOURCE_UNAVAILABLE", "Reminders are unavailable in this conversation.")
            await scope.verify_origin()
            rows = self.fetch_upcoming_for_user(scope.user_id, scope.guild_id or 0, scope.origin.id, limit=limit)
        except (ReminderOperationError, DiscordReadError) as error:
            logger.info("Reminder listing outcome=%s", error.code)
            return await ctx.send(str(error))
        if not rows:
            return await ctx.send("You dont have any upcoming reminders here.")

        lines = []

        for row in rows:
            remind_local = as_utc(row.remind_at_utc).astimezone(tz)
            msg = row.message.replace('\n', ' ')

            if len(msg) > 60:
                msg = msg[:57] + "..."

            destination = f"<#{row.channel_id}> • " if ctx.guild else ""
            lines.append(f"**#{row.id}** • {remind_local:%b %d %Y %I:%M %p} • {destination}{msg}")
        
        await ctx.send("**Your upcoming reminders:**\n" + '\n'.join(lines), allowed_mentions=AllowedMentions.none())

