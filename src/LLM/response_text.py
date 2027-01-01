from bisect import bisect_left
from ipaddress import ip_address
from re import compile, IGNORECASE, search
from urllib.parse import quote, unquote, urlsplit


MAX_PUBLIC_URL = 1800  # Leave room for a Markdown label in a Discord message.
WEB_LINK = compile(r"\[(?P<label>[^\]\r\n]+)\]\(<?(?P<url>https?://[^<>\s)]+)>?\)", IGNORECASE)
AP_ID_ONLY = compile(r"https?://(?:www\.)?apnews\.com/article/[0-9a-f]{32}/?(?:[?#].*)?", IGNORECASE)
# Web markers can have private-use or CJK delimiters. A token-limited reply can end mid-marker.
RAW_MARKER = compile(
    r"\ue200cite\ue202[^\ue200\ue201]*\ue201|\ue200cite(?:\ue202[A-Za-z0-9]*)*"
    r"|[\u3400-\u9fff]cite(?P<separator>[\u3400-\u9fff])turn[0-9]+[a-z]+[0-9]+"
    r"(?:(?P=separator)turn[0-9]+[a-z]+[0-9]+)*[\u3400-\u9fff]"
    r"|【[^】\r\n]*†[^】\r\n]*】"
)
PRIVATE_FILE_PATH = r"(?:(?:sandbox:)?/mnt/data/|sandbox:/|https?://api\.openai\.com/v1/containers/)[^<>\r\n]+?"
PRIVATE_FILE_LINK = compile(r"!?\[[^\]\r\n]*\]\(<?(?P<path>" + PRIVATE_FILE_PATH + r")>?\)", IGNORECASE)
PRIVATE_FILE_URL = compile(r"`?<?(?P<path>" + PRIVATE_FILE_PATH + r")(?=[>\s`)'\"\]]|$)>?`?", IGNORECASE)
CONTAINER_PATH = compile(r"^https?://api\.openai\.com/v1/containers/([^/]+)/files/([^/?#]+)", IGNORECASE)


def strip_raw_citations(text):
    return RAW_MARKER.sub('', text)


def clean_reply_citations(text, *, searched):
    text = strip_raw_citations(text)
    if not searched or "apnews.com/article/" not in text.lower():
        return text

    # Monitor notifications and stylize drafts can cite sources as Markdown without any annotations.
    def unlink_ap(match):
        if not AP_ID_ONLY.fullmatch(match["url"]):
            return match[0]
        label = match["label"]
        return "AP News" if label.isdigit() or AP_ID_ONLY.fullmatch(label) else label

    return WEB_LINK.sub(unlink_ap, text)


def public_url(value):
    if not isinstance(value, str) or len(value) > MAX_PUBLIC_URL or search(r"[\x00-\x20\x7f\\<>]", value):
        return None
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").rstrip('.')
        if parsed.scheme not in ("http", "https") or parsed.username is not None or parsed.port == 0:
            return None
        if host == "api.openai.com" and parsed.path.startswith("/v1/containers/"):
            return None
    except ValueError:
        return None

    try:
        if not ip_address(host).is_global:
            return None
    except ValueError:
        suffix = host.rsplit('.', 1)[-1]
        if '.' not in host or not suffix[:1].isalpha() or suffix in ("localhost", "local", "internal"):
            return None

    encoded = quote(value, safe=":/?#[]@!$&'*+,;=%-._~")
    return encoded if len(encoded) <= MAX_PUBLIC_URL else None


def add_web_citations(text, annotations, citation_numbers):
    lines = text.splitlines(keepends=True) or [text]
    ends = []
    end = 0
    for line in lines:
        end += len(line)
        ends.append(end)

    # A citation at the end of its claim's line preserves the surrounding Discord Markdown.
    # If it points inside a code fence, put it after the fence.
    inside_fence = False
    targets = {}
    held = []
    for index, line in enumerate(lines):
        if line.lstrip().startswith('```'):
            if inside_fence:
                targets.update({held_index: index for held_index in held})
                held.clear()
            inside_fence = not inside_fence
        if inside_fence:
            held.append(index)
    targets.update({held_index: len(lines) - 1 for held_index in held})

    citations = {}
    for annotation in annotations:
        if annotation.type != "url_citation":
            continue
        url = public_url(annotation.url)
        if not url:
            continue
        offset = annotation.end_index
        line = bisect_left(ends, offset) if type(offset) is int and 0 <= offset <= end else len(lines) - 1
        urls = citations.setdefault(targets.get(line, line), {})
        # Search can annotate a claim with AP's broken ID-only URL even when the text links the full story.
        if not AP_ID_ONLY.fullmatch(url):
            urls[url] = citation_numbers.setdefault(url, len(citation_numbers) + 1)

    for index, urls in citations.items():
        line = lines[index]
        content = line.rstrip('\r\n')
        suffix = line[len(content):]
        existing = set()

        def normalize_link(match):
            url = public_url(match["url"])
            if url not in urls:
                return match[0]
            if url in existing:
                return ""
            existing.add(url)
            return f"[{urls[url]}](<{url}>)"

        content = WEB_LINK.sub(normalize_link, content)
        new_links = [f"[{number}](<{url}>)" for url, number in urls.items() if url not in existing]
        # Keep a plain credit when the only source was an ID-only AP annotation.
        if not urls and not WEB_LINK.search(line):
            new_links.append("(AP News)")
        if new_links:
            gap = '\n' if content.lstrip().startswith('```') else ' '
            content = content.rstrip() + gap + ' '.join(new_links)
        lines[index] = content + suffix

    return strip_raw_citations(''.join(lines)), bool(citations)


def replace_file_paths(text, annotations, artifact_names, deliveries):
    files = {name: key for key, name in artifact_names.items() if name}
    for annotation in annotations:
        if annotation.type == "container_file_citation" and annotation.filename:
            files[annotation.filename.rsplit('/', 1)[-1]] = ("container_file", (annotation.container_id, annotation.file_id))

    def replace_path(match):
        path = match["path"]
        container_match = CONTAINER_PATH.match(path)
        if container_match:
            key = ("container_file", container_match.groups())
        else:
            raw_name = unquote(path.rsplit('/', 1)[-1])
            key = files.get(raw_name)
        if deliveries.get(key) == "delivered":
            return f"attached file `{artifact_names[key]}`"
        return "(file unavailable)"

    text = PRIVATE_FILE_LINK.sub(replace_path, text)
    return PRIVATE_FILE_URL.sub(replace_path, text)


def render_response_text(output, artifact_names, deliveries, citation_numbers, *, fallback=""):
    parts = []
    has_citations = False
    for item in output:
        if item.type != "message" or getattr(item, "role", None) != "assistant":
            continue
        for content in item.content:
            if content.type == "refusal":
                parts.append(strip_raw_citations(content.refusal))
            elif content.type == "output_text":
                annotations = content.annotations or []
                text, cited = add_web_citations(content.text, annotations, citation_numbers)
                parts.append(replace_file_paths(text, annotations, artifact_names, deliveries))
                has_citations |= cited

    if parts:
        return '\n\n'.join(part for part in parts if part.strip()), has_citations
    return replace_file_paths(strip_raw_citations(fallback), [], artifact_names, deliveries), False
