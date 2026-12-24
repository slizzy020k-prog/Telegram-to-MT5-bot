"""No signal or edit may pile several orders onto one spot. Real handlers, fake broker."""

import pytest

import main
from tests.test_instrument_matrix import rig  # noqa: F401  (fixture)

ZONE = "BUY XAUUSD 3590-3584\nSL 3570\nTP1 3620"


def resting(rig):
    return sorted(o.price_open for o in rig.broker.orders_get(symbol="XAUUSD.s"))


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["Sell Limit XAUUSD @ 3700 (3699.75)\nTP1 3600\nSL 3710",
                                  "SELL XAUUSD 3700-3699.6\nTP1 3600\nSL 3710"])
async def test_a_range_narrower_than_five_pips_is_one_order(rig, text):
    rig.broker.price("XAUUSD.s", 3680)
    await rig.send(500, text)
    assert len(rig.broker.entries()) == 1 and len(resting(rig)) == 1
    await rig.send(500, text + "\n", edited=True)
    await rig.send(500, text.replace("TP1 3600", "TP1 3610"), edited=True)
    assert len(resting(rig)) == 1


@pytest.mark.asyncio
async def test_a_real_range_still_uses_spread_layers(rig):
    rig.broker.price("XAUUSD.s", 3600)
    await rig.send(500, ZONE)
    prices = resting(rig)
    assert len(prices) == 4 and len(set(prices)) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("new", ["3588", "3588-3587.8"])
async def test_a_range_edited_to_one_price_leaves_one_order(rig, new):
    rig.broker.price("XAUUSD.s", 3600)
    await rig.send(500, ZONE)
    await rig.send(500, ZONE.replace("3590-3584", new), edited=True)
    assert len(resting(rig)) == 1
    await rig.send(500, ZONE.replace("3590-3584", new).replace("SL 3570", "SL 3571"), edited=True)
    assert len(resting(rig)) == 1


@pytest.mark.asyncio
async def test_a_market_now_signal_opens_one_order(rig, monkeypatch):
    monkeypatch.setattr(main, "STAGED_MARKET_ENTRY", True)
    calls = []
    real = rig.ex.execute_4layer_market
    monkeypatch.setattr(rig.ex, "execute_4layer_market",
                        lambda *a, **k: calls.append(k.get("max_layers")) or real(*a, **k))
    rig.broker.price("XAUUSD.s", 3600)
    await rig.send(500, "BUY XAUUSD NOW\nSL 3590\nTP1 3620")
    assert calls == [1] and len(rig.positions("XAUUSD.s")) == 1
