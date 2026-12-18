from contextlib import asynccontextmanager
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timedelta, timezone
from json import dumps, loads
from logging import getLogger
from uuid import uuid4

from mysql.connector import Error
from mysql.connector.errorcode import ER_BAD_FIELD_ERROR, ER_NO_SUCH_TABLE

from src.memory import MemoryOperationError
from src.memory_store import commit_write
from src.reminder_recurrence import DEFAULT_TZ, Recurrence, RecurrenceError, local_anchor, recurrence_zone
from src.scheduled_task_recurrence import MIN_TASK_INTERVAL_SECONDS, build_task_schedule, command_schedule, next_occurrence, \
                                          validate_interval


MAX_OBJECTIVE = 1500
MAX_CRITERIA = 1000
MAX_OBSERVATION = 2000
MAX_NOTIFICATION = 1900
MAX_OBSERVATION_SOURCES = 1024
OWNED = "owner_id = %s AND guild_id <=> %s AND channel_id = %s"
HELD = "id = %s AND claim_token = %s AND lease_expires_at > UTC_TIMESTAMP(6)"
ACTIVE_RUN = {"running", "delivering"}
EDITABLE = ACTIVE_RUN | {"pending", "paused"}
BATCH_SIZE = 16
logger = getLogger("discord.karn.scheduled")


class ScheduledTaskError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class MonitorResult:
    outcome: str
    observation: str | None = field(repr=False)
    notification: str | None = field(repr=False)

    def __post_init__(self):
        if self.outcome not in ("notify", "silent", "inconclusive"):
            raise ValueError("Unknown monitoring outcome.")
        for value, required, limit in ((self.observation, self.outcome != "inconclusive", MAX_OBSERVATION),
                                       (self.notification, self.outcome == "notify", MAX_NOTIFICATION)):
            if required and (not isinstance(value, str) or not value.strip() or len(value) > limit):
                raise ValueError("Supply a reliable observation and include a notification only for notify.")
            if not required and value is not None:
                raise ValueError("Use null for unused fields and both fields for inconclusive.")


@dataclass(frozen=True)
class ScheduledTask:
    id: int
    owner_id: int
    guild_id: int | None
    channel_id: int
    objective: str = field(repr=False)
    scheduled_at: datetime
    created_at: datetime
    version: int
    state: str
    claim_token: bytes | None
    claimed_at: datetime | None
    lease_expires_at: datetime | None
    finished_at: datetime | None
    agent_status: str | None
    outcome: str | None
    delivered_message_id: int | None
    recurrence_json: str | None = None
    anchor_at: datetime | None = None
    ends_at: datetime | None = None
    attempts_remaining: int | None = None
    attempt_started: bool = False
    started_at: datetime | None = None
    last_scheduled_at: datetime | None = None
    last_run_state: str | None = None
    state_reason: str | None = None
    notification_criteria: str | None = field(default=None, repr=False)
    stop_after_notification: bool = False
    observation: str | None = field(default=None, repr=False)
    observation_sources: str | None = field(default=None, repr=False)
    observed_at: datetime | None = None
    notified_at: datetime | None = None

    @property
    def monitoring(self):
        return self.notification_criteria is not None

    @property
    def source_channels(self):
        if not self.observation_sources:
            return {}
        return {int(key): history for key, history in loads(self.observation_sources).items()}

    def monitor_details(self, *, include_observation=False):
        data = {"notification_criteria": self.notification_criteria, "stop_after_notification": bool(self.stop_after_notification),
                "baseline_established": self.observation is not None, "last_check": self.last_run_state, "outcome": self.outcome,
                "last_check_at_utc": as_utc(self.finished_at).isoformat() if self.finished_at else None,
                "observed_at_utc": as_utc(self.observed_at).isoformat() if self.observed_at else None,
                "notified_at_utc": as_utc(self.notified_at).isoformat() if self.notified_at else None}
        if include_observation:
            data["observation"] = self.observation
        return data

    @property
    def recurring(self):
        return self.recurrence_json is not None

    @property
    def recurrence(self):
        if not self.recurring:
            return None
        rule = Recurrence.from_storage(self.recurrence_json, minimum_interval=1)
        return replace(rule, remaining_count=self.attempts_remaining)


FIELDS = ", ".join(item.name for item in fields(ScheduledTask))


def as_utc(stamp):
    return stamp.replace(tzinfo=timezone.utc)


def validate_objective(objective):
    if not objective or not objective.strip() or len(objective) > MAX_OBJECTIVE:
        raise ScheduledTaskError("invalid_objective", f"Supply an objective of 1 to {MAX_OBJECTIVE} characters.")


def validate_monitor(criteria, stop, recurring):
    if stop is not None and type(stop) is not bool:
        raise ScheduledTaskError("invalid_monitor", "Use true or false for stop_after_notification.")
    if criteria is None:
        if stop:
            raise ScheduledTaskError("invalid_monitor", "Supply notification criteria to stop after notification.")
        return
    if not recurring:
        raise ScheduledTaskError("invalid_monitor", "A monitor needs a recurring polling schedule.")
    if not isinstance(criteria, str) or not criteria.strip() or len(criteria) > MAX_CRITERIA:
        raise ScheduledTaskError("invalid_monitor", f"Supply notification criteria of 1 to {MAX_CRITERIA} characters.")


def schedule_fields(scheduled_at, anchor_at, rule):
    return {"scheduled_at": scheduled_at, "anchor_at": anchor_at, "ends_at": rule.deadline() if rule else None,
            "recurrence_json": replace(rule, remaining_count=None).serialize() if rule else None,
            "attempts_remaining": rule.remaining_count if rule else None}


def schedule_changes(task, now, minimum_interval, *, command, when, recurrence):
    if command is not None:
        when, recurrence = command_schedule(command)
    elif task.recurring and recurrence is None:
        # A structured edit to the first occurrence keeps the series unless explicitly converted to 'once'.
        recurrence = {}
    try:
        previous = task.recurrence
    except RecurrenceError:
        if command is None:
            raise
        previous = None
    anchor = as_utc(task.anchor_at) if task.anchor_at else None
    pending = as_utc(task.scheduled_at) if task.state == "pending" else None
    occurrence, anchor, rule = build_task_schedule(when, recurrence, as_utc(now), minimum_interval,
                                                  previous=previous, anchor=anchor, pending_at=pending)
    if command is None and rule == previous and (when is None or occurrence == pending):
        return {}
    return schedule_fields(occurrence, anchor, rule)


def completion_reason(task, now):
    if task.attempts_remaining == 0:
        return "attempts_exhausted"
    if task.ends_at is not None and now > task.ends_at:
        return "end_reached"
    return None


def next_slot(task, now):
    reason = completion_reason(task, now)
    if reason:
        return None, reason
    try:
        if task.anchor_at is None:
            raise RecurrenceError("The saved recurrence has no anchor.")
        occurrence = next_occurrence(task.recurrence, as_utc(task.anchor_at), as_utc(now))
    except RecurrenceError:
        return None, "invalid_recurrence"
    if occurrence is None:
        return None, "end_reached" if task.ends_at else "schedule_exhausted"
    return occurrence, None


def resume_slot(task, now, not_before, minimum_interval):
    occurrence, reason = next_slot(task, now)
    if reason == "invalid_recurrence":
        raise RecurrenceError("Edit the recurrence before resuming this task.")
    if occurrence is None:
        return None, reason
    rule = task.recurrence
    validate_interval(rule, minimum_interval)
    if not_before is not None:
        try:
            earliest, _ = local_anchor(not_before, recurrence_zone(None, rule, DEFAULT_TZ))
        except (ValueError, OverflowError):
            raise RecurrenceError("Use an ISO date or date and time for the earliest occurrence.") from None
        if earliest > occurrence:
            occurrence = next_occurrence(rule, as_utc(task.anchor_at), earliest - timedelta(microseconds=1))
            if occurrence is None:
                raise RecurrenceError("There are no eligible occurrences on or after that date.")
    return occurrence, None


async def database_now(cursor):
    await cursor.execute("SELECT UTC_TIMESTAMP(6) AS now_utc")
    return (await cursor.fetchone())["now_utc"]


async def update_task(cursor, identifier, **values):
    assignments = ", ".join(f"{name} = %s" for name in values)
    await cursor.execute(f"UPDATE ScheduledAgentTasks SET {assignments} WHERE id = %s", (*values.values(), identifier))


async def require_capacity(cursor, owner_id, limit):
    await cursor.execute("SELECT COUNT(*) AS total FROM ScheduledAgentTasks "
                         "WHERE owner_id = %s AND state IN ('pending', 'running', 'delivering')", (owner_id,))
    if (await cursor.fetchone())["total"] >= limit:
        raise ScheduledTaskError("pending_limit", f"You can have up to {limit} active scheduled tasks.")


class ScheduledTaskStore:
    def __init__(self, database):
        self.database = database

    @asynccontextmanager
    async def cursor(self, *, lock=None):
        connection = self.database.cursor() if lock is None else self.database.write_transaction(*lock)
        try:
            async with connection as (conn, cursor):
                try:
                    yield conn, cursor
                except Error as error:
                    if error.errno in (ER_NO_SUCH_TABLE, ER_BAD_FIELD_ERROR):
                        raise ScheduledTaskError("schema_required", "Scheduled tasks require migrations 009 through 011.") from None
                    raise
        except MemoryOperationError as error:
            if error.uncertain:
                raise ScheduledTaskError("write_uncertain", "The task change could not be confirmed. Check its current status.") from None
            if error.code == "MEMORY_BUSY":
                raise ScheduledTaskError("busy", "Scheduled task storage is busy.") from None
            raise ScheduledTaskError("database_error", "Scheduled task storage is unavailable.") from None

    @asynccontextmanager
    async def transaction(self, *, lock=None):
        async with self.cursor(lock=lock) as (conn, cursor):
            if lock is None:
                await conn.start_transaction(isolation_level="READ COMMITTED")
            # Closing this dedicated connection rolls back exceptions and releases its row locks.
            yield cursor
            await commit_write(conn)

    async def create(self, destination, objective, scheduled_at, limit, *, anchor_at=None, rule=None):
        task = await self.create_owned(destination, objective, scheduled_at, limit, anchor_at=anchor_at, rule=rule)
        return task.id

    async def create_owned(self, destination, objective, scheduled_at, limit, *, anchor_at=None, rule=None,
                           notification_criteria=None, stop_after_notification=None):
        validate_objective(objective)
        validate_monitor(notification_criteria, stop_after_notification, rule is not None)
        owner_id, guild_id, channel_id = destination
        async with self.transaction(lock=("scheduled-task-owner", owner_id)) as cursor:
            await require_capacity(cursor, owner_id, limit)
            schedule = schedule_fields(scheduled_at, anchor_at, rule)
            await cursor.execute("INSERT INTO ScheduledAgentTasks (owner_id, guild_id, channel_id, objective, created_at, "
                                 "notification_criteria, stop_after_notification, "
                                 f"{', '.join(schedule)}) VALUES (%s, %s, %s, %s, UTC_TIMESTAMP(6), %s, %s, %s, %s, %s, %s, %s)",
                                 (owner_id, guild_id, channel_id, objective, notification_criteria, bool(stop_after_notification),
                                  *schedule.values()))
            await cursor.execute(f"SELECT {FIELDS} FROM ScheduledAgentTasks WHERE id = %s", (cursor.lastrowid,))
            return ScheduledTask(**(await cursor.fetchone()))

    async def list_owned(self, destination, *, limit=10, current_first=False, before_id=None):
        sort_keys = ("state IN ('pending', 'running', 'delivering', 'paused')", "id") if current_first else ("id",)
        where = OWNED
        params = list(destination)
        if before_id is not None:
            # The first history row can have a higher ID than the last active or paused task.
            key = ", ".join(sort_keys)
            where += f" AND ({key}) < (SELECT {key} FROM ScheduledAgentTasks WHERE id = %s AND {OWNED})"
            params.extend((before_id, *destination))
        order_by = ", ".join(f"{key} DESC" for key in sort_keys)
        async with self.cursor() as (_, cursor):
            await cursor.execute(f"SELECT {FIELDS} FROM ScheduledAgentTasks WHERE {where} ORDER BY {order_by} LIMIT %s",
                                 (*params, limit))
            return [ScheduledTask(**row) for row in await cursor.fetchall()]

    async def get_owned(self, destination, identifier):
        async with self.cursor() as (_, cursor):
            await cursor.execute(f"SELECT {FIELDS} FROM ScheduledAgentTasks WHERE id = %s AND {OWNED}",
                                 (identifier, *destination))
            row = await cursor.fetchone()
            return ScheduledTask(**row) if row else None

    async def cancel(self, destination, identifier):
        return await self.change(destination, identifier, "cancel") == "cancelled"

    async def change(self, destination, identifier, operation, *, value=None, minimum_interval=MIN_TASK_INTERVAL_SECONDS,
                     owner_limit=5):
        task = await self.change_owned(destination, identifier, operation, value=value, minimum_interval=minimum_interval,
                                       owner_limit=owner_limit)
        return task.state if task else None

    async def change_owned(self, destination, identifier, operation, *, minimum_interval, owner_limit, value=None,
                           expected_version=None, objective=None, when=None, recurrence=None, not_before=None,
                           notification_criteria=None, stop_after_notification=None, reset_observation=None):
        owner_id = destination[0]
        lock = ("scheduled-task-owner", owner_id) if operation in ("resume", "schedule", "update") else None
        async with self.transaction(lock=lock) as cursor:
            await cursor.execute(f"SELECT {FIELDS} FROM ScheduledAgentTasks WHERE id = %s AND {OWNED} FOR UPDATE",
                                 (identifier, *destination))
            row = await cursor.fetchone()
            if row is None:
                return None
            task = ScheduledTask(**row)
            if expected_version is not None and task.version != expected_version:
                raise ScheduledTaskError("stale_version", "The task changed. Retrieve it again before applying the requested change.")
            if task.state not in EDITABLE or (task.state == "delivering" and not task.recurring):
                if expected_version is not None:
                    raise ScheduledTaskError("invalid_state", f"A {task.state} task cannot be changed.")
                return None
            now = await database_now(cursor)
            reason = completion_reason(task, now)
            state = "pending" if task.state in ACTIVE_RUN else task.state
            values = {}
            if operation == "cancel":
                values["state"] = "cancelled"
                if not task.recurring:
                    values.update(outcome="cancelled", finished_at=now)
                reason = None
            elif operation == "pause" and task.recurring and task.state != "paused":
                values["state"] = "completed" if reason else "paused"
                reason = reason or "owner_paused"
            elif operation == "resume" and task.state == "paused":
                occurrence, reason = resume_slot(task, now, not_before, minimum_interval)
                if occurrence is not None:
                    values["scheduled_at"] = occurrence
                values["state"] = "pending" if occurrence else "completed"
            elif operation in ("update", "objective", "schedule"):
                if operation == "objective":
                    objective = value
                monitor_edit = notification_criteria is not None or stop_after_notification is not None or reset_observation
                if operation == "update" and objective is None and when is None and recurrence is None and not monitor_edit:
                    raise ScheduledTaskError("invalid_update", "Supply an objective, schedule or monitoring change.")
                if objective is not None:
                    validate_objective(objective)
                    if objective != task.objective:
                        values["objective"] = objective
                if operation == "schedule" or when is not None or recurrence is not None:
                    values.update(schedule_changes(task, now, minimum_interval, command=value if operation == "schedule" else None,
                                                   when=when, recurrence=recurrence))
                if monitor_edit and not task.monitoring:
                    raise ScheduledTaskError("invalid_monitor", "Only an existing monitor has monitoring settings.")
                if task.monitoring:
                    criteria = task.notification_criteria if notification_criteria is None else notification_criteria
                    validate_monitor(criteria, stop_after_notification, values.get("recurrence_json", task.recurrence_json))
                    if criteria != task.notification_criteria:
                        values["notification_criteria"] = criteria
                    if stop_after_notification is not None and stop_after_notification != task.stop_after_notification:
                        values["stop_after_notification"] = stop_after_notification
                    if reset_observation:
                        values.update(observation=None, observation_sources=None, observed_at=None)
                if not values:
                    return task
                if "recurrence_json" in values:
                    reason = "attempts_exhausted" if values["attempts_remaining"] == 0 else None
                    if not values["recurrence_json"]:
                        state = "pending"
                values["state"] = "completed" if reason else state
            else:
                if expected_version is not None:
                    raise ScheduledTaskError("invalid_state", "Pause an active recurring task or resume a paused task.")
                return None

            if task.state == "paused" and values["state"] == "pending":
                await require_capacity(cursor, owner_id, owner_limit)
            if task.state in ACTIVE_RUN and (task.recurring or operation != "cancel"):
                last_state = "delivery_uncertain" if task.state == "delivering" else "interrupted"
                values.update(last_run_state=last_state, outcome="configuration_changed", finished_at=now)
                if task.monitoring and task.state == "delivering" and values["state"] == "pending":
                    values["state"], reason = "paused", "delivery_uncertain"
            # Keep an active lease until the old worker stops or it expires, even after invalidating its version.
            reason = reason or (task.state_reason if values["state"] == "paused" else None)
            values.update(version=task.version + 1, state_reason=reason)
            await update_task(cursor, task.id, **values)
        logger.info("Scheduled task id=%s change=%s state=%s reason=%s monitor=%s reset=%s",
                    identifier, operation, values["state"], reason, task.monitoring, bool(reset_observation))
        return replace(task, **values)

    async def claim_due(self, lease_seconds, hourly_limit, *, minimum_interval=MIN_TASK_INTERVAL_SECONDS):
        # Keep the deployment-wide hourly allowance exact even if the same task runs more than once.
        async with self.transaction(lock=("scheduled-task-claim", 0)) as cursor:
            now = await database_now(cursor)
            await self.recover(cursor, now)
            await cursor.execute("DELETE FROM ScheduledAgentTaskClaims WHERE claimed_at <= %s", (now - timedelta(hours=1),))
            await cursor.execute("SELECT COUNT(*) AS total FROM ScheduledAgentTaskClaims")
            if (await cursor.fetchone())["total"] >= hourly_limit:
                return None
            return await self.claim_next(cursor, await database_now(cursor), lease_seconds, minimum_interval)

    async def recover(self, cursor, now):
        await cursor.execute("UPDATE ScheduledAgentTasks SET state = 'completed', state_reason = 'end_reached' "
                             "WHERE state IN ('pending', 'paused') AND ends_at < %s", (now,))
        await cursor.execute(f"SELECT {FIELDS} FROM ScheduledAgentTasks WHERE lease_expires_at <= %s "
                             "ORDER BY lease_expires_at LIMIT %s FOR UPDATE", (now, BATCH_SIZE))
        for row in await cursor.fetchall():
            task = ScheduledTask(**row)
            if task.state in ACTIVE_RUN:
                result = "interrupted" if task.state == "running" else "delivery_uncertain"
                await self.settle(cursor, task, now, result, "lease_expired")
                logger.info("Scheduled task id=%s invocation=%s recovery=%s", task.id, task.claim_token.hex(), result)
            else:
                await self.release_obsolete(cursor, task, now)

    async def claim_next(self, cursor, now, lease_seconds, minimum_interval):
        for _ in range(BATCH_SIZE):
            await cursor.execute(f"SELECT {FIELDS} FROM ScheduledAgentTasks WHERE state = 'pending' "
                                 "AND lease_expires_at IS NULL AND scheduled_at <= %s "
                                 "ORDER BY scheduled_at, id LIMIT 1 FOR UPDATE", (now,))
            row = await cursor.fetchone()
            if row is None:
                return None
            task = ScheduledTask(**row)
            slot = task.scheduled_at
            if task.recurring:
                slot, reason = self.due_slot(task, now, minimum_interval)
                if reason:
                    state = "paused" if reason in ("invalid_recurrence", "interval_below_minimum") else "completed"
                    await update_task(cursor, task.id, state=state, state_reason=reason)
                    logger.info("Scheduled task id=%s state=%s reason=%s", task.id, state, reason)
                    continue
                if slot != task.scheduled_at:
                    logger.info("Scheduled task id=%s catch_up_from=%s occurrence=%s", task.id, task.scheduled_at, slot)
            claim = uuid4().bytes
            values = dict(scheduled_at=slot, last_scheduled_at=slot, claimed_at=now, state="running", claim_token=claim,
                          lease_expires_at=now + timedelta(seconds=lease_seconds), attempt_started=False, agent_status=None)
            # A monitor needs the previous check's status and time until this occurrence settles.
            if not task.monitoring:
                values.update(finished_at=None, last_run_state=None, outcome=None)
            await update_task(cursor, task.id, **values)
            await cursor.execute("INSERT INTO ScheduledAgentTaskClaims (claim_token, claimed_at) VALUES (%s, %s)", (claim, now))
            return replace(task, **values)
        return None

    @staticmethod
    def due_slot(task, now, minimum_interval):
        if reason := completion_reason(task, now):
            return None, reason
        try:
            rule = task.recurrence
        except RecurrenceError:
            return None, "invalid_recurrence"
        if task.anchor_at is None:
            return None, "invalid_recurrence"
        if rule.frequency == "interval" and rule.interval_seconds < minimum_interval:
            return None, "interval_below_minimum"
        slot = rule.latest_at_or_before(as_utc(now), scheduled=as_utc(task.scheduled_at))
        return (slot.replace(tzinfo=None), None) if slot else (None, "invalid_recurrence")

    async def active_claim(self, cursor, task, expected):
        await cursor.execute(f"SELECT {FIELDS} FROM ScheduledAgentTasks WHERE {HELD} FOR UPDATE", (task.id, task.claim_token))
        row = await cursor.fetchone()
        if row is None:
            return None, None
        current = ScheduledTask(**row)
        now = await database_now(cursor)
        if current.lease_expires_at <= now:
            return None, None
        if current.version != task.version and current.state not in ACTIVE_RUN:
            await self.release_obsolete(cursor, current, now)
        if current.version != task.version or current.state != expected:
            return None, None
        return current, now

    @staticmethod
    async def release_obsolete(cursor, task, now):
        values = {"lease_expires_at": None}
        if task.recurring and task.state == "pending" and task.scheduled_at <= now:
            occurrence, reason = next_slot(task, now)
            if occurrence is not None:
                values["scheduled_at"] = occurrence
            else:
                values.update(state="paused" if reason == "invalid_recurrence" else "completed", state_reason=reason)
        await update_task(cursor, task.id, **values)

    async def start_attempt(self, task):
        async with self.transaction() as cursor:
            current, now = await self.active_claim(cursor, task, "running")
            if current is None or current.attempt_started:
                return None
            if reason := completion_reason(current, now):
                await self.settle(cursor, current, now, "skipped", reason)
                return None
            remaining = current.attempts_remaining
            # Persist the attempt before any provider request. A second start of this claim cannot charge it again.
            await update_task(cursor, task.id, attempt_started=True, started_at=now,
                              attempts_remaining=remaining - 1 if remaining is not None else None)
            return now

    async def begin_delivery(self, task):
        async with self.transaction() as cursor:
            current, _ = await self.active_claim(cursor, task, "running")
            if current is None or not current.attempt_started:
                return False
            await update_task(cursor, task.id, state="delivering", agent_status="completed")
        return True

    async def finish(self, task, state, outcome, *, expected, agent_status=None, message_id=None, pause=False,
                     monitor_result=None, sources=None):
        async with self.transaction() as cursor:
            current, now = await self.active_claim(cursor, task, expected)
            if current is None:
                return False
            if current.monitoring and state in ("delivered", "silent", "inconclusive"):
                notifying = state == "delivered"
                if (not current.attempt_started or not isinstance(monitor_result, MonitorResult)
                        or monitor_result.outcome != ("notify" if notifying else state)
                        or expected != ("delivering" if notifying else "running") or notifying != bool(message_id)):
                    raise ScheduledTaskError("invalid_monitor_result", "The result does not match this monitoring attempt.")
            elif monitor_result is not None or state in ("silent", "inconclusive"):
                raise ScheduledTaskError("invalid_monitor_result", "Unexpected monitoring result.")
            await self.settle(cursor, current, now, state, outcome, agent_status=agent_status, message_id=message_id, pause=pause,
                              monitor_result=monitor_result, sources=sources)
        return True

    @staticmethod
    async def settle(cursor, task, now, result, outcome, *, agent_status=None, message_id=None, pause=False,
                     monitor_result=None, sources=None):
        values = dict(state=result, outcome=outcome, agent_status=agent_status or task.agent_status,
                      finished_at=now, lease_expires_at=None, last_run_state=result)
        if monitor_result and monitor_result.observation is not None and not pause:
            values.update(observation=monitor_result.observation, observation_sources=dumps(sources) if sources else None,
                          observed_at=now)
        if task.monitoring and result == "delivered":
            values["notified_at"] = now
        if task.recurring:
            occurrence, reason = next_slot(task, now)
            if task.stop_after_notification and result == "delivered":
                values.update(state="completed", state_reason="notified")
            elif task.monitoring and result == "delivery_uncertain" and occurrence is not None:
                values.update(state="paused", state_reason="delivery_uncertain")
            elif reason == "invalid_recurrence" or (occurrence is not None and pause):
                values.update(state="paused", state_reason=reason or "authorization_required")
            elif occurrence is None:
                values.update(state="completed", state_reason=reason)
            else:
                values.update(state="pending", state_reason=None, scheduled_at=occurrence)
            logger.info("Scheduled task id=%s invocation=%s occurrence=%s result=%s state=%s reason=%s remaining=%s next=%s "
                        "finished=%s last_notification=%s",
                        task.id, task.claim_token.hex(), task.last_scheduled_at, result, values["state"], values["state_reason"],
                        task.attempts_remaining, occurrence if values["state"] == "pending" else None,
                        now, values.get("notified_at", task.notified_at))
        if result == "delivered" or (not task.recurring and message_id is not None):
            values["delivered_message_id"] = message_id
        await update_task(cursor, task.id, **values)
