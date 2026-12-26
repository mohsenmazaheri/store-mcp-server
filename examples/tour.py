"""See what an AI assistant sees: start the server over stdio and call its tools.

Run from the project folder: uv run python examples/tour.py
"""

import asyncio
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

from mcp import Client, StdioServerParameters

from store_mcp.db import seed


async def tour(db: Path) -> None:
    server = StdioServerParameters(
        command=sys.executable, args=["-m", "store_mcp.server", "--db", str(db)]
    )
    async with Client(server) as client:

        async def call(name: str, **arguments):
            shown = ", ".join(f"{k}={v!r}" for k, v in arguments.items())
            print(f"\n> {name}({shown})")
            result = await client.call_tool(name, arguments)
            if result.is_error:
                print(f"  refused: {result.content[0].text}")
                return None
            data = result.structured_content
            return data.get("result", data)

        tools = (await client.list_tools()).tools
        print("Tools:", ", ".join(t.name for t in tools))

        found = await call("search_products", query="tent", in_stock_only=True)
        for p in found["products"]:
            print(f"  {p['sku']:<9} {p['name']:<28} {p['price_eur']:>8.2f} EUR  {p['stock']:>3} in stock")

        for p in await call("list_low_stock"):
            print(f"  {p['sku']:<9} {p['name']:<28} {p['stock']:>3} left, reorder at "
                  f"{p['reorder_level']}, {p['sold_last_30_days']} sold in 30 days")

        order = await call("get_order", order_id="ORD-1042")
        print(f"  {order['status']}, ordered {order['ordered_on']} by {order['customer']}, "
              f"tracking {order['tracking_code']}, {order['total_eur']:.2f} EUR")

        end = date.today() - timedelta(days=1)
        report = await call("sales_report", start=str(end - timedelta(days=29)), end=str(end),
                            group_by="category")
        for row in report["rows"]:
            print(f"  {row['group']:<9} {row['orders']:>3} orders {row['units']:>4} units "
                  f"{row['revenue_eur']:>10.2f} EUR")

        print("\n# Two calls that should be refused")
        print("# 1. A wrong order id: the message tells the assistant how to correct it")
        await call("get_order", order_id="42")
        print("\n# 2. A stock change: this server is read-only, so the write tool does not exist")
        await call("adjust_stock", sku="TENT-01", delta=5, expected_stock=9, reason="test")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        demo = Path(folder) / "store.db"
        seed(demo)
        asyncio.run(tour(demo))
