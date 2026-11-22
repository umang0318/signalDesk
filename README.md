# groww-claude

A local, **read-only** dashboard for a Groww account, built with Flask and the official
[`growwapi`](https://pypi.org/project/growwapi/) SDK. It shows profile, funds/margins,
holdings, positions and a locally stored watchlist. It never places, modifies or cancels orders.

## Setup

```bash
uv sync                      # create .venv and install deps (incl. dev tools)
uv run pre-commit install    # ruff + secret-file guard on every commit
```

Credentials are read at runtime from the `keys` file in this folder:

```
API-key: <your Groww API key>
API-secret: <your Groww API secret>
```

or from `GROWW_API_KEY` / `GROWW_API_SECRET` (env or `.env`). Both `keys` and `.env` are git-ignored
and blocked by a pre-commit hook. Approval-type keys must be approved daily in Groww's
Trading APIs settings; the app re-authenticates automatically when the daily token expires.

## Start the server

From the project folder:

```bash
cd ~/stock-market/groww-claude
uv run groww-claude
```

Then open http://127.0.0.1:5050. The server only listens on your own machine.
To use another port: `FLASK_PORT=8000 uv run groww-claude`.

To run it in the background and keep your terminal free:

```bash
nohup uv run groww-claude > server.log 2>&1 &
```

## Stop the server

- **Started in the foreground:** press `Ctrl+C` in that terminal.
- **Running in the background (or you're not sure where):** stop whatever is listening on port 5050:

```bash
kill $(lsof -ti tcp:5050)
```

Check it's stopped (no output means nothing is running):

```bash
lsof -i tcp:5050
```

If it refuses to stop, force it with `kill -9 $(lsof -ti tcp:5050)`.

## Dev

```bash
uv run pytest
uv run ruff check . && uv run ruff format .
```

## Notes

- Groww's Trade API has no watchlist endpoint, so the watchlist lives in `data/watchlist.json`.
- Live prices (LTP) need Groww's live-data access; without it the watchlist shows symbols without prices.
