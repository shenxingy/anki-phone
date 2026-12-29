# anki-phone

Review your own [Anki](https://apps.ankiweb.net) collection from a phone browser, offline included.
Self-hosted, no app store, no AnkiWeb account.

- **Real Anki scheduling.** Every rating is applied by Anki's own library, so intervals match the desktop app.
- **Works offline.** Cards and audio are saved on the phone. Ratings are kept there with their original
  timestamps and handed in when the server is reachable again.
- **Two-way sync with the desktop.** The desktop app syncs with your server through its normal Sync button.
- **Says how long it takes.** The home screen turns the cards left today into minutes, using your own pace
  over the last 14 days. Today's new words go up or down by ten; tomorrow the deck's own setting applies again.
- **Short sets.** Reviews come in sets of 20 answers. Each ends with what you missed and what is left today.
  A set you leave halfway can be continued within half an hour.
- **Made for one thumb.** Tap anywhere on a card for the answer, swipe from the left edge to go home,
  and undo the last answer for up to a minute. In dark mode, cards drawn for white paper turn dark too.
- **Look up and add words.** If a word is already in your deck, move it to the front of the new cards.
  If not, add a card on the spot.
- **"I already know this."** One tap suspends a card, and if it was a new one, another takes its place.

The interface is in Chinese for now.

## How it works

```
 phone browser ──HTTPS──▶ anki-phone (server.py) ──▶ its own copy of the collection
                                                             │ syncs with
 Anki desktop ───HTTPS──────────────────────────▶ Anki's official sync server
```

`server.py` starts Anki's official sync server and then acts as one more client of it. It never uploads
over the server's collection: only the desktop app can seed it, and a full download backs up the
phone side's copy first.

## Quick start

Requires [uv](https://docs.astral.sh/uv/) and Anki desktop. Keep the pinned `anki` package close to your desktop version.

```bash
uv sync --no-dev
uv run server.py setup   # writes data/secrets.json
uv run server.py         # web app on 127.0.0.1:8088, sync server on 127.0.0.1:8090
```

Then, in Anki desktop:

1. Back up first: *File → Export*, including scheduling information.
2. In *Preferences → Syncing*, set the self-hosted sync server to your sync address.
3. Press *Sync*, sign in with `sync_user` and `sync_password` from `data/secrets.json`, and choose **Upload**.

Then sign the phone in. There is no password: this prints a link that works once.

```bash
uv run server.py pair https://your.address
```

Add the app to the home screen. If the home screen app asks again, run `pair` once more and type the code there.
A phone that is in use stays signed in.

## Putting it behind a domain

Both services listen on localhost only. Put an HTTPS reverse proxy or tunnel in front:

| Path | Forward to |
|---|---|
| `/sync/*`, `/msync/*` | `127.0.0.1:8090` |
| everything else | `127.0.0.1:8088` |

For example, with a [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/),
which needs no open ports at home:

```yaml
tunnel: <tunnel-id>
credentials-file: /path/to/<tunnel-id>.json
ingress:
  - hostname: anki.example.com
    path: ^/m?sync/
    service: http://127.0.0.1:8090
  - hostname: anki.example.com
    service: http://127.0.0.1:8088
  - service: http_status:404
```

HTTPS is required: the session cookie is `Secure`, and browsers only allow offline storage on secure origins.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `ANKI_PHONE_DATA` | `./data` | Collection, media, backups and secrets |
| `ANKI_PHONE_PORT` | `8088` | Web app port |
| `ANKI_PHONE_SYNC_PORT` | `8090` | Anki sync server port |
| `ANKI_PHONE_SYNC_EVERY` | `120` | Seconds between background syncs |
| `ANKI_PHONE_ADD_DECK` | `我的生词` | Deck for cards added on the phone |

## Security

- Single user, no password. A phone is signed in with a random code that works once and expires after ten minutes;
  repeated wrong codes lock pairing for ten minutes.
- To sign every phone out, change `session_key` in `data/secrets.json` and restart.
- Card HTML and scripts run in a sandboxed frame with no access to the session.
- `data/` holds your collection and credentials. It is git-ignored; keep it that way.

## Limitations

- Offline, button intervals for cards still being learned are estimates until the server answers.
- A review handed in late keeps its timestamp, but its next interval counts from when the server receives it.
- Type-in-the-answer cards show without the input box.
- On iPhones with a Dynamic Island, iOS shows its audio player there for a moment at every word.

## Development

```bash
uv sync
uv run playwright install webkit
uv run pytest
```

The tests run the real server, a real desktop-side collection and WebKit at iPhone size, with a made-up deck.

## License

[AGPL-3.0-or-later](LICENSE), the same as the Anki library this builds on. Not affiliated with or endorsed by Anki.
