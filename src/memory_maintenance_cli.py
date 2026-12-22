from argparse import ArgumentParser, ArgumentTypeError
from asyncio import run
from json import dumps
import sys
from uuid import UUID

from dotenv import load_dotenv
from openai import OpenAIError


def main(argv=None):
    load_dotenv(".env")
    if __name__ == "__main__":
        from src.logging_setup import configure_logging
        configure_logging(maintenance=True)

    from src.memory import MemoryOperationError, memory_id
    from src.memory_maintenance import MemoryMaintenanceSettings
    from src.memory_maintenance_execute import recovery_days_from_env

    def parse_id(value):
        try:
            return memory_id(value)
        except MemoryOperationError as error:
            raise ArgumentTypeError(str(error)) from None

    def parse_proposal_id(value):
        try:
            return UUID(value)
        except ValueError:
            raise ArgumentTypeError("Supply the proposal ID shown in the maintenance output.") from None

    parser = ArgumentParser(description="Analyze or administer personal memory maintenance from the bot host.", allow_abbrev=False)
    parser.add_argument("--user-id", type=parse_id, help="Discord ID of the owner to analyze")
    parser.add_argument("--memory-ids", nargs="+", default=(), type=parse_id,
                        help="Exact group of personal memory IDs owned by the specified user")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="Review and confirm one full-partition proposal")
    action.add_argument("--inspect", type=parse_proposal_id, metavar="PROPOSAL_ID", help="Inspect a receipt and available recovery data")
    action.add_argument("--rollback", type=parse_proposal_id, metavar="PROPOSAL_ID", help="Inspect and confirm reversal of a proposal")
    args = parser.parse_args(argv)
    if args.inspect or args.rollback:
        if args.user_id or args.memory_ids:
            parser.error("Inspection and rollback use a proposal ID.")
    elif args.user_id is None:
        parser.error("Analysis requires --user-id.")
    if args.apply and args.memory_ids:
        parser.error("An explicit memory-ID group is read-only.")
    if (args.apply or args.rollback) and not sys.stdin.isatty():
        print("Application and rollback require confirmation in an interactive terminal.", file=sys.stderr)
        return 1

    try:
        if args.inspect or args.rollback:
            proposal_id = args.inspect or args.rollback
            receipt = run(inspect(proposal_id))
            print(dumps(receipt, indent=2), flush=True)
            if args.inspect:
                return int(receipt["status"] == "not_found")
            if not receipt["eligible_for_rollback"]:
                return 1
            if not confirm((proposal_id.hex,), "rollback"):
                return 1
            result = run(execute(proposal_id=proposal_id))
            print(dumps(result, indent=2), flush=True)
            return int(result["status"] != "rolled_back")

        days = recovery_days_from_env() if args.apply else None
        if days is not None and not 1 <= days <= 365:
            raise ValueError("Invalid recovery retention")
        report = run(analyze(args, MemoryMaintenanceSettings.from_env()))
        output = {**report.summary(), "analyses": report.analyses}
        if args.apply:
            output["recovery_days"] = days
        print(dumps(output, indent=2), flush=True)
        if args.apply:
            if not report.previews:
                print("The analysis yielded no current full-partition proposal.", file=sys.stderr)
                return 1
            choice = confirm(report.previews, "apply")
            if not choice:
                return 1
            result = run(execute(preview=report.previews[choice], recovery_days=days))
            print(dumps(result, indent=2), flush=True)
            return int(result["status"] not in ("applied", "already_applied", "no_change"))
        return int(report.status != "completed" or any(item["status"] != "current" for item in report.analyses)
                   or "MEMORY_UNAVAILABLE" in report.outcomes)
    except KeyboardInterrupt:
        return 130
    except MemoryOperationError as error:
        print(f"{error.code} {error}", file=sys.stderr)
        return 1
    except (ValueError, OpenAIError):
        print("Check the bot host's maintenance, embedding, and OpenAI settings.", file=sys.stderr)
        return 1


def confirm(ids, action):
    try:
        value = input(f"Type the proposal ID to {action} it, or press Enter to cancel. ").strip().lower()
    except EOFError:
        return None
    return value if value in ids else None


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


async def inspect(proposal_id):
    from src.memory_maintenance_journal import MemoryMaintenanceJournal
    from src.memory_store import MemoryStore

    return await MemoryMaintenanceJournal(MemoryStore().cursor).inspect(proposal_id.bytes)


async def execute(*, preview=None, proposal_id=None, recovery_days=30):
    from src.LLM.client import OpenAIClient
    from src.memory_embeddings import EmbeddingSettings, MemoryEmbeddings
    from src.memory_maintenance_execute import MemoryMaintenanceExecutor
    from src.memory_store import MemoryStore

    store = MemoryStore()
    executor = MemoryMaintenanceExecutor(store, recovery_days=recovery_days)
    client = None
    try:
        embedding = EmbeddingSettings.from_env()
        if embedding.enabled:
            client = OpenAIClient()
    except (ValueError, OpenAIError):
        pass
    if client is None:
        return await (executor.apply(preview) if preview is not None else executor.rollback(proposal_id))
    async with client.sdk:
        executor.embeddings = MemoryEmbeddings(store, client.sdk, embedding)
        return await (executor.apply(preview) if preview is not None else executor.rollback(proposal_id))


if __name__ == "__main__":
    raise SystemExit(main())
