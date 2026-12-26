import sys
from datetime import date

import anyio
import pytest
from mcp import Client, MCPError, StdioServerParameters

from store_mcp.db import Store, seed
from store_mcp.server import build_server

TODAY = date(2026, 1, 31)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "store.db"
    seed(path, TODAY)
    return path


def session(db, scenario, writes=False):
    async def run():
        server = build_server(Store(db, writable=writes), writes, today=lambda: TODAY)
        async with Client(server) as client:
            return await scenario(client)

    return anyio.run(run)


def call(db, name, args=None, writes=False):
    async def scenario(client):
        return await client.call_tool(name, args or {})

    return session(db, scenario, writes)


def rows(result):
    assert not result.is_error, result.content
    return result.structured_content["result"]


def products(result):
    assert not result.is_error, result.content
    return result.structured_content["products"]


def test_write_tool_exists_only_when_enabled(db):
    async def names(client):
        return {t.name for t in (await client.list_tools()).tools}

    read_only = session(db, names)
    assert read_only == {"search_products", "list_low_stock", "get_order", "sales_report"}
    assert session(db, names, writes=True) - read_only == {"adjust_stock"}


def test_read_only_store_cannot_write(db):
    with pytest.raises(Exception, match="readonly"):
        Store(db).change_stock("TENT-01", 1, "test", 9)


def test_search_filters(db):
    assert [p["sku"] for p in products(call(db, "search_products", {"query": "waterproof boot"}))] == ["BOOT-01"]
    tents = products(call(db, "search_products", {"category": "tents", "in_stock_only": True}))
    assert [p["sku"] for p in tents] == ["TENT-01"]
    assert products(call(db, "search_products", {"query": "%"})) == []  # wildcard is literal
    assert products(call(db, "search_products", {"query": "' OR 1=1 --"})) == []


def test_low_stock_is_most_urgent_first(db):
    assert [p["sku"] for p in rows(call(db, "list_low_stock"))] == ["TENT-02", "SHOE-02", "SLEEP-01"]


def test_order_is_masked_and_totals_match(db):
    result = call(db, "get_order", {"order_id": " ord-1001 "})
    order = result.structured_content
    assert "@" not in str(result.content)
    assert order["customer"].endswith(".")
    total = sum(i["quantity"] * i["unit_price_eur"] for i in order["items"])
    assert order["total_eur"] == pytest.approx(total)


def test_errors_explain_the_fix(db):
    result = call(db, "get_order", {"order_id": "42"})
    assert result.is_error and "ORD-1042" in result.content[0].text
    result = call(db, "sales_report", {"start": "2026-01-31", "end": "2026-01-01"})
    assert result.is_error and "end must not be before start" in result.content[0].text


def test_sales_groupings_agree(db):
    period = {"start": "2025-11-01", "end": "2026-01-31"}
    reports = [
        call(db, "sales_report", {**period, "group_by": g, "limit": 400}).structured_content
        for g in ("product", "category", "day")
    ]
    cancelled = Store(db).query("SELECT count(*) n FROM orders WHERE status = 'cancelled'")[0]["n"]
    assert cancelled > 0
    for report in reports:
        assert report["total_orders"] == 160 - cancelled
        assert sum(r["revenue_eur"] for r in report["rows"]) == pytest.approx(report["total_revenue_eur"])


def test_empty_period_is_zero_not_an_error(db):
    report = call(db, "sales_report", {"start": "2020-01-01", "end": "2020-01-02"}).structured_content
    assert report["total_revenue_eur"] == 0 and report["rows"] == []


def adjust(db, sku, delta, expected):
    args = {"sku": sku, "delta": delta, "expected_stock": expected, "reason": "damaged"}
    return call(db, "adjust_stock", args, writes=True)


def test_adjust_stock_is_logged_and_never_negative(db):
    assert adjust(db, "TENT-01", -9, 9).structured_content["new_stock"] == 0
    bad = adjust(db, "TENT-01", -1, 0)
    assert bad.is_error and "Only 0 units" in bad.content[0].text
    unknown = adjust(db, "NOPE", 1, 0)
    assert unknown.is_error and "search_products" in unknown.content[0].text
    assert len(Store(db).query("SELECT * FROM stock_changes")) == 1


def test_repeated_stock_change_is_applied_once(db):
    assert not adjust(db, "TENT-01", 5, 9).is_error
    again = adjust(db, "TENT-01", 5, 9)  # a client that retries after a timeout
    assert again.is_error and "is 14, not 9" in again.content[0].text
    assert Store(db).query("SELECT stock FROM products WHERE sku = 'TENT-01'") == [{"stock": 14}]


def test_cut_off_lists_say_so(db):
    page = call(db, "search_products", {"limit": 3}).structured_content
    assert (len(page["products"]), page["total_matches"]) == (3, 8)
    period = {"start": "2025-11-01", "end": "2026-01-31", "group_by": "day"}
    full = call(db, "sales_report", {**period, "limit": 400}).structured_content
    cut = call(db, "sales_report", {**period, "limit": 2}).structured_content
    assert len(cut["rows"]) == 2 and cut["total_rows"] == len(full["rows"]) > 50
    assert cut["total_revenue_eur"] == full["total_revenue_eur"]


def test_report_tells_the_model_what_day_it_is(db):
    report = call(db, "sales_report", {"start": "2020-01-01", "end": "2020-01-02"}).structured_content
    assert report["today"] == "2026-01-31" and report["orders_on_record"].endswith("2026-01-31")


def test_resource_and_prompt(db):
    async def scenario(client):
        policy = await client.read_resource("store://policies/returns")
        prompt = await client.get_prompt("weekly_review")
        with pytest.raises(MCPError):
            await client.read_resource("store://policies/secrets")
        return policy.contents[0].text, prompt.messages[0].content.text

    policy, prompt = session(db, scenario)
    assert "14 days" in policy
    assert "2026-01-24 to 2026-01-30" in prompt


def test_real_stdio_process(db):
    async def run():
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "store_mcp.server", "--db", str(db)]
        )
        async with Client(params) as client:
            return await client.call_tool("search_products", {"query": "tent"})

    assert len(products(anyio.run(run))) == 2
