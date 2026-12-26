# store-mcp-server

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant answer questions about an online store: "What should we reorder?", "Where is order ORD-1042?", "How did tents sell last month?"

It ships with a fictional demo store, so you can try it in two minutes.

![Output of the tour: product search, low stock, an order, a sales report and two refused calls](docs/tour.png)

*Output of `examples/tour.py`, which starts the server and calls its tools through a real MCP client. The last two calls are refused on purpose, to show that a wrong id gets a helpful answer and that stock cannot be changed without `--allow-writes`.*

## Quick start

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run python examples/tour.py            # see the tools work, no AI client needed
uv run store-mcp --db store.db --seed     # create the demo store for the clients below
```

**Claude Code**

```bash
claude mcp add store -- uv --directory /absolute/path/to/store-mcp-server run store-mcp --db store.db
```

**Claude Desktop** (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "store": {
      "command": "uv",
      "args": ["--directory", "/absolute/path/to/store-mcp-server", "run", "store-mcp", "--db", "store.db"]
    }
  }
}
```

`uv run store-mcp --http 8001` serves the same tools over HTTP on localhost. It has no authentication, so do not expose it to a network.

## What it offers

| Kind | Name | Purpose |
|---|---|---|
| Tool | `search_products` | Search with category, price and stock filters |
| Tool | `list_low_stock` | Items at or below reorder level, with 30-day demand |
| Tool | `get_order` | Status, tracking and items, customer masked |
| Tool | `sales_report` | Revenue by product, category or day |
| Tool | `adjust_stock` | Change stock. Only with `--allow-writes` |
| Resource | `store://policies/{topic}` | Shipping and returns policy |
| Prompt | `weekly_review` | Week-over-week sales and a reorder list |

## Design decisions

- **Read-only by default, twice.** Without `--allow-writes`, the write tool is not registered and the database is opened read-only. A model cannot be talked into calling a tool that does not exist.
- **Purpose-built tools, no raw SQL tool.** Each tool answers a real question, so rules such as "exclude cancelled orders" live in tested code and not in the model's guess.
- **Personal data is masked at the source.** The customer's email never reaches the model.
- **Errors tell the model what to do next**, for example which id format to use.
- **Every stock change is atomic and logged** with a reason, and stock cannot go below zero.
- **An immediate retry does not change stock twice.** `adjust_stock` needs the stock the caller expects. After a timeout, repeating the call is refused with a clear message instead of booking the delivery again. If sales have meanwhile brought stock back to the old number, the repeat would go through; a request id would close that gap.
- **Cut-off lists say so.** Results carry the total number of matches, so the model does not present 10 products as the whole catalogue.
- **The sales report names today's date** and the period the store has orders for. A model does not know the date, and would otherwise guess what "last month" means.

## Connect a real store

All SQL runs through `Store` in [`db.py`](src/store_mcp/db.py). Point it at your database, or keep the method signatures and call your shop's API.

## Tests

```bash
uv run pytest
uv run ruff check .
```

Tests use a real MCP client, both in-process and over stdio.

## License

MIT
