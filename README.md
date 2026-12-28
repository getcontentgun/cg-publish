# contentgun-publish

The publishing service of ContentGun: it puts finished cards, carousels and videos on Instagram,
Facebook, TikTok, YouTube and LinkedIn, at once or at a planned time, through the APIs of these
platforms, and reads how they did there.

It is deliberately thin: one process and one SQLite file, no queue, no user interface. It writes no
texts and renders no cards, those come finished. The media stay in the storage of
`contentgun-assets`. Meta and TikTok fetch them from there, and for YouTube and LinkedIn the service
reads them and passes them on.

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
and a first comment, and a video can have a cover. TikTok and YouTube have settings of their own,
such as who sees the post. Once a post is out, `GET /v1/posts/<id>/insights` shows its views, its
likes and what else the platforms count. Every route and field is in
[docs/README.md](docs/README.md), and so is
[what each channel takes](docs/README.md#what-each-channel-takes).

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
development machine as well. For that, Meta and TikTok must reach the media under
`PUBLIC_FILES_URL` from the internet. To connect an account in the browser, `PUBLIC_API_URL` has to
be a public address with https that leads to this machine.

## Connecting a tenant

### Instagram and Facebook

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
post fails.

### TikTok, YouTube and LinkedIn

On these three, the owner of an account connects it in the browser. The service needs an app at the
platform for that, which ContentGun makes once, for all tenants:
[docs/tiktok-app.md](docs/tiktok-app.md), [docs/youtube-app.md](docs/youtube-app.md) and
[docs/linkedin-app.md](docs/linkedin-app.md) show how. Then this prints a link:

```
.venv/bin/python -m app.admin link default youtube --notify team@example.com
```

Whoever opens it logs in at the platform, agrees, and with that connects their account to the
tenant: an account on TikTok, a channel on YouTube, the own profile on LinkedIn. Pages of companies
on LinkedIn are not possible. The page at the end names the account. The link works once, for seven
days, and a new one replaces it. It is a secret: send it to the owner of the account only.

The consent does not last forever, and its owner can end it at the platform at any time:

| Channel | How long the consent lasts |
|---|---|
| `tiktok` | A year |
| `youtube` | Until its owner ends it |
| `linkedin` | 60 days |

`list` shows the day, if the platform has named one. A week before it, the one given to `--notify`
gets a mail with a new link, and an older link stops working with that. Once the consent has ended,
the posts on that channel fail until the owner has agreed again.

YouTube wants more than that: the service has to find out whether a consent still counts, and to
delete what it has stored when it does not. So it asks once a day. When a consent has ended, a mail
with a new link goes out as well. If nobody agrees again within seven days, the service deletes the
channel and the ids and addresses of its videos. On YouTube nothing changes.
[docs/youtube-app.md](docs/youtube-app.md#youtubes-rules-for-stored-data) has the details.

### The admin commands

They work while the service runs:

| Command | What it does |
|---|---|
| `connect <tenant> <page-id> --notify <mail>` | Connects a tenant to Meta, or replaces that connection |
| `link <tenant> <channel> --notify <mail>` | Prints the link that connects an account on `tiktok`, `youtube` or `linkedin` |
| `list` | Shows the tenants that are connected or switched on |
| `disconnect <tenant> [<channel>]` | Deletes the connections of a tenant and their tokens, or only one: `meta`, `tiktok`, `youtube` or `linkedin`. With YouTube, the ids and addresses of the videos go as well. To connect a channel again, `link` is enough, and keeps them |
| `delete <tenant>` | Deletes everything that is stored about a tenant, after it has shown what that is and asked for the name |
| `feed-url <tenant> [--rotate]` | Prints the secret URL of the calendar feed; `--rotate` replaces it |
| `backup <file>` | Copies the database into one file, which replaces an older copy |

In the container they run as `docker compose exec publish python -m app.admin <command>`. Leave out
`-T`: without a terminal, `connect` takes the token from stdin, and what is typed there shows.

`delete` is for a customer who leaves, or who wants their data deleted: the accounts and their
tokens, the posts, the calendar URL and open links. What is out on the platforms stays there. While
a post is being published, it refuses and deletes nothing.

It is the first of several steps, and "Deleting a tenant" in `docs/server-setup.md` of
`contentgun-infra` has them all. Next, `bin/tenant remove` in `contentgun-templates` takes the
tenant out of the tenants file and deletes its files, with the images and videos of its posts. Do
not take it out by hand: `contentgun-assets` does not start while templates of it are left. Then
`bin/backup --delete-older` in `contentgun-infra` deletes the older backups. Only the customer can
revoke the token of Meta and end the access at LinkedIn.

`TOKEN_KEY` seals the tokens and is not in the database. Keep a copy of it, apart from the backups:
with another key the service does not start, and every tenant has to be connected again. In a
restored copy, the token of an account on TikTok can be one that was replaced since. Then the owner
of that account has to connect it once more.

## When a post fails

The one given to `--notify` gets a mail, in German and in English, with the post, the channel, the
time and what the platform said. `failed` means that the post is not out. `unknown` means that
nobody can say: look at the account first, and create the post again only if it is missing there.

A post can also be out while something of it is missing: its first comment, its AI label on
Facebook, or the cover of its video on Facebook or YouTube. The mail then names the address of the
post and what is missing, to be added there by hand.

The service has to be running when a post is due. After a restart it makes up for what it missed, up
to `LATE_TOLERANCE_MINUTES` late. Only one process may run on a database; a second one does not
start.

## Tests

```
bin/test
```

ruff, then pytest. No test reaches the network: every platform and `contentgun-assets` have a
`tests/fake_*.py` that answers in their place, as the docs of the platform say. How TikTok, YouTube
and LinkedIn really answer, only posts there show.

For Meta there is a script. `scripts/try_meta.py` runs all of it through the real Graph API, without
the service: every field of a post, an image, a carousel and a reel, and the numbers of the latest
posts. Run it before `GRAPH_API_VERSION` changes. It publishes nothing unless `--publish` is given,
and then it does so for everyone to see:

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
| `PUBLIC_API_URL` | | Where browsers reach the service, `https://api.contentgun.de` in production. Required with one of the three apps below, each of which has to know `<PUBLIC_API_URL>/connect/<channel>/` as the address that leads back |
| `TIKTOK_CLIENT_ID`, `TIKTOK_CLIENT_SECRET` | | ContentGun's app at TikTok, both or neither. Without them there is no TikTok |
| `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET` | | The same for YouTube |
| `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` | | The same for LinkedIn |
| `LINKEDIN_API_VERSION` | `202611` | Version of LinkedIn's API, as year and month. LinkedIn switches each off after about a year, and from then on every post there fails |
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
Videos need 0.9.0. Images on TikTok need a version that keeps them as JPEG as well, which 0.9.0 does
not do yet; until then such a post is refused. The service reads the file again when it changes, and
keeps what it read before when the new file is invalid. A tenant without `publish = true` gets `403`
on every route.

## Image

```
docker build -t contentgun-publish .
bin/smoke contentgun-publish
```

A stop waits for a request that publishes, which can take up to five minutes with a video on
YouTube. So give the container a `stop_grace_period` of `6m`. If it is stopped earlier, nobody can
say whether that post is out.

`bin/release` sets the version, tags `vX.Y.Z` and lets CI publish
`ghcr.io/getcontentgun/publish:X.Y.Z`; `bin/deploy publish X.Y.Z` in `contentgun-infra` deploys it.
