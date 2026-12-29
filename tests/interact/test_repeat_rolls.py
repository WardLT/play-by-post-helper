"""Exercise roll commands without connecting to Discord."""

from csv import DictReader
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pytest import fixture, mark, raises

from modron.config import TeamConfig, config
from modron.interact import NoExitParserError
from modron.interact.dice_roll import DiceRollInteraction


@fixture
def context(monkeypatch, tmp_path):
    team = TeamConfig(name="test", watch_channels=["ic"], blind_rolls=["perception"])
    monkeypatch.setitem(config.team_options, 1, team)
    monkeypatch.setattr(config, "dice_log_dir", str(tmp_path))
    gm = SimpleNamespace(name=team.blind_channel, send=AsyncMock())
    return SimpleNamespace(
        author=SimpleNamespace(id=42, name="player"),
        guild=SimpleNamespace(id=1, categories=[], channels=[gm]),
        channel=SimpleNamespace(name="table"),
        send=AsyncMock(),
    )


@mark.asyncio
async def test_repeat_rolls(context, monkeypatch):
    draws = iter([2, 3, 5, 4, 1, 6])
    monkeypatch.setattr("modron.dice.randint", lambda low, high: next(draws))
    await DiceRollInteraction().command(
        context, "3x2d6+1", "fire", "damage", "-c", "Joe"
    )

    context.send.assert_awaited_once()
    reply = context.send.await_args.args[0]
    assert "rolled for fire damage" in reply
    assert "1. *6* (Rolls: 2, 3)" in reply
    assert "2. *10* (Rolls: 5, 4)" in reply
    assert "3. *8* (Rolls: *1*, _6_)" in reply
    with config.get_dice_log_path(1).open() as fp:
        rows = list(DictReader(fp))
    assert [r["dice_values"] for r in rows] == ["[2, 3]", "[5, 4]", "[1, 6]"]
    assert [r["total_value"] for r in rows] == ["6", "10", "8"]
    assert all(r["dice"] == "2d6+1" and r["reason"] == "fire damage" for r in rows)


@mark.asyncio
async def test_repeat_blind(context, monkeypatch):
    draws = iter([8, 4, 6, 17])
    monkeypatch.setattr("modron.dice.randint", lambda low, high: next(draws))
    await DiceRollInteraction().command(
        context, "2xd20", "perception", "-a", "-c", "Joe"
    )

    context.send.assert_awaited_once_with(
        "<@!42> rolled 2x 1d20+0 at advantage, and only the GM will see the result"
    )
    gm = context.guild.channels[0]
    gm.send.assert_awaited_once()
    reply = gm.send.await_args.args[0]
    assert "1. *8* (Rolls: 8 ~~4~~)" in reply
    assert "2. *17* (Rolls: ~~6~~ 17)" in reply


@mark.asyncio
async def test_repeat_public(context, monkeypatch):
    public = SimpleNamespace(name="public", send=AsyncMock())
    context.guild.channels.append(public)
    context.channel.name = "ic"
    config.team_options[1].public_channel = public.name
    monkeypatch.setattr("modron.dice.randint", lambda low, high: 3)
    await DiceRollInteraction().command(
        context, "2xd6+d4-1", "perception", "--show", "-c", "Joe"
    )
    context.send.assert_not_awaited()
    context.guild.channels[0].send.assert_not_awaited()
    public.send.assert_awaited_once()
    assert public.send.await_args.args[0].count("*5* (Rolls: 3, 3)") == 2


@mark.asyncio
async def test_repeat_too_long(context, monkeypatch):
    monkeypatch.setattr("modron.dice.randint", lambda low, high: 6)
    await DiceRollInteraction().command(context, "20x25d6", "--blind", "-c", "Joe")
    context.send.assert_awaited_once()
    assert "Try fewer rolls" in context.send.await_args.args[0]
    context.guild.channels[0].send.assert_not_awaited()
    assert not config.get_dice_log_path(1).exists()


@mark.parametrize("dice", ["0xd6", "21xd6", "2x", "3x2xd20", "2xd0", "2x1000d6"])
def test_invalid_multiplier(dice):
    with raises(NoExitParserError):
        DiceRollInteraction().parser.parse_args([dice])


@mark.asyncio
async def test_single_roll(context, monkeypatch):
    monkeypatch.setattr("modron.dice.randint", lambda low, high: 5)
    await DiceRollInteraction().command(context, "3d6", "-c", "Joe")
    context.send.assert_awaited_once_with("<@!42> rolled 3d6+0 = *15*\nRolls: 5, 5, 5")
