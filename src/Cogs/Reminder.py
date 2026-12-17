from asyncio import CancelledError
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from dateparser import parse
from datetime import datetime, time, timedelta, timezone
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
from src.reminder_recurrence import Recurrence, RecurrenceError, build_recurrence, command_recurrence, local_clock, \
                                    recurrence_zone, resolve_local
from src.utils import get_cursor, package_message


DELIMETER = '/'
DEFAULT_TZ = "America/Detroit"
DEFAULT_REMIND_LIMIT = 50
DEFAULT_LIST_LIMIT = 10
MAX_ID = (1 << 64) - 1
OWNED = "owner_id = %s AND guild_id = %s AND channel_id = %s"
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


def utc_now():
    return datetime.now(timezone.utc)


def parse_schedule_time(when_text, tz_name):
    tz = ZoneInfo(tz_name)
    parsed = parse(when_text, settings={"RELATIVE_BASE": datetime.now(tz), "PREFER_DATES_FROM": "future",
                                       "RETURN_AS_TIMEZONE_AWARE": True, "TIMEZONE": tz_name})
    return parsed.astimezone(timezone.utc) if parsed is not None else None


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
    recurrence_json: str | None = None

    @property
    def recurrence(self):
        return Recurrence.from_storage(self.recurrence_json) if self.recurrence_json is not None else None


class Reminders(Cog):
    has_recurrence = False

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
                        recurrence_json TEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL,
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
            self.has_recurrence = False
            try:
                cursor.execute("SELECT recurrence_json FROM Reminders LIMIT 0")
                cursor.fetchall()
                self.has_recurrence = True
            except Error as error:
                if error.errno != ER_BAD_FIELD_ERROR:
                    raise
                logger.warning("Recurring reminders require migration 008_reminder_recurrence.sql")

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

    parse_when = staticmethod(parse_schedule_time)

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

    def series_anchor(self, when, zone, *, date_clock=None):
        try:
            specified = datetime.fromisoformat(when.replace("Z", "+00:00"))
        except ValueError:
            scheduled = self.parse_when(when, zone.key)
            if scheduled is None:
                raise ReminderTimeError("I couldn't understand the first scheduled time.")
            return scheduled, scheduled.astimezone(zone).time().isoformat()
        if specified.tzinfo is not None:
            return as_utc(specified), specified.astimezone(zone).time().isoformat()
        if len(when) == 10 and date_clock is not None:
            specified = datetime.combine(specified.date(), time.fromisoformat(local_clock(date_clock)))
        return resolve_local(specified, zone), specified.time().isoformat()

    def revise_series(self, row, when, shift_seconds, options, tz_name):
        current, previous = as_utc(row.remind_at_utc), row.recurrence
        if options is None and when is None and shift_seconds is None:
            return current, previous
        now = utc_now()
        options = options or {}
        zone = recurrence_zone(options, previous, tz_name)
        frequency = options.get("frequency") or (previous.frequency if previous else None)
        if frequency == "once":
            build_recurrence(options, zone, previous=previous)
            next_at = self.rescheduled_time(current, when, shift_seconds, zone.key)
            if next_at <= now:
                next_at = previous.next_after(now, scheduled=current)
            if next_at is None:
                raise RecurrenceError("Choose a future time for the final reminder.")
            return next_at, None

        candidate, clock = None, None
        if frequency != "interval" and when is not None:
            if fullmatch(r"[0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?", when):
                clock = local_clock(when)
                if options.get("local_time") is not None and local_clock(options["local_time"]) != clock:
                    raise RecurrenceError("Choose one local time for the series.")
            else:
                date_clock = (options.get("local_time") or (previous.local_time if previous else None)
                              or current.astimezone(zone).time().isoformat())
                candidate, clock = self.series_anchor(when, zone, date_clock=date_clock)
        elif when is not None or shift_seconds is not None:
            candidate = self.rescheduled_time(current, when, shift_seconds, zone.key)
            if frequency != "interval":
                clock = candidate.astimezone(zone).time().isoformat()

        rule = build_recurrence(options, zone, previous=previous, anchor=candidate or current, clock=clock)
        if candidate is not None:
            next_at = candidate
        elif rule == previous:
            return current, previous
        elif previous and rule.same_schedule(previous):
            next_at = current if current > now else rule.next_after(now, scheduled=current)
        elif previous is None and current > now and rule.matches(current):
            next_at = current
        else:
            next_at = rule.next_after(now)
        self.validate_series_start(rule, next_at, now)
        return next_at, rule

    @staticmethod
    def validate_series_start(rule, next_at, now):
        if next_at is None or next_at <= now or not rule.permits(next_at):
            raise RecurrenceError("Choose a future occurrence within the recurrence's end date.")
        if not rule.matches(next_at):
            raise RecurrenceError("That scheduled occurrence does not match the recurrence. Adjust the starting time or calendar rule.")

    def require_recurrence_schema(self):
        if not self.has_recurrence:
            raise ReminderOperationError("REMINDER_SCHEMA_REQUIRED", "Recurring reminders require migration 008.")

    @property
    def pending_condition(self):
        due = "remind_at_utc > UTC_TIMESTAMP(6)"
        if self.has_recurrence:
            due = f"({due} OR recurrence_json IS NOT NULL)"
        return f"{OWNED} AND {due}"

    @property
    def recurrence_field(self):
        return ", recurrence_json" if self.has_recurrence else ""

    def insert_reminder(self, guild_id, channel_id, author_id, owner_id, remind_at_utc, message, *, recurrence_json=None):
        fields = "guild_id, channel_id, author_id, owner_id, remind_at_utc, message, created_at_utc"
        values = "%s, %s, %s, %s, %s, %s, UTC_TIMESTAMP(6)"
        args = (guild_id, channel_id, author_id, owner_id, remind_at_utc, message)
        if recurrence_json is not None:
            self.require_recurrence_schema()
            fields += ", recurrence_json"
            values += ", %s"
            args += (recurrence_json,)
        with self.cursor(write=True) as cursor:
            cursor.execute(f"INSERT INTO Reminders ({fields}) VALUES ({values})", args)
            return cursor.lastrowid

    def fetch_due(self, limit=DEFAULT_REMIND_LIMIT):
        with self.cursor() as cursor:
            cursor.execute(f"SELECT {DELIVERY_FIELDS}{self.recurrence_field} FROM Reminders WHERE remind_at_utc <= UTC_TIMESTAMP(6) "
                           "ORDER BY remind_at_utc, id LIMIT %s", (limit,))
            return [Reminder(**row) for row in cursor.fetchall()]

    def delete_reminder(self, reminder_id, scheduled_at, recurrence_json=None):
        # Completing an old dispatch must leave a concurrently rescheduled occurrence pending.
        where = "id = %s AND remind_at_utc = %s"
        args = (reminder_id, scheduled_at)
        if self.has_recurrence:
            where += " AND recurrence_json <=> %s"
            args += (recurrence_json,)
        with self.cursor(write=True) as cursor:
            cursor.execute(f"DELETE FROM Reminders WHERE {where}", args)
            return cursor.rowcount == 1

    def settle_occurrence(self, reminder, rule, delivered):
        if rule is not None:
            if delivered and rule.remaining_count is not None:
                rule = replace(rule, remaining_count=rule.remaining_count - 1)
            scheduled = as_utc(reminder.remind_at_utc)
            next_at = rule.next_after(max(utc_now(), scheduled), scheduled=scheduled)
            if next_at is not None:
                with self.cursor(write=True) as cursor:
                    cursor.execute("UPDATE Reminders SET remind_at_utc = %s, recurrence_json = %s "
                                   "WHERE id = %s AND remind_at_utc = %s AND recurrence_json <=> %s",
                                   (next_at, rule.serialize(), reminder.id, reminder.remind_at_utc, reminder.recurrence_json))
                    advanced = cursor.rowcount == 1
                logger.info("Reminder series id=%s outcome=%s", reminder.id, "advanced" if advanced else "changed_during_delivery")
                return
        completed = self.delete_reminder(reminder.id, reminder.remind_at_utc, reminder.recurrence_json)
        if reminder.recurrence_json is not None:
            logger.info("Reminder series id=%s outcome=%s", reminder.id, "completed" if completed else "changed_during_delivery")

    @loop(seconds=10)
    async def dispatch_due(self):
        try:
            due = self.fetch_due()
        except ReminderOperationError as error:
            logger.warning("Reminder dispatch lookup outcome=%s", error.code)
            return

        for reminder in due:
            rule = None
            delivered = False
            try:
                rule = reminder.recurrence
                if rule is not None and not rule.permits(utc_now()):
                    continue
                channel = self.bot.get_channel(reminder.channel_id) or await self.bot.fetch_channel(reminder.channel_id)
                if reminder.guild_id:
                    valid = isinstance(channel, (TextChannel, Thread)) and channel.guild.id == reminder.guild_id
                else:
                    valid = isinstance(channel, DMChannel) and getattr(channel.recipient, "id", None) == reminder.author_id
                if not valid:
                    logger.warning("Reminder delivery id=%s outcome=destination_unavailable", reminder.id)
                    continue
                if rule is not None and not rule.permits(utc_now()):
                    continue

                author_mention = f"<@{reminder.author_id}>"
                await channel.send(f"Reminder for {author_mention}:\n{reminder.message}",
                                   allowed_mentions=AllowedMentions(everyone=False, roles=False,
                                                                    users=[Object(id=reminder.author_id)],
                                                                    replied_user=False))
                delivered = True
                logger.info("Reminder delivery id=%s outcome=delivered", reminder.id)
            except Exception as error:
                logger.warning("Reminder delivery id=%s outcome=%s", reminder.id, type(error).__name__)
            finally:
                try:
                    self.settle_occurrence(reminder, rule, delivered)
                except ReminderOperationError as error:
                    logger.warning("Reminder dispatch cleanup id=%s outcome=%s", reminder.id, error.code)

    @dispatch_due.before_loop
    async def before_dispatch(self):
        await self.bot.wait_until_ready()

    def fetch_upcoming_for_user(self, owner_id, guild_id, channel_id, *, after=None, before=None, query=None, recurring=None,
                                limit=DEFAULT_LIST_LIMIT, offset=0):
        if recurring is True and not self.has_recurrence:
            return []
        where = [self.pending_condition]
        args = [owner_id, guild_id, channel_id]
        if self.has_recurrence and recurring is not None:
            where.append("recurrence_json IS NOT NULL" if recurring else "recurrence_json IS NULL")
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
            cursor.execute(f"SELECT {OWNED_FIELDS}{self.recurrence_field} FROM Reminders WHERE " + " AND ".join(where)
                           + " ORDER BY remind_at_utc, id LIMIT %s OFFSET %s", (*args, limit, offset))
            return [Reminder(**row) for row in cursor.fetchall()]

    def pending_reminder(self, cursor, identifier, destination, *, lock=False):
        cursor.execute(f"SELECT {OWNED_FIELDS}{self.recurrence_field} FROM Reminders WHERE id = %s AND {self.pending_condition}"
                       + (" FOR UPDATE" if lock else ""),
                       (identifier, *destination))
        row = cursor.fetchone()
        if row is None:
            raise missing_reminder()
        return Reminder(**row)

    def get_pending(self, identifier, destination):
        with self.cursor() as cursor:
            return self.pending_reminder(cursor, identifier, destination)

    def update_pending(self, identifier, destination, *, when, shift_seconds, message, tz_name, recurrence=None):
        if when is None and shift_seconds is None and message is None and recurrence is None:
            raise ReminderOperationError("INVALID_REMINDER_UPDATE", "Supply a time, an adjustment, replacement text, or a recurrence change.")
        if when is not None and shift_seconds is not None:
            raise ReminderOperationError("INVALID_REMINDER_UPDATE", "Supply either a new time or an adjustment.")
        with self.cursor(write=True) as cursor:
            row = self.pending_reminder(cursor, identifier, destination, lock=True)
            current = as_utc(row.remind_at_utc)
            rule_json = row.recurrence_json
            if recurrence is not None or rule_json is not None:
                self.require_recurrence_schema()
                schedule, rule = self.revise_series(row, when, shift_seconds, recurrence, tz_name)
                rule_json = rule.serialize() if rule is not None else None
            else:
                schedule = self.rescheduled_time(current, when, shift_seconds, tz_name)
            message = row.message if message is None else message
            if schedule == current and message == row.message and rule_json == row.recurrence_json:
                return row, False
            changed_at = utc_now()
            fields = "remind_at_utc = %s, message = %s, updated_at_utc = %s"
            args = (schedule, message, changed_at)
            if rule_json != row.recurrence_json:
                fields += ", recurrence_json = %s"
                args += (rule_json,)
            cursor.execute(f"UPDATE Reminders SET {fields} WHERE id = %s AND {self.pending_condition}",
                           (*args, identifier, *destination))
            if not cursor.rowcount:
                raise missing_reminder()
            return replace(row, remind_at_utc=schedule, message=message, updated_at_utc=changed_at, recurrence_json=rule_json), True

    def cancel_pending(self, identifier, destination):
        with self.cursor(write=True) as cursor:
            cursor.execute(f"DELETE FROM Reminders WHERE id = %s AND {self.pending_condition}", (identifier, *destination))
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
            recurrence = command_recurrence(when_text.lower())
            _, confirmation = self.create_reminder(scope, None if recurrence else when_text, message, recurrence=recurrence)
        except (ReminderOperationError, RecurrenceError) as error:
            return await ctx.send(str(error))

        await ctx.send(confirmation)

    def create_reminder(self, scope, when_text, message, *, recurrence=None):
        if scope is None or scope.author_is_bot or (scope.guild_id is None and not scope.authorized(scope.origin)):
            raise ReminderOperationError("REMINDER_ACCESS_DENIED", "Reminders are unavailable in this conversation.")

        tz_name = self.get_guild_tz(scope.guild)
        rule = None
        if recurrence is None:
            remind_at_utc = self.one_time_schedule(when_text, tz_name)
        else:
            self.require_recurrence_schema()
            zone = recurrence_zone(recurrence, None, tz_name)
            tz_name = zone.key
            try:
                first, clock = (None, None)
                if when_text is not None:
                    first, clock = self.series_anchor(when_text, zone, date_clock=recurrence.get("local_time"))
                rule = build_recurrence(recurrence, zone, anchor=first, clock=clock)
                now = utc_now()
                remind_at_utc = first if first is not None else rule.next_after(now)
                self.validate_series_start(rule, remind_at_utc, now)
            except RecurrenceError as error:
                logger.info("Reminder creation outcome=%s", error.code)
                raise

        recurrence_json = rule.serialize() if rule is not None else None
        try:
            r_id = self.insert_reminder(
                    guild_id=scope.guild_id or 0,
                    channel_id=scope.origin.id,
                    author_id=scope.user_id,
                    owner_id=scope.user_id,
                    remind_at_utc=remind_at_utc,
                    message=message,
                    **({"recurrence_json": recurrence_json} if rule is not None else {}))
        except ReminderOperationError as error:
            logger.warning("Reminder creation outcome=%s", error.code)
            raise
        logger.info("Reminder creation id=%s outcome=created frequency=%s", r_id, rule.frequency if rule else "once")

        local = remind_at_utc.astimezone(ZoneInfo(tz_name))
        row = Reminder(r_id, scope.guild_id or 0, scope.origin.id, scope.user_id, remind_at_utc, message,
                       owner_id=scope.user_id, recurrence_json=recurrence_json)
        if rule is not None:
            return row, f"Recurring reminder #{r_id} starts **{local:%a, %b %d %Y %I:%M %p} ({tz_name})**."
        return row, f"Reminder #{r_id} set for **{local:%a, %b %d %Y %I:%M %p} ({tz_name})**"

    def one_time_schedule(self, when_text, tz_name):
        if when_text is None:
            raise ReminderTimeError("Supply a time for this reminder.")
        # Add "today" if user only specified a time
        if match(r"^\s*\d{1,2}:\d{2}\s*$", when_text):
            when_text = f"today {when_text}"

        if (remind_at_utc := self.parse_when(when_text, tz_name)) is None:
            raise ReminderTimeError("I couldn't understand that time.\n"
                                    "Try things like:\n"
                                    "* in 45 minutes\n"
                                    "* tomorrow at 9am\n"
                                    "* next friday at 5pm\n"
                                    "* 2026-01-15 14:30")

        if remind_at_utc <= datetime.now(timezone.utc):
            raise ReminderTimeError("That time is in the past. Which is bold, but not useful.")

        return remind_at_utc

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
            rule = row.recurrence
            zone = ZoneInfo(rule.timezone) if rule else tz
            remind_local = as_utc(row.remind_at_utc).astimezone(zone)
            msg = row.message.replace('\n', ' ')

            if len(msg) > 60:
                msg = msg[:57] + "..."

            destination = f"<#{row.channel_id}> • " if ctx.guild else ""
            recurrence = f" • {rule.frequency} series ({zone.key})" if rule else ""
            lines.append(f"**#{row.id}** • {remind_local:%b %d %Y %I:%M %p}{recurrence} • {destination}{msg}")
        
        await package_message("**Your upcoming reminders:**\n" + '\n'.join(lines), ctx, multi_send=True,
                              allowed_mentions=AllowedMentions.none())

