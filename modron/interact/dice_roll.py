"""Interaction for receiving a dice roll"""

import csv
import json
import logging
import os
import re
from argparse import ArgumentParser, ArgumentTypeError, Namespace
from datetime import datetime
from typing import List, Optional

from discord import TextChannel, Guild
from discord.ext.commands import Context
from discord import utils

from modron.config import config
from modron.db import ModronState
from modron.dice import DiceRoll, dice_regex
from modron.interact.base import InteractionModule
from modron.characters.utils import list_available_characters, load_character

logger = logging.getLogger(__name__)

_private_channel_pattern = re.compile(r"(?:[-_]|^)gm(?:[-_]|$)")
_max_rolls = 20
_message_limit = 2000


def _parse_dice(value: str) -> tuple[int, str]:
    """Split a repeat prefix from a dice expression, leaving ability names alone."""
    match = re.fullmatch(r"(\d+)[xX](.*)", value)
    if match is None:
        return 1, value

    count = int(match[1])
    dice = match[2]
    if not 1 <= count <= _max_rolls:
        raise ArgumentTypeError(f"Roll multiplier must be between 1 and {_max_rolls}.")
    die = r"(?:[1-9]\d*)?d[1-9]\d*"
    if not re.fullmatch(rf"{die}(?:\+{die})*(?:[+-]\d+)?", dice):
        raise ArgumentTypeError("Expected dice after the multiplier, e.g. 3x1d20+2.")
    # Even a single digit and its separator take three characters per die.
    # Reject impossible requests before allocating the dice.
    n_dice = sum(int(d["number"] or 1) for d in dice_regex.finditer(dice))
    if count * n_dice * 3 > _message_limit:
        raise ArgumentTypeError("Too many dice for one message. Try fewer dice.")
    return count, dice


def _render_dice_rolls(roll: DiceRoll) -> List[str]:
    """Render the dice values in an pretty HTML format

    Args:
        roll (DiceRoll): Dice roll to be rendered
    Returns:
        ([str]) Rendered form of each dice
    """

    output = []
    for (value, rolls), d in zip(roll.results, roll.dice):
        # Get whether the dice was used
        used_ix = rolls.index(value)
        assert used_ix is not None, (
            "Outcome of roll is not in the list of dice rolled!?"
        )
        was_used = [False] * len(rolls)
        was_used[used_ix] = True

        # Render the roll value
        if value == 1:
            value_str = "*1*"
        elif value == d:
            value_str = f"_{value}_"
        else:
            value_str = f"{value}"

        # Render the value of all dice
        output.append(
            " ".join([value_str if u else f"~~{v}~~" for v, u in zip(rolls, was_used)])
        )
    return output


_description = """Roll dice with all the options of D&D 5e.

Dice are expressed in the format: `<number of dice>d<number of sides>[+|-]<modifier>`

Dice results will be sent to the public roll channel for public in-character channels,
a GM-only channel if the roll is blind,
and to the channel in which you made the roll otherwise.

*examples*

A common dice roll without any special rolls: `$modron roll 1d20+1`
A common dice roll, with a defined purpose: `$modron roll 10d6+5 sneak attack damage`

Option flags alter rules when rolling. Example: rolling at disadvantage: `$roll -d 1d20+2`
"""


class DiceRollInteraction(InteractionModule):
    """Servicing requests to roll dice"""

    def __init__(self):
        super().__init__(
            "roll",
            "Roll a set of dice. Ex: `/modron roll 1d20+4 --advantage`",
            _description,
        )

    def register_argparse(self, parser: ArgumentParser):
        # Add the roll definition
        parser.add_argument(
            "dice",
            help="List of dice to roll and a modifier. There should be no spaces in this"
            " list of dice. Separate multiple types of dice with a plus sign."
            ' For example, "1d6+4d6+4" would be accepted and "1d6+4d6 + 4"'
            " would not.\n"
            f"Prefix the dice with a multiplier for up to {_max_rolls} independent "
            "rolls, e.g. 3x1d20+2. "
            "Alternatively, you can omit the dice and instead have Modron lookup "
            'your roll modifier based on the purpose (e.g., "stealth")',
            type=_parse_dice,
        )
        parser.add_argument(
            "purpose",
            help="Purpose of the roll. Used for making the reply prettier "
            "and tracking player statistics.",
            nargs="*",
            default=None,
            type=str,
        )
        parser.add_argument(
            "--character", "-c", help="Name of the character sheet to use"
        )

        # Add modifiers to how the roll is computed
        adv_group = parser.add_mutually_exclusive_group(required=False)
        adv_group.add_argument(
            "--advantage",
            "-a",
            help="Perform the roll at advantage",
            action="store_true",
        )
        adv_group.add_argument(
            "--disadvantage",
            "-d",
            help="Perform the roll at disadvantage",
            action="store_true",
        )
        reroll_group = parser.add_mutually_exclusive_group(required=False)
        reroll_group.add_argument(
            "--reroll_ones",
            "-1",
            help="Re-roll any dice that roll a 1 the first time",
            action="store_true",
        )
        reroll_group.add_argument(
            "--reroll_twos",
            "-2",
            help="Re-roll any dice that roll a 1 or 2 the first time",
            action="store_true",
        )

        # Mark how it is logged
        blind_group = parser.add_mutually_exclusive_group(required=False)
        blind_group.add_argument(
            "--blind",
            "-b",
            help="Only report the roll to the GM, regardless of the defaults",
            action="store_const",
            const=True,
        )
        blind_group.add_argument(
            "--show",
            "-s",
            help="Report the roll to this channel, regardless of the defaults",
            action="store_const",
            const=True,
        )

    def log_dice_roll(
        self, context: Context, character: Optional[str], roll: DiceRoll, purpose: str
    ):
        """Log a dice roll to disk

        Only logs dice rolls if ``config.DICE_LOG`` is not ``None``
        and the requests comes from a channel that is not on the skip list.

        Args:
            context: Command send to Modron
            character:
            roll: Value of the dice roll
            purpose: Purpose of the roll
        """

        # Get the channels where tracking is allowed
        guild: Guild = context.guild
        allowed_channels = sum(
            [
                cat.channels
                for cat in guild.categories
                if cat.id in config.team_options[guild.id].dice_tracked_categories
            ],
            [],
        )

        # Determine if we should log or not
        if isinstance(context.channel, TextChannel):
            channel: TextChannel = context.channel
            channel_name = channel.name
            skipped_channel = channel not in allowed_channels
        else:
            skipped_channel = False
            channel_name = None
        no_log = not config.team_options[context.guild.id].dice_log

        if no_log or skipped_channel:
            logger.info(
                f"Refusing to log dice roll. Reasons: No log - {no_log}, skipped channel - {skipped_channel}"
            )
            return

        # Get the information about this dice roll
        dice_info = {
            "time": datetime.now().isoformat(),
            "user": context.author.name,
            "user_id": context.author.id,
            "character": character,
            "channel": channel_name,
            "reason": purpose,
            "dice": roll.dice_description,
            "advantage": roll.advantage,
            "disadvantage": roll.disadvantage,
            "reroll_ones": roll.reroll_ones,
            "reroll_twos": roll.reroll_twos,
            "total_value": roll.value,
            "dice_values": json.dumps(roll.dice_values),
            "raw_rolls": json.dumps(roll.raw_rolls),
        }

        # If desired, save the dice roll
        dice_path = config.get_dice_log_path(context.guild.id)
        new_file = not os.path.isfile(dice_path)
        os.makedirs(os.path.dirname(dice_path), exist_ok=True)
        with open(config.get_dice_log_path(context.guild.id), "a") as fp:
            writer = csv.DictWriter(fp, fieldnames=list(dice_info.keys()))
            if new_file:
                writer.writeheader()
            writer.writerow(dice_info)

    async def interact(self, args: Namespace, context: Context):
        # Get the associated character
        if args.character is None:
            if len(list_available_characters(context.guild.id, context.author.id)) == 0:
                character = None
            else:
                state = ModronState.load()
                character = state.get_active_character(
                    context.guild.id, context.author.id
                )[0]
        else:
            character = args.character.lower()

        # Check if the user is requesting a roll by name
        count, dice = args.dice
        if dice_regex.match(dice) is None:
            logger.info(
                "Dice did not match regex, attempting to match to character ability"
            )
            ability_name = " ".join([dice] + args.purpose).lower()

            # Remove "at advantage" if is in the roll
            if ability_name.endswith("at advantage") or ability_name.endswith(
                "at disadvantage"
            ):
                args.disadvantage = "disadvantage" in ability_name
                args.advantage = not args.disadvantage
                ability_name = " ".join(
                    ability_name.rsplit(" ", maxsplit=2)[:1]
                )  # Remove last two words
                logger.info(
                    f"User asked for a {ability_name} roll to be "
                    f"at {'advantage' if args.advantage else 'disadvantage'}"
                )

            # Mark the ability name as the ability for the roll
            args.purpose = [ability_name]

            if ability_name == "luck":
                dice = "1d20"
                args.purpose = ["luck"]
            else:
                if character is None:
                    raise ValueError("No characters available for your player")

                # Reformat command to use a specific character roll
                sheet, _ = load_character(context.guild.id, character)

                # Get the roll
                dice = sheet.create_roll(ability_name)
                logger.info(
                    f"Reformatted command to be for {ability_name} for {sheet.name}"
                )

        rolls = [
            DiceRoll.make_roll(
                dice,
                advantage=args.advantage,
                disadvantage=args.disadvantage,
                reroll_ones=args.reroll_ones,
                reroll_twos=args.reroll_twos,
            )
            for _ in range(count)
        ]

        # Route the whole set together, including when only the GM can see it.
        purpose = " ".join(args.purpose)
        description = rolls[0].roll_description
        if count > 1:
            description = f"{count}x {description}"
        reply = f"<@!{context.author.id}> rolled "
        if purpose:
            reply += f"for {purpose}\n"
        reply += description
        if count == 1:
            roll = rolls[0]
            reply += f" = *{roll.value}*\nRolls: {', '.join(_render_dice_rolls(roll))}"
        else:
            for i, roll in enumerate(rolls, 1):
                values = ", ".join(_render_dice_rolls(roll))
                reply += f"\n{i}. *{roll.value}* (Rolls: {values})"
        if len(reply) > _message_limit:
            await context.send("Too many results for one message. Try fewer rolls.")
            return
        logger.info(
            f"{context.author.name} rolled {description} (purpose={purpose!r})."
            f" Results = {[roll.value for roll in rolls]}"
        )

        # Conditions which define where the dice roll is going
        blind_channel = (
            purpose.lower() in config.team_options[context.guild.id].blind_rolls
        )
        force_blind = args.blind
        force_show = args.show
        ic_channel = (
            context.channel.name in config.team_options[context.guild.id].watch_channels
        )
        is_private = _private_channel_pattern.search(context.channel.name) is not None
        has_public_channel = (
            config.team_options[context.guild.id].public_channel is not None
        )

        # Send the result in the appropriate channel: blind, in channel, or publicly
        postfix = (
            f"channel={context.channel.name} forced={force_show or force_blind} "
            f"has-public={has_public_channel} ic_channel={ic_channel}"
        )
        if force_blind or (blind_channel and not force_show):  # Role blind
            logger.info(f"Rolling blind. {postfix}")
            channel_name = config.team_options[context.guild.id].blind_channel
            channel: TextChannel = utils.get(context.guild.channels, name=channel_name)

            # Tell the user we are rolling blind
            await context.send(
                f"<@!{context.author.id}> rolled {description}, and "
                "only the GM will see the result"
            )
            await channel.send(reply)
        elif (
            (ic_channel and is_private) or not ic_channel or not has_public_channel
        ):  # Reply in channel
            logger.info(f"Rolling in channel. {postfix}")
            await context.send(reply)
        else:  # Public channel exists, we're in an IC channel and that channel is not private
            logger.info(f"Rolling publicly. {postfix}")
            channel_name = config.team_options[context.guild.id].public_channel
            channel: TextChannel = utils.get(context.guild.channels, name=channel_name)
            await channel.send(reply)

        for roll in rolls:
            self.log_dice_roll(context, character, roll, purpose)
