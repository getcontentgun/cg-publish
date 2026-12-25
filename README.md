# contentgun-publish

The publishing service of ContentGun: it puts finished cards, carousels and videos on Instagram and
Facebook, at once or at a planned time, through Meta's Graph API, and reads how they did there.

It is deliberately thin: one process and one SQLite file, no queue, no user interface. It writes no
texts and renders no cards, those come finished. The media stay in the storage of
`contentgun-assets`, and Meta fetches them from there.

The service is reachable for a tenant only when the tenants file of ContentGun switches it on with
`publish = true`. Customers reach it on `api.contentgun.de/v1/posts` with their API key, and through
the remote MCP server of `contentgun-assets`.

## API in short

```
curl -sS -X POST -H "Authorization: Bearer $API_KEY" -H "Content-Type: application/json" http://127.0.0.1:8050/v1/posts \
  -d '{"text": "Hello", "channels": ["instagram", "facebook"], "media": ["https://files.contentgun.de/o/default/…/card.png"], "publish_at": "2027-01-10T18:00:00+01:00"}'
curl -sS -H "Authorization: Bearer $API_KEY" http://127.0.0.1:8050/v1/posts/<id>
```

The first answers `201` with the post and publishes it at that time, or at once without
`publish_at`. The second shows its status on every channel. Until its time comes, a post can be
changed and cancelled. It can also have alt texts, an AI label, collaborators on Instagram, a place
and a first comment, and a video can have a cover. Once a post is out, `GET /v1/posts/<id>/insights`
shows its views, its reach and what else Meta counts. Every route and field is in
[docs/README.md](docs/README.md).

A post never goes out twice: the request that publishes is sent once, and when its outcome stays
unclear, the service asks a person to look instead of trying again.

## Running it locally

Needs Python 3.11 or newer.

```
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
cp .env.example .env
```

In `.env`, put a key from `openssl rand -hex 32` into `API_KEYS` and another one into `TOKEN_KEY`.
`ASSETS_KEEP_KEY` is the `KEEP_KEY` of the `contentgun-assets` at `ASSETS_BASE_URL`, and
`PUBLIC_FILES_URL` is the same as there. Then:

```
bin/development
```

It checks the setup and serves `http://127.0.0.1:8050`:

```
curl -sS -H "Authorization: Bearer $API_KEY" http://127.0.0.1:8050/v1/channels
```

There is no test mode: with a connected tenant, a post goes out for everyone to see, from a
development machine as well. For that, Meta must reach the media under `PUBLIC_FILES_URL` from the
internet.

## Connecting a tenant

A tenant publishes to one Facebook page and to the Instagram account linked to that page, both with
one System User Token of Meta. [docs/meta-token.md](docs/meta-token.md) shows step by step how to make
one, and which permissions it needs.

Its system user needs access to the Instagram account, and to the page with the right to create
content: Facebook takes the photos of a carousel from the page itself only, so the service asks Meta
for the token of the page before every post there. A first comment needs three more permissions, and
on Facebook the right to moderate comments on the page. Without them a post goes out all the same,
but its comment fails. The numbers of a post need two more.

```
.venv/bin/python -m app.admin connect default 1234567890 --notify team@example.com
```

The command asks for the token without showing it, reads the names of both accounts with it, and
stores it sealed. The number is the id of the Facebook page; the mail address is who is told when a
post fails. The commands work while the service runs:

| Command | What it does |
|---|---|
| `connect <tenant> <page-id> --notify <mail>` | Connects a tenant, or replaces its connection |
| `list` | Shows the tenants that are connected or switched on |
| `disconnect <tenant>` | Deletes the connection and the token |
| `feed-url <tenant> [--rotate]` | Prints the secret URL of the calendar feed; `--rotate` replaces it |
| `backup <file>` | Copies the database into one file, which replaces an older copy |

In the container they run as `docker compose exec publish python -m app.admin <command>`. Leave out
`-T`: without a terminal, `connect` takes the token from stdin, and what is typed there shows.

`TOKEN_KEY` seals the tokens and is not in the database. Keep a copy of it, apart from the backups:
with another key the service does not start, and every tenant has to be connected again.

## When a post fails

The one given to `--notify` gets a mail, in German and in English, with the post, the channel, the
time and what Meta said. `failed` means that the post is not out. `unknown` means that nobody can say:
look at the account first, and create the post again only if it is missing there.

A post can also be out without its first comment, or on Facebook without its AI label or the cover
of its video. The mail then names the address of the post and what is missing, to be added there by
hand.

The service has to be running when a post is due. After a restart it makes up for what it missed, up
to `LATE_TOLERANCE_MINUTES` late. Only one process may run on a database; a second one does not
start.

## Tests

```
bin/test
```

ruff, then pytest. No test reaches the network: `tests/fake_graph.py` answers in place of Meta, and
`tests/fake_assets.py` in place of `contentgun-assets`.

`scripts/try_meta.py` runs all of it through the real Graph API, without the service: every field of
a post, an image, a carousel and a reel, and the numbers of the latest posts. Run it before
`GRAPH_API_VERSION` changes. It publishes nothing unless `--publish` is given, and then it does so
for everyone to see:

```
.venv/bin/python scripts/try_meta.py 1234567890 https://files.example/1.png https://files.example/2.png \
  --video https://files.example/3.mp4 --cover https://files.example/4.png \
  --place 9876543210 --collaborator acme.partner
```

`--place` takes the id of a Facebook page with an address and `--collaborator` the name of another
Instagram account, who is invited only with `--publish`. Everything after the id of the page can be
left out. With the page alone, the script only reads.

## Configuration

Settings come from the environment, and locally from `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `TOKEN_KEY` | required | Seals the stored tokens, at least 32 characters, not the value of `INTERNAL_KEY` |
| `PUBLIC_FILES_URL` | required | Base of the media and of the calendar URLs, as in `contentgun-assets`; `https://files.contentgun.de` in production |
| `ASSETS_BASE_URL` | required | Where `contentgun-assets` answers, `http://assets:8010` in production |
| `ASSETS_KEEP_KEY` | required | Its `KEEP_KEY`, which allows to keep media and nothing else |
| `API_KEYS` | | Keys in plain text for the one tenant `default`, with publishing on. Not with `TENANTS_FILE` |
| `TENANTS_FILE` | | The tenants file of ContentGun, see below |
| `INTERNAL_KEY` | | Key of the remote MCP server, at least 32 characters |
| `DATA_DIR` | `./data` | Where the database lies, on a local disk; `/data` in the image |
| `GRAPH_API_VERSION` | `v27.0` | Version of the Graph API |
| `LATE_TOLERANCE_MINUTES` | `60` | How late a post may still go out when the service was down |
| `MAX_SCHEDULE_DAYS` | `180` | How far ahead a post can be planned, at most `192`: `contentgun-assets` keeps a file for 199 days at most, and a post needs it until 7 days after it is due |
| `MAIL` | `smtp` | `console` writes a line to the log in place of every mail |
| `MAIL_FROM` | | Sender of the mails, such as `ContentGun <login@contentgun.de>`. Required with `smtp` |
| `SMTP_HOST` | | Mail server. Required with `smtp`, empty with `console` |
| `SMTP_PORT` | | By default `587` with `starttls` and `465` with `tls` |
| `SMTP_SECURITY` | `starttls` | or `tls`; there is no way to send without encryption |
| `SMTP_USER`, `SMTP_PASSWORD` | | Login at the mail server, both or neither |
| `LOG_FORMAT` | `text` | `json` in production: one JSON object per line on stdout |

A missing or invalid setting stops the start with a sentence that names it.

## Tenants

With `TENANTS_FILE`, the service reads the same file as `contentgun-assets`, but only two keys of
each tenant: `api_keys`, the hashes of its keys, and `publish`:

```
[tenants.acme]
api_keys = ["sha256:…"]
publish = true
```

Every other key is left to `contentgun-assets`, which refuses keys it does not know: `publish` needs
version 0.7.0 of it or a later one, and so does this service, which has it keep the media of a post.
Videos need 0.9.0. The service reads the file again when it changes, and keeps what it read before
when the new file is invalid. A tenant without `publish = true` gets `403` on every route.

## Image

```
docker build -t contentgun-publish .
bin/smoke contentgun-publish
```

`bin/release` sets the version, tags `vX.Y.Z` and lets CI publish
`ghcr.io/getcontentgun/publish:X.Y.Z`; `bin/deploy publish X.Y.Z` in `contentgun-infra` deploys it.
