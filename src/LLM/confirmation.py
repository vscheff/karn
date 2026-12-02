from asyncio import TimeoutError, get_running_loop, wait_for
from dataclasses import dataclass
from math import isfinite
from os import getenv
from time import monotonic

from discord import AllowedMentions, ButtonStyle, ui


@dataclass(frozen=True)
class ConfirmationLimits:
    timeout: float = 60
    max_requests: int = 3
    max_wait: float = 180

    def __post_init__(self):
        if (not isfinite(self.timeout) or self.timeout <= 0 or self.max_requests < 0
                or not isfinite(self.max_wait) or self.max_wait < 0):
            raise ValueError("Invalid confirmation limits")

    @classmethod
    def from_env(cls):
        defaults = cls()
        return cls(timeout=float(getenv("AGENT_CONFIRMATION_TIMEOUT") or defaults.timeout),
                   max_requests=int(getenv("AGENT_MAX_CONFIRMATIONS") or defaults.max_requests),
                   max_wait=float(getenv("AGENT_MAX_CONFIRMATION_WAIT") or defaults.max_wait))


class ConfirmationView(ui.View):
    def __init__(self, *, user_id, guild_id, channel_id, seconds):
        super().__init__(timeout=seconds)
        self.user_id = user_id
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.deadline = monotonic() + seconds
        self.message = None
        self.decision = get_running_loop().create_future()

    def finish(self, outcome):
        if not self.decision.done():
            self.decision.set_result(outcome)
        for button in self.children:
            button.disabled = True
        self.stop()

    async def choose(self, interaction, outcome):
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message("Only the requester can decide this operation.", ephemeral=True)
        if (self.message is None or interaction.guild_id != self.guild_id or interaction.channel_id != self.channel_id
                or getattr(interaction.message, "id", None) != self.message.id or self.decision.done()
                or monotonic() >= self.deadline):
            return await interaction.response.send_message("This confirmation is no longer open.", ephemeral=True)
        # There is no await between checking and claiming the one decision.
        self.finish(outcome)
        await interaction.response.defer()

    @ui.button(label="Approve", style=ButtonStyle.danger)
    async def approve(self, interaction, _button):
        await self.choose(interaction, "approved")

    @ui.button(label="Cancel", style=ButtonStyle.secondary)
    async def cancel(self, interaction, _button):
        await self.choose(interaction, "cancelled")

    async def on_timeout(self):
        self.finish("expired")

    async def update(self, embed, status):
        if self.message is None:
            return
        embed.set_footer(text=status)
        try:
            await wait_for(self.message.edit(embed=embed, view=self), timeout=2)
        except Exception:
            # The local view is closed even if Discord cannot edit the message.
            pass

    async def ask(self, session, send, embed):
        outcome = "terminated"
        try:
            try:
                self.message = await send(embed=embed, view=self, allowed_mentions=AllowedMentions.none())
            except Exception:
                outcome = "delivery_failed"
                return outcome
            if getattr(self.message, "id", None) is None:
                outcome = "delivery_failed"
                return outcome
            remaining = min(self.deadline - monotonic(), session.remaining_confirmation_wait, session.remaining_lifetime)
            if session.remaining_seconds <= 0:
                outcome = "terminated"
            elif remaining <= 0:
                outcome = "expired"
            else:
                try:
                    with session.pause_for_confirmation():
                        outcome = await wait_for(self.decision, timeout=remaining)
                except TimeoutError:
                    outcome = "expired"
            return outcome
        finally:
            self.finish(outcome)
            await self.update(embed, {
                "approved": "Approved. The operation will be revalidated before execution.",
                "cancelled": "Cancelled by the requester.",
                "expired": "Confirmation expired.",
                "terminated": "Invocation ended.",
                "delivery_failed": "Confirmation delivery failed.",
            }[outcome])
