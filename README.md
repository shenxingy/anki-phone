# anki-phone

[![tests](https://github.com/shenxingy/anki-phone/actions/workflows/tests.yml/badge.svg)](https://github.com/shenxingy/anki-phone/actions/workflows/tests.yml)

Review your own [Anki](https://apps.ankiweb.net) collection in your phone's browser, offline included.
You run the server yourself. It needs no app store and no AnkiWeb account.

![Four screens: today's cards with the time they take, a card with its answer, the end of a set, and a card in dark mode](docs/screens.png)

**Is it for you?** On an iPhone the official app is [AnkiMobile](https://docs.ankiweb.net/ankimobile/intro); it does far more,
and buying it pays for Anki's development. On Android, [AnkiDroid](https://ankidroid.org) is free. This project is for people
who like to host things themselves and want a small, quick way through the day's cards. It is young and made by one person,
so keep backups.

## What it does

- **Real Anki scheduling.** Anki's own library applies every rating, so the desktop app and the phone agree.
- **Works offline.** Cards and audio are saved on the phone. Ratings are kept there with their original
  timestamps and handed in when the server is reachable again.
- **Two-way sync with the desktop.** The desktop app syncs with your server through its normal Sync button.
- **Says how long it takes.** The home screen turns the cards left today into minutes, using your own pace
  over the last 14 days. Today's new cards go up or down by ten; tomorrow the deck's own setting applies again.
- **Short sets.** Reviews come in sets of 20 answers. Each ends with what you missed and what is left today.
  A set you leave halfway can be continued within half an hour.
- **Made for one thumb.** Tap anywhere on a card for the answer, swipe from the left edge to go home,
  and undo the last answer for up to a minute. In dark mode, cards drawn for white paper turn dark too.
- **Look up and add cards.** If a word is already in your collection, move it to the front of the new cards.
  If not, add a card on the spot.
- **"I know this."** One tap suspends a card, and if it was a new one, another takes its place.

The app is in English and Chinese and follows the phone's language.

## How it works

```
 phone browser ──HTTPS──▶ anki-phone (server.py) ──▶ its own copy of the collection
                                                             │ syncs with
 Anki desktop ───HTTPS──────────────────────────▶ Anki's official sync server
```

`server.py` starts Anki's official sync server and then acts as one more client of it. It never uploads
over the server's collection: only the desktop app can seed it, and a full download backs up the
phone side's copy first. Both keep a copy of the collection and its media, so plan twice the space.

## Quick start

You need a computer that stays on (macOS or Linux) with [uv](https://docs.astral.sh/uv/), an address with HTTPS that
leads to it (see [below](#putting-it-behind-a-domain)), and Anki on your desktop.

```bash
git clone https://github.com/shenxingy/anki-phone && cd anki-phone
uv sync --no-dev
.venv/bin/python server.py setup   # writes data/secrets.json
.venv/bin/python server.py         # web app on 127.0.0.1:8088, sync server on 127.0.0.1:8090
```

Then, in Anki desktop:

1. Back up first: *File → Export*, including scheduling information.
2. In *Preferences → Syncing*, set the self-hosted sync server to your address, like `https://anki.example.com/`.
3. Press *Sync*, sign in with `sync_user` and `sync_password` from `data/secrets.json`, and choose **Upload**.

From then on the desktop app syncs with your server instead of AnkiWeb.

Now sign the phone in. There is no password: this prints a link that works once.

```bash
.venv/bin/python server.py pair https://anki.example.com
```

Open the link on the phone and add the page to the home screen. If the app there asks for a code, run `pair` once more
and type it in. A phone that is in use stays signed in.

### Anki versions

The server must not be older than your desktop app, because newer versions may change how they sync. The tests run with
Anki 26.11, which `uv sync` installs, and with 25.09.4. To use another version, for example the one your desktop app shows
under *About*, install it after every `uv sync`:

```bash
uv pip install "anki==25.9.4"
```

### Keeping it running

Any process manager will do: run `.venv/bin/python server.py` in the project folder and restart it when it stops.
Two examples, for a clone in your home folder:

<details>
<summary>Linux: systemd</summary>

`~/.config/systemd/user/anki-phone.service`

```ini
[Unit]
Description=anki-phone

[Service]
WorkingDirectory=%h/anki-phone
ExecStart=%h/anki-phone/.venv/bin/python server.py
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user enable --now anki-phone
loginctl enable-linger   # keep it running when you are not logged in
```

</details>

<details>
<summary>macOS: launchd</summary>

`~/Library/LaunchAgents/anki-phone.plist`, with your user name in the paths:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>anki-phone</string>
  <key>WorkingDirectory</key><string>/Users/you/anki-phone</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/you/anki-phone/.venv/bin/python</string>
    <string>server.py</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardErrorPath</key><string>/Users/you/Library/Logs/anki-phone.log</string>
</dict>
</plist>
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/anki-phone.plist
```

</details>

To update: `git pull && uv sync --no-dev`, then restart it. An open app picks up the new version by itself.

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

The first upload sends the whole collection, without media, in one request. Anki's sync server takes up to 100 MB, and so
does [Cloudflare's free plan](https://developers.cloudflare.com/workers/platform/limits/#request-and-response-limits).

## Settings

All of them are environment variables.

| Variable | Default | Meaning |
|---|---|---|
| `ANKI_PHONE_DATA` | `./data` | Collection, media, backups and secrets |
| `ANKI_PHONE_PORT` | `8088` | Web app port |
| `ANKI_PHONE_SYNC_PORT` | `8090` | Anki sync server port |
| `ANKI_PHONE_SYNC_EVERY` | `120` | Seconds between background syncs |
| `ANKI_PHONE_ADD_DECK` | `My cards` | Deck for cards added on the phone |
| `ANKI_PHONE_LANGUAGE` | `auto` | `en` or `zh` for one language on every phone |
| `TZ` | the computer's | Your time zone, like `Europe/Berlin`, if the server runs in another one: it decides when a day ends |

Settings of [Anki's sync server](https://docs.ankiweb.net/manual/sync-server), such as `MAX_SYNC_PAYLOAD_MEGS`, are passed on to it.

## Security

- Single user, no password. A phone is signed in with a random code that works once and expires after ten minutes;
  repeated wrong codes lock pairing for ten minutes.
- To sign every phone out, change `session_key` in `data/secrets.json` and restart.
- Card HTML and scripts run in a sandboxed frame with no access to the session or to other sites.
- `data/` holds your collection and credentials. It is git-ignored; keep it that way.

More in [SECURITY.md](SECURITY.md), including how to report a problem.

## Limitations

- Made for the iPhone. Android phones have not been tried.
- MathJax formulas show as source text, and image occlusion cards do not work. Type-in-the-answer cards have no box to
  type in, only the answer on the back. Text-to-speech fields stay silent.
- Pictures larger than 1.5 MB are not shown.
- Offline, button intervals for cards still being learned are estimates until the server answers.
- A review handed in late keeps its timestamp, but its next interval counts from when the server receives it.
- On iPhones with a Dynamic Island, iOS shows its audio player there for a moment whenever a card plays a sound.

## Development

```bash
uv sync
uv run playwright install webkit
uv run pytest
```

The tests run the real server, a real desktop-side collection and WebKit at iPhone size, with a made-up deck.
[CONTRIBUTING.md](CONTRIBUTING.md) says what a change needs and how to add a language.

## License

[AGPL-3.0-or-later](LICENSE), the same as the Anki library this builds on.

Anki is a registered trademark of Anki Software, LLC. This is an independent project, not affiliated with or endorsed by it.
