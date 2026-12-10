from argparse import ArgumentParser, ArgumentTypeError
from asyncio import run
from json import dumps
from sys import stderr

from dotenv import load_dotenv
from openai import OpenAIError


def main(argv=None):
    load_dotenv(".env")
    from src.memory import MemoryOperationError, memory_id
    from src.memory_maintenance import MemoryMaintenanceSettings

    def parse_id(value):
        try:
            return memory_id(value)
        except MemoryOperationError as error:
            raise ArgumentTypeError(str(error)) from None

    parser = ArgumentParser(description="Inspect personal memory maintenance proposals from the bot host.", allow_abbrev=False)
    parser.add_argument("--user-id", required=True, type=parse_id, help="Discord ID of the test user")
    parser.add_argument("--memory-ids", nargs="+", default=(), type=parse_id,
                        help="Exact group of personal memory IDs owned by the specified user")
    args = parser.parse_args(argv)
    try:
        report = run(analyze(args, MemoryMaintenanceSettings.from_env()))
    except KeyboardInterrupt:
        return 130
    except (ValueError, OpenAIError):
        print("Check the bot host's maintenance, embedding, and OpenAI settings.", file=stderr)
        return 1
    print(dumps({**report.summary(), "analyses": report.analyses}, indent=2))
    return int(report.status != "completed" or any(item["status"] != "current" for item in report.analyses)
               or "MEMORY_UNAVAILABLE" in report.outcomes)


async def analyze(args, settings):
    from src.LLM.client import OpenAIClient
    from src.memory_embeddings import EmbeddingSettings
    from src.memory_maintenance import MemoryMaintenance
    from src.memory_maintenance_store import MemoryMaintenanceStore
    from src.memory_store import MemoryStore

    store = MemoryMaintenanceStore(MemoryStore().cursor)
    client = OpenAIClient()
    async with client.sdk:
        maintenance = MemoryMaintenance(store, client, settings, EmbeddingSettings.from_env())
        return await maintenance.run(owner_id=args.user_id, memory_ids=args.memory_ids)


if __name__ == "__main__":
    raise SystemExit(main())
