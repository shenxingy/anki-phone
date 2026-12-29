# Security

## Reporting a problem

Please do not open a public issue. On this repository's **Security** tab, choose **Report a vulnerability**;
only the maintainer sees it. Say which version you run, how to reproduce the problem and what an attacker gains.

Fixes land on `main`. There are no older versions to patch.

## What the server protects

- **It is made for one person.** Every signed-in phone sees and changes the whole collection.
- **Signing in** takes a random code of 8 characters that works once and expires after 10 minutes. Only its hash is
  stored. After 8 wrong codes, pairing is locked for 10 minutes.
- **The session** is a signed cookie: `HttpOnly`, `Secure`, `SameSite=Strict`, renewed while the phone is in use and
  valid for 400 days. There is no list of phones; changing `session_key` in `data/secrets.json` signs all of them out.
- **Cards are treated as untrusted**, because shared decks can contain scripts. They run in a sandboxed frame with an
  origin of its own, cannot read the session, and the page's security policy lets them load nothing from other sites.
- **Media files** need a session and are never served as pages that can run scripts.

## What is up to you

- **HTTPS.** Both services listen on localhost and speak plain HTTP. The proxy or tunnel in front adds encryption.
- **The sync address.** `/sync/` and `/msync/` lead to Anki's own sync server, which protects the collection with
  `sync_user` and `sync_password`. `setup` makes a random password; keep it that way.
- **The `data` folder** holds the collection, its backups and the secrets in readable form. Only your user can read
  what the server writes there. Keep it out of shared folders and out of git.
