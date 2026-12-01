from comics import directory, search
from comics.exceptions import InvalidEndpointError
from copy import deepcopy
from discord import Embed, File
from discord.ext.commands import Cog, errors, hybrid_command
from ddgs import DDGS
from io import BytesIO
from os import getenv
from PIL import Image
from random import choice, randint
from requests import get
from re import sub
from wikipedia import DisambiguationError, page, PageError, random, set_user_agent
from xkcd import getComic, getLatestComic, getLatestComicNum, getRandomComic

from src.global_vars import USER_AGENT
import src.help_messages as hlp
from src.us_state_abbrev import abbrev_to_us_state as states
from src.utils import get_flags, is_slash_command, is_supported_filetype, get_supported_filetype, package_message, run_blocking


DEFAULT_RESULT_COUNT = 1
LOOKUP_TIMEOUT = 10

# $card constants
SCRYFALL_URL = "https://api.scryfall.com/cards"

# $define constants
MAX_DEFINITIONS = 16
WORDNIK_API_KEY = getenv("WORDNIK_TOKEN")
WORDNIK_URL = "https://api.wordnik.com/v4/word.json/"

# $weather constants
WEATHER_API_KEY = getenv("WEATHER_TOKEN")
WEATHER_URL = "https://api.openweathermap.org/data/2.5/weather?"

set_user_agent(USER_AGENT)


class Query(Cog):
    @hybrid_command(help=hlp.CARD_FULL,
                    brief="Returns data of an MtG card")
    async def card(self, ctx, *, card: str):
        flags, query = get_flags(card)
        _, error = await self.send_cards(ctx.send, ' '.join(query), randomize='r' in flags)
        if error:
            return await ctx.send(error)

    async def send_cards(self, send, card_name, randomize=False):
        headers = {"User-Agent": USER_AGENT}
        if randomize:
            url, params = f"{SCRYFALL_URL}/random", {'q': "game:paper -stamp:acorn"}
        else:
            url, params = f"{SCRYFALL_URL}/named", {"fuzzy": card_name}

        card_req = await run_blocking(get, url, params=params, headers=headers, timeout=LOOKUP_TIMEOUT)
        card_json = card_req.json()

        if "status" not in card_json:
            await send_card(send, card_json)
            return 1, None

        if "type" not in card_json:
            return 0, card_json["details"]

        card_req = await run_blocking(get, f"{SCRYFALL_URL}/search", params={'q': f"{card_name} game:paper"},
                                      headers=headers, timeout=LOOKUP_TIMEOUT)
        card_json = card_req.json()
        if "status" in card_json:
            return 0, card_json["details"]

        for card_data in card_json["data"]:
            await send_card(send, card_data)
        return len(card_json["data"]), None

    @card.error
    async def card_error(self, ctx, error):
        if isinstance(error, errors.MissingRequiredArgument):
            await ctx.send("You must include a card name or search query with this command.\n"
                           "Example: `$card nekusar`\n\n"
                           "Please use `$help card` for more information.")
            error.handled = True

    @hybrid_command(help=hlp.COMIC_FULL,
                    brief="Returns a random comic strip")
    async def comic(self, ctx, *, comic: str):
        flags, query = get_flags(comic, join=True)

        if 'l' in flags:
            return await package_message(build_comic_list(), ctx)
       
        if is_slash_command(ctx):
            await ctx.defer()

        try:
            comic = await run_blocking(search, query, date="random")
        except InvalidEndpointError:
            if not (results := directory.search(query)):
                await ctx.send(f"Unknown comic \"{query}\"\nAvailable comics include:")
                await package_message(build_comic_list(), ctx)
                return
            
            comic = await run_blocking(search, results[0], date="random")

        await ctx.send(comic.image_url)

    @comic.error
    async def comic_error(self, ctx, error):
        if isinstance(error, errors.MissingRequiredArgument):
            await ctx.send("You must include a comic name with this command.\n"
                           "Example: `$comic Calvin and Hobbes`\n\n"
                           "Please use `$help comic` for more information.")
            error.handled = True

    @hybrid_command(help=hlp.DEFINE_FULL,
                    brief="Returns definitions for a given word")
    async def define(self, ctx, word: str):
        params = {"limit": MAX_DEFINITIONS, "sourceDictionaries": "wiktionary",
                  "includeTags": "false", "api_key": WORDNIK_API_KEY}
        response = get(f"{WORDNIK_URL}{word}/definitions", params=params).json()

        if "statusCode" in response:
            await ctx.send(f"{word} not found in the dictionary. Please check the spelling.")
            return

        definitions = {}

        for dic in response:
            try:
                definition = sub(r"<[^<>]+>", '', dic["text"])
            except KeyError:
                continue

            if dic["partOfSpeech"] in definitions:
                definitions[dic["partOfSpeech"]].append(definition)
            else:
                definitions[dic["partOfSpeech"]] = [definition]

        msg = []

        for part_of_speech in definitions:
            msg.append(f"\n\n{part_of_speech.capitalize()}")
            def_num = 0
            for definition in definitions[part_of_speech]:
                def_num += 1
                msg.append(f"\n    {def_num}. {definition}")

        await ctx.send(f"**{word.capitalize()}**```{''.join(msg)}```")

    @define.error
    async def define_error(self, ctx, error):
        if isinstance(error, errors.MissingRequiredArgument):
            await ctx.send("You must include a word to define.\n"
                           "Example: `$define hate`\n\n"
                           "Please use `$help define` for more information.")
            error.handled = True

    @hybrid_command(help=hlp.IMAGE_FULL.format(count=DEFAULT_RESULT_COUNT),
                    brief="Search the web for an image",
                    aliases=["images", "imagine"])
    async def image(self, ctx, *, query: str):
        flags, query = get_flags(query)
        sub_arg = int(query.pop(0)) if 'c' in flags and query and query[0].isnumeric() else None
        await self.send_images(ctx.send, ' '.join(query), sub_arg or DEFAULT_RESULT_COUNT, randomize='r' in flags)

    async def send_images(self, send, search_query, count, randomize=False):
        results = await run_blocking(DDGS().images, query=search_query, safesearch="off")
        image_urls = [i["image"] for i in results or []]
        sent = 0

        for _ in range(count):
            if img := get_supported_filetype(image_urls, randomize):
                await send(img)
                sent += 1
            else:
                break

        if not sent:
            await send(f"No results found for \"{search_query}\".")
        return sent

    @image.error
    async def image_error(self, ctx, error):
        if isinstance(error, errors.MissingRequiredArgument):
            await ctx.send("You must include a search term with this command.\n"
                           "Example: `$image Natalie Dormer`\n\n"
                           "Please use `$help image` for more information.")
            error.handled = True

    @hybrid_command(help=hlp.SEARCH_FULL.format(count=DEFAULT_RESULT_COUNT),
                    brief="Search the web")
    async def search(self, ctx, *, query: str):
        flags, query = get_flags(query)
        sub_arg = int(query.pop(0)) if 'c' in flags and query and query[0].isnumeric() else None

        search_query = ' '.join(query)

        if not (results := DDGS().text(query=search_query, safesearch="off")):
            return await ctx.send(f"No results found for \"{search_query}\".")

        for result in results[:sub_arg if sub_arg else DEFAULT_RESULT_COUNT]:
            embed = Embed(title=result["title"],
                          url=result["href"],
                          description=result["body"],
                          color=randint(0, 0xFFFFFF))
            await ctx.send(embed=embed)

    @search.error
    async def search_error(self, ctx, error):
        if isinstance(error, errors.MissingRequiredArgument):
            await ctx.send("You must include a search term with this command.\n"
                           "Example: `$search Christine Weston Chandler`\n\n"
                           "Please use `$help search` for more information.")
            error.handled = True

    @hybrid_command(help=hlp.VIDEO_FULL.format(count=DEFAULT_RESULT_COUNT),
                    brief="Search the web for videos")
    async def video(self, ctx, *, query: str):
        flags, query = get_flags(query)
        sub_arg = int(query.pop(0)) if 'c' in flags and query and query[0].isnumeric() else None

        search_query = ' '.join(query)

        if not (results := DDGS().videos(query=search_query, safesearch="off")):
            return await ctx.send(f"No results found for \"{search_query}\".")

        for result in results[:sub_arg if sub_arg else DEFAULT_RESULT_COUNT]:
            await ctx.send(result["content"])

    @video.error
    async def video_error(self, ctx, error):
        if isinstance(error, errors.MissingRequiredArgument):
            await ctx.send("You must include a search term with this command.\n"
                           "Example: `$video dracula flow`\n\n"
                           "Please use `$help video` for more information.")
            error.handled = True

    @hybrid_command(help=hlp.WIKI_FULL,
                    brief="Search for a Wikipedia article")
    async def wiki(self, ctx, *, query: str):
        flags, query = get_flags(query)

        sub_arg = int(query.pop(0)) if 'i' in flags and query and query[0].isnumeric() else None

        title = random() if 'r' in flags else ' '.join(query)

        try:
            try:
                result = page(title, auto_suggest=False)
            except PageError:
                try:
                    result = page(title)
                except PageError:
                    return await ctx.send(f"Unable to find a Wikipedia article titled \"{title}\". "
                                          f"Please check the spelling and try again.")
        except DisambiguationError as e:
            if 'r' not in flags:
                options = "\n* ".join(e.options)
                return await ctx.send(f"\"{title}\" may refer to:\n* {options}\n\n"
                                      f"Please repeat the search using one of the options listed above.")
            try:
                result = page(choice(e.options))
            except DisambiguationError:
                return await self.wiki(ctx, query)

        if 'i' in flags:
            supported_images = []

            for image in result.images:
                if is_supported_filetype(image):
                    supported_images.append(image)

            if not supported_images:
                return await ctx.send(f"Zero supported images found in the article for {result.title}")

            num_images = min(len(supported_images), sub_arg) if sub_arg else len(supported_images)

            await ctx.send(f"# {result.title}")

            for _ in range(num_images):
                await ctx.send(supported_images.pop(randint(0, len(supported_images) - 1)))

            return

        try:
            img = get_supported_filetype(deepcopy(result.images))
        except KeyError:
            img = None
        
        if getattr(ctx, "interaction", False):
            await ctx.interaction.response.defer()

        await ctx.send(f"**{result.title}**")

        if 'f' in flags or not result.summary:
            await package_message(result.content.replace(" () ", ' '), ctx)
        else:
            await ctx.send(f"{result.summary[:1997].replace(' () ', ' ')}{'...'if len(result.summary) > 1997 else ''}")

        await ctx.send(f"<{result.url}>")

        if img:
            await ctx.send(img)

    @wiki.error
    async def wiki_error(self, ctx, error):
        if isinstance(error, errors.MissingRequiredArgument):
            await ctx.send("You must include a Wikipedia page title with this command."
                           "Please use `$help wiki` for more information.")
            error.handled = True

    @hybrid_command(help=hlp.WEATHER_FULL,
                    brief="Returns the weather of a city")
    async def weather(self, ctx, *, location: str):
        await ctx.send(await run_blocking(get_weather, location))

    @weather.error
    async def weather_error(self, ctx, error):
        if isinstance(error, errors.MissingRequiredArgument):
            await ctx.send("You must include a city or zip code with this command.\n"
                           "Example: $weather kalamazoo\n\n"
                           "Please use `$help weather` for more information.")
            error.handled = True

    @hybrid_command(help=hlp.XKCD_FULL,
                    brief="Return an XKCD comic")
    async def xkcd(self, ctx, number: str="-l"):
        flags, arg = get_flags(number)

        if 'r' in flags:
            comic = getRandomComic()
        elif 'l' in flags:
            comic = getLatestComic()
        else:
            try:
                comic = getComic(int(arg[0]))
            except ValueError:
                return await ctx.send("Invalid argument, please only input integer values for comic number.")
            except IndexError:
                return await ctx.send("You must include a comic number with this command.\n"
                                      "Example: `$xkcd 327`\n\nPlease use `$help xkcd` for more information.")

        if comic.number == -1:
            await ctx.send(f"Invalid comic number, please use an integer in the range [1, {getLatestComicNum()}].")
            return

        await ctx.send(f"# {comic.title}")
        await ctx.send(comic.imageLink)
        await ctx.send(f"||*{comic.altText}*||")


def get_weather(location, return_json=False):
    city = [i.strip() for i in location.split(',') if i.strip()]
    if not city:
        return "City not found"

    params = {"appid": WEATHER_API_KEY, "units": "imperial"}

    if city[0].isnumeric():
        params["zip"] = city[0]
    else:
        if len(city) == 1:
            city = city[0]
        elif len(city) == 2:
            if len(city[1]) == 2:
                city[1] = states.get(city[1].upper(), city[1])
            city = f"{city[0]},{city[1]}"
        params['q'] = city

    weather = get(WEATHER_URL, params=params, timeout=LOOKUP_TIMEOUT).json()

    if weather["cod"] == "404":
        return "City not found"

    if return_json:
        return weather

    main = weather["main"]
    
    return f"**Temperature:** {main['temp']:.0f}°F (*Feels Like* {main['feels_like']:.0f}°)\n"  \
           f"**Wind:** {weather['wind']['speed']:.0f} mph\n"                                    \
           f"**Description:** {weather['weather'][0]['description']}\n"                         \
           f"**Pressure:** {main['pressure'] / 33.863886666667:.2f} in\n"                       \
           f"**Humidity:** {main['humidity']}%\n"                                               \
           f"**Visibility:** {weather['visibility'] // 1609} mi"
 
async def send_card(send, card_json):
    if img_links := card_json.get("image_uris"):
        await send(img_links["png"])
    else:
        front, back = card_json["card_faces"][:2]
        with await run_blocking(merge_double, front["image_uris"]["png"], back["image_uris"]["png"]) as img:
            file = File(img, filename="output.png")
            try:
                await send(file=file)
            finally:
                file.close()

    if price := card_json['prices']['usd']:
        await send(f"**Price:** ${price}")

def merge_double(link0, link1):
    face0 = get(link0, timeout=LOOKUP_TIMEOUT).content
    face1 = get(link1, timeout=LOOKUP_TIMEOUT).content
    with Image.open(BytesIO(face0)) as img0, Image.open(BytesIO(face1)) as img1:
        output_img = Image.new("RGBA", (img0.width * 2, img0.height), color=(0, 0, 0, 0))
        output_img.paste(remove_border_white(img0))
        output_img.paste(remove_border_white(img1), (img0.width, 0))
        output = BytesIO()
        output_img.save(output, format="PNG")
        output.seek(0)
        return output

def remove_border_white(img, threshold=25):
    img = img.convert("RGBA")
    pixels = img.load()
    width, height = img.size
    visited = set()
    stack = [(0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)]

    while stack:
        x, y = stack.pop()

        if (x, y) in visited:
            continue

        visited.add((x, y))

        red, green, blue, _ = pixels[x, y]

        if any(i < threshold for i in [red, green, blue]):
            continue

        pixels[x, y] = (0, 0, 0, 0)

        for dx, dy in [(x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)]:
            if 0 <= dx < width and 0 <= dy < height and (dx, dy) not in visited:
                    stack.append((dx, dy))

    return img

def build_comic_list():
    return "* " + "\n* ".join(directory.listall())
