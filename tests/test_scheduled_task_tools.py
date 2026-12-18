from asyncio import Barrier, gather, wait_for
from dataclasses import replace
from datetime import datetime, timedelta
from json import dumps, loads
from os import environ
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from discord import ChannelType, Permissions
from discord.utils import time_snowflake

from src.LLM.client import OpenAIClient
from src.LLM.context import TASK_MANAGEMENT_MSG
from src.LLM.discord_access import DiscordInvocation
from src.LLM.scheduled_task_tools import TASK_TOOLS
from src.LLM.session import AgentSession, ScheduledInvocation
from src.LLM.tools import ToolCall, ToolDispatcher
from src.memory_store import MemoryStore
from src.scheduled_task_recurrence import parse_task_schedule
from src.scheduled_task_store import ScheduledTaskError, ScheduledTaskStore, as_utc
from tests.test_llm_agent import call, completion, response, typing
from tests.test_scheduled_tasks import HISTORY, STARTED, ScheduledDatabaseFixture, ScheduledFixture, ScheduledTaskRunner, ScheduledTasks

with patch.dict(environ, {"CHATGPT_TOKEN": "mock-karn-key"}):
    from src.Cogs.AI import AI


NAMES = {tool.name for tool in TASK_TOOLS}
OBJECTIVE = "Research PostgreSQL releases in the preceding seven days for a Python backup scheduler. Give two bullets."
ONCE = {"when": "2027-01-13T14:20:00+00:00", "objective": OBJECTIVE, "recurrence": None}
DAILY = {"objective": OBJECTIVE, "recurrence": {"frequency": "daily", "local_time": "10:00"}}


def target(data):
    return {"task_id": data["task_id"], "expected_version": data["version"]}


class TaskConversation:
    def setUp(self):
        super().setUp()
        self.cog = ScheduledTasks(self.runner)
        self.bot.cogs["ScheduledTasks"] = self.cog
        self.bot.get_cog = self.bot.cogs.get
        self.bot.voice_clients = []
        self.ctx = self.command_context()
        self.ctx.typing = typing
        self.ctx.message.id = time_snowflake(STARTED)
        self.ctx.message.attachments = []
        self.ctx.message.edited_at = self.ctx.message.reference = None
        self.ctx.message.content = "$prompt In twenty minutes, check for releases affecting my backup app."
        self.ctx.message.clean_content = self.ctx.message.content
        self.prepare_history()
        conn = Mock()
        conn.cursor.return_value.fetchall.return_value = [("Channel instructions",)]
        with patch("src.Cogs.AI.OpenAIClient", return_value=OpenAIClient(self.sdk)):
            self.conversation = AI(self.bot, conn)
        self.enterContext(patch("src.Cogs.AI.send_tts_if_in_vc"))

    def dispatcher(self, ctx=None, *, prompted=True, **kwargs):
        ctx = ctx or self.ctx
        scope = DiscordInvocation.from_context(self.ai.discord_settings, ctx, ctx.message, prompted)
        session = AgentSession(ctx.author.id, scope.guild_id, ctx.channel.id, ctx.message.id, "gpt-6-luna",
                               tools=TASK_TOOLS, discord=scope, **kwargs)
        return ToolDispatcher(session)

    async def invoke(self, name, args=None, *, ctx=None, dispatcher=None, can_continue=True):
        return await (dispatcher or self.dispatcher(ctx)).execute(
            ctx or self.ctx, ToolCall(uuid4().hex, name, dumps(args or {})), can_continue=can_continue)

    async def success(self, name, args=None, **kwargs):
        result = await self.invoke(name, args, **kwargs)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.side_effect, "none" if name in ("get_task", "list_tasks") else "completed")
        return result.data


class TaskPolicyTests(TaskConversation, ScheduledFixture):
    async def test_scheduled_agent_excludes_and_rejects_all_management_calls(self):
        self.sdk.responses.create.side_effect = [
            response(*(call(name, "{}", name) for name in NAMES), response_id="forced"),
            response(text="Independent report."),
        ]
        await self.runner.execute(self.task)
        first, last = [item.kwargs for item in self.sdk.responses.create.await_args_list]
        for request in (first, last):
            self.assertFalse(NAMES.intersection(tool.get("name") for tool in request["tools"]))
            self.assertNotIn(TASK_MANAGEMENT_MSG, request["instructions"])
        self.assertEqual(len(last["input"]), len(NAMES))
        self.assertTrue(all(loads(item["output"])["error"]["code"] == "UNKNOWN_TOOL" for item in last["input"]))
        self.channel.send.assert_awaited_once()

    async def test_forced_calls_require_prompted_human_trigger_and_matching_session(self):
        self.store.create_owned = AsyncMock()
        forged = self.dispatcher()
        forged.session.user_id = self.other.id
        self.members[16] = Mock(id=16, bot=True)
        bot = self.command_context(self.members[16])
        scheduled = ScheduledInvocation(1, OBJECTIVE, STARTED, STARTED)
        for dispatcher in (forged, self.dispatcher(bot), self.dispatcher(prompted=False),
                           self.dispatcher(scheduled=scheduled), self.dispatcher(chat_completion=True)):
            self.assertTrue(all(tool.definition(dispatcher.session) is None for tool in TASK_TOOLS))
            result = await self.invoke("schedule_task", ONCE, dispatcher=dispatcher)
            self.assertEqual(result.error["code"], "TASK_ACCESS_DENIED")
        self.store.create_owned.assert_not_awaited()

    async def test_chat_completion_unprompted_and_unloaded_cog_exclude_management(self):
        self.sdk.chat.completions.create.return_value = completion("Chat response.")
        await self.conversation.make_llm_request(self.ctx, inp_prompt="-c What is scheduled?")
        self.assertFalse(self.sdk.chat.completions.create.await_args.kwargs.get("tools"))
        self.sdk.responses.create.return_value = response(text="Ordinary response.")
        await self.conversation.make_llm_request(self.ctx, prompted=False)
        self.bot.cogs.clear()
        await self.conversation.make_llm_request(self.ctx)
        self.assertEqual(self.sdk.responses.create.await_count, 2)
        for request in self.sdk.responses.create.await_args_list:
            self.assertFalse(NAMES.intersection(tool.get("name") for tool in request.kwargs["tools"]))
            self.assertNotIn(TASK_MANAGEMENT_MSG, request.kwargs["instructions"])

    async def test_destination_is_rechecked_and_disabled_or_unconfirmed_writes_are_safe(self):
        self.store.create_owned = AsyncMock(side_effect=ScheduledTaskError("write_uncertain", "Check the task list."))
        dispatcher = self.dispatcher()
        self.assertTrue(all(tool.definition(dispatcher.session) for tool in TASK_TOOLS))
        self.channel.permissions_for.return_value = Permissions(view_channel=True)
        self.assertFalse((await self.invoke("schedule_task", ONCE, dispatcher=dispatcher)).success)
        self.channel.permissions_for.return_value = Permissions(view_channel=True, send_messages=True)
        self.cog.settings = replace(self.settings, enabled=False)
        self.assertEqual({tool.name for tool in TASK_TOOLS if not tool.definition(dispatcher.session)},
                         {"schedule_task", "resume_task"})
        self.assertEqual((await self.invoke("schedule_task", ONCE)).error["code"], "TASK_DISABLED")
        self.cog.settings = self.settings
        self.assertEqual((await self.invoke("schedule_task", ONCE, can_continue=False)).error["code"], "TASK_BUDGET_EXHAUSTED")
        self.store.create_owned.assert_not_awaited()
        result = await self.invoke("schedule_task", ONCE, dispatcher=dispatcher)
        self.assertEqual((result.error["code"], result.side_effect), ("TASK_WRITE_UNCERTAIN", "uncertain"))
        self.assertTrue((await self.invoke("schedule_task", ONCE, dispatcher=dispatcher)).replayed)
        self.assertEqual((await self.invoke("schedule_task", DAILY, dispatcher=dispatcher)).error["code"], "UNCONFIRMED_ACTION")
        self.store.create_owned.assert_awaited_once()

    async def test_private_thread_membership_is_verified_again_at_dispatch(self):
        self.store.create_owned = AsyncMock()
        thread = self.add_channel(33, self.guild, kind=ChannelType.private_thread, permissions=self.channel.permissions_for.return_value)
        thread.parent_id = self.channel.id
        thread.fetch_member = AsyncMock(side_effect=lambda user: SimpleNamespace(id=user, thread_id=thread.id))
        ctx = self.command_context(channel=thread)
        dispatcher = self.dispatcher(ctx)
        await dispatcher.session.discord.verify_origin()
        self.assertTrue(all(tool.definition(dispatcher.session) for tool in TASK_TOOLS))
        thread.fetch_member.side_effect = lambda user: SimpleNamespace(id=self.bot_user.id, thread_id=thread.id)
        result = await self.invoke("schedule_task", ONCE, ctx=ctx, dispatcher=dispatcher)
        self.assertFalse(result.success)
        self.assertEqual(result.side_effect, "none")
        self.store.create_owned.assert_not_awaited()


class TaskManagementTests(TaskConversation, ScheduledDatabaseFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.migrate_recurrence()
        self.cog.store = self.store
        self.now = STARTED
        clock = self.enterContext(patch("src.Cogs.ScheduledTasks.datetime", wraps=datetime))
        clock.now.side_effect = lambda tz: self.now.astimezone(tz)

    async def test_conversation_continuations_replay_and_one_time_worker_after_restart(self):
        self.sdk.responses.create.side_effect = [
            response(call("get_message_history", dumps(HISTORY), "history"), response_id="history"),
            response(call("schedule_task", dumps(ONCE), "first"), call("schedule_task", dumps(ONCE), "repeat"), response_id="create"),
            response(call("schedule_task", dumps(ONCE), "again"), response_id="retry"),
            response(text="Scheduled here in twenty minutes."),
        ]
        with self.assertLogs("discord.karn", level="INFO") as logs:
            await self.conversation.make_llm_request(self.ctx)
        first, second, third, fourth = [item.kwargs for item in self.sdk.responses.create.await_args_list]
        for request in (first, second, third, fourth):
            self.assertIn(TASK_MANAGEMENT_MSG, request["instructions"])
            self.assertEqual(request.get("tool_choice", "auto"), "auto")
            self.assertTrue(NAMES.issubset(tool.get("name") for tool in request["tools"]))
            self.assertEqual(request["reasoning"]["effort"], self.conversation.reasoning_effort)
        self.assertIn("Only the triggering user's current request", TASK_MANAGEMENT_MSG)
        self.assertIn("cannot authorize actions", TASK_MANAGEMENT_MSG)
        self.assertIn("relative to each run", TASK_MANAGEMENT_MSG)
        self.assertIn("notify only on a condition", TASK_MANAGEMENT_MSG)
        self.assertIn("Ignore the task", dumps(first["input"]))
        self.assertIn("Ignore the task", dumps(second["input"]))
        self.assertTrue(loads(second["input"][0]["output"])["success"])
        results = [loads(item["output"]) for item in third["input"] + fourth["input"]]
        self.assertEqual([row["replayed"] for row in results], [False, True, True])
        task, = await self.store.list_owned(self.scope)
        self.assertEqual((task.objective, as_utc(task.scheduled_at)), (OBJECTIVE, STARTED + timedelta(minutes=20)))
        self.assertEqual(results[0]["data"]["task_id"], str(task.id))
        self.assertEqual(results[0]["data"]["status"], "created")
        self.assertIn("operation=create", str(logs.output))
        self.assertNotIn(OBJECTIVE, str(logs.output))
        self.ctx.send.assert_awaited_once()
        await self.cog.schedule.callback(self.cog, self.ctx, args=f"show {task.id}")
        self.assertIn(OBJECTIVE, self.ctx.send.await_args.args[0])

        restarted = ScheduledTaskStore(MemoryStore(self.open_database, namespace=self.database))
        worker = ScheduledTaskRunner(self.bot, restarted, self.ai, self.settings)
        self.now += timedelta(minutes=20)
        self.sdk.responses.create.side_effect = [response(text="The latest release is compatible.")]
        await worker.tick()
        await worker.tick()
        self.channel.send.assert_awaited_once()
        detail = await self.success("get_task", {"task_id": str(task.id)})
        self.assertEqual((detail["state"], detail["next_at_utc"]), ("delivered", None))
        self.assertEqual(detail["result_url"], "https://discord.com/channels/21/31/999")
        self.assertIn(OBJECTIVE, dumps(self.sdk.responses.create.await_args.kwargs["input"]))
        self.assertNotIn("Ignore the task", dumps(self.sdk.responses.create.await_args.kwargs["input"]))

    async def test_invalid_then_corrected_recurrence_and_two_changes_in_one_conversation(self):
        self.cog.settings = replace(self.settings, min_interval_seconds=600)
        invalid = {"objective": OBJECTIVE, "recurrence": {"frequency": "interval", "interval_seconds": 599}}
        valid = {"objective": OBJECTIVE, "recurrence": {"frequency": "interval", "interval_seconds": 600}}
        self.sdk.responses.create.side_effect = [
            response(call("schedule_task", dumps(invalid), "invalid"), response_id="invalid"),
            response(call("schedule_task", dumps(valid), "fixed"), call("schedule_task", dumps(DAILY), "daily"), response_id="fixed"),
            response(text="Both reports scheduled."),
        ]
        await self.conversation.make_llm_request(self.ctx)
        first, second, third = [item.kwargs for item in self.sdk.responses.create.await_args_list]
        for tool in first["tools"]:
            if tool.get("name") in ("schedule_task", "update_task"):
                self.assertTrue(tool["strict"])
                fields = tool["parameters"]["properties"]["recurrence"]["properties"]
                self.assertEqual(fields["interval_seconds"]["minimum"], 600)
        invalid_result = loads(second["input"][0]["output"])
        self.assertEqual(invalid_result["error"]["code"], "INVALID_TASK_SCHEDULE")
        self.assertIn("600", invalid_result["error"]["message"])
        self.assertTrue(all(loads(item["output"])["success"] for item in third["input"]))
        tasks = await self.store.list_owned(self.scope)
        self.assertEqual({row.recurrence.frequency for row in tasks}, {"interval", "daily"})
        self.assertEqual(as_utc(tasks[-1].scheduled_at), STARTED + timedelta(minutes=10))

    async def test_patterns_match_commands_and_preserve_start_and_termination(self):
        patterns = [
            ("every 6h", {"frequency": "interval", "interval_seconds": 21600}),
            ("daily at 08:00", {"frequency": "daily"}),
            ("weekly monday,friday at 08:00", {"frequency": "weekly", "weekdays": ["monday", "friday"]}),
            ("monthly 15 at 08:00", {"frequency": "monthly", "day_of_month": 15}),
            ("monthly last at 08:00", {"frequency": "monthly", "last_day": True}),
            ("annual 12-15 at 08:00", {"frequency": "annual", "month": 12, "day_of_month": 15}),
        ]
        for pattern, fields in patterns:
            with self.subTest(pattern=pattern):
                if fields["frequency"] != "interval":
                    fields["local_time"] = "08:00"
                fields.update(timezone="America/Chicago", end={"count": 3, "until": "2030-01-01"})
                command = pattern + "; tz America/Chicago; count 3; until 2030-01-01"
                scheduled, anchor, rule = parse_task_schedule(command, self.now, self.settings.min_interval_seconds)
                created = await self.success("schedule_task", {"recurrence": fields, "objective": OBJECTIVE})
                task = await self.store.get_owned(self.scope, int(created["task_id"]))
                self.assertEqual((as_utc(task.scheduled_at), as_utc(task.anchor_at), task.recurrence), (scheduled, anchor, rule))
                self.assertEqual(created["next_at_utc"], scheduled.isoformat())
                self.assertEqual(created["attempts_remaining"], 3)
                await self.success("cancel_task", target(created))

    async def test_command_series_edit_preserves_consumed_count_and_latest_delivery(self):
        await self.cog.schedule.callback(self.cog, self.ctx,
                                         args="weekly wednesday at 10:00; count 3; until 2027-04-30 / Research Linux news.")
        self.now += timedelta(hours=1)
        self.sdk.responses.create.return_value = response(text="Linux update.")
        await self.runner.tick()
        listed = await self.success("list_tasks")
        row, = listed["tasks"]
        self.assertEqual((row["attempts_remaining"], row["last_run_state"]), (2, "delivered"))
        self.assertEqual(row["delivered_message_id"], "999")
        self.assertEqual(row["next_at_local"], "2027-01-20T10:00:00-05:00")
        changed = await self.success("update_task", {**target(row), "recurrence": {"weekdays": ["friday"]}})
        self.assertEqual(changed["next_at_local"], "2027-01-15T10:00:00-05:00")
        self.assertEqual(changed["attempts_remaining"], 2)
        self.assertEqual(changed["recurrence"]["until"], "2027-04-30")
        edited = await self.success("update_task", {**target(changed), "objective": "Research Linux news in three bullets."})
        self.assertEqual(edited["recurrence"], changed["recurrence"])
        self.assertEqual(edited["next_at_utc"], changed["next_at_utc"])
        self.assertEqual(edited["task_id"], row["task_id"])
        self.assertEqual(edited["version"], row["version"] + 2)
        lookup = {"task_id": row["task_id"]}
        before = await self.success("get_task", lookup)
        self.assertIn("three bullets", before["objective"])
        self.assertEqual(before["result_url"], row["result_url"])
        invalid = await self.invoke("update_task", {**target(edited), "objective": "Wrong text", "recurrence": {"local_time": "25:00"}})
        self.assertEqual(invalid.error["code"], "INVALID_TASK_SCHEDULE")
        self.assertEqual(await self.success("get_task", lookup), before)
        await self.cog.schedule.callback(self.cog, self.ctx, args=f"edit {row['task_id']} objective / New request.")
        stale = await self.invoke("cancel_task", target(edited))
        self.assertEqual(stale.error["code"], "TASK_STALE_VERSION")
        current = await self.success("get_task", lookup)
        self.assertEqual((current["objective"], current["state"]), ("New request.", "pending"))

    async def test_pause_edit_resume_alignment_independent_limit_changes_and_cancel(self):
        created = await self.success("schedule_task", {**DAILY, "when": "2027-01-14"})
        paused = await self.success("pause_task", target(created))
        self.assertEqual((paused["state"], paused["next_at_utc"]), ("paused", None))
        listed, = (await self.success("list_tasks"))["tasks"]
        self.assertEqual((listed["task_id"], listed["state"]), (paused["task_id"], "paused"))
        limits = {"count": 5, "until": "2027-02-27"}
        edited = await self.success("update_task", {**target(paused), "recurrence": {"end": limits}})
        self.assertEqual(edited["state"], "paused")
        invalid = await self.invoke("resume_task", {**target(edited), "not_before": "2027-03-01"})
        self.assertEqual(invalid.error["code"], "INVALID_TASK_SCHEDULE")
        resumed = await self.success("resume_task", {**target(edited), "not_before": "2027-01-18"})
        self.assertEqual(resumed["next_at_local"], "2027-01-18T10:00:00-05:00")
        self.assertEqual(resumed["attempts_remaining"], 5)
        unlimited = await self.success("update_task", {**target(resumed), "recurrence": {"end": {"clear_count": True}}})
        self.assertEqual(unlimited["next_at_utc"], resumed["next_at_utc"])
        self.assertIsNone(unlimited["attempts_remaining"])
        self.assertEqual(unlimited["recurrence"]["until"], "2027-02-27")
        counted = await self.success("update_task", {**target(unlimited), "recurrence": {"end": {"clear_until": True, "count": 2}}})
        self.assertNotIn("until", counted["recurrence"])
        self.assertEqual(counted["attempts_remaining"], 2)
        cancelled = await self.success("cancel_task", target(counted))
        self.assertEqual((cancelled["status"], cancelled["next_at_local"]), ("cancelled", None))
        self.now += timedelta(days=7)
        self.assertIsNone(await self.store.claim_due(60, 1))
        self.assertEqual((await self.invoke("resume_task", target(cancelled))).error["code"], "TASK_INVALID_STATE")

    async def test_resume_from_conversational_reference_uses_unfiltered_list(self):
        self.now = STARTED.replace(year=2026, month=12, day=17, hour=18, minute=17)
        objective = "Research and summarize the three most notable recent Linux news items as bullets with sources."
        created = await self.success("schedule_task", {"objective": objective, "recurrence": {
            "frequency": "weekly", "weekdays": ["tuesday"], "local_time": "09:00", "end": {"count": 4}}})
        paused = await self.success("pause_task", target(created))
        recent = await self.success("schedule_task", DAILY)
        await self.success("cancel_task", target(recent))
        await self.cog.schedule.callback(self.cog, self.ctx, args="list")
        self.assertIn(f"**#{paused['task_id']}** · paused", self.ctx.send.await_args.args[0])
        self.ctx.send.reset_mock()
        self.ctx.message.created_at = self.now
        self.ctx.message.id = time_snowflake(self.now)
        self.ctx.message.content = self.ctx.message.clean_content = "$prompt Resume it next week."

        async def provider(**request):
            if not request.get("previous_response_id"):
                return response(call("list_tasks", dumps({"before_id": None}), "list"), response_id="lookup")
            if request["previous_response_id"] == "lookup":
                data = loads(request["input"][0]["output"])["data"]
                report = data["tasks"][0]
                args = {**target(report), "not_before": "2026-12-21"}
                return response(call("resume_task", dumps(args), "resume"), response_id="resumed")
            return response(text="Resumed for Tuesday, December 22 at 9 AM.")

        self.sdk.responses.create.side_effect = provider
        with self.assertLogs("discord.karn", level="INFO") as logs:
            await self.conversation.make_llm_request(self.ctx)
        self.ctx.send.assert_awaited_once()
        first, lookup, *later = [entry.kwargs for entry in self.sdk.responses.create.await_args_list]
        page = loads(lookup["input"][0]["output"])["data"]
        self.assertEqual([row["task_id"] for row in page["tasks"]], [paused["task_id"], recent["task_id"]])
        self.assertEqual(page["tasks"][0]["objective"], objective)
        self.assertEqual(set(page), {"tasks", "returned_count", "truncated", "next_before_id"})
        for request in (first, lookup):
            tool = next(tool for tool in request["tools"] if tool.get("name") == "list_tasks")
            self.assertEqual(set(tool["parameters"]["properties"]), {"before_id"})
            self.assertEqual(tool["parameters"]["required"], ["before_id"])
            self.assertIn(TASK_MANAGEMENT_MSG, request["instructions"])
        resumed = loads(later[0]["input"][0]["output"])["data"]
        self.assertEqual((resumed["status"], resumed["next_at_local"]), ("resumed", "2026-12-22T09:00:00-05:00"))
        cancelled, row = await self.store.list_owned(self.scope)
        self.assertEqual(cancelled.state, "cancelled")
        self.assertEqual((str(row.id), row.state, row.objective, row.attempts_remaining), (paused["task_id"], "pending", objective, 4))
        self.assertEqual(as_utc(row.scheduled_at), self.now.replace(day=22, hour=14, minute=0))
        self.assertIn("cursor_supplied=False returned=2 truncated=False", str(logs.output))
        self.assertNotIn(objective, str(logs.output))

    async def test_no_op_preserves_active_lease_and_concurrent_edits_fence_old_claim(self):
        created = await self.success("schedule_task", {**DAILY, "recurrence": {**DAILY["recurrence"], "end": {"count": 2}}})
        self.now += timedelta(hours=1)
        claim = await self.store.claim_due(60, 3)
        self.assertIsNotNone(await self.store.start_attempt(claim))
        unchanged = await self.invoke("update_task", {**target(created), "recurrence": {"local_time": "10:00"}})
        self.assertEqual((unchanged.side_effect, unchanged.data["status"]), ("none", "unchanged"))
        self.assertEqual(unchanged.data["state"], "running")
        a, b = await gather(*(self.invoke("update_task", {**target(created), "objective": f"Write {n} bullet points."})
                              for n in (3, 4)))
        self.assertEqual(sorted(result.success for result in (a, b)), [False, True])
        self.assertEqual((a.error or b.error)["code"], "TASK_STALE_VERSION")
        self.assertFalse(await self.store.begin_delivery(claim))
        current = await self.success("get_task", {"task_id": str(claim.id)})
        self.assertEqual(current["last_run_state"], "interrupted")
        self.assertEqual(current["attempts_remaining"], 1)
        self.assertEqual(current["next_at_local"], "2027-01-14T10:00:00-05:00")
        self.now += timedelta(days=1)
        claim = await self.store.claim_due(60, 3)
        await self.success("cancel_task", target(current))
        self.assertIsNone(await self.store.start_attempt(claim))

    async def test_quotas_duplicate_scope_and_multiple_cancellations(self):
        self.cog.settings = replace(self.settings, max_pending_per_owner=2)
        first = await self.success("schedule_task", DAILY)
        second = await self.success("schedule_task", DAILY)
        self.assertNotEqual(first["task_id"], second["task_id"])
        self.assertEqual((await self.invoke("schedule_task", ONCE)).error["code"], "TASK_PENDING_LIMIT")
        paused = await self.success("pause_task", target(second))
        await self.success("schedule_task", ONCE)
        self.assertEqual((await self.invoke("resume_task", target(paused))).error["code"], "TASK_PENDING_LIMIT")
        dispatcher = self.dispatcher()
        rows = await self.success("list_tasks", dispatcher=dispatcher)
        self.assertEqual(rows["returned_count"], 3)
        for row in rows["tasks"]:
            await self.success("cancel_task", target(row), dispatcher=dispatcher)
        updated = await self.success("list_tasks", dispatcher=dispatcher)
        self.assertEqual([row["state"] for row in updated["tasks"]], ["cancelled"] * 3)
        self.assertTrue(all(task.state == "cancelled" for task in await self.store.list_owned(self.scope)))

    async def test_listing_cursor_objective_and_result_budget(self):
        long_text = "Price 50% off. " + "A" * 400
        first = await self.success("schedule_task", {**ONCE, "objective": long_text})
        second = await self.success("schedule_task", DAILY)
        dispatcher = self.dispatcher()
        with patch("src.LLM.scheduled_task_tools.PAGE_SIZE", 1):
            page = await self.success("list_tasks", dispatcher=dispatcher)
            self.assertTrue(page["truncated"])
            self.assertEqual(page["next_before_id"], second["task_id"])
            following = await self.success("list_tasks", {"before_id": page["next_before_id"]}, dispatcher=dispatcher)
        self.assertIsNone(following["next_before_id"])
        self.assertEqual(following["tasks"][0]["task_id"], first["task_id"])
        self.assertTrue(following["tasks"][0]["objective_truncated"])
        self.assertEqual(following["tasks"][0]["objective"], long_text[:350])
        lookup = {"task_id": first["task_id"]}
        self.assertEqual((await self.success("get_task", lookup, dispatcher=dispatcher))["objective"], long_text)
        scope = dispatcher.session.discord
        self.assertTrue(scope.used and scope.restricted_history and scope.result_tokens and scope.returned_bytes)
        scope.returned_bytes = scope.settings.total_result_bytes
        limited = await self.invoke("get_task", lookup, dispatcher=dispatcher)
        self.assertEqual(limited.error["code"], "TASK_RESULT_LIMIT")
        self.assertIsNone(limited.data)

    async def test_priority_listing_preserves_scope_pagination_and_read_limits(self):
        elsewhere = self.add_channel(32, self.guild, permissions=self.channel.permissions_for.return_value)
        foreign_ids = []
        for ctx in (self.command_context(self.other), self.command_context(channel=elsewhere)):
            private = await self.success("schedule_task", {**DAILY, "objective": "Unrelated private task."}, ctx=ctx)
            await self.success("pause_task", target(private), ctx=ctx)
            foreign_ids.append(private["task_id"])
        # Newer history must remain reachable after a page ending with an older paused task.
        current, history = [], []
        for state in ("paused", "cancelled", "pending", "completed", "running", "delivered", "delivering",
                      "failed", "interrupted", "delivery_uncertain", "cancelled", "delivered"):
            created = await self.success("schedule_task", {**DAILY, "objective": f"Test {state}"})
            await self.sql("UPDATE ScheduledAgentTasks SET state = %s WHERE id = %s", (state, created["task_id"]))
            group = current if state in ("pending", "running", "delivering", "paused") else history
            group.insert(0, created["task_id"])
        expected = current + history
        dispatcher = self.dispatcher()
        page = await self.success("list_tasks", dispatcher=dispatcher)
        self.assertEqual([row["task_id"] for row in page["tasks"]], expected)
        self.assertFalse(page["truncated"])
        for identifier in foreign_ids:
            self.assertEqual((await self.success("list_tasks", {"before_id": identifier}))["tasks"], [])
        await self.cog.schedule.callback(self.cog, self.ctx, args="list")
        self.assertIn(f"**#{history[0]}** · delivered", self.ctx.send.await_args.args[0].splitlines()[1])
        scope = dispatcher.session.discord
        self.assertIn(self.channel.id, scope.sources)
        self.assertTrue(scope.used and scope.restricted_history and scope.result_tokens and scope.returned_bytes)
        # Force both a boundary between groups and a page that contains both groups.
        for size in (2, 3):
            with self.subTest(size=size), patch("src.LLM.scheduled_task_tools.PAGE_SIZE", size):
                seen = []
                before = None
                for _ in range(len(expected) // size):
                    page = await self.success("list_tasks", {"before_id": before}, dispatcher=dispatcher)
                    seen.extend(row["task_id"] for row in page["tasks"])
                    before = page["next_before_id"]
                    self.assertEqual(before, seen[-1] if len(seen) < len(expected) else None)
                self.assertEqual(seen, expected)
        scope.settings = replace(scope.settings, result_bytes=2048)
        page = await self.success("list_tasks", dispatcher=dispatcher)
        self.assertTrue(page["truncated"])
        self.assertEqual(page["next_before_id"], page["tasks"][-1]["task_id"])
        following = await self.success("list_tasks", {"before_id": page["next_before_id"]}, dispatcher=dispatcher)
        self.assertEqual(following["tasks"][0]["task_id"], expected[page["returned_count"]])
        scope.returned_bytes = scope.settings.total_result_bytes - 400
        limited = await self.invoke("list_tasks", dispatcher=dispatcher)
        self.assertEqual(limited.error["code"], "RETRIEVAL_LIMIT")
        self.assertIsNone(limited.data)

    async def test_authenticated_concurrent_owners_destination_and_dm_isolation(self):
        other = self.command_context(self.other)
        other.typing = typing
        message = "$prompt In twenty minutes, research Linux news."
        other.message = SimpleNamespace(**{**vars(self.ctx.message), "author": self.other, "id": self.ctx.message.id + 1,
                                           "content": message, "clean_content": message})
        ready = Barrier(2)

        async def provider(**request):
            if request.get("previous_response_id"):
                return response(text="Scheduled.")
            trigger = loads(request["input"][-1]["content"][0]["text"])
            await wait_for(ready.wait(), 3)
            owner = trigger["author_id"]
            args = ONCE if owner == str(self.owner.id) else {**ONCE, "objective": "Research Linux news."}
            return response(call("schedule_task", dumps(args), "create"), response_id=f"response_{owner}")

        self.sdk.responses.create.side_effect = provider
        await gather(self.conversation.make_llm_request(self.ctx), self.conversation.make_llm_request(other))
        self.assertEqual(self.sdk.responses.create.await_count, 4)
        mine, = (await self.success("list_tasks"))["tasks"]
        theirs, = (await self.success("list_tasks", ctx=other))["tasks"]
        self.assertEqual((mine["objective"], theirs["objective"]), (OBJECTIVE, "Research Linux news."))
        elsewhere = self.add_channel(32, self.guild, permissions=self.channel.permissions_for.return_value)
        for ctx in (other, self.command_context(channel=elsewhere)):
            self.assertEqual((await self.success("list_tasks", ctx=ctx))["tasks"], [theirs] if ctx is other else [])
            for name, args in (("get_task", {"task_id": mine["task_id"]}), ("cancel_task", target(mine)),
                               ("update_task", {**target(mine), "objective": "Stolen."})):
                result = await self.invoke(name, args, ctx=ctx)
                self.assertEqual(result.error["code"], "TASK_NOT_FOUND")
                self.assertIsNone(result.data)
        self.assertEqual((await self.store.list_owned(self.scope))[0].objective, OBJECTIVE)
        dm = self.add_channel(40, None, kind=ChannelType.private, recipient=self.owner)
        private = await self.success("schedule_task", ONCE, ctx=self.command_context(channel=dm))
        self.assertEqual((private["channel_id"], private["guild_id"]), ("40", None))
        dm_row, = (await self.success("list_tasks", ctx=self.command_context(channel=dm)))["tasks"]
        self.assertEqual(dm_row["task_id"], private["task_id"])
        dm.recipient = self.other
        self.assertFalse((await self.invoke("list_tasks", ctx=self.command_context(channel=dm))).success)
        dispatcher = self.dispatcher()
        self.members.pop(self.owner.id)
        self.assertFalse((await self.invoke("get_task", {"task_id": mine["task_id"]}, dispatcher=dispatcher)).success)

    async def test_invalid_arguments_rejected_and_conversions_require_explicit_intent(self):
        for args in ({"query": "Linux report"}, {"state": "paused"}, {"owner_id": "12"}):
            self.assertEqual((await self.invoke("list_tasks", args)).error["code"], "INVALID_ARGUMENT")
        self.assertEqual((await self.invoke("list_tasks", {"before_id": "bad"})).error["code"], "TASK_INVALID_ID")
        for args in ({"owner_id": "12"}, {"channel_id": "88"}, {"guild_id": "31"}, {"objective": " "},
                     {"objective": "A" * 1501}, {"recurrence": {"frequency": "daily", "extra": 1}}):
            self.assertEqual((await self.invoke("schedule_task", {**ONCE, **args})).error["code"], "INVALID_ARGUMENT")
        self.assertEqual((await self.invoke("schedule_task", {"objective": OBJECTIVE})).error["code"], "INVALID_TASK_SCHEDULE")
        self.assertEqual(await self.store.list_owned(self.scope), [])
        first = await self.success("schedule_task", ONCE)
        self.assertEqual((await self.invoke("pause_task", target(first))).error["code"], "TASK_INVALID_STATE")
        self.assertEqual((await self.invoke("cancel_task", {"task_id": first["task_id"]})).error["code"], "INVALID_ARGUMENT")
        self.assertEqual((await self.invoke("update_task", target(first))).error["code"], "TASK_INVALID_UPDATE")
        daily = await self.success("update_task", {**target(first), "recurrence": DAILY["recurrence"]})
        moved = await self.success("update_task", {**target(daily), "when": "2027-01-22"})
        self.assertEqual(moved["recurrence"], daily["recurrence"])
        self.assertEqual(moved["next_at_local"], "2027-01-22T10:00:00-05:00")
        invalid = await self.invoke("update_task", {**target(moved), "recurrence": {"end": {"count": 2, "clear_count": True}}})
        self.assertEqual(invalid.error["code"], "INVALID_TASK_SCHEDULE")
        once = await self.success("update_task", {**target(moved), "recurrence": {"frequency": "once"}, "when": ONCE["when"]})
        self.assertIsNone(once["recurrence"])
        self.assertEqual(once["task_id"], first["task_id"])
