import copy
import json
import logging
import random
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from wedge.clob import (
    CLOB_BOOK_URL,
    ClobFetchError,
    ClobParseError,
    DEFAULT_MIN_ORDER_SIZE,
    DEFAULT_TICK_SIZE,
    OrderBook,
    PriceLevel,
    canonical_book,
    fetch_book,
)

FIXTURE = Path(__file__).parent / "fixtures" / "clob_book_sample.json"


def load_sample() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# Saved live fixture + canonicalization
# --------------------------------------------------------------------------


def test_live_fixture_shape_and_observed_fields():
    raw = load_sample()
    assert set(raw) == {
        "market",
        "asset_id",
        "timestamp",
        "hash",
        "bids",
        "asks",
        "min_order_size",
        "tick_size",
        "neg_risk",
        "last_trade_price",
        "version",
    }
    assert isinstance(raw["bids"], list) and len(raw["bids"]) == 11
    assert isinstance(raw["asks"], list) and len(raw["asks"]) == 18
    assert raw["tick_size"] == "0.01"
    assert raw["min_order_size"] == "5"
    assert set(tuple(sorted(level)) for level in raw["bids"] + raw["asks"]) == {
        ("price", "size")
    }
    # Observed live ordering: bids ascending (worst first), asks descending
    raw_bid_prices = [Decimal(x["price"]) for x in raw["bids"]]
    raw_ask_prices = [Decimal(x["price"]) for x in raw["asks"]]
    assert raw_bid_prices == sorted(raw_bid_prices)
    assert raw_ask_prices == sorted(raw_ask_prices, reverse=True)


def test_canonical_book_from_fixture():
    raw = load_sample()
    book = canonical_book(raw)
    assert isinstance(book, OrderBook)
    assert len(book.bids) == 11
    assert len(book.asks) == 18
    assert all(isinstance(lvl, PriceLevel) for lvl in book.bids + book.asks)
    assert all(isinstance(lvl.price, Decimal) for lvl in book.bids + book.asks)
    assert all(isinstance(lvl.size, Decimal) for lvl in book.bids + book.asks)

    bid_prices = [lvl.price for lvl in book.bids]
    ask_prices = [lvl.price for lvl in book.asks]
    assert bid_prices == sorted(bid_prices, reverse=True)
    assert ask_prices == sorted(ask_prices)
    assert bid_prices[0] == Decimal("0.73")
    assert bid_prices[-1] == Decimal("0.01")
    assert ask_prices[0] == Decimal("0.82")
    assert ask_prices[-1] == Decimal("0.99")

    assert book.best_bid == Decimal("0.73")
    assert book.best_ask == Decimal("0.82")
    assert book.mid == Decimal("0.775")
    assert book.spread == Decimal("0.09")
    assert book.depth_at_best_bid == Decimal("5")
    assert book.depth_at_best_ask == Decimal("5.55")
    assert book.depth_at(Decimal("0.73")) == Decimal("5")
    assert book.depth_at(Decimal("0.82")) == Decimal("5.55")
    assert book.depth_at(Decimal("0.10")) == Decimal("0")
    assert book.depth_at_best_bid == book.bids[0].size
    # price 0.82 not present on bid side, 0.73 not present on ask side
    assert book.depth_at("0.99") == Decimal("793.13")

    assert book.tick_size == Decimal("0.01")
    assert book.min_order_size == Decimal("5")
    assert book.market == raw["market"]
    assert book.asset_id == raw["asset_id"]
    assert book.timestamp == raw["timestamp"]
    assert book.hash == raw["hash"]
    assert book.neg_risk is True
    assert book.last_trade_price == Decimal("0.810")
    assert book.version == "v2"


def test_shuffled_and_reversed_arrays_produce_identical_canonical_books():
    raw = load_sample()
    expected = canonical_book(raw)

    reversed_raw = copy.deepcopy(raw)
    reversed_raw["bids"] = list(reversed(reversed_raw["bids"]))
    reversed_raw["asks"] = list(reversed(reversed_raw["asks"]))
    assert canonical_book(reversed_raw) == expected

    rng = random.Random(42)
    shuffled_raw = copy.deepcopy(raw)
    rng.shuffle(shuffled_raw["bids"])
    rng.shuffle(shuffled_raw["asks"])
    assert canonical_book(shuffled_raw) == expected

    # sorted independently by price then size tie-break
    shuffled_raw["bids"].append({"price": "0.60", "size": "1"})
    book = canonical_book(shuffled_raw)
    assert [lvl.price for lvl in book.bids] == sorted(
        [lvl.price for lvl in book.bids], reverse=True
    )


def test_zero_size_levels_are_ignored():
    raw = {
        "bids": [
            {"price": "0.50", "size": "0"},
            {"price": "0.30", "size": "10"},
            {"price": "0.45", "size": "0.000"},
            {"price": "0.40", "size": "2.5"},
        ],
        "asks": [
            {"price": "0.55", "size": "0"},
            {"price": "0.70", "size": "4"},
            {"price": "0.60", "size": "0.00"},
        ],
    }
    book = canonical_book(raw)
    assert [lvl.price for lvl in book.bids] == [Decimal("0.40"), Decimal("0.30")]
    assert [lvl.price for lvl in book.asks] == [Decimal("0.70")]
    assert book.best_bid == Decimal("0.40")
    assert book.best_ask == Decimal("0.70")
    assert book.mid == Decimal("0.55")
    assert book.spread == Decimal("0.30")
    assert book.depth_at(Decimal("0.50")) == Decimal("0")
    assert book.depth_at_best_bid == Decimal("2.5")


# --------------------------------------------------------------------------
# Empty / missing side edge cases
# --------------------------------------------------------------------------


def test_empty_bids_book():
    raw = {"bids": [], "asks": [{"price": "0.99", "size": "25"}]}
    book = canonical_book(raw)
    assert book.bids == ()
    assert book.asks == (PriceLevel(Decimal("0.99"), Decimal("25")),)
    assert book.best_bid is None
    assert book.best_ask == Decimal("0.99")
    assert book.mid is None
    assert book.spread is None
    assert book.depth_at_best_bid == Decimal(0)
    assert book.depth_at_best_ask == Decimal("25")
    assert book.depth_at("0.99") == Decimal("25")


def test_empty_asks_book():
    raw = {"bids": [{"price": "0.01", "size": "25"}], "asks": []}
    book = canonical_book(raw)
    assert book.asks == ()
    assert book.best_bid == Decimal("0.01")
    assert book.best_ask is None
    assert book.mid is None
    assert book.spread is None
    assert book.depth_at_best_bid == Decimal("25")
    assert book.depth_at_best_ask == Decimal(0)


def test_completely_empty_or_missing_book_does_not_crash():
    for raw in ({}, {"bids": [], "asks": []}, {"bids": None, "asks": None}):
        book = canonical_book(raw)
        assert book.bids == ()
        assert book.asks == ()
        assert book.best_bid is None
        assert book.best_ask is None
        assert book.mid is None
        assert book.spread is None
        assert book.depth_at_best_bid == Decimal(0)
        assert book.depth_at_best_ask == Decimal(0)
        assert book.depth_at(Decimal("0.5")) == Decimal(0)
        assert book.tick_size == DEFAULT_TICK_SIZE == Decimal("0.01")
        assert book.min_order_size == DEFAULT_MIN_ORDER_SIZE == Decimal("5")


# --------------------------------------------------------------------------
# tick_size / min_order_size parsing and defaults
# --------------------------------------------------------------------------


def test_tick_and_min_order_size_parsing_and_defaults():
    raw = load_sample()
    # explicit values from fixture
    book = canonical_book(raw)
    assert book.tick_size == Decimal("0.01")
    assert book.min_order_size == Decimal("5")

    # custom string values
    custom = canonical_book(
        {
            "bids": [],
            "asks": [],
            "tick_size": "0.001",
            "min_order_size": "10.5",
        }
    )
    assert custom.tick_size == Decimal("0.001")
    assert custom.min_order_size == Decimal("10.5")

    # numeric JSON values
    numeric = canonical_book(
        {"bids": [], "asks": [], "tick_size": 0.001, "min_order_size": 5}
    )
    assert numeric.tick_size == Decimal("0.001")
    assert numeric.min_order_size == Decimal("5")

    # absent or empty -> defaults
    for raw_missing in (
        {"bids": [], "asks": []},
        {"bids": [], "asks": [], "tick_size": None, "min_order_size": None},
        {"bids": [], "asks": [], "tick_size": "", "min_order_size": ""},
    ):
        b = canonical_book(raw_missing)
        assert b.tick_size == Decimal("0.01")
        assert b.min_order_size == Decimal("5")


# --------------------------------------------------------------------------
# Parse error handling
# --------------------------------------------------------------------------


def test_canonical_book_parse_errors():
    with pytest.raises(ClobParseError):
        canonical_book([])  # type: ignore[arg-type]
    with pytest.raises(ClobParseError):
        canonical_book({"bids": "not-a-list"})
    with pytest.raises(ClobParseError):
        canonical_book({"bids": [{"price": "0.5"}], "asks": []})
    with pytest.raises(ClobParseError):
        canonical_book({"bids": [{"price": "abc", "size": "1"}], "asks": []})
    with pytest.raises(ClobParseError):
        canonical_book({"bids": [{"price": "0.5", "size": "NaN"}], "asks": []})
    with pytest.raises(ClobParseError):
        canonical_book({"bids": [], "asks": [], "tick_size": "0"})
    with pytest.raises(ClobParseError):
        canonical_book({"bids": [], "asks": [], "min_order_size": "-1"})
    with pytest.raises(ClobParseError):
        canonical_book({"bids": ["bad-level"], "asks": []})


# --------------------------------------------------------------------------
# fetch_book HTTP tests
# --------------------------------------------------------------------------


def test_fetch_book_success_params_and_headers():
    raw = load_sample()
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = f"{request.url.scheme}://{request.url.host}{request.url.path}"
        seen["params"] = dict(request.url.params)
        seen["ua"] = request.headers.get("user-agent")
        seen["accept"] = request.headers.get("accept")
        return httpx.Response(200, json=raw)

    token = raw["asset_id"]
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        book = fetch_book(client, token)

    assert seen["url"] == CLOB_BOOK_URL == "https://clob.polymarket.com/book"
    assert seen["params"] == {"token_id": token}
    assert seen["ua"] and "weather-edge" in seen["ua"]
    assert seen["accept"] == "application/json"
    assert book == canonical_book(raw)


def test_fetch_book_retries_on_429_5xx_with_backoff(caplog):
    raw = load_sample()
    statuses = iter([429, 500, 200])
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        code = next(statuses)
        if code == 200:
            return httpx.Response(200, json=raw)
        return httpx.Response(code, json={"error": "busy"})

    with caplog.at_level(logging.WARNING, logger="wedge.clob"):
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            book = fetch_book(
                client,
                "token-123",
                max_retries=3,
                backoff_base=0.5,
                sleep=sleeps.append,
            )
    assert sleeps == [0.5, 1.0]
    assert "clob_fetch_retry" in caplog.text
    assert "token-123" in caplog.text
    assert book.best_bid == Decimal("0.73")


def test_fetch_book_gives_up_after_retries(caplog):
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "down"})

    with caplog.at_level(logging.ERROR, logger="wedge.clob"):
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ClobFetchError):
                fetch_book(
                    client,
                    "token-503",
                    max_retries=2,
                    backoff_base=0.25,
                    sleep=sleeps.append,
                )
    assert sleeps == [0.25, 0.5]
    assert "clob_fetch_failed" in caplog.text
    assert "token-503" in caplog.text


def test_fetch_book_retries_transport_errors():
    raw = load_sample()
    attempts = {"n": 0}
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.ConnectError("connection reset", request=request)
        return httpx.Response(200, json=raw)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        book = fetch_book(
            client,
            "token-net",
            max_retries=1,
            backoff_base=0.1,
            sleep=sleeps.append,
        )
    assert attempts["n"] == 2
    assert sleeps == [0.1]
    assert book.asset_id == raw["asset_id"]


def test_fetch_book_does_not_retry_non_retryable_status(caplog):
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "not found"})

    with caplog.at_level(logging.ERROR, logger="wedge.clob"):
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ClobFetchError):
                fetch_book(
                    client,
                    "token-404",
                    max_retries=3,
                    backoff_base=1.0,
                    sleep=sleeps.append,
                )
    assert sleeps == []
    assert "clob_fetch_failed" in caplog.text


def test_fetch_book_invalid_json_and_non_object_json(caplog):
    def bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=b"not json", headers={"content-type": "application/json"}
        )

    def list_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[1, 2, 3])

    with caplog.at_level(logging.ERROR, logger="wedge.clob"):
        with httpx.Client(transport=httpx.MockTransport(bad_json)) as client:
            with pytest.raises(ClobFetchError):
                fetch_book(client, "token-bad-json", max_retries=0)
    assert "clob_fetch_bad_json" in caplog.text

    with httpx.Client(transport=httpx.MockTransport(list_json)) as client:
        with pytest.raises(ClobFetchError):
            fetch_book(client, "token-list-json", max_retries=0)


def test_fetch_book_rejects_empty_token_id():
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        with pytest.raises(ValueError):
            fetch_book(client, "")
        with pytest.raises(ValueError):
            fetch_book(client, "   ")
