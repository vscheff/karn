from asyncio import CancelledError, Lock, TimeoutError, sleep, wait_for
from collections import OrderedDict
from dataclasses import dataclass
from discord import AllowedMentions, ChannelType, ClientException, Embed, File, HTTPException, Interaction, Message
from discord.app_commands import ContextMenu
from discord.ext.tasks import loop
from discord.ext.commands import Bot, Cog, Context, errors, hybrid_command
from discord.utils import DEFAULT_FILE_SIZE_LIMIT_BYTES
from functools import partial
from io import BytesIO
from logging import getLogger
from math import isfinite
from mysql.connector.errorcode import ER_DATA_TOO_LONG
from mysql.connector.errors import DataError
from os import getenv, name as os_name
from random import choice, randint
from re import IGNORECASE, match, search, sub
from requests import post
from socket import SO_REUSEADDR, SOL_SOCKET, socket
from time import monotonic


# Local dependencies
from src.global_vars import FILE_ROOT_DIR
import src.help_messages as hlp
from src.LLM.agent import Agent
from src.LLM.client import OpenAIClient
from src.LLM.confirmation import ConfirmationLimits
from src.LLM.context import FILE_COMPLETION_TEMP, GENESIS_MESSAGE, MAX_INPUT_TOKENS, MODEL, UNSOLICITED_GENESIS, \
                            build_context, build_context_from_file, get_token_len, unwrap_discord_reply
from src.LLM.discord_access import DiscordInvocation, DiscordReadError, DiscordReadSettings
from src.LLM.discord_tools import DISCORD_TOOLS
from src.LLM.memory_context import AutoMemorySettings, add_initial_memories
from src.LLM.memory_tools import MEMORY_TOOLS, MemoryInvocation
from src.LLM.native_tools import NativeInvocation, NativeSettings, SearchImage
from src.LLM.reminder_tools import REMINDER_LIFECYCLE_TOOLS
from src.LLM.scheduled_task_tools import TASK_TOOLS
from src.LLM.self_tools import SELF_TOOLS, SelfDiscovery, build_metadata
from src.LLM.session import AgentLimits, AgentSession, DEFAULT_REASONING, DEFAULT_VERBOSITY
from src.LLM.usage import attempt, speech_origin
from src.LLM.terminal_tools import TERMINAL_TOOL, TerminalInvocation
from src.LLM.tools import DISENGAGE_TOOL, SILENCE_TOOL, SILENT_DECISIONS, TOOLS
from src.utils import DEFAULT_TTS_SPEED, DEFAULT_TTS_VOICE, SOCKET_PORT, SOCKET_TIMEOUT, SUPPORTED_SPEEDS, \
                      SUPPORTED_VOICES, get_cursor, get_flags, get_id_from_mention, get_json_from_socket, \
                      is_slash_command, package_message, run_blocking, send_tts_if_in_vc, smart_typing, text_to_speech
from src.util_objects import BoTracker

LEONARDO_API_KEY = getenv("LEONARDO_TOKEN")
LEONARDO_WEBHOOK_AUTH = getenv("LEONARDO_WEBHOOK")

DEFAULT_LEONARDO_MODEL = "b2614463-296c-462a-9586-aafdb8f00e36"
LEONARDO_URL = "https://cloud.leonardo.ai/api/rest/v1/generations"

# Project specific constants
MIN_MESSAGE_LEN = 4                                     # Minimum message length bot will respond to
RUDE_MESSAGES_FILENAME = "rude.txt"                     # File containing phrases the bot considers "rude"
RUDE_RESPONSE_FILENAME = "respond_rude.txt"             # File containing responses to "rude" messages
NICE_MESSAGES_FILENAME = "nice.txt"                     # File containing phrases the bot considers "nice"
NICE_RESPONSE_FILENAME = "respond_nice.txt"             # File containing responses to "nice" messages
AI_DESCRIPTOR_FILENAME = "descriptor.txt"               # File containing alternate self-descriptors of the bot
DEFAULT_RUDE_MESSAGE = "shut up"                        # Phrase to consider "rude" if file not found
DEFAULT_RUDE_RESPONSE = "I will leave, my apologies."   # Response to "rude" messages if file not found
DEFAULT_NICE_MESSAGE = "good job"                       # Phrase to consider "nice" if file not found
DEFAULT_NICE_RESPONSE = "Thanks, I aim to please!"      # Response to "nice" messages if file not found
DEFAULT_DESCRIPTOR = "your humble assistant"            # Self-descriptor to use if file not found
REPLY_UPPER_LIMIT = 100                                 # Upper limit for unprompted reply chance
ERROR_MESSAGE = "An error occured while trying to generate your message. Please try again later."
MAX_CHANNEL_CONTEXT_CHARS = 4096                        # Genesis.content in setup/discord.sql
CONTEXT_TOO_LONG = "Input genesis message is too long. Context was not set."

@dataclass(frozen=True)
class Engagement:
    expires_at: float


class AI(Cog):

    # param          bot - our client
    # param         conn - connection to the SQL database
    #  attr reply_chance - discretionary opportunity chance per channel, default 1%
    def __init__(self, bot: Bot, conn, memory_service=None):
        self.bot = bot
        self.conn = conn
        self.memory_service = memory_service
        self.reply_chance = {}
        self.discretionary_in_flight = set()
        self.pending_engaged = {}
        self.engagements = OrderedDict()
        self.engagement_seconds = float(getenv("AGENT_ENGAGEMENT_SECONDS") or 180)
        if not isfinite(self.engagement_seconds) or self.engagement_seconds < 0:
            raise ValueError("AGENT_ENGAGEMENT_SECONDS must be finite and nonnegative")
        self.force_discretionary_channel = getenv("AGENT_FORCE_DISCRETIONARY_CHANNEL_ID")
        self.agent = Agent(OpenAIClient())
        self.agent_limits = AgentLimits.from_env()
        self.auto_memory_settings = AutoMemorySettings.from_env()
        self.confirmation_limits = ConfirmationLimits.from_env()
        self.native_settings = NativeSettings.from_env()
        self.discord_settings = DiscordReadSettings.from_env()
        self.build_metadata = build_metadata()
        self.reasoning_effort = getenv("AGENT_REASONING_EFFORT") or DEFAULT_REASONING
        self.verbosity = getenv("AGENT_VERBOSITY") or DEFAULT_VERBOSITY
        self.image_generation_lock = Lock()
        self.trackers = {}

        self.generate_menu = ContextMenu(name="Generate image", callback=self.generate_from_message)
        bot.tree.add_command(self.generate_menu)

    # Import "rude" phrases from input file
    def get_rude_messages(self, guild_id):
        try:
            with open(f"{FILE_ROOT_DIR}/{guild_id}/{RUDE_MESSAGES_FILENAME}", 'r') as in_file:
                return [i.strip().lower() for i in in_file.readlines()]
        except FileNotFoundError:
            return [DEFAULT_RUDE_MESSAGE]

    # Import "nice" phrases from input file
    def get_nice_messages(self, guild_id):
        try:
            with open(f"{FILE_ROOT_DIR}/{guild_id}/{NICE_MESSAGES_FILENAME}", 'r') as in_file:
                return [i.strip().lower() for i in in_file.readlines()]
        except FileNotFoundError:
            return [DEFAULT_NICE_MESSAGE]

    # Import self descriptors from input file
    def get_descriptors(self, guild_id):
        try:
            with open(f"{FILE_ROOT_DIR}/{guild_id}/{AI_DESCRIPTOR_FILENAME}", 'r') as in_file:
                return [i.strip() for i in in_file.readlines()]
        except FileNotFoundError:
            return [DEFAULT_DESCRIPTOR]
    
    async def generate_from_message(self, interaction: Interaction, message: Message):
        ctx = await Context.from_interaction(interaction)
        ctx.message = message
        await self.generate(ctx, query=message.content)

    @hybrid_command(help=hlp.GENERATE_FULL,
                    brief="Generate an image",
                    aliases=["gen"])
    async def generate(self, ctx, *, query: str):
        flags, prompt = get_flags(query, join=True, make_dic=True, no_args=['p', 'v'])

        if not prompt:
            return await ctx.send("You must include a prompt used to generate the image. Please use `$help generate` for more information.")

        try:
            num_images = int(flags.get('c', 1))
            if not 1 <= num_images <= 8:
                raise ValueError
        except ValueError:
            return await ctx.send("Invalid argument given for number of images. "
                                  "Please use a valid integer. Use `$help generate` for more information.")

        _, generation, error = await self.request_images(ctx, prompt, num_images, enhance_prompt='p' not in flags)
        if error:
            return await ctx.send(error)

        await self.send_generated_images(ctx.send, generation)

        if 'v' in flags:
            await ctx.send(f"||{generation['prompt']}||")

    async def request_images(self, ctx, prompt, num_images=1, enhance_prompt=True):
        msg = await ctx.send(f"Generating your image{'' if num_images == 1 else 's'}...")
        headers = {
            'accept': 'application/json',
            'authorization': f'Bearer {LEONARDO_API_KEY}',
            'content-type': 'application/json',
        }
        json_data = {
            "enhancePrompt": enhance_prompt,
            'modelId': DEFAULT_LEONARDO_MODEL,
            'num_images': num_images,
            "presetStyle": "DYNAMIC",
            'prompt': prompt,
        }

        generation_id = generation = None
        try:
            async with smart_typing(ctx), self.image_generation_lock:
                with socket() as listener:
                    listener.setblocking(False)
                    if os_name != 'nt':
                        listener.setsockopt(SOL_SOCKET, SO_REUSEADDR, 1)
                    listener.bind(("127.0.0.1", SOCKET_PORT))
                    listener.listen(1)
                    with attempt("leonardo", "image", DEFAULT_LEONARDO_MODEL, images_requested=num_images) as call:
                        response = call.response = await run_blocking(post, LEONARDO_URL, headers=headers, json=json_data,
                                                                      timeout=SOCKET_TIMEOUT, allow_redirects=False)
                    job = response.json()
                    if "error" in job and response.status_code < 500:
                        return None, None, "Unable to generate that image. Try modifying your prompt."

                    response.raise_for_status()
                    generation_id = job["sdGenerationJob"]["generationId"]
                    if not isinstance(generation_id, str) or not generation_id:
                        raise ValueError("Leonardo did not return a generation ID")
                    generation = await wait_for(get_json_from_socket(listener, LEONARDO_WEBHOOK_AUTH, generation_id),
                                                timeout=SOCKET_TIMEOUT)

            if not generation["images"]:
                return generation_id, None, "Unable to retrieve image. Please try again later."
            return generation_id, generation, None
        except TimeoutError:
            return generation_id, None, "Unable to retrieve image. Please try again later."
        except PermissionError:
            return generation_id, None, "An error occured, please try again."
        finally:
            if not generation or not generation.get("images") or not is_slash_command(ctx):
                await msg.delete(delay=0)

    @staticmethod
    async def send_generated_images(send, generation):
        for image in generation["images"]:
            await send(image["url"])

    @generate.error
    async def generate_error(self, ctx, error):
        if isinstance(error, errors.MissingRequiredArgument):
            await ctx.send("You must include a query used to generate the image.\n"
                           "Example: `$generate a kitten dressed as a cowboy`\n\n"
                           "Please use `$help generate` for more information.")
            error.handled = True

    @hybrid_command(help=hlp.JOIN_FULL,
                    brief="Add bot to your voice channel")
    async def join(self, ctx):
        try:
            await ctx.author.voice.channel.connect()
        except AttributeError:
            return await ctx.send("You must currently be in a voice channel to use this command.")
        except ClientException:
            if ctx.author.voice.channel == ctx.guild.voice_client.channel:
                return await ctx.send("I'm already in your channel!")
            
            await ctx.guild.voice_client.move_to(ctx.author.voice.channel)
       
        if not self.check_empty_channel.is_running():
            self.check_empty_channel.start()
        
        if is_slash_command(ctx):
            await ctx.send(f"I have joined *{ctx.author.voice.channel.name}*", ephemeral=True)

    async def join_voice_channel(self, channel):
        try:
            await channel.connect()
        except ClientException:
            await channel.guild.voice_client.move_to(channel)


    @hybrid_command(help=hlp.LEAVE_FULL,
                    brief="Remove bot from a voice channel")
    async def leave(self, ctx):
        try:
            await ctx.message.guild.voice_client.disconnect()
        except AttributeError:
            return await ctx.send("I am not currently in any voice channels. Try using `$join` first!")

        if is_slash_command(ctx):
            await ctx.send("I have disconnected from the voice channel", ephemeral=True)

    @loop(seconds=20)
    async def check_empty_channel(self):
        if not self.bot.voice_clients:
            self.check_empty_channel.stop()
            return

        for client in self.bot.voice_clients:
            if len(client.channel.members) < 2:
                await client.disconnect()

    @hybrid_command(help=hlp.SAY_FULL.format(voices=', '.join(SUPPORTED_VOICES)),
                    brief="Say something in a voice channel")
    async def say(self, ctx, *, content: str):
        if not ctx.author.voice:
            await ctx.send("You must currently be in a voice channel to use this command.", ephemeral=True)
            return

        flags, not_flags = get_flags(content, join=True, make_dic=True)
        voice = flags.get('v', DEFAULT_TTS_VOICE).lower()

        if voice not in SUPPORTED_VOICES:
            await ctx.send("The selected voice is not supported.\nPlease use `$help say` for a list of supported voices.", ephemeral=True)
            return

        try:
            speed = float(flags.get('s', DEFAULT_TTS_SPEED))
        
            if not SUPPORTED_SPEEDS[0] <= speed <= SUPPORTED_SPEEDS[1]:
                raise ValueError
        except ValueError:
            await ctx.send("You must use a real number in the range [0.25, 4.0] for speed.\nPlease use `$help say` for more information.", ephemeral=True)
            return

        user_channel = ctx.author.voice.channel
        v_client = ctx.guild.voice_client
        prev_channel = v_client.channel if v_client else None

        if not v_client:
            v_client = await user_channel.connect()
            temp_join = True
        elif v_client.channel != user_channel:
            await v_client.move_to(user_channel)
            temp_join = True
        else:
            temp_join = False

        if is_slash_command(ctx):
            await ctx.interaction.response.defer(ephemeral=True)

        await text_to_speech(not_flags, ctx.message.guild.voice_client, voice=voice, speed=speed)

        if temp_join:
            while v_client.is_playing():
                await sleep(1)

            await sleep(1)

            if prev_channel:
                await v_client.move_to(prev_channel)
            else:
                await v_client.disconnect()

        if is_slash_command(ctx):
            await ctx.send("Message succesfully played.", ephemeral=True)

    @say.error
    async def say_error(self, ctx, error):
        if isinstance(error, errors.MissingRequiredArgument):
            await ctx.send("You must include a message that will be read aloud.\n"
                           "Example: `$say I will read this message aloud`\n\n"
                           "Please use `$help say` for more information.")
            error.handled = True

    def check_skip(self, ctx):
        if ctx.message.author.id in self.trackers:
            return self.trackers[ctx.message.author.id].check_skip()
        
        self.trackers[ctx.message.author.id] = BoTracker(ctx.message.author.id)
        
        return False

    # $prompt command for users to submit prompts to the language model
    # param   args - will contain the prompt to send
    # param author - used by `send_reply()` to forward author name from message
    @hybrid_command(help=hlp.PROMPT_FULL,
                    brief="Generates natural language",
                    aliases=["chat", "promt"])
    async def prompt(self, ctx, *, inp_prompt: str=None):
        await self.make_llm_request(ctx, inp_prompt=inp_prompt if is_slash_command(ctx) else None)

    def active_engagement(self, channel_id, now):
        # Every refresh moves to the end, so expired windows form a prefix even for idle channels.
        while self.engagements and next(iter(self.engagements.values())).expires_at <= now:
            self.engagements.popitem(last=False)
        return self.engagements.get(channel_id)

    def contribution_delivered(self, channel_id):
        self.reply_chance.pop(channel_id, None)
        if not self.engagement_seconds:
            return "disabled"
        now = monotonic()
        previous = self.active_engagement(channel_id, now)
        self.engagements[channel_id] = Engagement(now + self.engagement_seconds)
        self.engagements.move_to_end(channel_id)
        return "refreshed" if previous else "established"

    async def make_llm_request(self, ctx, *, inp_prompt=None, prompted=True, selection_chance=None, engagement=None):
        trigger = ctx.message
        if trigger.author.bot and self.check_skip(ctx):
            return

        channel_id = trigger.channel.id
        now = monotonic()
        active = self.active_engagement(channel_id, now)
        remaining = max(0, active.expires_at - now) if active else 0
        outcome = "preserved" if active else "inactive"
        delivered = False

        def on_delivery():
            nonlocal delivered, outcome
            transition = self.contribution_delivered(channel_id)
            if not delivered:
                outcome = transition
            delivered = True

        # Only explicit prompts can select API modes or load a prompt file.
        flags = {}
        if prompted:
            prompt_text = trigger.content if inp_prompt is None else inp_prompt
            # Accept the old -w option so existing prompts still parse.
            flags, _ = get_flags(prompt_text, make_dic=True, no_args=['c', 'w'])
            if flags is None:
                await ctx.send("Invalid prompt options. Use `$help prompt` for more information.")
                return

        file_context = 'f' in flags
        chat_completion = file_context or 'c' in flags
        discord = None if file_context else DiscordInvocation.from_context(self.discord_settings, ctx, trigger, prompted)
        if not file_context and discord is None:
            return
        native = None
        if not chat_completion:
            attachments = tuple(trigger.attachments) if prompted and not trigger.author.bot and trigger.author.id == ctx.author.id else ()
            guild_limit = getattr(ctx.guild, "filesize_limit", DEFAULT_FILE_SIZE_LIMIT_BYTES)
            post = partial(send_native_result, ctx, discord=discord, on_delivery=on_delivery)
            native = NativeInvocation(self.native_settings, post,
                                      attachment_limit=getattr(ctx, "filesize_limit", guild_limit), inputs=attachments)
        discovery = None if chat_completion or not prompted else SelfDiscovery(self.build_metadata, self.read_channel_settings)
        terminal = None
        if not chat_completion and prompted and discord.guild_id is not None:
            reserved = tuple(name.removesuffix(".txt") for name in (
                RUDE_MESSAGES_FILENAME, RUDE_RESPONSE_FILENAME, NICE_MESSAGES_FILENAME, NICE_RESPONSE_FILENAME,
                AI_DESCRIPTOR_FILENAME,
            ))
            terminal = TerminalInvocation(self.confirmation_limits, reserved_files=reserved)
        tools = () if chat_completion else (TOOLS + REMINDER_LIFECYCLE_TOOLS + (DISCORD_TOOLS if discord.enabled else ())
                                            + (SELF_TOOLS if discovery else ()))
        if not chat_completion and discord.can_manage_tasks and "ScheduledTasks" in getattr(self.bot, "cogs", {}):
            tools += TASK_TOOLS
        if terminal:
            tools += (TERMINAL_TOOL,)
        if not prompted and not chat_completion:
            tools += (SILENCE_TOOL,)
            if engagement:
                tools += (DISENGAGE_TOOL,)
        memory = None
        if self.memory_service and not chat_completion and (prompted or (discord.guild_id is not None and not discord.author_is_bot)):
            memory = MemoryInvocation(self.memory_service)
            if prompted:
                tools += MEMORY_TOOLS
        session = AgentSession(user_id=ctx.author.id, guild_id=ctx.guild.id if ctx.guild else None,
                               channel_id=ctx.channel.id, message_id=trigger.id, model=MODEL,
                               chat_completion=chat_completion, tools=tools,
                               reasoning_effort="none" if file_context else self.reasoning_effort,
                               verbosity=self.verbosity, temperature=FILE_COMPLETION_TEMP if file_context else None,
                               limits=self.agent_limits, native=native, discord=discord, self_discovery=discovery, terminal=terminal,
                               memory=memory, on_delivery=on_delivery, engaged=engagement is not None)

        channel_context = []

        async def initial_context():
            if file_context:
                if ctx.guild is None:
                    raise FileNotFoundError
                return build_context_from_file(ctx.guild.id, flags['f'])

            channel_context.extend(self.read_channel_context(session.channel_id))
            genesis = UNSOLICITED_GENESIS if session.unsolicited else GENESIS_MESSAGE
            developer_messages = [genesis.copy()]
            developer_messages.extend({"role": "developer", "content": content} for content in channel_context)
            items, tokens = await build_context(trigger, self.bot.user, developer_messages, session, inp_prompt)
            if memory:
                return await add_initial_memories(session, items, tokens, self.auto_memory_settings)
            return items, tokens

        error = None
        decision = None
        stale = False
        try:
            await self.agent.run(session, ctx, initial_context)
            if session.status == "completed" and session.detail in SILENT_DECISIONS:
                decision = session.detail
                if decision == "disengage":
                    # Compare window identity, even when two deliveries share a clock tick.
                    current = self.active_engagement(channel_id, monotonic())
                    stale = current is None or current is not engagement
                    if not stale:
                        del self.engagements[channel_id]
                        outcome = "terminated"
                return
            await self.deliver_reply(ctx, session, channel_context, file_context)
        except (CancelledError, Exception) as exc:
            error = type(exc).__name__
            raise
        finally:
            if decision is None:
                decision = "participate" if delivered or session.reply.strip() else "none"
            if outcome == "preserved" and not self.active_engagement(channel_id, monotonic()):
                outcome = "expired"
            forced = session.invocation_mode == "discretionary" and self.force_discretionary_channel == str(channel_id)
            getLogger("discord.karn.agent").info(
                "Agent %s mode=%s channel=%s selection_chance=%s forced=%s decision=%s delivered=%s reset=%s error=%s "
                "engagement_active=%s engagement_seconds=%g remaining_seconds=%.3f probability_bypassed=%s engagement=%s stale=%s",
                session.invocation_id, session.invocation_mode, channel_id, selection_chance, forced, decision,
                delivered, delivered, error, bool(active), self.engagement_seconds, remaining, forced or session.engaged, outcome, stale)
        if session.reply_source and delivered:
            getLogger("discord.karn.agent").info("Agent %s final reply delivered source=%s", session.invocation_id, session.reply_source)

    async def deliver_reply(self, ctx, session, channel_context, file_context):
        trigger, discord = ctx.message, session.discord
        if session.status == "context_missing":
            return await ctx.send("Input file not found. Use `$ls` to view available input files.")
        reply = session.reply if file_context else unwrap_discord_reply(session.reply, trigger, session.user_id)
        on_delivery = session.on_delivery if reply.strip() else None
        delivery_notice = get_native_delivery_notice(session.native)
        if session.status != "completed":
            notice = get_agent_notice(session)
            if not notice:
                return
            if not reply.strip():
                return await ctx.send(notice)

            reply = f"{reply}\n\n{notice}"
        elif delivery_notice:
            reply = f"{reply}\n\n{delivery_notice}" if reply.strip() else delivery_notice
        elif not reply.strip():
            return

        # Apply default self-descriptors to prose while preserving structured examples and code.
        if (ctx.guild is not None and session.reply_source is None and not any(content.strip() for content in channel_context)
                and not reply.lstrip().startswith('"') and not any(marker in reply for marker in ('{', '[', '`', '~~~'))):
            descriptors = self.get_descriptors(ctx.guild.id)
            # https://regex101.com/r/oWjuWt/2
            reply = sub("([aA]s|I am)* an* (?:digital)*(?:virtual)*(?:responsible)*(?:time-traveling)* *(?:golem)* "
                        "*(?:AI|digital|artificial intelligence|language model)"
                        "(?: language)*(?: text-based)*(?: model)*(?: assistant)*",
                        r"\1 " + choice(descriptors),
                        reply)

        if not reply.strip():
            return await ctx.send(ERROR_MESSAGE)

        if discord and (discord.used or session.reminder_confirmations):
            await package_message(reply, ctx, multi_send=True, suppress_embeds=True, allowed_mentions=AllowedMentions.none(),
                                  on_delivery=on_delivery)
        else:
            await package_message(reply, ctx, multi_send=True, suppress_embeds=bool(session.native and session.native.has_citations),
                                  on_delivery=on_delivery)

        if not discord or not (discord.retrieved_data or discord.restricted_history):
            token = speech_origin.set((session.invocation_id, session.invocation_mode))
            try:
                await send_tts_if_in_vc(self.bot, ctx.message.author, reply)
            finally:
                speech_origin.reset(token)

    # $set_context command used to set the genesis message of a channel
    @hybrid_command(help=hlp.SET_CONTEXT_FULL,
                    brief="Set a new genesis message",
                    aliases=["context"])
    async def set_context(self, ctx, *, message: str=None):
        content = message
        # Consume leading command options and preserve the rest as written. -o is a legacy alias.
        while content and (option := match(r"\s*-([co]+)(?:\s|\Z)", content)):
            if 'c' in option[1]:
                content = None
                break
            content = content[option.end():]
        token_len = self.save_channel_context(ctx.channel.id, content, replace=True)

        if token_len is None:
            return await ctx.send(CONTEXT_TOO_LONG)
        if content is None:
            return await ctx.send("System context message has been reset to default settings")

        await ctx.send(f"New genesis message of length {token_len} has been set!")

    @hybrid_command(help=hlp.ADD_CONTEXT_FULL,
                    brief="Add additional system context")
    async def add_context(self, ctx, *, message: str):
        token_len = self.save_channel_context(ctx.channel.id, message)
        if token_len is None:
            return await ctx.send(CONTEXT_TOO_LONG)

        await ctx.send(f"New system context message of length {token_len} has been added!")

    def save_channel_context(self, channel_id, content, *, replace=False):
        token_len = 0
        if content is not None:
            if len(content) > MAX_CHANNEL_CONTEXT_CHARS:
                return None
            token_len = get_token_len({"role": "developer", "content": content})
            if token_len > MAX_INPUT_TOKENS:
                return None

        cursor = get_cursor(self.conn)
        try:
            if replace:
                cursor.execute("DELETE FROM Genesis WHERE channel_id = %s", [channel_id])
            if content is not None:
                cursor.execute("INSERT INTO Genesis (channel_id, content) VALUES (%s, %s)", [channel_id, content])
            self.conn.commit()
        except Exception as error:
            self.conn.rollback()
            if isinstance(error, DataError) and error.errno == ER_DATA_TOO_LONG:
                return None
            raise
        finally:
            cursor.close()

        return token_len

    def read_channel_context(self, channel_id):
        cursor = get_cursor(self.conn)
        try:
            cursor.execute("SELECT content FROM Genesis WHERE channel_id = %s ORDER BY context_id", [channel_id])
            return [row[0] for row in cursor.fetchall()]
        finally:
            cursor.close()
    
    @add_context.error
    async def add_context_error(self, ctx, error):
        if isinstance(error, errors.MissingRequiredArgument):
            await ctx.send("You must include a system context message with this command.\n"
                           "Example: `$add_context Respond using only Lovecraftian speech`\n\n"
                           "Please use `$help add_context` for more information.")
            error.handled = True

    @hybrid_command(help=hlp.VIEW_CONTEXT_FULL,
                    brief="View system context messages")
    async def view_context(self, ctx):
        if not (context := self.read_channel_context(ctx.channel.id)):
            await ctx.send("No system context messages set for this channel. Try using `$add_context` first!")
        else:
            response = "\n* ".join(context)
            await ctx.send(f"System context messages for this channel:\n* {response}")

    @hybrid_command(help=hlp.IGNORE_FULL,
                    brief="Toggle unprompted responses")
    async def ignore(self, ctx, *, args: str=None):
        flags, args = get_flags(args)

        if 'c' in flags:
            channel = get_id_from_mention(args[0]) if args else ctx.channel.id
            
            if channel is None:
                return await ctx.send("Invalid channel. Please send channel in the format: #channel\n"
                                      "Use `$help ignore` for more information")

            return await self.ignore_channel(ctx, channel)

        cursor = get_cursor(self.conn)

        respond = False

        cursor.execute("SELECT respond FROM Users WHERE user_id = %s", [ctx.author.id])

        if not (result := cursor.fetchall()):
            cursor.execute("INSERT INTO Users (user_id, respond) VALUES (%s, %s)", [ctx.author.id, 0])
        elif result[0][0]:
            cursor.execute("UPDATE Users SET respond = 0 WHERE user_id = %s", [ctx.author.id])
        else:
            cursor.execute("UPDATE Users SET respond = 1 WHERE user_id = %s", [ctx.author.id])
            respond = True

        self.conn.commit()
        cursor.close()

        if respond:
            await ctx.send("I will now occasionally respond your messages without being prompted.")
        else:
            await ctx.send("I will no longer respond to your messages without being prompted.")

    async def ignore_channel(self, ctx, channel):
        cursor = get_cursor(self.conn)

        respond = False

        cursor.execute("SELECT respond FROM Channels WHERE channel_id = %s", [channel])

        if not (result := cursor.fetchall()):
            cursor.execute("INSERT INTO Channels (channel_id, respond) VALUES (%s, %s)", [channel, 0])
        elif result[0][0]:
            cursor.execute("UPDATE Channels SET respond = 0 WHERE channel_id = %s", [channel])
        else:
            cursor.execute("UPDATE Channels SET respond = 1 WHERE channel_id = %s", [channel])
            respond = True

        self.conn.commit()
        cursor.close()

        if respond:
            await ctx.send(f"I will now occasionally respond to messages in <#{channel}> without being prompted.")
        else:
            await ctx.send(f"I will no longer respond to messages in <#{channel}> without being prompted.")

    @staticmethod
    def channel_unprompted_replies_enabled(cursor, channel_id):
        cursor.execute("SELECT respond FROM Channels WHERE channel_id = %s", [channel_id])
        rows = cursor.fetchall()
        return bool(not rows or rows[0][0])

    def read_channel_settings(self, channel_id):
        cursor = get_cursor(self.conn)
        try:
            unprompted = self.channel_unprompted_replies_enabled(cursor, channel_id)
            cursor.execute("SELECT EXISTS(SELECT 1 FROM Genesis WHERE channel_id = %s)", [channel_id])
            return {"unprompted_replies_enabled": unprompted, "custom_context_configured": bool(cursor.fetchone()[0])}
        finally:
            cursor.close()

    def unsolicited_enabled(self, msg):
        cursor = get_cursor(self.conn)
        try:
            cursor.execute("SELECT respond FROM Users WHERE user_id = %s", [msg.author.id])
            result = cursor.fetchall()
            return (not result or result[0][0]) and self.channel_unprompted_replies_enabled(cursor, msg.channel.id)
        finally:
            cursor.close()

    # Called to read through server messages and feed them into the $prompt command if necessary
    async def send_reply(self, msg):
        if msg.guild is None and msg.channel.type == ChannelType.private and not msg.author.bot:
            return await self.make_llm_request(await self.bot.get_context(msg))

        # Check if the message contains the bot's name (Karn) but not as a voted item (Karn++ or Karn--)
        # https://regex101.com/r/qA25Ux/1
        mentioned = any(user.id == self.bot.user.id for user in getattr(msg, "mentions", ()))
        if mentioned or search(r"[Kk]arn(?:\Z|[^+\-])", msg.clean_content):
            clean_lower = msg.clean_content.lower()
            
            if msg.guild is not None:
                rude_messages = self.get_rude_messages(msg.guild.id)

                # If the message contains a rude phrase, reply with a response to rude messages
                # https://regex101.com/r/isXc6g/1
                if any(search(fr"(?:\A| ){i}(?:\Z| )", clean_lower, flags=IGNORECASE)
                       for i in rude_messages):
                    reply = get_random_response(msg.guild.id, rude=True)
                    await msg.add_reaction("\N{PENSIVE FACE}")
                    await msg.channel.send(reply)
                    self.contribution_delivered(msg.channel.id)
                    await send_tts_if_in_vc(self.bot, msg.author, reply)
                    return

                nice_messages = self.get_nice_messages(msg.guild.id)

                # If the message contains a nice phrase, reply with a response to nice messages
                if any(search(fr"(?:\A| ){i}(?:\Z| )", clean_lower, flags=IGNORECASE)
                       for i in nice_messages):
                    reply = get_random_response(msg.guild.id, rude=False)
                    await msg.add_reaction("\N{PINK HEART}")
                    await msg.channel.send(reply)
                    self.contribution_delivered(msg.channel.id)
                    await send_tts_if_in_vc(self.bot, msg.author, reply)
                    return

            return await self.make_llm_request(await self.bot.get_context(msg))

        channel_id = msg.channel.id
        engagement = self.active_engagement(channel_id, monotonic())
        if not engagement:
            if channel_id in self.discretionary_in_flight:
                return
            if len(msg.clean_content) < MIN_MESSAGE_LEN or len(msg.clean_content.split()) <= 1:
                return

        # Don't respond to messages that only contain tags
        # https://regex101.com/r/acF54R/3
        if all(search(r"^<(?:@[!&]?|#)\d+>$|@everyone|@here", word) for word in msg.content.split()):
            return

        # Don't respond to messages that contain only a voted item (i.e. "python++")
        # https://regex101.com/r/9eJZfe/2
        if search(r"\A(?:\([\w\s']+\)|[\w']+)(?:--|\+\+)", msg.content):
            return

        if not self.unsolicited_enabled(msg):
            return

        if channel_id in self.discretionary_in_flight:
            # Keep the latest eligible follow-up. Earlier messages remain in authorized history.
            self.pending_engaged[channel_id] = (msg, engagement)
            return

        if not engagement:
            chance = self.reply_chance.get(channel_id, 1)
            if self.force_discretionary_channel != str(channel_id) and randint(1, REPLY_UPPER_LIMIT) > chance:
                if not randint(0, chance):
                    self.reply_chance[channel_id] = min(REPLY_UPPER_LIMIT, chance + 1)
                return

        # Reserve before the first await. Prompts and other channels can still proceed.
        self.discretionary_in_flight.add(channel_id)
        try:
            while True:
                ctx = await self.bot.get_context(msg)
                if engagement:
                    await self.make_llm_request(ctx, prompted=False, engagement=engagement)
                else:
                    await self.make_llm_request(ctx, prompted=False, selection_chance=chance)
                pending = self.pending_engaged.pop(channel_id, None)
                if not pending:
                    break
                msg, engagement = pending
                if not self.unsolicited_enabled(msg):
                    break
        finally:
            self.pending_engaged.pop(channel_id, None)
            self.discretionary_in_flight.discard(channel_id)

async def send_native_result(ctx, result, *, discord=None, on_delivery=None):
    if discord:
        try:
            await discord.verify_sources()
        except DiscordReadError:
            discord.outcomes["delivery_unverified"] += 1
            return "authorization_failed"
    if isinstance(result, SearchImage):
        embed = Embed(title=result.caption or "Image source", url=result.source)
        embed.set_image(url=result.url)
        try:
            await ctx.send(embed=embed)
        except HTTPException as error:
            if error.status not in (400, 403):
                raise
            await package_message(f"Image preview unavailable. [Image](<{result.url}>) · [Source](<{result.source}>)",
                                  ctx, multi_send=True, suppress_embeds=True, on_delivery=on_delivery)
            return "source_link"
    else:
        with BytesIO(result.data) as content:
            file = File(content, filename=result.filename)
            try:
                await ctx.send(file=file)
            finally:
                file.close()
    if on_delivery:
        on_delivery()


def get_native_delivery_notice(native):
    if not native:
        return ""

    failures = set()
    generated = any(kind == "image_generation" and status == "delivered" for (kind, _), status in native.deliveries.items())
    for (kind, _), status in native.deliveries.items():
        if status in ("delivered", "source_link") or (kind == "image_generation" and status == "delivery_limit" and generated):
            continue
        failures.add("generated files" if kind == "container_file" else "images")

    return f"I couldn't confirm delivery of all {' or '.join(sorted(failures))}." if failures else ""


def get_agent_notice(session):
    results = [(tool.name, tool.result) for tool in session.tool_history if tool.executed]
    receipts = session.reply_source == "reminder_confirmations" and bool(session.reply)
    delivered = sorted({name for name, result in results if result.delivered})
    confirmed = sorted({name for name, result in results if result.side_effect == "completed"
                        and not (receipts and name == "remind")
                        and (not result.delivered or not result.success)})
    uncertain = sorted({name for name, result in results if result.side_effect == "uncertain" or result.delivery_uncertain})
    native = session.native
    delivery_notice = get_native_delivery_notice(native)
    if (session.unsolicited and session.status not in ("blank_response", "output_limit")
            and not (receipts or confirmed or uncertain or delivery_notice)):
        return ""
    if session.status == "blank_response" and delivery_notice and not (receipts or "remind" in uncertain):
        return delivery_notice

    if session.status == "discord_access_unverified":
        notice = "I couldn't verify that the referenced Discord information can still be shared here."
    elif session.status == "budget_exhausted":
        limit = {"llm_requests": "model request", "tool_calls": "tool call", "duration": "time"}[session.detail]
        notice = f"I reached the {limit} limit for this request."
    elif session.status == "output_limit":
        notice = "I reached the output limit for this request."
    elif receipts or delivered or confirmed or uncertain or (native and (native.delivered or native.request_pending)):
        notice = "I couldn't finish the response."
    elif session.status == "blank_response":
        notice = ERROR_MESSAGE
    else:
        notice = "Sorry I am unable to assist currently. Please try again later."

    if delivered:
        notice += f" I already posted output from {', '.join(f'`{name}`' for name in delivered)}."
    if confirmed:
        notice += f" I confirmed changes made by {', '.join(f'`{name}`' for name in confirmed)}."
    if receipts and any(name == "remind" and result.error and result.side_effect == "none" and not result.delivered
                        for name, result in results):
        notice += " At least one reminder attempt was rejected."
    if uncertain:
        notice += f" I couldn't confirm all actions from {', '.join(f'`{name}`' for name in uncertain)}. Check what happened before retrying."
    if native and native.delivered:
        notice += " I already posted the available images or files."
    if delivery_notice:
        notice += f" {delivery_notice}"
    if native and native.request_pending:
        notice += " I stopped waiting locally. OpenAI may still be processing the last request."

    return notice


# Imports responses from the input file, and returns a random line from it
def get_random_response(guild_id, rude=True):
    filename = RUDE_RESPONSE_FILENAME if rude else NICE_RESPONSE_FILENAME
    filepath = f"{FILE_ROOT_DIR}/{guild_id}/{filename}"

    try:
        with open(filepath, 'r') as in_file:
            return choice(in_file.readlines())
    except FileNotFoundError:
        return DEFAULT_RUDE_RESPONSE if rude else DEFAULT_NICE_RESPONSE
