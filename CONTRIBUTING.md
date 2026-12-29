# Contributing

Bug reports and small fixes are welcome as they are. For anything larger, open an issue first, so that we agree on it
before you write it. Security problems go to the [private channel](SECURITY.md) instead.

The aim is a small app that gets one person through the day's cards on a phone. Scheduling stays in Anki's own library,
and deck editing, statistics and the like stay in the desktop app.

## Running it

```bash
uv sync
uv run playwright install webkit
uv run ruff check
uv run pytest
```

The tests start the real server, sync it with a real desktop-side collection and drive the app in WebKit at iPhone
size. The deck is made up.

There is no build step. `server.py` is the whole server; `static/` holds the app. The server puts the script and the
styles into the page, so restart it to see a change.

## What a change needs

- A test that fails without it.
- No real collections, media, addresses or passwords in code, tests or pictures.
- Every text in `static/text.js`, in every language.
- For anything about touch, sound or layout: a look on an iPhone or in the iOS simulator, as the installed home screen
  app. WebKit on a computer does not show these:
  - A sandboxed frame only gets touches if the page around it listens for touches as well.
  - Empty space on a card never gets a `click`.
  - A quick double tap zooms the page, even with `touch-action: manipulation`.
  - Loading a new card into the same frame adds a step to the history, and a swipe from the edge then leads to old cards.

## Adding a language

Copy a block in `static/text.js`, name it by its two-letter code and translate it. Phones set to that language use it
from then on.

By contributing you agree that your work is licensed under the [AGPL-3.0-or-later](LICENSE), like the rest.
