from contextlib import asynccontextmanager
from dataclasses import dataclass, field, fields
from datetime import datetime
from logging import getLogger
from uuid import uuid4

from mysql.connector import Error
from mysql.connector.errorcode import ER_NO_SUCH_TABLE

from src.memory import MemoryOperationError
from src.memory_store import commit_write


MAX_OBJECTIVE = 1500
OWNED = "owner_id = %s AND guild_id <=> %s AND channel_id = %s"
HELD = "id = %s AND version = %s AND claim_token = %s AND lease_expires_at > UTC_TIMESTAMP(6)"
logger = getLogger("discord.karn.scheduled")


class ScheduledTaskError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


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

    @property
    def claim(self):
        return self.id, self.version, self.claim_token


FIELDS = ", ".join(item.name for item in fields(ScheduledTask))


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
                    if error.errno == ER_NO_SUCH_TABLE:
                        raise ScheduledTaskError("schema_required", "Scheduled tasks require migration 009.") from None
                    raise
        except MemoryOperationError as error:
            if error.uncertain:
                raise ScheduledTaskError("write_uncertain", "The task change could not be confirmed. Check its current status.") from None
            if error.code == "MEMORY_BUSY":
                raise ScheduledTaskError("busy", "Scheduled task storage is busy.") from None
            raise ScheduledTaskError("database_error", "Scheduled task storage is unavailable.") from None

    async def create(self, destination, objective, scheduled_at, limit):
        owner_id, guild_id, channel_id = destination
        async with self.cursor(lock=("scheduled-task-owner", owner_id)) as (conn, cursor):
            await cursor.execute("SELECT COUNT(*) AS total FROM ScheduledAgentTasks "
                                 "WHERE owner_id = %s AND state IN ('pending', 'running', 'delivering')", (owner_id,))
            if (await cursor.fetchone())["total"] >= limit:
                raise ScheduledTaskError("pending_limit", f"You can have up to {limit} active scheduled tasks.")
            await cursor.execute("INSERT INTO ScheduledAgentTasks (owner_id, guild_id, channel_id, objective, scheduled_at, created_at) "
                                 "VALUES (%s, %s, %s, %s, %s, UTC_TIMESTAMP(6))",
                                 (owner_id, guild_id, channel_id, objective, scheduled_at))
            identifier = cursor.lastrowid
            await commit_write(conn)
            return identifier

    async def list_owned(self, destination, *, limit=10):
        async with self.cursor() as (_, cursor):
            await cursor.execute(f"SELECT {FIELDS} FROM ScheduledAgentTasks WHERE {OWNED} "
                                 "ORDER BY id DESC LIMIT %s", (*destination, limit))
            return [ScheduledTask(**row) for row in await cursor.fetchall()]

    async def get_owned(self, destination, identifier):
        async with self.cursor() as (_, cursor):
            await cursor.execute(f"SELECT {FIELDS} FROM ScheduledAgentTasks WHERE id = %s AND {OWNED}",
                                 (identifier, *destination))
            row = await cursor.fetchone()
            return ScheduledTask(**row) if row else None

    async def cancel(self, destination, identifier):
        async with self.cursor() as (_, cursor):
            await cursor.execute("UPDATE ScheduledAgentTasks SET state = 'cancelled', version = version + 1, "
                                 "finished_at = UTC_TIMESTAMP(6), lease_expires_at = NULL, outcome = 'cancelled' "
                                 f"WHERE id = %s AND {OWNED} AND state IN ('pending', 'running')", (identifier, *destination))
            return cursor.rowcount == 1

    async def claim_due(self, lease_seconds, hourly_limit):
        # Use the same short connection-scoped lock pattern as memory writes for the deployment-wide quota.
        async with self.cursor(lock=("scheduled-task-claim", 0)) as (conn, cursor):
            await cursor.execute("UPDATE ScheduledAgentTasks SET state = 'interrupted', outcome = 'lease_expired', "
                                 "finished_at = UTC_TIMESTAMP(6), lease_expires_at = NULL "
                                 "WHERE state = 'running' AND lease_expires_at <= UTC_TIMESTAMP(6)")
            interrupted = cursor.rowcount
            await cursor.execute("UPDATE ScheduledAgentTasks SET state = 'delivery_uncertain', outcome = 'lease_expired', "
                                 "finished_at = UTC_TIMESTAMP(6), lease_expires_at = NULL "
                                 "WHERE state = 'delivering' AND lease_expires_at <= UTC_TIMESTAMP(6)")
            uncertain = cursor.rowcount
            await cursor.execute("SELECT COUNT(*) AS total FROM ScheduledAgentTasks "
                                 "WHERE claimed_at > TIMESTAMPADD(HOUR, -1, UTC_TIMESTAMP(6))")
            task = None
            if (await cursor.fetchone())["total"] < hourly_limit:
                task = await self.claim_next(cursor, lease_seconds)
            await commit_write(conn)
        if interrupted or uncertain:
            logger.info("Scheduled task recovery interrupted=%s delivery_uncertain=%s", interrupted, uncertain)
        return task

    @staticmethod
    async def claim_next(cursor, lease_seconds):
        await cursor.execute("SELECT id FROM ScheduledAgentTasks WHERE state = 'pending' AND scheduled_at <= UTC_TIMESTAMP(6) "
                             "ORDER BY scheduled_at, id LIMIT 1 FOR UPDATE")
        row = await cursor.fetchone()
        if row is None:
            return None
        await cursor.execute("UPDATE ScheduledAgentTasks SET state = 'running', claim_token = %s, claimed_at = UTC_TIMESTAMP(6), "
                             "lease_expires_at = TIMESTAMPADD(SECOND, %s, UTC_TIMESTAMP(6)) WHERE id = %s AND state = 'pending'",
                             (uuid4().bytes, lease_seconds, row["id"]))
        if cursor.rowcount != 1:
            return None
        await cursor.execute(f"SELECT {FIELDS} FROM ScheduledAgentTasks WHERE id = %s", (row["id"],))
        return ScheduledTask(**(await cursor.fetchone()))

    async def current(self, task):
        async with self.cursor() as (_, cursor):
            await cursor.execute(f"SELECT id FROM ScheduledAgentTasks WHERE {HELD} AND state = 'running'", task.claim)
            return await cursor.fetchone() is not None

    async def begin_delivery(self, task):
        async with self.cursor() as (_, cursor):
            await cursor.execute("UPDATE ScheduledAgentTasks SET state = 'delivering', agent_status = 'completed' "
                                 f"WHERE {HELD} AND state = 'running'", task.claim)
            return cursor.rowcount == 1

    async def finish(self, task, state, outcome, *, expected, agent_status=None, message_id=None):
        async with self.cursor() as (_, cursor):
            await cursor.execute("UPDATE ScheduledAgentTasks SET state = %s, outcome = %s, agent_status = COALESCE(%s, agent_status), "
                                 "delivered_message_id = %s, finished_at = UTC_TIMESTAMP(6), lease_expires_at = NULL "
                                 f"WHERE {HELD} AND state = %s",
                                 (state, outcome, agent_status, message_id, *task.claim, expected))
            return cursor.rowcount == 1
