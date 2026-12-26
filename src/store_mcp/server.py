"""MCP tools, resources and prompts over the store."""

import argparse
import os
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from mcp_types import ToolAnnotations
from pydantic import BaseModel, Field

from .db import Store, seed

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)

POLICIES = {
    "shipping": "Orders ship within 1 working day. Delivery takes 2 to 5 working days. "
    "Shipping is free above 100 EUR, otherwise 6 EUR.",
    "returns": "Unused items can be returned within 14 days of delivery. Opened sleeping bags "
    "cannot be returned. Refunds are paid within 5 working days of inspection.",
}

Sku = Annotated[str, Field(description="Product SKU, for example TENT-01", max_length=40)]


class Product(BaseModel):
    sku: str
    name: str
    category: str
    description: str
    price_eur: float
    stock: int


class ProductPage(BaseModel):
    total_matches: int = Field(description="May be higher than the number of products listed")
    products: list[Product]


class LowStock(BaseModel):
    sku: str
    name: str
    stock: int
    reorder_level: int
    sold_last_30_days: int


class OrderItem(BaseModel):
    sku: str
    name: str
    quantity: int
    unit_price_eur: float


class Order(BaseModel):
    id: str
    status: str
    ordered_on: str
    tracking_code: str | None
    customer: str = Field(description="Masked: first name and initial only")
    items: list[OrderItem]
    total_eur: float


class SalesRow(BaseModel):
    group: str
    orders: int
    units: int
    revenue_eur: float


class SalesReport(BaseModel):
    today: str
    start: str
    end: str
    orders_on_record: str = Field(description="First and last order date in the store")
    note: str
    total_revenue_eur: float
    total_orders: int
    total_rows: int = Field(description="May be higher than the number of rows listed")
    rows: list[SalesRow]


class StockChange(BaseModel):
    sku: str
    delta: int
    new_stock: int


def _product(row: dict) -> Product:
    return Product(**{k: row[k] for k in ("sku", "name", "category", "description", "stock")},
                   price_eur=row["price_cents"] / 100)


def _mask(name: str) -> str:
    first, _, last = name.partition(" ")
    return f"{first} {last[:1]}." if last else first


def build_server(store: Store, allow_writes: bool = False, today=date.today) -> MCPServer:
    server = MCPServer(
        "store",
        version="0.1.0",
        instructions="Query an online store: catalog, stock, orders and sales. Prices are in EUR.",
        log_level="WARNING",
    )

    @server.tool(annotations=READ_ONLY)
    def search_products(
        query: Annotated[str, Field(description="Words to look for; empty lists all", max_length=100)] = "",
        category: Literal["footwear", "tents", "packs", "sleep"] | None = None,
        max_price_eur: Annotated[float | None, Field(ge=0)] = None,
        in_stock_only: bool = False,
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
    ) -> ProductPage:
        """Find products by words in the name or description, with optional filters.

        Every word must match. If nothing is found, retry with fewer or more general words.
        """
        where, params = ["1=1"], []
        for word in query.split():
            escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("(name || ' ' || description || ' ' || sku) LIKE ? ESCAPE '\\'")
            params.append(f"%{escaped}%")
        if category:
            where.append("category = ?")
            params.append(category)
        if max_price_eur is not None:
            where.append("price_cents <= ?")
            params.append(round(max_price_eur * 100))
        if in_stock_only:
            where.append("stock > 0")
        source = f"FROM products WHERE {' AND '.join(where)}"
        rows = store.query(f"SELECT * {source} ORDER BY name LIMIT ?", (*params, limit))
        total = store.query(f"SELECT COUNT(*) AS n {source}", tuple(params))[0]["n"]
        return ProductPage(total_matches=total, products=[_product(r) for r in rows])

    @server.tool(annotations=READ_ONLY)
    def list_low_stock() -> list[LowStock]:
        """List products at or below their reorder level, with recent demand, most urgent first."""
        since = (today() - timedelta(days=30)).isoformat()
        rows = store.query(
            """SELECT p.sku, p.name, p.stock, p.reorder_level,
                 (SELECT COALESCE(SUM(i.quantity), 0) FROM order_items i
                  JOIN orders o ON o.id = i.order_id
                  WHERE i.sku = p.sku AND o.ordered_on > ? AND o.status != 'cancelled')
                 AS sold_last_30_days
               FROM products p WHERE p.stock <= p.reorder_level
               ORDER BY 1.0 * p.stock / MAX(p.reorder_level, 1), sold_last_30_days DESC""",
            (since,),
        )
        return [LowStock(**r) for r in rows]

    @server.tool(annotations=READ_ONLY)
    def get_order(
        order_id: Annotated[str, Field(description="For example ORD-1042", max_length=40)],
    ) -> Order:
        """Get one order's status, tracking code and items. Customer details are masked."""
        order_id = order_id.strip().upper()
        orders = store.query("SELECT * FROM orders WHERE id = ?", (order_id,))
        if not orders:
            raise ToolError(f"No order {order_id!r}. Order ids look like ORD-1042.")
        items = store.query(
            "SELECT i.*, p.name FROM order_items i JOIN products p USING (sku) WHERE order_id = ?",
            (order_id,),
        )
        order = orders[0]
        return Order(
            id=order["id"], status=order["status"], ordered_on=order["ordered_on"],
            tracking_code=order["tracking_code"], customer=_mask(order["customer_name"]),
            items=[OrderItem(sku=i["sku"], name=i["name"], quantity=i["quantity"],
                             unit_price_eur=i["unit_price_cents"] / 100) for i in items],
            total_eur=sum(i["quantity"] * i["unit_price_cents"] for i in items) / 100,
        )

    @server.tool(annotations=READ_ONLY)
    def sales_report(
        start: Annotated[date, Field(description="First day, YYYY-MM-DD")],
        end: Annotated[date, Field(description="Last day, inclusive, YYYY-MM-DD")],
        group_by: Literal["product", "category", "day"] = "product",
        limit: Annotated[int, Field(ge=1, le=400, description="Most rows to list")] = 50,
    ) -> SalesReport:
        """Revenue, units and orders for a period, highest revenue first (by date for "day").

        Cancelled orders are excluded. An order with several products counts once in each row it
        touches, so use total_orders rather than adding up the rows. The totals cover all rows,
        listed or not. The result names today's date: use it to work out "last month".
        """
        if end < start:
            raise ToolError("end must not be before start.")
        column = {"product": "p.name", "category": "p.category", "day": "o.ordered_on"}[group_by]
        source = """FROM orders o JOIN order_items i ON i.order_id = o.id
                    JOIN products p ON p.sku = i.sku
                    WHERE o.status != 'cancelled' AND o.ordered_on BETWEEN ? AND ?"""
        measures = """COUNT(DISTINCT o.id) AS orders, COALESCE(SUM(i.quantity), 0) AS units,
                      COALESCE(SUM(i.quantity * i.unit_price_cents), 0) AS cents"""
        period = (start.isoformat(), end.isoformat())
        order_by = '"group"' if group_by == "day" else "cents DESC"
        rows = store.query(
            f'SELECT {column} AS "group", {measures} {source} GROUP BY 1 ORDER BY {order_by}', period
        )
        total = store.query(f"SELECT {measures} {source}", period)[0]
        span = store.query("SELECT MIN(ordered_on) AS a, MAX(ordered_on) AS b FROM orders")[0]
        return SalesReport(
            today=today().isoformat(), start=period[0], end=period[1],
            orders_on_record=f"{span['a']} to {span['b']}" if span["a"] else "none",
            note="Cancelled orders are excluded.", total_rows=len(rows),
            total_revenue_eur=total["cents"] / 100, total_orders=total["orders"],
            rows=[SalesRow(group=r["group"], orders=r["orders"], units=r["units"],
                           revenue_eur=r["cents"] / 100) for r in rows[:limit]],
        )

    if allow_writes:

        @server.tool(
            annotations=ToolAnnotations(
                # Not idempotent: a repeat is refused only while stock differs from expected_stock.
                read_only_hint=False, destructive_hint=True, idempotent_hint=False,
                open_world_hint=False,
            )
        )
        def adjust_stock(
            sku: Sku,
            delta: Annotated[int, Field(ge=-1000, le=1000, description="Units to add or remove")],
            expected_stock: Annotated[
                int, Field(ge=0, description="The current stock, read with search_products")
            ],
            reason: Annotated[str, Field(min_length=3, max_length=200)],
        ) -> StockChange:
            """Add or remove units of stock. Nothing changes if the stock is no longer
            expected_stock, for example after a sale or because this call was already made.
            The reason is kept in an audit log."""
            if delta == 0:
                raise ToolError("delta must not be 0.")
            new_stock = store.change_stock(sku, delta, reason, expected_stock)
            if new_stock is None:
                found = store.query("SELECT stock FROM products WHERE sku = ?", (sku,))
                if not found:
                    raise ToolError(f"No product with SKU {sku!r}. Use search_products to find it.")
                stock = found[0]["stock"]
                if stock != expected_stock:
                    raise ToolError(
                        f"Nothing changed: stock of {sku} is {stock}, not {expected_stock}. "
                        "Check whether the change was already made before you try again."
                    )
                raise ToolError(f"Only {stock} units of {sku} in stock.")
            return StockChange(sku=sku, delta=delta, new_stock=new_stock)

    @server.resource("store://policies/{topic}", mime_type="text/plain")
    def policy(topic: str) -> str:
        """Store policy text. Topics: shipping, returns."""
        if topic not in POLICIES:
            raise ResourceNotFoundError(f"No policy {topic!r}. Topics: {', '.join(POLICIES)}")
        return POLICIES[topic]

    @server.prompt()
    def weekly_review() -> str:
        """Review last week's sales and what to reorder."""
        end = today() - timedelta(days=1)
        week, before = end - timedelta(days=6), end - timedelta(days=13)
        return (
            f"Compare store sales for {week} to {end} with {before} to {week - timedelta(days=1)}. "
            "Then check low stock. Reply with: the revenue change, the products that drove it, "
            "and a short reorder list with a reason for each item. Use only numbers from the tools."
        )

    return server


def main() -> None:
    parser = argparse.ArgumentParser(prog="store-mcp", description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("STORE_DB", "store.db")))
    parser.add_argument("--seed", action="store_true", help="create a demo database and exit")
    parser.add_argument("--allow-writes", action="store_true", help="enable adjust_stock")
    parser.add_argument("--http", type=int, metavar="PORT", help="serve HTTP on 127.0.0.1")
    args = parser.parse_args()
    # stdout carries the protocol in stdio mode, so messages go to stderr.
    if args.seed:
        try:
            seed(args.db)
        except FileExistsError:
            sys.exit(f"{args.db} already exists; delete it first if you want fresh demo data.")
        print(f"Created {args.db}", file=sys.stderr)
        return
    try:
        store = Store(args.db, writable=args.allow_writes)
    except FileNotFoundError:
        sys.exit(f"{args.db} not found. Create demo data with: store-mcp --db {args.db} --seed")
    server = build_server(store, args.allow_writes)
    if args.http:
        server.run("streamable-http", host="127.0.0.1", port=args.http)
    else:
        server.run("stdio")


if __name__ == "__main__":
    main()
