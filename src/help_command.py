from discord import Interaction
from discord.app_commands import command, describe
from discord.ext.commands import Cog, Command, HelpCommand

from src.utils import package_message


def command_documentation(cmd):
    if isinstance(cmd, Command):
        return cmd.help or None
    return cmd.extras.get("help") or getattr(cmd, "description", None)


def format_command_help(cmd):
    return f"# {cmd.name}\n{command_documentation(cmd) or 'No detailed help is available.'}"


class CustomHelpCommand(HelpCommand):
    def __init__(self):
        super().__init__()

    # Called when a user gives the $help command
    # param mapping - a mapping of cogs to commands
    async def send_bot_help(self, mapping):
        cog_list = {}

        for cog, commands in mapping.items():
            # Skip cogs that don't contain commands
            if not commands:
                continue
            
            cog_list[cog.qualified_name if cog else "Miscellaneous"] = commands

        for cmd in self.context.bot.tree.get_commands():
            if not hasattr(cmd, "binding"):
                continue

            if (cog_name := cmd.binding.__class__.__name__ if cmd.binding else "Miscellaneous") == "SlashHelp":
                continue       

            cog_list.setdefault(cog_name, [])
            
            if not any(i.name == cmd.name for i in cog_list[cog_name]):
                cog_list[cog_name].append(cmd)

        command_list = [f"# {key}\n{self.get_command_list(val)}" for key, val in cog_list.items()]
        await package_message('\n'.join(command_list), self.get_destination(), multi_send=True)

    # Called when user gives the $help {cog_name} command
    # param cog - the cog that was requested for help
    async def send_cog_help(self, cog, return_text=False):
        command_list = cog.get_commands()

        for cmd in self.context.bot.tree.get_commands():
            if not hasattr(cmd, "binding"):
                continue

            if cmd.binding and cmd.binding.__class__.__name__ == cog.qualified_name and not any(i.name == cmd.name for i in command_list):
                command_list.append(cmd)
        
        response = f"# {cog.qualified_name}\n{self.get_command_list(command_list)}"

        if return_text:
            return response

        await self.get_destination().send(response)

    # Called when user gives the $help {command_name} command
    # param command - the command that was requested for help
    async def send_command_help(self, cmd):
        if cmd.hidden:
            return
        await package_message(format_command_help(cmd), self.get_destination(), multi_send=True)

    async def send_group_help(self, group):
        await self.send_command_help(group)

    async def command_not_found(self, name):
        for cmd in self.context.bot.tree.get_commands():
            if cmd.name.casefold() != name.casefold() or cmd.extras.get("hidden"):
                continue

            return format_command_help(cmd)

        for cog in self.context.bot.cogs.values():
            if cog.qualified_name.casefold() == name.casefold():
                return await self.send_cog_help(cog, return_text=True)

        return f"No command called \"{name}\" found."

    def get_command_list(self, commands):
        ret_list = []

        for cmd in commands:
            if isinstance(cmd, Command):
                if cmd.hidden:
                    continue
                
                ret_list.append({"name": cmd.name, "brief": cmd.brief, "prefix": "$"})
            else:
                if cmd.extras.get("hidden"):
                    continue

                ret_list.append({"name": cmd.name, "brief": cmd.extras.get("brief", ""), "prefix": "/"})
        
        return "* " + "\n* ".join([f"`{i['prefix']}{i['name']}` - {i['brief']}" for i in sorted(ret_list, key=lambda x: x["name"])])


class SlashHelp(Cog):
    def __init__(self, bot):
        self.bot = bot

    @command(name="help", description="Gives a brief explanation of my commands", extras={"prefix_equivalent": "help"})
    @describe(target="Optional command or category name")
    async def help_slash(self, interaction: Interaction, target: str=None):
        class FakeCtx:
            def __init__(self, interaction: Interaction, bot):
                self.interaction = interaction
                self.bot = bot
                self.guild = interaction.guild
                self.channel = interaction.channel
                self.author = interaction.user

        def slash_destination():
            class SlashDest:
                async def send(_, *args, **kwargs):
                    if interaction.response.is_done():
                        return await interaction.followup.send(*args, **kwargs)

                    return await interaction.response.send_message(*args, **kwargs)
                
            return SlashDest()

        help_cmd = self.bot.help_command.copy()
        help_cmd.context = FakeCtx(interaction, self.bot)
        help_cmd.get_destination = slash_destination

        if not target:
            mapping = {i: [] for i in self.bot.cogs.values()}

            for cmd in self.bot.commands:
                mapping.setdefault(cmd.cog, []).append(cmd)

            return await help_cmd.send_bot_help(mapping)

        if (cmd := self.bot.get_command(target)):
            return await help_cmd.send_command_help(cmd)

        await package_message(await help_cmd.command_not_found(target), help_cmd.get_destination(), multi_send=True)
