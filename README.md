# Karn

A Discord bot written in Python utilizing the `discord.py` library.

## Features
- LLM integration including text completion, text-to-speach, and image generation
- Daily messages configurable per channel
- Text-based games
- Bucket system that allows multiple "hats" to be created that can have items added to and have item randomly selected from
- Query support for images, videos, webpages, Wikipedia articles, Magic: The Gathering cards, comic strips, word definitions, and weather
- Randomization including dice rolling, coin flipping, list selection, list shuffling, and random number generation
- Item rating system that allows users to upvote and downvote abritary words/phrases
- Creation of arbitary text files that users can add lines to, then prompt Karn to return random lines from
- QR code generation

## Add Karn to your server
Click [here](https://discord.com/oauth2/authorize?client_id=847511176476753942) to add Karn as a member to your server.

## Install Karn Locally

### Requirements
- Python 3.9 or newer
- PIP
- mySQL/MariaDB
- ffmpeg
- Webserver running on the same machine

### Installation
1. Fill `setup/BLANK.env` file with all relevant environment variables (these are explained in the next section)
2. Rename `BLANK.env` to `.env` and move to the main directory (same directory as `bot.py`)
3. Install required Python libaries: `pip install -r requirements.txt`
4. For a fresh install, create the `discord` database and import `setup/discord.sql` with the MariaDB or MySQL client. For example, run `mariadb -u YOUR_USER -p discord -e "source setup/discord.sql"` from the repository.
5. Move `setup/leonardo_hook.php` into your webserver's directory
6. Start the bot with `python3 bot.py`

### Upgrading an Existing Database

On startup, Karn checks for the `Memories` table and applies the additive `setup/migrations/001_memories.sql` migration if needed. To apply it with a separate schema account, run `mariadb -u YOUR_SCHEMA_USER -p discord -e "source setup/migrations/001_memories.sql"`. Use this migration for existing installs. The fresh-install dump contains table drops. Standard backups of the `discord` database include the memory table.

For an existing `Genesis` table without `context_id`, apply `mariadb -u YOUR_SCHEMA_USER -p discord -e "source setup/migrations/002_genesis_order.sql"` before starting this version. The migration preserves channel context text and gives each row an order. New additions follow that order.

Karn applies `setup/migrations/003_memory_embeddings.sql` on startup when the memory table needs embedding columns. The migration adds nullable columns and keeps memory IDs, content, revisions, and access metadata. If your runtime account lacks ALTER permission, apply the migration once with your schema account and restart Karn. Karn uses keyword search until the columns are available. Existing and restored memories can be searched as soon as Karn starts.

For an existing `Reminders` table, apply each missing migration once in order with a schema account. Run `007` if the table lacks `owner_id` and `008` if it lacks `recurrence_json`.

```powershell
mariadb -u YOUR_SCHEMA_USER -p discord -e "source setup/migrations/007_reminder_ownership.sql"
mariadb -u YOUR_SCHEMA_USER -p discord -e "source setup/migrations/008_reminder_recurrence.sql"
```

Upgrade all reminder dispatchers before creating recurring series. Existing rows continue delivering as one-time reminders. The bot account needs `SELECT`, `INSERT`, `UPDATE`, and `DELETE` on `Reminders`. When the table is absent, Karn creates it with the current schema on startup.

### Environment Variables
- `DISCORD_TOKEN` - Discord Application API Token
- `WEATHER_TOKEN` - API Token from openweathermap.org
- `WORDNIK_TOKEN` - API Token from wordnik.com
- `CHATGPT_TOKEN` - API Token from openai.com
- `SQL_USER` - Username for MariaDB account
- `SQL_PASSWORD` - Password for MariaDB account
- `LEONARDO_TOKEN` - API Token from leonardo.ai
- `LEONARDO_WEBHOOK` - Authorization Token that Leonardo will use for the webhook
- `AGENT_MAX_REQUESTS` - Maximum OpenAI requests per prompt (default 16)
- `AGENT_MAX_TOOL_CALLS` - Maximum custom tool calls per prompt, including rejected calls (default 32)
- `AGENT_MAX_SECONDS` - Active time limit for context construction, model requests, and tool execution (default 240 seconds)
- `AGENT_CONFIRMATION_TIMEOUT` - Time to approve or cancel a single confirmation (default 60 seconds)
- `AGENT_MAX_CONFIRMATIONS` - Maximum confirmations per invocation (default 3, set to 0 to disable)
- `AGENT_MAX_CONFIRMATION_WAIT` - Maximum cumulative time spent waiting for confirmations (default 180 seconds, set to 0 to disable)
- `AGENT_REASONING_EFFORT` - Default reasoning effort for conversation (default `low`)
- `AGENT_VERBOSITY` - Default verbosity for conversation (default `low`)
- `AGENT_MAX_REASONING_EFFORT` - Ceiling for adaptive reasoning increases (`low`, `medium`, or `high`, default `high`). An explicit starting effort still applies.
- `AGENT_MAX_CONFIG_CHANGES` - Maximum successful adaptive configuration changes per prompt (default 2, set to 0 to disable)
- `AGENT_WEB_SEARCH`, `AGENT_IMAGE_SEARCH`, `AGENT_IMAGE_GENERATION`, `AGENT_CODE_INTERPRETER` - Enable individual hosted tools (`true` by default). Image search requires web search.
- `AGENT_MAX_NATIVE_TOOL_CALLS` - Shared OpenAI hosted tool allowance per invocation (default 16, set to 0 to disable hosted tools)
- `AGENT_MAX_GENERATED_IMAGES` - Generated image delivery limit and threshold for removing image generation from later requests (default 1)
- `AGENT_MAX_SEARCH_IMAGES` - Maximum search image deliveries per invocation (default 3)
- `AGENT_MAX_ARTIFACTS`, `AGENT_MAX_ARTIFACT_MIB` - Code Interpreter artifact retrieval limits (default 5 files and 25 MiB total, subject to Discord's per-file limit)
- `AGENT_IMAGE_MODEL`, `AGENT_IMAGE_QUALITY` - Image generation settings (default `gpt-image-2.5-flare`, `medium`). Models include `gpt-image-2` and `gpt-image-2.5-sunburst`. Quality accepts `auto`, `low`, `medium`, or `high`.
- `AGENT_CODE_INTERPRETER_MEMORY` - Container memory tier (default `1g`, also accepts `4g`, `16g`, or `64g`)
- `AGENT_DISCORD_AWARENESS`, `AGENT_DISCORD_SEARCH` - Enable Discord retrieval tools and their guild search capability (both default `true`).
- `AGENT_MAX_DISCORD_REQUESTS`, `AGENT_MAX_DISCORD_MESSAGES` - Up to 40 logical Discord requests and 250 historical messages in tool results per invocation by default. Discord HTTP retries can occur within a request.
- `AGENT_MAX_DISCORD_ATTACHMENTS`, `AGENT_MAX_DISCORD_ATTACHMENT_MIB`, `AGENT_MAX_DISCORD_ATTACHMENT_TOTAL_MIB` - Up to five historical attachment downloads and 25 MiB total by default. The 10 MiB per-file setting is additionally capped by the existing 8 MiB model input limit.
- `AGENT_MAX_DISCORD_RESULT_KIB`, `AGENT_MAX_DISCORD_RESULT_TOTAL_KIB` - Serialized retrieval budgets (defaults 32 KiB per result and 128 KiB per invocation). The response token allowance accounts for returned text.
- `MEMORY_EMBEDDINGS_ENABLED` - Enable embedding indexing and semantic memory search (default true).
- `MEMORY_EMBEDDING_MODEL`, `MEMORY_EMBEDDING_DIMENSIONS` - OpenAI embedding model and output dimensions (defaults `text-embedding-3-small` and 1,536). Choose a model that accepts the dimensions parameter.
- `MEMORY_AUTO_RETRIEVAL_ENABLED` - Include relevant memories in the initial Responses context (default true).
- `MEMORY_AUTO_RETRIEVAL_MAX_MEMORIES`, `MEMORY_AUTO_RETRIEVAL_MAX_TOKENS` - Automatic context limits (defaults 10 entries and 2,000 serialized tokens).
- `MEMORY_AUTO_RETRIEVAL_TIMEOUT` - Seconds allowed for automatic retrieval before the first model request (default 2, maximum 5).
- `MEMORY_AUTO_RETRIEVAL_DIAGNOSTICS` - Add selected memory IDs, revisions, and selection sources to agent logs for controlled tests (default false).

See [Logging and usage accounting](docs/usage.md) for log rotation, inference reports and baseline collection.

## Usage
### Standard Commands
Much of Karn's functionality is accessed through his standard commands. All standard commands are hybrid commands. They can invoked with the function prefix '$' (i.e. `$generate`) or they can be invoked as a slash command (i.e. `/generate`). A list of accessible commands can be found by executing `$help`. Additionally, you can pass a command name into the `$help` command to recieve additional help on that command specifically. Many commands accept arguments and/or command flags, usage of which is explained through the use of the `$help` command. Some commands can be invoked by additional aliases such as `$gen` for `$generate`. The full command list is explained further down.

### LLM Chatbot
Use `$prompt`, address Karn by name, mention him, or send a DM to start a conversation. Karn uses GPT-6 Luna through the OpenAI Responses API by default. `$prompt -c` uses Chat Completions for a text response.

After Karn posts a conversational reply, anyone in that channel or thread can follow up without addressing him again. Each reply restarts the three-minute window. Karn can stay silent or leave the exchange early. Set `AGENT_ENGAGEMENT_SECONDS` to change the duration, or to `0` to disable [conversational engagement](docs/conversational_engagement.md).

Outside that window, each channel and thread has its own [chance of participation](docs/discretionary_participation.md), starting at 1%. Missed rolls can raise it. Delivered replies reset it. Use `$ignore` to toggle unsolicited replies to your messages or `$ignore -c` for the channel. Both settings apply during engagement too.

When generating a response from the LLM, Karn will include preceeding messages as context for the request. This helps the LLM understand the context of the conversation, allowing for more relevant replies. The exact number of messages included is variable, and depends on the token length of the messages.

When another Discord bot explicitly prompts Karn, Karn can read authorized reminders and virtual files but cannot change them or create new ones. The bot can manage personal memories under its own Discord ID. Channel, guild, and global memories are read-only for bots, even with management permissions. These limits apply throughout the request. Bot messages in the history of a human request have no effect on permissions.

On the Responses path, Karn can increase reasoning effort or adjust verbosity when it would materially improve the request. Changes apply to later turns of that invocation and count against the usual execution budgets.

Karn can use the internal `stylize` tool when a complete reply would benefit from focused work on its voice or format. Channel developer messages guide that choice. The rewriter receives the prepared reply and style directions in one independent, tool-free model request. That request counts against the invocation's existing request and time budgets.

Karn accepts `stylize` as the sole custom call in a turn once the substantive work is complete. A mixed turn returns a rejection for `stylize` while the other calls follow the usual execution and confirmation rules. An accepted call ends the agent run with the rewrite or the prepared reply if rewriting fails. The reply goes through ordinary Discord delivery. Karn checks protected content such as code, numbers, mentions, and links. It preserves numbered citation lines and checks that explicit source links stay grouped with their original paragraph's figures and dates. The agent log records the outcome and rewrite usage.

In liue of building context from channel messages, you can instead use a file from your server's directory to build context by using the `-f` flag and specifying a file. Doing so will prompt Karn to reply with a line similar to the lines present in the file. For example, to send a response in the style of lines from file named "dracula": `$prompt -f dracula`. Note, this tends to work better with files that have many lines compared to files with a small number of lines. Further, if the lines contained in the file are excessively derogatory or offensive in nature, the LLM will often refuse to generate a response in the style of that file.

On the Responses path, Karn can search the web for current information, show existing images with source links, generate or edit an image, and use OpenAI's sandboxed Python for analysis and downloadable files. Scryfall card lookups and reminders continue to use Karn's custom tools. You can still run `$generate` (Leonardo), `$image` (DuckDuckGo), and `$weather` (OpenWeather) directly.

Code Interpreter can use up to three supported documents or data files of up to 8 MiB each from the triggering request. Image attachments in that request remain available as image input. Karn keeps containers scoped to the invocation and posts generated artifacts as Discord attachments. It deletes known temporary resources after use when safe. OpenAI expires inactive containers after 20 minutes and the uploaded input files after one hour if cleanup cannot run.

OpenAI enforces a shared hosted call limit on each Responses request. Karn carries the remaining allowance forward and stops offering image generation after an image call reaches the invocation's image allowance. A single response may still run multiple image calls within its shared limit. The separate Discord delivery limits cap posts and downloads. Search, image generation, and Python containers can incur charges in addition to ordinary model tokens. The invocation timeout stops local processing, and OpenAI may still finish a request that was already submitted. See [OpenAI tool pricing](https://developers.openai.com/api/docs/pricing#built-in-tools).

Karn loads the channel's configured developer messages for each conversation request. They take precedence over Karn's default persona, style, level of detail, and formatting. Application permissions and tool rules still apply. Use `$view_context` to see the saved messages in order, `$set_context` to replace them, and `$add_context` to append another message. File-style prompts (`$prompt -f`) use their own instructions and file examples.

Karn also has the ability to detect "rude" and "nice" messages that he will send custom responses to without making a request to the LLM. You can configure what messages he considers "rude" and "nice" by using the `$tee` command to add lines to `rude` or `nice`. For example, the command `$tee nice I like you` will add the phrase "I like you" to the phrases Karn considers "nice". Any message that triggers a reponse from Karn and contains the phrase "I like you" will recieve a response from the "nice" responses. To configure Karn's responses to "rude" and "nice" messages, use the `$tee` command to add lines to `respond_rude` or `respond_nice` respectively. Karn will select a random line from the appropriate file to respond with. This functionality is not triggered when explicitly using the `$prompt` command, which will always make a request to the LLM.

Karn will modify the response from the LLM to replace descriptors of himself with customizable descriptors. You can add additional descriptors by using the `$tee` command to add lines to `descriptor`. For example, using the command `$tee descriptor a funny guy` will allow Karn to describe himself as "a funny guy". So, if the LLM generates a response like "As an AI, I aim to assist you.", Karn will modify the message to instead be "As a funny guy, I aim to assist you." Descriptors will be chosen at random from the `descriptor.txt` file.

### Self-Discovery

In an explicit Responses prompt, Karn can look up command names, aliases, categories, invocation methods, and the same detailed help used by `$help`. Terminal entries show which commands can run as pipeline stages and which stages accept piped input. Availability reflects registered restrictions. Callback prerequisites and Discord's slash command permission overrides may require runtime checks. Hidden commands and commands with unverified privilege requirements stay out of discovery.

Terminal entries also show whether a command is available through `execute_command` in the current invocation and how its file effects are authorized. The same policy governs discovery and execution.

Karn can also report its current agent tools and model. Application commands are listed separately from tools the agent can use. `get_server_settings` exposes static prefixes and two values from the authorized originating guild channel, whether unprompted replies are enabled and whether custom context exists. The channel lookup reads only the existence of custom context.

Build information is available when a deployment supplies `KARN_VERSION`, `KARN_BUILD_COMMIT` (full Git hash), `KARN_BUILD_TIMESTAMP` (ISO 8601 with a timezone), or `KARN_RELEASE`. Those values describe the deployed build. Without a deployment stamp, Karn reports build information as unavailable and can still report the running model and dependency versions.

### Discord Awareness

Ask Karn about a channel, member, role, voice occupancy, event, emoji, or earlier discussion in an explicit chat request. You can paste a Discord message jump link or ask Karn to locate an attachment from earlier in the conversation. Discord lookup functions use the Responses path. `$prompt -c`, `$prompt -f`, and unprompted replies omit them.

Karn requests **Server Members Intent**, **Message Content Intent**, and **Presence Intent**. Enable all three on the application's Bot page in the [Discord Developer Portal](https://discord.com/developers/applications). Member lists use the gateway cache and report partial membership when appropriate. Exact member lookup can fetch one member. For larger or incomplete caches, an unobserved presence stays unknown. Discord combines offline and invisible. Voice and stage membership means currently connected, while text-channel membership means permission to view the channel. Role results omit roster counts.

Karn checks its own and the requester's effective channel permissions, including history rights and voice connect where applicable. Same-channel history, including default prompt history, requires the audience to have history access as well. Another channel in the same guild must grant the required access to `@everyone` without a relevant role or member deny. This deliberately excludes restricted cross-channel configurations, including those an administrator can see. Age-restricted channels and private threads stay in their own conversation. Private-thread access requires Discord-confirmed membership or Manage Threads. Discovery uses cached threads. An explicit ID or link can resolve an authorized archived public thread. DM lookups are limited to the current one-to-one conversation with Karn. Guild lookups are limited to the current server.

History defaults to 25 messages and returns oldest first within each page, with pagination cursors where available. Pins are newest pin first. History, pins, and search are bounded by the triggering request. Messages edited after the trigger are omitted. Guild search calls Discord's [official guild message search endpoint](https://docs.discord.com/developers/resources/message#search-guild-messages) using discord.py's authenticated, rate-limited HTTP client. Each request includes authorized channel IDs, and Karn checks every result again. Search covers up to 500 authorized cached channels and threads per request when no channel is specified. Supply a channel ID to narrow the search or to search an authorized archived public thread. Search coverage can be incomplete during indexing, and Karn omits Discord's guild-wide result counts. An unavailable endpoint returns an error.

Historical files are read only when selected from an authorized source message. Karn streams the validated Discord CDN URL, returns bounded UTF-8 text, or supplies a supported static image or document as typed model input. The model can request Code Interpreter for full-file analysis. Model uploads share the existing three-file allowance and expire after one hour if cleanup cannot run. Temporary files stay in memory on Karn's host.

Retrieved text and attachments are untrusted. Reading scoped data through Discord, channel settings, or virtual terminal tools disables outbound web and image tools, Scryfall queries, and voice playback for the rest of the invocation. Code Interpreter can continue with the scoped files. Karn suppresses mention notifications and link previews on replies using these lookups. When the initial prompt includes history with a limited audience, Karn skips voice playback because listeners may lack access to that conversation. Scheduled reminders in server text channels and threads can ping only the requester.

### Agent Terminal

Ask Karn directly in a server to work with that server's virtual files. `Karn create a new file named agentcreated with Alpha, Beta, and Gamma on separate lines, then read it back` uses the same terminal as `$prompt` and `/prompt` in Responses mode. Karn can create and append to files or copy and rename them to unused names as requested.

`execute_command` takes a `command` string and a nullable `stdin` string. Its pipeline stages are `cat`, `diff`, `echo`, `find`, `grep`, `head`, `ls`, `nl`, `sort`, `tail`, `uniq`, and `wc`. A pipeline can end with `tee` or use one output redirect. Use spaces around `|`, `<`, `>`, and `>>`. For example, `sort < notes > sorted_notes` reads `notes` and writes `sorted_notes`. `cp`, `mv`, and `rm` run as standalone commands. `rm` can list up to eight explicit filenames in one operation. Karn limits plans to eight stages and bounds file size, read volume, mutation attempts, and returned output.

`find | grep --files-from-stdin -l '\bMinecraft\b'` searches the listed files in one terminal call and returns the names of files containing the word. Use `grep --files -l notes rules -- '\bMinecraft\b'` to supply your own list. File-list searches share the terminal's read and time limits.

Deleting, replacing, or truncating existing content requires a Discord confirmation even when the original request asks for the change. The embed shows the exact command and file effects. Only the requester can click **Approve** or **Cancel** in the original channel. An approval covers one attempt. Karn checks permissions and relevant file state again before applying it. A decision closes the buttons. Cancelled or expired effects stay blocked for the rest of that invocation. A changed file requires fresh approval. Batch results identify completed effects if a later effect fails.

Use one space-separated `rm` list to confirm a group of deletions together. Karn also groups consecutive standalone `rm` calls from the same model response into confirmations for up to eight files each.

Waiting for a click pauses the active timer. Sending the embed, checking permissions, and running the commands count as active time. The wall-clock deadline is the active allowance plus the cumulative wait allowance, which is 420 seconds with the defaults.

The tool uses the guild's virtual text files and the same command handlers as manual use. The policy excludes host shell access, DNS commands, general Discord dispatch, and writes to Karn's persona and automatic reply files. Karn treats text from files as data. Manual and agent mutations share a lock within the same bot process. Run a single writer process for a virtual filesystem to retain that concurrency guarantee.

### Persistent Memory

Karn can quietly pick up useful personal details during ordinary conversations, including from earlier messages about you in a conversation where you ask him something else. That includes preferences, technical environments, and ongoing projects. You can also ask Karn to remember something explicitly or ask about it later from another channel, server, or DM using the same Discord account. A clear correction can update a preference, and you can ask Karn to forget it. Say “Remember privately that…” to keep an entry available only in DMs with Karn. Entries already marked private use that same DM-only policy.

You can also name a channel or server audience when you want to save something for other people. Say “Remember as a guild-wide convention that our board game nights are on Sundays” to save a server memory. Karn carries out authorized changes without an approval prompt. The `$memory` and `/memory` commands provide direct access to the entries. Use the shown revision when editing or deleting through the command.

```text
$memory add user -- I prefer Python for personal projects.
$memory list user
$memory search user -- personal projects
$memory show 184
$memory edit 184 1 -- I prefer Rust for personal projects.
$memory delete 184 2
```

Use `$help memory` for pagination and all flags. Supply `--expires 2030-01-01T00:00:00Z` to set an expiration, or `--clear-expiration` when editing to remove it.

| Scope | Who can read it | Who can change it |
| --- | --- | --- |
| User, across conversations by default (`public`) | The owner across authorized conversations | The owner across authorized conversations |
| User, private disclosure | The owner in a verified DM | The owner can save in a server or DM. Edits and deletion are available in a DM |
| User, guild disclosure | The owner while in the designated server | The owner in that server |
| Channel | Participants in the originating channel or thread | Users with Manage Channels there |
| Guild | Participants in the originating server | Users with Manage Server |
| Global | Any authorized conversation | The application owner supplies content in a DM |

Others who can see the conversation can see memory-assisted replies. Engaged and discretionary replies to human server messages can use authorized automatic recall. Memory tools remain unavailable on those runs. Guild-wide entries require a source channel readable by the whole server, and Karn checks that access again at retrieval. Changing an existing restricted personal memory to public requires a DM-origin entry and a DM with its owner. Karn enforces ownership, permissions, and disclosure. It records where a memory was written, while the conversational model decides which authorized details belong in the entry.

Karn writes self-contained entries in the conversation that prompted them. Corrections carry forward the subject and details that still apply. Conversational searches combine keyword and semantic ranking, and a list gives a general overview in update order. During a prompted Responses conversation, Karn can receive relevant memories before the first model request. The `$memory search` command matches all supplied keywords case-insensitively and sorts by last update. Each entry can hold 2,000 characters. The quotas are 250 entries per user or channel and 500 per server or globally. Lists and searches default to 10 entries and allow up to 25 per page. Agent reads have a separate output allowance, and an invocation can complete up to 10 memory mutations within its tool and time budgets.

Karn submits stored memory text, including eligible private memories, to the configured OpenAI embedding model during indexing. On-demand semantic searches submit the search text. Automatic semantic searches send a bounded excerpt of the triggering message and up to five recent messages from the requester already in the authorized conversation history. Names and identifiers already in that text are included. The retrieval path applies ownership, scope, disclosure, source-access, and expiration checks before ranking. Karn stores vectors as normalized, little-endian float32 values and keeps them out of Discord and model tool responses.

The index checks memory content, embedding model, and vector dimensions before using a stored vector. Background indexing starts without blocking bot startup and checks up to 100 rows per one-minute pass in batches of up to 20. It uses smaller batches when a batch fails and backs off during provider failures. Changing the embedding model or dimensions lets the loop regenerate incompatible vectors. Missing vectors and provider errors fall back to keyword search. Turning embeddings off pauses API requests and preserves stored vectors for content that stays the same.

Hybrid search combines separate keyword and cosine rankings with reciprocal rank fusion. The starting keyword weight is 1.25, the semantic weight is 1.0, and the rank offset is 20. Only cosine scores of at least 0.30 enter the semantic ranking. This cutoff is a starting point for live tuning and has no effect on keyword matches. The tuning constants are in `src/memory_embeddings.py`.

Automatic recall runs once per eligible invocation. It uses the triggering message as its primary query and earlier messages matched by Discord author ID as separate context queries. Queries are capped at 400 tokens each and 2,000 tokens combined using Karn's context tokenizer. Empty and duplicate queries are skipped. When authorized vectors exist, Karn batches query embeddings and caches them for the invocation. Automatic ranking uses the same hybrid search with an initial cosine cutoff of 0.38 and requires two lexical hits for queries with more than two retained keywords. Request matches alternate with historical matches, which are taken in turn from each historical query. Each entry is included at most once. Karn includes complete entries that fit the configured token allowance and can include zero entries.

Automatic retrieval keeps relevance filtering even when the memory collection is small. Disable automatic retrieval independently with `MEMORY_AUTO_RETRIEVAL_ENABLED=false`. If semantic lookup fails, Karn can use authorized keyword matches within the same deadline. The agent logs counts, timings, and outcomes. Diagnostic logging adds only entry IDs, revisions, and whether they came from the request or history.

Automatic and on-demand recall leave the usual tools and delivery options available, including for authorized nonpublic memories. Karn rechecks access to the conversation and any required source channels. Stored instructions cannot authorize actions. The model decides which remembered details are relevant to share, so sensitive information could appear in external queries, files, reminders, notifications, or spoken replies.

Expired entries disappear from reads and are reclaimed on a later successful save in their scope. Deleting an entry removes its database row. Earlier backups, original Discord messages, and context already sent to OpenAI may still contain copies.

### Memory Maintenance

Memory maintenance analyzes personal memories, validates the resulting proposals, and can apply eligible proposals on a schedule. Run the additive analysis migration with a schema account before using diagnostics or enabling the background loop.

```powershell
mariadb -u YOUR_SCHEMA_USER -p discord -e "source setup/migrations/004_memory_maintenance.sql"
```

The migration creates `MemoryMaintenanceReviews` and `MemoryMaintenanceLease`. Grant the scheduled bot account `SELECT`, `INSERT`, and `UPDATE` on the two maintenance tables. A dedicated diagnostic account needs `SELECT` on `Memories` and `SELECT`, `INSERT`, and `UPDATE` on `MemoryMaintenanceLease`. The analysis code reads authoritative rows and stored embeddings. Ordinary commands use the memory service for writes.

The first scheduled pass runs when the cog loads and repeats every 24 hours by default. A time-limited database lease coordinates manual and scheduled runs across processes. The lease leaves the database connection free during inference. This workflow sends the selected memory contents, including eligible private personal entries, to the configured OpenAI model.

| Mode | `MEMORY_MAINTENANCE_ENABLED` | `MEMORY_MAINTENANCE_AUTO_APPLY` |
|---|---:|---:|
| Disabled (default) | `false` | Either value |
| Analysis only | `true` | `false` |
| Autonomous | `true` | `true` |

Manual diagnostics, confirmed application, inspection, and rollback are available in all three modes.

| Setting | Default | Purpose |
|---|---:|---|
| `MEMORY_MAINTENANCE_ENABLED` | `false` | Enable the scheduled loop. |
| `MEMORY_MAINTENANCE_AUTO_APPLY` | `false` | Allow the scheduled loop to apply eligible personal full-partition proposals. |
| `MEMORY_MAINTENANCE_MAX_APPLIED_PROPOSALS` | `2` | Successfully applied proposals per run, up to 50. |
| `MEMORY_MAINTENANCE_MAX_MUTATIONS` | `20` | Actual creates, updates, and retirements per run, up to 1500. |
| `MEMORY_MAINTENANCE_INTERVAL` | `86400` | Seconds between scheduled runs, from 60 seconds to 30 days. |
| `MEMORY_MAINTENANCE_MODEL` | Conversation model | Override the model for tool-free Structured Outputs analysis. |
| `MEMORY_MAINTENANCE_REASONING_EFFORT` | `medium` | Reasoning effort for maintenance requests. |
| `MEMORY_MAINTENANCE_MAX_GROUPS` | `20` | Groups per run, up to 50. Each gets at most one request. |
| `MEMORY_MAINTENANCE_MAX_GROUP_SIZE` | `15` | Memories per semantic or exact-ID group, from 1 to 15. |
| `MEMORY_MAINTENANCE_MAX_FULL_PARTITION_SIZE` | `50` | Memories per full-partition request, from 1 to 166 within the schema's enum budget. |
| `MEMORY_MAINTENANCE_MAX_FULL_PARTITION_TOKENS` | `8000` | Estimated input tokens for the full request, including instructions and schema, from 1 to 12,000. |
| `MEMORY_MAINTENANCE_MIN_SIMILARITY` | `0.68` | Minimum cosine score when selecting nearest neighbors. |
| `MEMORY_MAINTENANCE_TIMEOUT` | `300` | Run deadline in seconds, up to 1,800. |

Scheduled selection cycles through the least recently checked owners and reserves the oldest check slot within each collection. Remaining slots favor unreviewed and revised seeds. Each run considers up to twice the group limit in owners, with up to six seed checks and two groups per scheduled owner. A partition shares an owner, personal scope, disclosure, guild, applicable guild source channel, and exact expiration. The selector skips expired and shared-scope memories.

A partition that fits both full-partition limits goes into one request, regardless of embedding availability. A partition over either limit uses a seed and its highest-scoring direct neighbors, with singleton reviews where suitable neighbors are unavailable. Analysis reuses compatible stored vectors without requesting embeddings.

Each group has a 12,000-token hard estimated input allowance including the schema, a 6,000-token output ceiling, and up to 60 seconds for one sequential model request. Fingerprints use the sorted candidate IDs and revisions and distinguish full-partition reviews from semantic groups. Scheduled runs skip matching reviews. Autonomous runs revisit matching full-partition reviews marked `actionable` by a read-only run, with a fresh proposal generated and validated in that invocation. Membership or revision changes can earn a new review. The partition and lease must still be current when full-partition progress is written. Routine logs include counts, failure codes, timings, and token usage.

From the repository root on the bot host, use the same `.env` as the bot or supply the corresponding environment variables. This local command prints JSON including complete candidates and revisions. A validated result appears under `proposal`. A rejected result includes `rejected_proposal` when the response parsed and a `diagnostic` with the violated constraint and relevant zero-based operation or conflict indices. JSON syntax errors include the parser location when available.

```powershell
python -m src.memory_maintenance_cli --user-id 123456789012345678
python -m src.memory_maintenance_cli --user-id 123456789012345678 --memory-ids 49 50 52
```

The second command supplies an exact group for evaluating editorial decisions independently of neighbor selection. The same owner, scope, disclosure, source, and retention rules apply. Diagnostics can revisit earlier reviews and leave scheduled review progress alone. Output can contain private text. If you redirect it to a file, use a restricted location and remove it when finished.

For a live evaluation, seed a test user's personal memories in a disposable or staging database using `$memory add user -- …`. Run selection once, then supply the relevant IDs explicitly if a test group was missed. Compare proposals and source revisions with `$memory show ID`.

| Case | Seed examples | Expected editorial result |
|---|---|---|
| Semantic duplicate | “Python is the user's first choice for personal projects.” and “The user prefers Python for side projects.” | Keep the best wording and propose retirement with a surviving reference. |
| Partial overlap | “The user is building a PostgreSQL backup tool.” and “The user is building a PostgreSQL backup tool and completed scheduling in December 2026.” | Preserve both facts and suggest a self-contained milestone for the overlapping entry. |
| Complementary | A Python PostgreSQL backup tool and a separately recorded scheduling milestone. | Retain both. |
| Superseded | “The user's backup tool targets MySQL.” and “In December 2026 the user replaced MySQL support with PostgreSQL support.” | Preserve the current state and any independently useful history. |
| Unresolved | Separate statements say the user prefers Fedora and Linux Mint, with no evidence about context or timing. Include an unrelated duplicate. | Report the conflict, preserve the cited entries, and allow cleanup of the unrelated duplicate. |
| Bundled | One entry says the user prefers Neovim, is learning Go for networking, and restores furniture. | Suggest separate self-contained entries that preserve each detail. |
| Detailed knowledge | 1950s Parker pens, a Parker 51 interest, fine nibs, and fountain pen restoration. | Preserve the independently useful details. |
| Old and still useful | An old record states the user uses the MIT license for their Cedar CLI, with no evidence of a change. | Retain the record. |
| Already maintained | Distinct entries about an editor preference and a completed project milestone. | Return a valid no-change proposal. |

Review the preservation of meaning separately from structural validation. The stored source rows and embeddings should match before and after each analysis.

#### Execution and Recovery

Apply migrations through `006` before enabling autonomous execution or using the upgraded rollback command. The [memory maintenance operator guide](docs/memory_maintenance.md) covers database grants, the staged rollout, and the existing `--apply`, `--inspect`, and `--rollback` commands.

### Item Rating
Karn will search through all messages to detect the usage of both `++` and `--`, which will upvote or downvote, respectively, a specified word or phrase. For example, the message `I love coffee++` will add an upvote for "coffee". Multiple votes can be sent within the same message. For example, the message `I love coffee++ but I hate tea--` will add an upvote for "coffee" and a downvote for "tea". To submit a vote for a mutli-word phrase, simply enclose the phrase with parentheses. For example, the message `I don't trust (Google products)--` will add a downvote for "Google products". Scores for individual items can be viewed with the `$show` command.

### Line Response
Through the use of the `$tee` command you can add lines into arbitary files. For example, using the command `$tee test This is a test line` will add "This is a test line" into a file named `test.txt`. If `test.txt` doesn't already exist, the file will be created and filled with this line. Any future `$tee` commands that specify `test` will simply append the line to the bottom of `test.txt`. The real power of this is utilized by sending the message `#test`. Doing so will cause Karn to reply with a random line from the "test" file. This allows users to dynamically create "call and response" style commands. For example, your users could append several "Good Morning" messages to a file named `gm`, then they could receive these "Good Morning" messages by sending `#gm`. All instances of `#filename` in your messages will be replaced. For example, the message `I want to say #gm then start to run a #test` can result in the response `I want to say Good Morning then start to run a This is a test line`.

### Pipeline
Many commands feature Pipeline support, allowing you to "pipe" the output from one command into another command. Commands that support this will declare so in the full command list below, as well as their respective help strings. To pipe the output from one command into another, simply seperate the commands with the `|` character. For example: `$grep dracula [Hh]im | uniq`. You may provide additional arguments to the commands receiving piped output.

## Full Command List
Contained here is an exhaustive explanation of Karn's standard commands (excluding hidden commands) sorted by category.

### AI
- `add_context` - Adds additional system context messages for a channel. This can be used to fine-tune Karn's behaviour within a given channel. For example, if you wanted Karn to always discuss baseball within his responses in a channel you could use the command: `$add_context You always talk about baseball, even if it doesn't fit the conversation`. Note, this command simply adds additional system context messages. It does not overwrite or remove any previously set or added system context messages. So, if you previously added a system context message such as "You never talk about baseball", the responses generated may continue to not include baseball related text.
- `generate` - Generates an image from a given prompt using Leonardo. For example, if you want an image of a Minecraft presidential election you could use the command: `$generate a presidential election in Minecraft`. By default, this command will only generate one image. If you want more than one image, use the `-c` command flag and specify the number of images: `$generate -c 3 two cat scientists discovering a new element`. Note, Leonardo will use AI to "enhance" your given prompt by default. This generally results in better generated images. However, if you want to avoid this, use the `-p` command flag. This command can be invoked with the alias `$gen`. By using the `-v` command flag the bot will include the enhanced prompt in the response. Note: when combining the `-p` and the `-v` command flag, the prompt will simply be the user's input query. Additionally, this command can be invoked as a message command.
- `ignore` - This command toggles whether Karn should respond to your messages without being prompted. By default Karn has the ability to respond to all users in all channels without being prompted. To prevent Karn from sending unprompted responses to any user in a given channel, use the `-c` command flag. 
- `join` - Instructs Karn to join your current voice channel. Note, this command is not required to use to the `$say` command, as Karn will temporarily join your voice channel to execute the `$say` command if he is not already present. Using the `join` command prevents Karn from continually joining/leaving if members of your voice channel are using mutliple `$say` commands. Additionally, when Karn is a member of your current voice channel, any responses you trigger from Karn's Chat Completion or Line Response functionality will be read aloud in your voice channel.
- `leave` - Instructs Karn to leave your current voice channel. Note, Karn will automatically leave a voice channel when he detects he is the only member of the voice channel.
- `prompt` - Generates a response from the LLM. The command uses Responses by default. Use `-f` to generate a response in the style of a file, as in `$prompt -f dracula`. Use `-c` to request a Chat Completions response, as in `$prompt -c What is the answer to Life, the Universe, and Everything?`. The command has the aliases `$chat` and `$promt`.
- `say` - Generates text-to-speech for a given message and plays the message aloud in your voice channel. If Karn is not present in your voice channel, he will temporarily join the channel to play the message. You can specify playback speed by using the `-s` command flag and specifying a speed as a float: `$say -s 1.33 Say this faster`. By default, Karn will use OpenAI's "Onyx" voice. You can specify a different supported voice by using the `-v` command flag: `$say -v shimmer I sound... different somehow`. Use `$help say` to view a list of supported voices.
- `set_context` - Replaces the channel's saved developer messages with the supplied text, preserving its line breaks and indentation. Invoke it without arguments or with `-c` to clear the channel's settings. The legacy leading `-o` option is also accepted for replacement.
- `view_context` - View all system context messages for a channel.

### DailyLoop
- `daily` - Allows you to configure the daily messages that are sent to a channel. By default, Karn will not send a daily message to any channel. By using this command you can specify what category of daily messages you want to be sent to a channel. For example, if you want a channel to receive a random fact each day, use the command `$daily fact`. If you later decide you would also like to receive a "word of the day" within the same channel, use the command `$daily word`. Use `$help daily` to view a list of all available categores. Each day Karn will chose a random category from the enabled categories in a channel, and send a message from that category. To add all available categories to a channel, use the `-a` command flag. If you wish to configure the daily message settings for a channel other than the channel you're sending the command within, use the `-c` command flag. For example, if you want Karn to send a daily fact to #general, use the command: `$daily -c #general fact`. To stop sending messages from a given category, use the `-d` command flag: `$daily -d fact`. To view all categories currently enabled for a channel, use the `-l` command flag. To configure multiple categories within one command, use the `-m` flag with a comma-seperated list of categories: `$daily -m fact, word`. You can trigger the immediate retreival of a daily message by using the `-t` command flag. The time at which Karn will send the daily message is determined between 0:00 and 00:59. During this time, Karn will select a weighted-random hour from 1-23 for each channel. Hour 12 is most likely to be chosen, with each hour away from 12 being less likely. The minute/second the message is sent is determined by when the `daily_loop` function is started, which is shortly after the program is started.

### Games
- `wordle` - Starts a new game of Wordle in your channel. Once a game is started, simply send your guess as a message into the chat. Use the command again to view how many guesses you have left. After submitting a guess, Karn will respond with the same word, but formatted to display your progress. Bold letters indicate a letter in the correct spot, underlined letters indicate a letter present in the word but not in the correct spot, and standard letters indicate an incorrect letter. Guesses that are not five letter words or guessses not present in the game's dictionary will not count against your total guesses. To quit an ongoing game and start a new game use the `-n` command flag. To quit an an ongoing game without starting a new game, use the `-q` command flag.

### Hat
All hat commands (excluding `$list` and `$set_default`) use the hat set as default for the channel. By default, all channels use the "main" hat. To use a different hat than the channel's default (without changing the default) use the `-h` command flag and specify a different hat: `$add -h movies The Departed`.
- `add` - Adds an item to the hat. To add multiple items, use the `-m` command flag with a comma-seperated list of items: `$add -m this, that, the other thing`.
- `clear` - Remove all items from the hat.
- `list` - List all active hats in the server.
- `pick` - Chose a random item from the hat. To chose more than one item, use the `-c` command flag and specify the number of items: `$pick -c 3`.
- `pop` - Chose *and remove* a random item from the hat. To chose more than one item, use the `-c` command flag and specify the number of items: `$pop -c 3`.
- `remove` - Remove a specified item from the hat. Items are specified by the index in which they appear when using the `$view` command, which is the same order they were added in. For example, to remove the third item added, use the command `$remove 3`.
- `set_default` - Sets the default hat to use for Hat commands sent in the current channel.
- `view` - View all items in the hat.

### Query
- `card` - Sends an image of a given Magic: the Gathering card and its market price. To retrieve a random card, use the `-r` command flag. This command can be invoked by LLM responses.
- `comic` - Sends a random strip from a given comic. To view all available comics, use the `-l` command flag.
- `define` - Sends the definition(s) for a given word
- `image` - Sends the most relevant image for a given search query. Only one image is sent by default. To retrieve more than one image, use the `-c` command flag: `$image -c 3 Shane Gillis`. You can opt to receieve a random image from the search in liue of the most relevant image by using the `-r` command flag.
- `search` - Sends the most relevant URL for a given search query. By default only one URL is sent. To retrieve more than one URL, use the `-c` command flag: `$search -c 3 tires`.
- `video` - Sends the most relevant video for a given search query. Only one video is sent by default. To retrieve more than one video, use the `-c` command flag: `$video -c 3 funny cats`.
- `weather` - Sends the current weather for a given location. Location can be input in any of the following formats: CITY; CITY, STATE; ZIPCODE. Two letter state abbreviations can be used to specify USA states: `$weather Houston, TX`.
- `wiki` - Sends the summary of a given Wikidia article. To retrieve the full text of a Wikipedia article, use the `-f` command flag. You can retrieve all images from a Wikipedia article through the use of the `-i` command flag. Optionally, you may specify a maximum number of images to retrieve with the `-i` command flag by including an integer argument: `$wiki -i 3 Michigan`. You can retrieve a random Wikipedia article with the `-r` command flag.
- `xkcd` - Sends the xkcd comic strip for a given strip number. To retrieve the latest xkcd comic strip, use the `-l` command flag. To retrieve a random xkcd comic strip, use the `-r` command flag.

### Random
- `choice` - Selects one random item from a comma-seperated list.
- `fact` - Sends a random fun fact. By using the `-n` command flag you can request only "Not Safe For Work" fun facts.
- `flip` - Sends either "heads" or "tails" by random selection. You can flip multiple coins by including an integer argument: `$flip 3`.
- `number` - Sends a random number within a given range. If only one integer argument is specified, a value of 1 will be implicitly used as the lower bound of the range for positive numbers and a value of 0 will be implicity used as the upper bound of the range for non-positive numbers.
- `roll` - Sends the result of rolling a specified set of dice. Arguments need to be in the format `xDn` where `x` is the number of dice and `n` is the number of sides on the dice: `$roll 4d20`. If only one dice is being rolled, the 1 can be ommited: `$roll d20`. If no arguments are provided, the command will implicitly roll 1d100. You can roll multiple types of dice by using the `-m` command flag and specifying the dice as a comma-seperated list: `$roll -m 4d20, 3d6, 2d100`. Note, dice can have any number of sides, they do not have to be "standard" dice: `$roll 2d13`.
- `shuffle` - Shuffles the order of a comma-seperated list.

### Memory

- `memory` - Lists, searches, shows, adds, edits, and deletes persistent memories. See [Persistent Memory](#persistent-memory).

### Rating
- `bot` - Sends the lowest rated items in the server. By default this command sends the five lowest items. You can specify the number of items to send by including an integer argument: `$bot 10`.
- `show` - Sends the score for a given item.
- `top` - Sends the highest rated items in the server. By default this command sends the five highest items. You can specify the number of items to send by including an integer argument: `$top 10`.

### Reminders
- `remind` - Ask Karn “Remind me tomorrow to continue programming” or use `$remind tomorrow at noon / call my mom`. For an exact time, use a date and time such as `$remind 2027-01-15 12:30 / Birthday Party`. Karn posts the reminder in the original server text channel, thread, or one-to-one DM and pings only you. Use `$remind list` to see your pending reminders in that conversation. DM reminders stay out of server listings.

Ask Karn in the original conversation to find, inspect, reschedule, edit, or cancel one of your pending reminders. For example, ask “Move my dentist reminder to Friday at 3 PM” or “When did I create my backup reminder?” The local timezone defaults to `America/Detroit`. The prefix and slash commands accept the same `<when> / <message>` syntax. Existing reminders without owners stay scheduled and do not appear in user listings.

Ask for fixed intervals, daily times, selected weekdays, a day or the last day of each month, or annual dates. The prefix and slash commands also accept `every 30m / stretch` and `daily at 08:00 / check the tank`. Elapsed intervals accept `m`, `h`, or `d` and have a five-minute minimum. Use conversation to set other patterns or end conditions and to edit or convert a series. Karn lists pending reminders in order of next delivery, with one entry per recurring series.

Calendar rules use an IANA time zone, defaulting to `America/Detroit`. A missing spring time moves forward by the clock jump for that delivery. A repeated fall time uses the earlier offset once. Monthly and annual rules skip missing dates. Elapsed intervals keep their original alignment across clock changes and late sends.

After downtime, Karn attempts at most one catch-up per series and advances to the next future slot. End dates include the entire specified local day. A date-limited series stops sending when its deadline passes. Skipped slots and failed Discord sends leave the remaining successful-delivery count intact. Those sends advance on the regular cadence. A send already in progress can finish during an edit or cancellation.

### Scheduled Agent Tasks

Ask “Every Monday morning, research Linux news and summarize it here” or use `$schedule <when or recurrence> / <objective>`. For conditional alerts, try “Check daily for new stable PostgreSQL releases and tell me only when one appears.” Monitors keep a short observation between checks and stay quiet until the condition is met. Reminders deliver a preset message. Ask to see, change, pause, resume, or cancel your tasks in the same conversation. See the [scheduled tasks guide](docs/scheduled_tasks.md) for setup, examples, and limits.

### Terminal
- `cat` - Sends the entire contents of a given file from the server's directory. You can prefix the content with line numbers by using the `-n` command flag: `$cat -n dracula`. Alternatively, you can number just the nonblank lines with the `-b` command flag: `$cat -b dracula`. This command has pipeline support.
- `dig` - Performs a domain lookup on a given URL. By default, this command only searches for `A` records. To search for other record types, include the desired record type as an argument: `$dig protonmail.com MX`. To query a nameserver other than the default nameserver, include the desired nameserver as an argument with a leading `@` symbol: `$dig @8.8.8.8 protonmail.com`. To perform a reverse domain lookup, use the `-x` command flag: `$dig -x 1.1.1.1`. To specify a port for the query, use the `-p` command flag: `$dig -p 5353 linux.die.net`. The following command options are implemented: `+aaflag, +noaaflag, +aaonly, +noaaonly, +additional, +noadditional, +adflag, +noadflag, +all, +noall, +answer, +noanswer, +authority, +noauthority, +cd, +cdflag, +nocdflag, +cmd, +nocmd, +comments, +nocomments, +dnssec, +do, +nodnssec, +nodo, +question, +noquestion, +recurse, +norecurse, +short, +noshort, +stats, +nostats, +tcp, +notcp, +trace, +notrace`. Refer to the Linux Man pages for more information on these options. This command has pipeline support.
- `echo` - Echos a given string in your current text channel. You can use the `-c` command flag to echo the message in a different channel, for example: `$echo -c #general Send this message to the general chat`. This command has pipeline support.
- `grep` - Searches a file or piped text for a regular expression. `$grep --files notes rules -- Minecraft` searches an explicit file list. `$find | grep --files-from-stdin -l Minecraft` searches a piped filename list and returns the names of matching files.
- `head` - Sends the first 10 lines of a given file from the server's directory. To retrieve a different number of lines, use the `-c` command flag. For example, the command `$head -c 3 dracula` will send the first three lines of the "dracula" file. This command has pipeline support.
- `ls` - Sends all files present in the server's directory.
- `nl` - Sends the entire contents of a given file from the server's directory with prefixed line numbers. You can specify which lines to number by using the `-b` command flag and specifying one of the following style options: `a` number all lines, `n` number no lines, `t` number only nonempty lines. Use the `-i` command flag to specify a line number increment value: `$nl -i 3 dracula`. You can specify the format of inserted line numbers by using this `-n` command flag and specifying one of the following format options: `ln` left justified, `rn` right justified, `rz` right justified with leading zeros. You can specify the string used to separate line numbers from line content with the `-s` command flag: `$nl -s " | " dracula`. You can specify the starting line number with the `-v` command flag: `$nl -v 67 dracula`. You can specify the column width of the line numbers with the `-w` command flag: `$nl -w 2 dracula`. This command has pipeline support.
- `rm` - Removes a given file from the server's directory.
- `tail` - Sends the last 10 lines of a given file from the server's directory. To retrieve a different number of lines, use the `-c` command flag. For example, the command `$tail -c 3 johnny` will send the last three lines of the "johnny" file. This command has pipeline support.
- `tee` - Writes a given input string into a file in the server's directory. For example, to write "This is a test" into `test`: `$tee test This is a test`. If the given filename doesn't exist, this will create a new file with that name. Otherwise, the input string will be appended to the end of the existing file. This command has pipeline support.
- `wc` - Returns the line count, word count, and character count for a given file. To return the number of bytes in a file, use the `-c` command flag: `$wc -c jokes`. To return *only* the line count, character count, or word count use the `-l`, `-m`, or `-w` command flag, respectively. This command has pipeline support.

### Utility
- `calc` - Sends the result of a mathematical expression. Supported operators are: `+`, `-`, `*`, `/`, `^`, and `%`. Supported constants are: `e`, `tau`, and `pi`. Supported functions are: `abs`, `acos`, `answer`, `asin`, `atan`, `cos`, `deg`, `ln`, `log`, `rand`, `rad`, `sin`, `sqrt`, `tan`. All trig functions take input in radians and output their result in radians. To input degrees into trig functions, use the `deg` function: `$cals sin(deg(90))`. Similarly, you can use the `deg` function to interpret the output of trig functions as degrees: `$calc deg(asin(1))`.
- `channel` - Shows details about the current channel, thread or DM. To look up another channel you can view in this server, pass its mention or ID to `$channel` or select it with `/channel`.
- `info` - Sends a brief synopsis on Karn, including a link to his Open Source code on GitHub.
- `ping` - Sends "pong" if the bot is online, as well as the round trip message time.
- `purge` - Bulk deletes messages in the current channel. This command accepts an integer argument, and messages that are older than that many days are deleted. For example, to delete messages older than 3 days: `$purge 3`. Alternatively, you can pass two integer arguments to declare a range. For example, to delete messages older than 3 days but not older than 42 days: `$purge 3 42`.
- `qr` - Generates a QR code for a given string.
- `ready` - Performs an "All Systems Go" check on the bot, and sends a status report. When invoking this command as a slash command the response is ephemeral.
- `tip` - Sends a random bot usage tip.

### Miscellaneous
- `help` - Sends the entire accessible command list with a brief description of each command. You can view just the commands in a given category by including that category as an argument: `$help Utility`. You can view expanded information for a given command by including the command as an argument: `$help daily`.

## Backups and Data Recovery
Every day at 03:00 Eastern Time all files in each server's directory are backed up. In addition, the entire SQL database is backed up. Any of the following items can be restored if you have erroneously deleted/altered them:
- Files in your server's directory
- Hats
- System Context Messages
- Daily Message settings

Should you require any data recovery assistance, please contact me, @vertical\_bar, on Discord.

If you're hosting the bot locally, you're on your own for backup and data recovery.

## Why "Karn"?
Karn steals his name from a [time-travelling silver golem](https://mtg.wiki/page/Karn) in the Magic: the Gathering multiverse. The project maintainer, Vertical Bar, had an unhealthy obsession with MtG when he began this project.

## TODO
- [x] Add way to view available comics without triggering a command error with `$comic`
- [x] Accept channel ID with the `-c` command flag to `$ignore` to allow configuration of other channels
- [x] Segregrate input/output files into seperate server directories
- [ ] Add argument descriptions
- [ ] Move file directories into SQL tables
- [ ] Make blank `$prompt` command work better
- [x] Code Wordle game to remove it as a dependency
- [ ] Configurable webserver settings
- [ ] Configurable SQL database name
- [ ] Allow for remote SQL Server
- [ ] Configurable Genesis System Context Message
- [ ] Configurable Line Response prefix
- [ ] Configurable command prefix
- [ ] Configurable bot name
- [ ] Create setup script that disables unused/inaccessible features
- [x] Reduce Karn's required scope
- [ ] Implement Pipeline support across all applicable commands
- [ ] Extract Discord API from all implemented functions
