from dataclasses import dataclass

from mysql.connector.errorcode import ER_DATA_TOO_LONG
from mysql.connector.errors import DataError

from src.LLM.context import MAX_INPUT_TOKENS, get_token_len
from src.utils import get_cursor


MAX_INSTRUCTION_CHARS = 4096
MAX_TOTAL_CHARS = 12_288
MAX_TOTAL_TOKENS = MAX_INPUT_TOKENS // 4
CHANNEL_ROWS = "FROM Genesis WHERE channel_id = %s ORDER BY context_id"


class InstructionError(ValueError):
    pass


def instruction_cost(items):
    return get_token_len([{"role": "developer", "content": item} for item in items])


@dataclass(frozen=True)
class Change:
    operation: str
    instructions: str | None = None
    number: int | None = None

    def __post_init__(self):
        if self.operation not in ("set", "add", "clear", "edit", "remove"):
            raise InstructionError("Unknown operation. Use `$context help`.")
        if self.operation in ("set", "add", "edit"):
            if not self.instructions or not self.instructions.strip():
                raise InstructionError("Include the channel instructions to save. Try `$context set Use short replies.`")
            if len(self.instructions) > MAX_INSTRUCTION_CHARS:
                raise InstructionError(f"Each channel instruction can have up to {MAX_INSTRUCTION_CHARS:,} characters.")
        elif self.instructions is not None:
            raise InstructionError("This operation takes no instruction text.")
        if (self.operation in ("edit", "remove")) != (self.number is not None):
            raise InstructionError("Supply an instruction number only for edit or remove.")

    def apply(self, current):
        if self.operation == "clear":
            return ()
        if self.operation == "set":
            updated = (self.instructions,)
        elif self.operation == "add":
            updated = (*current, self.instructions)
        else:
            if not 1 <= self.number <= len(current):
                raise InstructionError("Choose a saved instruction by its current number.")
            replacement = () if self.operation == "remove" else (self.instructions,)
            updated = current[:self.number - 1] + replacement + current[self.number:]
            if self.operation == "remove":
                return updated

        # Legacy configurations can shrink in stages, even while still over a limit.
        size = sum(map(len, updated))
        if size > MAX_TOTAL_CHARS and size >= sum(map(len, current)):
            raise InstructionError(f"Channel instructions can total up to {MAX_TOTAL_CHARS:,} characters. Shorten them first.")
        cost = instruction_cost(updated)
        if cost > MAX_TOTAL_TOKENS and cost >= instruction_cost(current):
            raise InstructionError("These channel instructions are too long for conversation. Shorten or simplify them first.")
        return updated


class ChannelInstructions:
    """Use a dedicated connection. Never hold a transaction across a Discord await."""

    def __init__(self, conn):
        self.conn = conn

    def read(self, channel_id):
        cursor = get_cursor(self.conn)
        try:
            cursor.execute(f"SELECT content {CHANNEL_ROWS}", [channel_id])
            return tuple(row[0] for row in cursor.fetchall())
        finally:
            cursor.close()
            self.conn.rollback()  # End the read snapshot, including after an external change.

    def save(self, channel_id, change, *, expected=None):
        cursor = get_cursor(self.conn)
        try:
            self.conn.start_transaction(isolation_level="REPEATABLE READ")
            # Lock the indexed channel range, including the gap for a currently empty channel.
            cursor.execute(f"SELECT content, context_id {CHANNEL_ROWS} FOR UPDATE", [channel_id])
            rows = cursor.fetchall()
            current = tuple(row[0] for row in rows)
            if expected is not None and current != expected:
                raise InstructionError("Channel instructions changed. Review them again before making another change.")
            updated = change.apply(current)
            if change.operation in ("set", "clear"):
                cursor.execute("DELETE FROM Genesis WHERE channel_id = %s", [channel_id])
            if change.operation in ("set", "add"):
                cursor.execute("INSERT INTO Genesis (channel_id, content) VALUES (%s, %s)", [channel_id, change.instructions])
            elif change.number is not None:
                row_id = rows[change.number - 1][1]
                if change.operation == "edit":
                    cursor.execute("UPDATE Genesis SET content = %s WHERE channel_id = %s AND context_id = %s",
                                   [change.instructions, channel_id, row_id])
                else:
                    cursor.execute("DELETE FROM Genesis WHERE channel_id = %s AND context_id = %s", [channel_id, row_id])
            self.conn.commit()
            return updated
        except Exception as error:
            self.conn.rollback()
            if isinstance(error, DataError) and error.errno == ER_DATA_TOO_LONG:
                raise InstructionError("The channel instruction was too long to save.") from None
            raise
        finally:
            cursor.close()
