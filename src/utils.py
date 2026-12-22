from asyncio import get_running_loop, sleep
import discord
from json import loads
from mysql.connector.errors import OperationalError
from openai import OpenAI
import os
from pathlib import Path
from random import choices, randint
from re import DOTALL, MULTILINE, finditer, search
from shlex import split
from string import ascii_letters, digits

from src.global_vars import FILE_ROOT_DIR, TEMP_DIR
from src.LLM.usage import attempt, speech_origin
from src.util_objects import TerminalResult as TR

OPENAI_CLIENT = OpenAI(api_key=os.getenv("CHATGPT_TOKEN"), organization=os.getenv("CHATGPT_ORG"))

SUPPORTED_FILE_FORMATS = (".jpg", ".jpeg", ".JPG", ".JPEG", ".png", ".PNG", ".gif", ".gifv", ".webm", ".mp4", ".wav")
TTS_RAND_STR_LEN = 8

MAX_MSG_LEN = 2000

SUPPORTED_VOICES = ("alloy", "ash", "coral", "echo", "fable", "onyx", "nova", "sage", "shimmer")
SUPPORTED_SPEEDS = (0.25, 4.0)
DEFAULT_TTS_VOICE = "onyx"
DEFAULT_TTS_SPEED = 1.05

SOCKET_PORT = 8008
SOCKET_TIMEOUT = 8
SOCKET_BUFF_SIZE = 1024
MAX_WEBHOOK_BYTES = 1_000_000


# Ensures the SQL database is still connected, and returns a cursor from that connection
def get_cursor(conn, dictionary=False):
    try:
        return conn.cursor(dictionary=dictionary)
    except OperationalError:
        conn.connect()
        return conn.cursor(dictionary=dictionary)

def get_flags(args, join=False, make_dic=False, no_args=None, plus_args=False, shell=False):
    if args is None:
        return [], []

    arg_list = split(args) if shell else args.split()
    flags = []
    not_flags = []
    flag_dic = {}
    no_args = [] if no_args is None else no_args

    while arg_list:
        arg = arg_list.pop(0)
        
        if arg[0] == '-':
            if len(arg) == 2 and make_dic:
                try:
                    flag_dic[arg[1]] = None if arg[1] in no_args else arg_list.pop(0)
                except IndexError:
                    return None, None
            elif len(arg) == 1:
                not_flags.append(arg)
            elif make_dic:
                for char in arg[1:]:
                    flag_dic[char] = None
            else:
                flags.extend(arg[1:])
        elif plus_args and arg[0] == '+':
            if make_dic:
                flag_dic[arg[1:]] = None
            else:
                flags.append(arg[1:])
        else:
            not_flags.append(arg)

    if join:
        not_flags = ' '.join(not_flags)

    if make_dic:
        return flag_dic, not_flags

    return flags, not_flags

def get_id_from_mention(mention):
    # regex101.com/r/OeJ1dG/1
    if not (match := search(r"<#(\d+)>", mention)):
        return None

    return match.group(1)

async def get_json_from_socket(listener, auth, generation_id):
    event_loop = get_running_loop()
    while True:
        conn, _ = await event_loop.sock_accept(listener)
        with conn:
            conn.setblocking(False)
            data = bytearray()
            while message := await event_loop.sock_recv(conn, SOCKET_BUFF_SIZE):
                data.extend(message)
                if len(data) > MAX_WEBHOOK_BYTES:
                    raise ValueError("Image webhook payload is too large")

        json_data = loads(data)
        if not auth or json_data.get("authorization") != f"Bearer {auth}":
            raise PermissionError

        generation = json_data["content"]["data"]["object"]
        if generation.get("id") == generation_id:
            return generation

def get_lines_from_file(guild_id, filename, join=False, stdin=None):
    if not stdin:
        if not filename:
            return TR(stderr="You must include a filename with this command.\nUse `$help uniq` for more usage information.")

        filename = filename.lower()

        if search(r"\W", filename):
            return TR(stderr=f"Invalid filename: `{filename}`\nPlease only use word characters.", exit_code=1)

        try:
            from src.virtual_files import terminal_files
            lines = terminal_files(guild_id, FILE_ROOT_DIR).read_lines(filename)
        except FileNotFoundError:
            return TR(stderr=f"No file named \"{filename}\" found! Try using `$tee` first.", exit_code=2)
    else:
        lines = stdin.splitlines(keepends=True)

    return TR(stdout=''.join(lines) if join else lines, exit_code=0)

def get_readme():
    with open("README.md", 'r', encoding="utf-8") as infile:
        return infile.read()

def get_supported_filetype(images, randomize=True):
    while True:
        if not images:
            return None

        img = images.pop(randint(0, len(images) - 1) if randomize else 0)

        if is_supported_filetype(img):
            return img

def is_supported_filetype(filename):
    return (match := search(r"\.[a-zA-z\d]+\Z", filename)) and match.group() in SUPPORTED_FILE_FORMATS

def make_guild_dir(guild_id):
    filepath = f"{FILE_ROOT_DIR}/{guild_id}"
    if not os.path.isdir(filepath):
        os.makedirs(filepath)

async def package_message(obj, ctx, multi_send=False, *, suppress_embeds=False, allowed_mentions=None, on_delivery=None):
    if isinstance(obj, (int, float)):
        obj = str(obj)
    elif isinstance(obj, (list, set, tuple)):
        obj = ', '.join([str(i) for i in obj])
    elif isinstance(obj, dict):
        obj = ', '.join([str(i) for i in obj.items()])

    send_options = {"suppress_embeds": True} if suppress_embeds else {}
    if allowed_mentions is not None:
        send_options["allowed_mentions"] = allowed_mentions

    async def send(*args, **kwargs):
        await ctx.send(*args, **kwargs, **send_options)
        if on_delivery:
            on_delivery()

    if len(obj) <= MAX_MSG_LEN:
        await send(obj)

        return

    if multi_send:
        fence_pattern = (r"^[ \t]*```[^`\r\n]*\r?\n"
                         r".*?(?P<closing>^[ \t]*```(?=[ \t]*\r?$)|\Z)")
        matches = finditer(fence_pattern, obj, MULTILINE | DOTALL) if isinstance(obj, str) else ()
        blocks = (match for match in matches if match["closing"] and match.end() - match.start() <= MAX_MSG_LEN)
        block = next(blocks, None)
        links = (match for match in finditer(r"\[[^\]\r\n]+\]\(<https?://[^<>\s]+>\)", obj)
                 if match.end() - match.start() <= MAX_MSG_LEN)
        link = next(links, None)
        has_links = link is not None

        i = 0
        while i < len(obj):
            limit = i + MAX_MSG_LEN
            end_index = limit
            if limit <= len(obj):
                newline = obj[i:limit].rfind('\n')
                if newline != -1:
                    end_index = i + newline

            while block and block.end() <= end_index:
                block = next(blocks, None)

            next_index = end_index + 1
            if block and block.start() <= next_index:
                # Extend the chunk through the closing fence or split at the newline before the opening fence.
                end_index = block.end() if block.end() <= limit else block.start() - 1
                next_index = end_index + (obj[end_index:end_index + 1] == '\n')
                if end_index == i:
                    i = next_index
                    continue

            while link and link.end() <= end_index:
                link = next(links, None)
            if link and link.start() < end_index < link.end():
                end_index = link.end() if link.end() <= limit else link.start()
            if has_links:
                # Keep the entire link and the character at a hard split.
                next_index = end_index + (obj[end_index:end_index + 1] == '\n')

            await send(obj[i:end_index])
            i = next_index

        return

    filepath = Path(TEMP_DIR) / f"msg_{''.join(choices(ascii_letters + digits, k=TTS_RAND_STR_LEN))}.txt"

    try:
        with open(filepath, 'w', encoding='utf8') as msg_file:
            msg_file.write(obj)

        await send(file=discord.File(filepath))
    finally:
        filepath.unlink(missing_ok=True)

async def run_blocking(func, *args, **kwargs):
    return await get_running_loop().run_in_executor(None, lambda: func(*args, **kwargs))

async def send_tts_if_in_vc(bot, author, text):
    voice = getattr(author, "voice", None)
    if voice is None or voice.channel is None:
        return
    for client in bot.voice_clients:
        if client.channel == voice.channel:
            await text_to_speech(text, client)

def is_slash_command(ctx):
    return bool(getattr(ctx, "interaction", False))

def smart_typing(ctx):
    return ctx.interaction.channel.typing() if is_slash_command(ctx) else ctx.typing()

async def text_to_speech(text, client, voice=DEFAULT_TTS_VOICE, speed=DEFAULT_TTS_SPEED):
    parent, mode = speech_origin.get()
    with attempt("tts", "speech", "tts-1", characters=len(text), parent=parent, mode=mode) as call:
        response = call.response = OPENAI_CLIENT.audio.speech.create(model="tts-1", input=text, voice=voice, speed=speed)

    filename = f"output_{''.join(choices(ascii_letters + digits, k=TTS_RAND_STR_LEN))}.mp3"
    TTS_TEMP_FILE = f"{TEMP_DIR}/{filename}"

    response.stream_to_file(TTS_TEMP_FILE)

    while client.is_playing():
        await sleep(1)

    client.play(discord.FFmpegPCMAudio(executable="ffmpeg",  source=TTS_TEMP_FILE))

    while client.is_playing():
        await sleep(1)

    os.remove(TTS_TEMP_FILE)
