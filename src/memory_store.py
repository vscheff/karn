from contextlib import asynccontextmanager, suppress
from hashlib import sha256
from logging import getLogger
from pathlib import Path

from mysql.connector import Error
from mysql.connector.aio import connect
from mysql.connector.errorcode import ER_BAD_FIELD_ERROR, ER_DUP_ENTRY, ER_DUP_FIELDNAME, ER_NO_SUCH_TABLE, \
                                      ER_SPECIFIC_ACCESS_DENIED_ERROR, ER_TABLEACCESS_DENIED_ERROR

from src.memory import MAX_OFFSET, MemoryOperationError, MemoryRecord, STORAGE_LIMITS, changed_memory
from src.sql import SQL_CONN_PARAMS


MIGRATION = Path(__file__).resolve().parents[1] / "setup" / "migrations" / "001_memories.sql"
EMBEDDING_MIGRATION = MIGRATION.with_name("003_memory_embeddings.sql")
FIELDS = ("id, scope, owner_id, disclosure, guild_id, content, source_guild_id, source_channel_id, "
          "source_message_id, source_direct, created_at, updated_at, expires_at, revision")
RECORD_FIELDS = tuple(FIELDS.split(", "))
ACTIVE = "(expires_at IS NULL OR expires_at > UTC_TIMESTAMP(6))"
EMBEDDING_FIELDS = "embedding, embedding_model, embedding_dimensions, embedding_fingerprint"
CURRENT_EMBEDDING = ("(embedding IS NOT NULL AND embedding_model <=> %s AND embedding_dimensions <=> %s "
                     "AND embedding_fingerprint <=> fingerprint AND OCTET_LENGTH(embedding) = %s)")

logger = getLogger("discord.karn.memory")


async def connect_memory():
    # Karn's database is local, including installs without TLS configured on MariaDB.
    return await connect(**SQL_CONN_PARAMS, autocommit=True, charset="utf8mb4",
                         connection_timeout=4, read_timeout=4, write_timeout=4,
                         ssl_disabled=SQL_CONN_PARAMS["host"] in ("localhost", "127.0.0.1", "::1"))


def fingerprint(content):
    return sha256(content.encode("utf-8")).digest()


def visibility(audiences):
    clauses, args = [], []
    for audience in audiences:
        clause = "(scope = %s AND owner_id = %s AND disclosure = %s AND guild_id = %s"
        args.extend((audience.scope, audience.owner_id, audience.disclosure, audience.guild_id))
        if audience.sources is not None:
            placeholders = ", ".join(["%s"] * len(audience.sources))
            clause += f" AND source_channel_id IN ({placeholders})"
            args.extend(audience.sources)
        clauses.append(clause + ")")
    return "(" + " OR ".join(clauses or ["0"]) + ")", args


def lexical_matches(terms):
    patterns = [f"%{term.replace('!', '!!').replace('%', '!%').replace('_', '!_')}%" for term in terms]
    return ["(content LIKE %s ESCAPE '!')"] * len(patterns), patterns


def unavailable():
    return MemoryOperationError("MEMORY_UNAVAILABLE", "Persistent memory storage could not complete this request.")


def write_uncertain():
    return MemoryOperationError("MEMORY_WRITE_UNCERTAIN", "The database could not confirm the change. Check the current memory before retrying.",
                       uncertain=True)


def duplicate():
    return MemoryOperationError("MEMORY_DUPLICATE", "That content already exists with the selected scope and disclosure.")


async def commit_write(conn):
    try:
        await conn.commit()
    except (Error, OSError):
        raise write_uncertain() from None


async def insert_row(cursor, record, *, actor_id, original=None):
    row_id, created_by, updated_by, created_at, revision = (
        (None, actor_id, actor_id, None, 1) if original is None else
        (original["id"], original["created_by"], original["updated_by"], original["created_at"], original["revision"] + 1)
    )
    try:
        await cursor.execute("INSERT INTO Memories (id, scope, owner_id, disclosure, guild_id, content, fingerprint, "
                             "source_guild_id, source_channel_id, source_message_id, source_direct, "
                             "created_by, updated_by, created_at, updated_at, expires_at, revision) "
                             "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                             "COALESCE(%s, UTC_TIMESTAMP(6)), UTC_TIMESTAMP(6), %s, %s)",
                             (row_id, record.scope, record.owner_id, record.disclosure, record.guild_id, record.content,
                              fingerprint(record.content), *record.provenance, created_by, updated_by, created_at,
                              record.expires_at, revision))
    except Error as error:
        if error.errno == ER_DUP_ENTRY:
            raise duplicate() from None
        raise
    return cursor.lastrowid


async def delete_row(cursor, row_id, revision):
    await cursor.execute(f"DELETE FROM Memories WHERE id = %s AND revision = %s AND {ACTIVE}", (row_id, revision))
    if cursor.rowcount != 1:
        raise changed_memory()


class MemoryStore:
    def __init__(self, connection_factory=connect_memory, *, namespace=SQL_CONN_PARAMS["database"]):
        self.connect = connection_factory
        self.namespace = namespace
        self.has_embeddings = False

    @asynccontextmanager
    async def cursor(self):
        conn = None
        try:
            conn = await self.connect()
            async with await conn.cursor(buffered=True, dictionary=True) as cursor:
                yield conn, cursor
        except (Error, OSError):
            raise unavailable() from None
        finally:
            if conn is not None:
                with suppress(Error, OSError):
                    await conn.close()

    @asynccontextmanager
    async def write_transaction(self, scope, owner_id, *, isolation="READ COMMITTED"):
        lock_scope = f"{self.namespace}:{scope}:{owner_id}"
        lock_key = "karn-memory:" + fingerprint(lock_scope).hex()[:48]
        async with self.cursor() as (conn, cursor):
            # This dedicated connection releases the named lock after commit, rollback, or cancellation.
            await cursor.execute("SELECT GET_LOCK(%s, 2) AS acquired", (lock_key,))
            if (await cursor.fetchone())["acquired"] != 1:
                raise MemoryOperationError("MEMORY_BUSY", "This memory scope is busy. Try again shortly.")
            await conn.start_transaction(isolation_level=isolation)
            try:
                yield conn, cursor
            finally:
                if conn.in_transaction:
                    with suppress(Error, OSError):
                        await conn.rollback()

    @staticmethod
    async def embedding_columns_available(cursor):
        try:
            await cursor.execute(f"SELECT {EMBEDDING_FIELDS} FROM Memories LIMIT 0")
        except Error as error:
            if error.errno != ER_BAD_FIELD_ERROR:
                raise
            return False
        return True

    async def initialize(self):
        async with self.cursor() as (_, cursor):
            try:
                await cursor.execute("SELECT id FROM Memories LIMIT 0")
            except Error as error:
                if error.errno != ER_NO_SUCH_TABLE:
                    raise
                await cursor.execute(MIGRATION.read_text(encoding="utf-8"))
            probe = f"SELECT {EMBEDDING_FIELDS} FROM Memories LIMIT 0"
            try:
                await cursor.execute(probe)
            except Error as error:
                if error.errno != ER_BAD_FIELD_ERROR:
                    raise
                try:
                    await cursor.execute(EMBEDDING_MIGRATION.read_text(encoding="utf-8"))
                except Error as migration_error:
                    # Another process can apply the migration between the probe and the ALTER.
                    if migration_error.errno == ER_DUP_FIELDNAME:
                        await cursor.execute(probe)
                    elif migration_error.errno in (ER_TABLEACCESS_DENIED_ERROR, ER_SPECIFIC_ACCESS_DENIED_ERROR):
                        logger.warning("Memory embeddings require migration 003_memory_embeddings.sql (database error %s)",
                                       migration_error.errno)
                        return
                    else:
                        raise
            self.has_embeddings = True

    async def get(self, audiences, row_id):
        where, args = visibility(audiences)
        async with self.cursor() as (_, cursor):
            await cursor.execute(f"SELECT {FIELDS} FROM Memories WHERE {ACTIVE} AND {where} AND id = %s",
                                 (*args, row_id))
            row = await cursor.fetchone()
        return MemoryRecord(**row) if row else None

    async def revisions(self, audiences, row_ids):
        where, args = visibility(audiences)
        ids = ", ".join(["%s"] * len(row_ids))
        async with self.cursor() as (_, cursor):
            await cursor.execute(f"SELECT id, revision FROM Memories WHERE {ACTIVE} AND {where} AND id IN ({ids})",
                                 (*args, *row_ids))
            return {row["id"]: row["revision"] for row in await cursor.fetchall()}

    async def listing(self, audiences, terms, limit, offset, *, ranked=False):
        if not audiences:
            return []
        where, args = visibility(audiences)
        order = "updated_at DESC, id DESC"
        matches, patterns = lexical_matches(terms)
        if patterns:
            joiner = " OR " if ranked else " AND "
            where += f" AND ({joiner.join(matches)})"
            args.extend(patterns)
            if ranked:
                order = f"({' + '.join(matches)}) DESC, {order}"
                args.extend(patterns)
        async with self.cursor() as (_, cursor):
            await cursor.execute(f"SELECT {FIELDS} FROM Memories WHERE {ACTIVE} AND {where} "
                                 f"ORDER BY {order} LIMIT %s OFFSET %s",
                                 (*args, limit + 1, offset))
            return [MemoryRecord(**row) for row in await cursor.fetchall()]

    async def semantic_vectors(self, audiences, model, dimensions, *, include_missing=False):
        where, args = visibility(audiences)
        metadata = model, dimensions, dimensions * 4
        if include_missing:
            projection = f"IF({CURRENT_EMBEDDING}, embedding, NULL) AS embedding"
            args = (*metadata, *args)
        else:
            projection = "embedding"
            where += f" AND {CURRENT_EMBEDDING}"
            args = (*args, *metadata)
        async with self.cursor() as (_, cursor):
            await cursor.execute(f"SELECT id, fingerprint, {projection} FROM Memories WHERE {ACTIVE} AND {where} LIMIT %s",
                                 (*args, MAX_OFFSET))
            return await cursor.fetchall()

    async def search_candidates(self, audiences, term_groups):
        if not audiences or not term_groups:
            return []
        where, args = visibility(audiences)
        columns, patterns = [], []
        for index, terms in enumerate(term_groups):
            matches, literals = lexical_matches(terms)
            columns.append(f"({' + '.join(matches) or '0'}) AS matches_{index}")
            patterns.extend(literals)
        async with self.cursor() as (_, cursor):
            await cursor.execute(f"SELECT {FIELDS}, fingerprint, {', '.join(columns)} "
                                 f"FROM Memories WHERE {ACTIVE} AND {where} "
                                 "ORDER BY updated_at DESC, id DESC LIMIT %s", (*patterns, *args, MAX_OFFSET))
            rows = await cursor.fetchall()
        return [(row.pop("fingerprint"), tuple(row.pop(f"matches_{index}") for index in range(len(columns))), MemoryRecord(**row))
                for row in rows]

    async def embedding_target(self, row_id, content, model, dimensions):
        async with self.cursor() as (_, cursor):
            await cursor.execute(f"SELECT id, fingerprint, IF({CURRENT_EMBEDDING}, embedding, NULL) AS embedding "
                                 f"FROM Memories WHERE {ACTIVE} AND id = %s AND fingerprint = %s",
                                 (model, dimensions, dimensions * 4, row_id, fingerprint(content)))
            return await cursor.fetchone()

    async def embedding_backlog(self, model, dimensions, after, limit, *, audit=False):
        predicate = CURRENT_EMBEDDING if audit else f"NOT {CURRENT_EMBEDDING}"
        fields = "id, fingerprint, content, embedding" if audit else "id, fingerprint, content"
        async with self.cursor() as (_, cursor):
            await cursor.execute(f"SELECT {fields} FROM Memories WHERE {ACTIVE} AND id > %s AND {predicate} "
                                 "ORDER BY id LIMIT %s", (after, model, dimensions, dimensions * 4, limit))
            return await cursor.fetchall()

    async def save_embeddings(self, model, dimensions, entries):
        async with self.cursor() as (_, cursor):
            await cursor.executemany("UPDATE Memories SET embedding = %s, embedding_model = %s, embedding_dimensions = %s, "
                                     "embedding_fingerprint = fingerprint "
                                     f"WHERE id = %s AND fingerprint = %s AND {ACTIVE}",
                                     [(vector, model, dimensions, row_id, digest) for row_id, digest, vector in entries])
            return cursor.rowcount

    async def create(self, access, plan):
        digest = fingerprint(plan.content)
        async with self.write_transaction(plan.scope, plan.owner_id) as (conn, cursor):
            await cursor.execute("DELETE FROM Memories WHERE scope = %s AND owner_id = %s AND expires_at <= UTC_TIMESTAMP(6)",
                                 (plan.scope, plan.owner_id))
            await cursor.execute(f"SELECT {FIELDS} FROM Memories WHERE scope = %s AND owner_id = %s "
                                 "AND disclosure = %s AND guild_id = %s AND fingerprint = %s",
                                 (plan.scope, plan.owner_id, plan.disclosure, plan.guild_id, digest))
            if row := await cursor.fetchone():
                existing = MemoryRecord(**row)
                owner_private_save = plan.private_creation and existing.owner_id == access.user_id
                if existing.content != plan.content or not (access.allows(existing) or owner_private_save):
                    raise unavailable()
                return existing.id, existing.revision, existing.expires_at, False
            await cursor.execute("SELECT COUNT(*) AS quantity FROM Memories WHERE scope = %s AND owner_id = %s",
                                 (plan.scope, plan.owner_id))
            if (await cursor.fetchone())["quantity"] >= STORAGE_LIMITS[plan.scope]:
                raise MemoryOperationError("MEMORY_LIMIT_REACHED", "This memory scope is full. Remove an entry or wait for it to expire.")
            row_id = await insert_row(cursor, plan, actor_id=access.user_id)
            await commit_write(conn)
        return row_id, 1, plan.expires_at, True

    async def update(self, plan):
        before = plan.before
        if (plan.content, plan.disclosure, plan.expires_at, plan.provenance) == (before.content, before.disclosure,
                                                                              before.expires_at, before.provenance):
            return False
        async with self.write_transaction(before.scope, before.owner_id) as (conn, cursor):
            await self.update_row(cursor, before, plan, actor_id=plan.requester[0])
            await commit_write(conn)
        return True

    async def update_row(self, cursor, before, record, *, actor_id):
        clear_embedding = (", embedding = NULL, embedding_model = NULL, embedding_dimensions = NULL, "
                           "embedding_fingerprint = NULL" if self.has_embeddings and record.content != before.content else "")
        try:
            await cursor.execute("UPDATE Memories SET disclosure = %s, guild_id = %s, content = %s, fingerprint = %s, "
                                 "source_guild_id = %s, source_channel_id = %s, source_message_id = %s, source_direct = %s, "
                                 "updated_by = %s, updated_at = UTC_TIMESTAMP(6), expires_at = %s, revision = revision + 1"
                                 f"{clear_embedding} WHERE id = %s AND revision = %s AND {ACTIVE}",
                                 (record.disclosure, record.guild_id, record.content, fingerprint(record.content), *record.provenance,
                                  actor_id, record.expires_at, before.id, before.revision))
        except Error as error:
            if error.errno == ER_DUP_ENTRY:
                raise duplicate() from None
            raise
        if cursor.rowcount != 1:
            raise changed_memory()

    async def delete(self, plan):
        from src.memory_maintenance_journal import forget_recovery

        before = plan.before
        async with self.write_transaction(before.scope, before.owner_id) as (conn, cursor):
            await delete_row(cursor, before.id, before.revision)
            if before.scope == "user":
                await forget_recovery(cursor, before.id)
            await commit_write(conn)
