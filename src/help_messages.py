ADD_FULL = \
'''Add an item to the hat.
Example: `$add The Room`

This command has the following flags:
* **-h**: Used to specify a hat other than the channel's default hat.
\tExample: `$add -h movies Troll 2`
* **-m**: Indicates your subcommand argument is a comma-separated list of elements.
\tExample: `$add -m Monster a Go-Go, Birdemic, Batman & Robin`'''

ADD_CONTEXT_FULL = \
'''Add additional system context messages for this channel. This can help get the bot to behave in a more specific manner.
Example: `$add_context You always talk about baseball, even if it doesn't fit the conversation.`'''

BOT_FULL = \
'''Returns the least voted items.

Include an integer argument to specify the number of results to return (default={count}).
Example: `$bot 3`'''

CALC_FULL = \
'''Returns the result of a mathematical expression.
Example: `$calc 6 * 7`
This function supports, addition `+`, subtraction `-`, multiplication `*`, division `/`, modulation `%`, exponentiation `^`, factorials `!`, and parenthesis `()`.
Additionally the constants `{constants}`, and the following functions are supported: `{functions}.`
Example: `$calc sin(pi/2)`

**Note**: All trig functions take input in radians and output their result in radians. To input degrees into trig functions, use the `deg` function: `$calc sin(deg(90))`. Similarly, you can use the `deg` function to interpet the output of a trig function as degrees: `$calc deg(asin(1))`'''

CARD_FULL = \
'''Returns Scryfall data for a given MtG card.
Example: `$card Black Lotus`

This command has the following flags:
* **-r**: Returns the data a random MtG card.
\tExample: `$card -r`'''

CAT_FULL = \
'''Returns the entire contents of a given text file from your server's directory.
Example: `$cat parody_bands`

This command has the following flags:
* **-b**: Number nonblank output lines.
\tExample: `$cat -b dracula`
* **-n**: Number all output lines.
\tExample: `$cat -n dracula`

This command features pipeline support.'''

CHANNEL_FULL = \
'''Shows the current channel's name, ID, type, category, server ID and creation date when available. Threads also show their parent channel.

Use `$channel` or `/channel` on its own, including in DMs.
In a server, mention a channel you can view, enter its ID or select it with `/channel`.
Try `$channel #general` or `$channel 123456789012345678`.'''

CHOICE_FULL = \
'''Returns one chosen item from a given list. The list can be of any size, with each item separated by a comma.
Example: `$choice Captain Kirk, Captain Picard, Admiral Adama`

This command has the following flags:
* **c**: Specify a different number of items to chose.
\tExample: `$choice -c 2 White, Blue, Black, Red, Green, Colorless`'''

CLEAR_FULL = \
'''Clear all items from the hat.

To clear a hat other than the channel's default hat, include it as an argument: `$clear movies`'''

COMIC_FULL = \
'''Returns a random comic strip from a given Comic name.
Example: `$comic Garfield`

This command has the following flags:
* **l**: Lists all available comics.
\tExample: `$comic -l`'''

CP_FULL = \
'''Copies a file in your server's directory byte for byte.
Use `$cp original_file copied_file` to create a copy.

This command has the following flags:
* **-n**: Prevents the command from overwriting an existing file.
\tExample: `$cp -n original_file file_that_already_exists`'''

DAILY_FULL = \
'''Configure the daily messages being sent to a channel.
Message categories include:
* *calvin*: Sends a random Calvin & Hobbes comic.
* *card*: Sends a random Magic: The Gathering card.
* *fact*: Sends a random fact.
* *garfield*: Sends a random Garfield comic.
* *peanuts*: Sends a random Peantus comic.
* *tip*: Sends a usage tip for Karn.
* *wiki*: Sends a random Wikipedia article.
* *word*: Sends a random English word and its definition.
* *xkcd*: Sends a random XKCD comic.
Example: `$daily fact`

This command has the following flags:
* **-a**: Instructs the command to use all available categories.
\tExample: `$daily -a`
* **-c**: Change options for a channel other than the current channel.
\tExample: `$daily -c #general garfield`
* **-d**: Stop sending messages from the given category.
\tExample: `$daily -d word`
* **-l**: List the categories currently being sent to this channel.
\tExample: `$daily -l`
* **-m**: Add (or delete) multiple categories given in a comma-separated list.
\tExample: `$daily -m fact, wiki, word, xkcd`
* **-t**: Trigger the immediate retrieval of a daily item in this channel.
\tExample: `$daily -t`'''

DEFINE_FULL = \
'''Returns definitions for a given English word.
Example: `$define love`'''

DIFF_FULL = \
'''Compares two files in your server's directory, and returns the differences between them.
Example: `$diff this_file that_file`
You can compare a file from your server's directory to the piped output from another command by using the `-` character for either file argument.
Example: `$grep some_file [Pp]ython | diff - that_file`

This comand has the following flags:
* **-B**: Ignore changes where lines are all blank.
\tExample: `$diff -B a_file a_file_with_blank_lines`
* **-b**: Ignore changes in the amount of white space.
\tExample: `$diff -b some_file some_file_with_more_white_space`
* **-i**: Ignore case differences in file contents.
\tExample: `$diff -i lowercase_file uppercase_file`
* **-U**: Outputs the diff in unified format and allows you to specify the number of unified context lines [default=3].
\tExample: `$diff -U 9 this_file that_file`
* **-u**: Outputs the diff in unified format.
\tExample: `$diff -u this_file that_file`
* **-w**: Ignore all white space.
\tExample: `$diff -w my_file my_file_with_white_space`

This command features pipeline support.'''

DIG_FULL = \
'''Perform a DNS lookup on a given address.
Example: `$dig verticalbar.org`
You can specify which nameserver to use by denoting it as an argument with a leading `@` symbol.
Example: `$dig @8.8.8.8 verticalbar.org`
By default this command queries for `A` records. To query for different record types include the record type as an argument.
Example: `$dig verticalbar.org MX`

This command has the following flags:
* **-p**: Allows you to specify a port to query through.
\tExample: `$dig -p 5353 verticalbar.org`
* **-x**: Performs a reverse domain lookup.
\tExample: `$dig -x 1.1.1.1`

This command has the following options:
* **+aaflag, +noaaflag:** This option is a synonym for **++aaonly**, **++noaaonly**.
* **++aaonly, +noaaonly:** This option sets the aa flag in the query.
* **+additional, +noadditional:** This option displays [or does not display] the additional section of a reply. The default is to display it.
* **+adflag, +noadflag:** This option sets [or does not set] the AD (authentic data) bit in the query. This requests the server to return whether all of the  answer  and  authority  sections  have  been  validated as secure, according to the security policy of the server. AD=1 indicates that all records have been validated as secure and the answer is not from a OPT-OUT range. AD=0 indicates that some part of the answer was  insecure or not validated.  This bit is set by default.
* **+all, +noall:** This option sets or clears all display flags.
* **+answer, +noanswer:** This option displays [or does not display] the answer section of a reply. The default is to display it.
* **+authority, +noauthority:** This option displays [or does not display] the authority section of a reply. The default is to display it.
* **+cd, +cdflag, +nocdflag:** This option sets [or does not set] the CD (checking disabled) bit in the query. This requests the server to not perform DNSSEC  validation of responses.
* **+cmd, +nocmd:** This  option  toggles  the printing of the initial comment in the output, identifying the version of dig and the query options that have been applied. The  default is to print this comment.
* **+comments, +nocomments:** This option toggles the display of some comment lines in the output, with information about the packet header and OPT pseudosection, and the names of the response section. The default is to print these comments. Other types  of  comments in the output are not affected by this option, but can be controlled using other options. These include **+cmd**, **+question**, **+stats**.
* **+dnssec, +do, +nodnssec, +nodo:** This option requests that DNSSEC records be sent by setting the DNSSEC OK (DO) bit in the OPT record in the additional section  of  the query.
* **+question, +noquestion:** This option toggles the display of the question section of a query when an answer is returned. The default is to print the question section as a comment.
* **+recurse, +norecurse:** This option  toggles  the setting of the RD (recursion desired) bit in the query.  This bit is set by default,  which means dig normally sends recursive queries. Recursion is automatically disabled when the **+trace** query option is used.
* **+short, +noshort:** This option toggles whether a terse answer is provided. The default is to print the answer in a verbose form.
* **+stats, +nostats:** This option toggles the printing of statistics: when the query was made, the size of the reply, etc. The default behavior is  to  print the query statistics as a comment after each lookup.
* **+tcp, +notcp:** This option  indicates  whether  to use TCP when querying name servers.  The default behavior is to use UDP.
* **+trace, +notrace:** This option  toggles tracing of the delegation path from the root name servers for the name being looked up. Tracing is disabled by default. When tracing is enabled, dig makes iterative queries to resolve the name being looked up. It  follows  referrals  from  the  root servers, showing the answer from each server that was used to resolve the lookup. If **@server** is also specified, it affects only the initial query for the root zone name servers. **+dnssec** is also set when **+trace** is set, to better emulate the default queries from a name server.

**Note:** All negative options will override their corresponding positive options if both are given.

This command features pipeline support.'''

ECHO_FULL = \
'''Echoes a given string within your current text channel.
Example: `$echo Repeat this back to me`

This command has the following flags:
* **-c**: Echoes the message in a different given channel.
\tExample: `$echo -c #general Repeat this in the general channel`

This command features pipeline support.'''

FACT_FULL = \
'''Sends a randomly selected fact.

This command has the following flags:
* **-n**: Select from exclusively "not safe for work" facts.
\tExample: `$fact -n`'''

FIND_FULL = \
'''Search the current server's virtual text files. With no expression, list the virtual text files.
Usage: `$find [expression]`
Example: `$find -name dracula`

The following tests are supported:
* **-empty**: File contains at most one byte.
\tExample: `$find -empty`
* **-iname __pattern__**: Like `-name`, but the match is case insensitive.
\tExample: `$find -iname FiLe_WiTh_DiFfErEnT_CaSeS`
* **-iregex __pattern__**: Like `-regex`, but the match is case insensitive.
\tExample: `$find -iregex 'cap.*_files'`
* **-mmin __n__**: File's data was last modified less than, more than or exactly __n__ minutes ago.
\tExample: `$find -mmin 67`
* **-mtime __n__**: Files data was last modified less than, more than or exactly __n__*24 hours ago.
\tExample: `$find -mtime 3`
* **-name __pattern__**: File name matches shell pattern __pattern__.
\tExample: `$find -name my_file`
* **-newer __reference__**: Time of the last data modification of the current file is more recent than that of the last data modification of the __reference__ file.
* **-regex __pattern__**: Match the entire filename stem against a Python regular expression.
\tExample: `$find -regex '.*bar'`
* **-size __n__[ckMG]**: Compare the file's byte size against a threshold. The following suffixes can be used:
  - *c*: for bytes (this is the default if no suffix is used)
  - *k*: for kibibytes (KiB, units of 1024 bytes)
  - *M*: for mebibytes (MiB, units of 1024 * 1024 = 1048576 bytes)
  - *G*: for gibibytes (GiB, units of 1024 * 1024 * 1024 = 1073741824 bytes)

Use `+` or `-` before a time or size to test for greater or less than the value. Adjacent tests must all match.
Use `-o` for alternatives, `-not` to negate a test, and separated parentheses to group tests.
Results contain virtual filenames, one per line, and can feed the next pipeline stage.'''

FLIP_FULL = \
'''Returns either "heads" or "tails" via random selection.
To flip multiple coins simultaneously, include an integer argument.
Example: `$flip 3`'''

GENERATE_FULL = \
'''Generate an image from a given prompt
Example: `$generate a presidential election in minecraft`
**Note:** By default this command will use AI to "enhance" your prompt by adding more detail and context.

This command has the following flags:
* **-c**: Specify the number of images to generate. Must be in range [1, 8].
\tExample: `$generate -c 3 two cat scientists discovering a new element`
* **-p**: Use the raw prompt text for generation without any prompt enhancement.
\tExample: `$generate -p a hand with seven fingers`
* **-v**: Response will include the prompt used for generation. If used with the `-p` command flag, this will simply be the query itself.
\tExample: `$generate -v a white horse`'''

GREP_FULL = \
r'''Search your server's virtual files for a regular expression.

* `$grep parody_bands Von` searches one file. A plain pipeline such as `$cat parody_bands | grep Von` searches the incoming text.
* `$grep --files notes rules -- \bMinecraft\b` searches the named files. Put the regular expression after `--`.
* `$find | grep --files-from-stdin -l '\bMinecraft\b'` searches the files listed by `find`. Supply one virtual filename per line in this mode.

You can wrap the entire regular expression in single or double quotes. Regex escapes such as `\b` are preserved.
Both file-list forms accept bare filenames and `./name` entries. They prefix matching lines with the filename. Add `-l` immediately after the file-list option to return only matching filenames, one per line.
File-list searches use the terminal's read and time limits. Use a smaller list or a `find` filter if a search reaches a limit.'''

HEAD_FULL = \
'''Returns the first {line_count} lines of a given file.
Example: `$head fleshsim`
You can include multiple filenames with this command.
Example: `$head nice rude

This command has the following flags
* **-n**: Specifies the number of lines to return
\tExample: `$head -n 5 johnny`

This command features pipeline support.'''

IGNORE_FULL = \
'''Toggle whether the bot should respond to your messages without being prompted. The bot will still respond if your message contain its name, or if you use the `$prompt` command.

This command has the following flags:
* **-c**: Toggle unprompted messages for the entire text channel. You can specify a channel other than the current channel by including the channel mention as an argument.
\tExample: `$ignore -c #general`'''

IMAGE_FULL = \
'''Returns images relevant to a given query.
Example: `$image Grant MacDonald`

This command has the following flags:
* **-c**: Specify a number of images to return [default={count}].
\tExample: `$image -c 10 Margaery Tyrell`
* **-r**: Return randomly selected images from the search rather than the most relevant images.
\tExample: `$image -r Cressida`'''

INFO_FULL = "Provides a brief synopsis of Karn, including a link to his Open Source code."

JOIN_FULL = "Adds Karn to your current voice channel."

LEAVE_FULL = "Remove Karn from a voice channel."

LIST_FULL = "List all active hats for this server."

LS_FULL = "Lists the text files currently present in your server's directory."

MV_FULL = \
'''Renames a file in your server's directory.
Example: `$mv old_filename new_filename`
By default, this command will return an error if the new filename already exists in your server's directory.

This command has the following flags:
* **-f**: Allows the command to overwrite an existing filename in your server's directory.
\tExample: `$mv -f old_filename filename_that_already_exists`'''

NL_FULL = \
'''Outputs the lines of a given file from your server's directory with prefixed line numbers.
Example: `$nl dracula`

This command has the following flags:
* **-b**: Specify the style for numbering body lines. The following subarguments are supported for style:
  - *a*: number all lines. Example: `$nl -b a dracula`
  - *n*: number no lines. Example: `$nl -b n dracula`
  - *t*: number only nonempty lines [default]. Example: `$nl -b t dracula`
* **-i**: Specify the line number increment at each line [default=1].
\tExample: `$nl -i 3 dracula`
* **-n**: Specify the format for inserting line numbers. The following subarguments are supported for format:
  - *ln*: left justified, no leading zeros. Example: `$nl -n ln dracula`
  - *rn*: right justified, no leading zeros [default]. Example: `$nl -n rn dracula`
  - *rz*: right justified, leading zeros. Example: `$nl -n rz dracula`
* **-s**: Specify the string used to separate line numbers from line content [default=" "].
\tExample: `$nl -s " | " dracula`
* **-v**: Specify the starting line number [default=1].
\tExample: `$nl -v 67 dracula`
* **-w**: Specify the number of reserved columns for line numbers [default=6].
\tExample: `$nl -w 2 dracula`

This command features pipeline support.'''

NUMBER_FULL = \
'''Returns a randomly chosen number between two given integers.
Example: `$number 1 10`

If only one positive integer is given, a number between 1 and that integer will be chosen.
Example: `$number 10`

If only one nonnegative integer is given, a number between that integer and 0 will be chosen.
Example: `$number -10`
'''

PICK_FULL = \
'''Randomly selects an item from the hat.

To pick more than one item, include the desired number of items as an argument: `$pick 3`

This command has the following flags:
* **-h**: Used to specify a hat other than the channel's default hat.
\tExample: `$pick -h movies`'''

PING_FULL = "Returns \"pong\" and the round-trip latency if the bot is online."

POP_FULL = \
'''Randomly selects *and removes* an item from the hat.

To pop more than one item, include the desired number of items as an argument: `$pop 3`

This command has the following flags:
* **-h**: Used to specify a hat other than the channel's default hat.
\tExample: `$pop -h movies`
'''

PROMPT_FULL = \
'''Generates natural language or code from a given prompt.
Example: `$prompt Tell me story about a man who wanted to be a hockey player, but played golf instead`

This command has the following flags:
* **-c**: Generate a response using Chat Completions instead of Responses.
\tExample: `$prompt -c What is the answer to Life, the Universe, and Everything?`
* **-f**: Generate a response in the style of an input file.
\tExample: `$prompt -f dracula`

In server Responses prompts, ask for virtual file changes in plain language. Destructive changes require the requester's Discord confirmation.'''

PURGE_FULL = \
'''Delete all messages in a channel older than a given number of days.
Example: `$purge 3`
That command will delete all messages older than 3 days.

Alternatively, you can include two integers to declare a range.
Example: `$purge 3 42`
That command will delete all messages older than 3 days, but not older than 42 days.'''

QR_FULL = \
'''Generate a QR code for input data
Example: `$qr https://www.gnu.org/`'''

READY_FULL = "Performs an \"All-Systems-Go\" check for the bot, and returns a status report."

REMIND_FULL = \
'''Sets a reminder for a given time. You can specify an exact time, or a time relative to now. Examples:
\t`$remind in 1 hour {delimeter} call mom`
\t`$remind tomorrow at this time {delimeter} time to raid`
\t`$remind 2026-01-15 14:30 {delimeter} party time!`

Use `$remind every 30m {delimeter} stand up` or `$remind daily at 08:00 {delimeter} check the tank` for a recurring reminder.
Elapsed intervals accept `m`, `h`, or `d` with a five-minute minimum. Ask Karn conversationally for weekly, monthly, or yearly rules and end conditions.
Use `$remind list` to see your pending reminders and recurring series.'''

REMOVE_FULL = \
'''Remove an item at a given index from the hat.
Example: `$remove 3`
To view the indexes for a hat, use the `$view` command.

This command has the following flags:
* **-h**: Used to specify a hat other than the channel's default hat.
\tExample: `$remove -h movies 3`'''

RM_FULL = \
'''Use `$rm filename` to remove a text file from your server's directory.

In Karn's `execute_command` tool, a standalone `rm` can take up to eight virtual filenames separated by spaces.
`rm file_one file_two file_three` asks the requester to confirm all three files together.'''

ROLL_FULL = \
'''Rolls any number of n-sided dice in the classic "xDn" format.
Where **x** is the quantity of dice being rolled, and **n** is the number of sides on the die.
Example: `$roll 3d20`
When rolling only one die, you may ommit the leading "1".
Example: `$roll d6`
If no arguments are provided, the command will implicitly roll 1d100.

This command has the following flags:
* **-m**: Allows you to roll multiple dice simultaneously given by a comma-separated list.
\tExample: `$roll -m 4d20, d3, 6d9`'''

SAY_FULL = \
'''Command Karn to say something in your voice channel.
Example: `$say Life is Mizzy`

This command has the following flags:
* **-s**: Specify the playback speed. Speed argument must be in range [0.25, 4.0].
\tExample: `$say -s 1.33 Say this faster`
* **-v**: Specify the voice to use. Supported voices include: **{voices}**.
\tExample: `$say -v shimmer I sound... different somehow`'''

SEARCH_FULL = \
'''Search the web with a given query.
Example: `$search Chris Chan`

This command has the following flags:
* **-c**: Specify a number of results to return [default={count}].
\tExample: `search -c 10 Sam Hyde`'''

SET_CONTEXT_FULL = \
'''Replace the saved developer messages for this channel. Use this to set Karn's personality, tone, and reply format.
Example: `$set_context you must answer all prompts in J. R. R. Tolkien's writing style`

Use `$set_context -c` or invoke the command without arguments to restore the default behavior.
The legacy leading `-o` flag also replaces the saved channel messages.'''

SET_DEFAULT_FULL = \
'''Set the default hat for this channel.
Example: `$set_default movies`'''

SHOW_FULL = \
'''Show the rating score for a given item.
Example: `$show linux`'''

SHUFFLE_FULL = \
'''Returns a given list in a randomized order.
The list can be of any size, with each item separated by a comma
Example: `$shuffle Cryzel Rosechu, Magi-Chan, Mewtwo, Sylvana`'''

SORT_FULL = \
'''Alphabetically sorts a file from your server's directory.
Example: `$sort dracula`

This command has the following flags:
* **-f**: Ignore uppercase and lowercase differences.
\tExample: `$sort -f dracula`
* **-n**: Compare lines numerically
\tExample: `$sort -n dracula`
* **-r**: Reverse the sorting order
\tExample: `$sort -r dracula`
* **-u**: Remove duplicate lines
\tExample: `$sort -u dracula`

This command features pipeline support.'''

TAIL_FULL = \
'''Returns the last {line_count} lines of a given file.
Example: `$tail silverhand`
You can include multiple filenames with this command.
Example: `$tail respond_nice response_rude`

This command has the following flags
* **-n**: Specifies the number of lines to return
\tExample: `$tail -n 5 dracula`

This command features pipeline support.'''

TEE_FULL = \
'''Writes text to a file in your server's directory. This command adds a newline to its input, including piped text. It appends to the file by default.
Example: `tee parody_bands Jon Von Jovi`

This command has the following flags:
* **-b**: Inserts a blank line before the appeneded line of data (or just a blank line if no data is provided).
\tExample: `$tee -n test Add a line before this data` or `$tee -n test`
* **-o**: Place this flag before the filename to replace its contents.
\tExample: `$tee -o test This line will be the only line in this file now`

With `execute_command`, use `tee -o filename` and pass the replacement text in `stdin`. Replacing an existing file requires Discord confirmation.

This command features pipeline support.'''

TIP_FULL = "Sends a random bot usage tip."

TOP_FULL = \
'''Returns the top voted items

Include an integer argument to specify the number of results to return (default={count}).
Example: `$top 3`'''

UNIQ_FULL = \
'''Filters adjacent matching lines from a file in your server's directory.
Example: `$uniq dracula`

This command has the following flags:
* **-c**: Prefixes each line by the number of occurences.
\tExample: `$uniq -c dracula`
* **-d**: Print only the duplicated lines, one for each group.
\tExample: `$uniq -d dracula`
* **-i**: Ignore differences in case when comparing.
\tExample: `$uniq -i dracula`
* **-u**: Print only the unique lines.
\tExample: `$uniq -u dracula`

This command features pipeline support.'''

VIDEO_FULL = \
'''Search the web for videos with a given query
Example: `$search Dizaster - Love Me Long Time`

This command has the following flags:
* **-c**: Specify a number of results to return [default={count}].
\tExample: `$search -c 10 Fishtank`'''

VIEW_FULL = \
'''View all items in the hat.

To view a hat other than the channel's default hat, include it as an argument.
Example: `$view movies`'''

VIEW_CONTEXT_FULL = "View the system context message(s) for this channel."

WC_FULL = \
'''Returns the line count, word count, and character count for a given file.
Example: `$wc nice`
Multiple files can be specified in the same command.
Example: `$wc nice rude`

This command has the following flags:
* **-c**: Return the number of bytes in the file.
\tExample: `$wc -c dracula`
* **-l**: Return the line count for the file.
\tExample: `$wc -l johnny`
* **-m**: Return the character count for the file.
\tExample: `$wc -m silverhand`
* **-w**: Return the word count for the file.
\tExample: `$wc -w jules`

This command features pipeline support.'''

WEATHER_FULL = \
'''Returns the current weather for a given city
Example: `$weather 49078`
The city can be input in any of the following formats: `kalamazoo`; `kalamazoo, mi`; `kalamazoo, michigan`; `49006`'''

WIKI_FULL = \
'''Returns the summary of a given Wikipedia article
Example: `$wiki Thelema`

This command has the following flags:
* **-f**: Used to retrieve the full text of the given article.
\tExample: `$wiki -f Jack Parsons`
* **-i**: Used to retrieve all images from the given article.
\tExample: `$wiki -i L. Ron Hubbard`
\tOptionally, you may provide an integer sub-argument to limit the number of images sent.
\tExample: `$wiki -i 3 L. Ron Hubbard` will only result in three images sent.
* **-r**: Used to retrieve a random Wikipedia article.
\tExample: `$wiki -r`'''

WORDLE_FULL = \
'''Starts a new game of Wordle in the chat.

This command has the following flags:
* **-n**: Quits an ongoing game and starts a new game of Wordle.
\tExample: `$wordle -n`
* **-q**: Quits an ongoing game of Wordle.
\tExample: `$wordle -q`'''

XKCD_FULL = \
'''Returns the XKCD comic for a given comic number.

This command has the following flags:
* **-r**: Returns a random XKCD comic.
\tExample: `$xkcd -r`
* **-l**: Returns the latest XKCD comic
\tExample: `$xkcd -l'''
