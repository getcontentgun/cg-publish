# CLAUDE.md

## What this is

`contentgun-publish` is the publishing service of ContentGun: it puts finished cards, carousels and
videos on Instagram and Facebook through Meta's Graph API, at once or at a planned time, and reads
the numbers of what is out. It runs as the container `publish` next to `assets`, `mcp` and
`transcribe` on the server described in `contentgun-infra`. `README.md` has the overview, the
settings and the admin commands, `docs/README.md` the API, `docs/meta-token.md` how to make the
token of Meta and its permissions.

It is thin on purpose. One process, one SQLite file with the stdlib `sqlite3`, no ORM, no queue, no
SDK of Meta, no user interface. Keep it that way; a need for more is a decision to discuss first.

## Layout

| Module | Role |
|---|---|
| `app/main.py` | `create_app()` and the lifespan, which opens the store and runs the scheduler |
| `app/config.py` | The settings, and `check()` for what the service cannot start without |
| `app/tenants.py`, `app/auth.py` | The tenants file read leniently, key checks, the switch `publish` |
| `app/crypto.py` | Seals and opens the tokens of the tenants |
| `app/store.py` | The schema, its migrations and every query |
| `app/meta.py` | The Graph API: requests and their errors, the flows of Instagram and Facebook |
| `app/assets.py` | The one request to `contentgun-assets`: keep a medium until a time |
| `app/accounts.py` | Opens the account of a tenant at Meta, with the token that Meta wants for it |
| `app/posts.py` | What may be created, changed and cancelled, and until when |
| `app/scheduler.py` | Takes what is due, publishes it, adds the AI label, the cover and the comment, settles what a crash left behind, sends the mails |
| `app/insights.py` | The numbers of a post on every channel it is out on |
| `app/notify.py` | The mail about a post that did not work out, or not in full |
| `app/feed.py` | The calendar, written by hand after RFC 5545 |
| `app/admin.py` | The commands `connect`, `list`, `disconnect`, `feed-url`, `backup` |
| `app/routers/` | The routes and the shape of their answers |
| `app/concurrency.py`, `app/times.py` | A few at a time, in order; times of requests, answers and people |
| `app/errors.py`, `app/logs.py`, `app/request_id.py` | Copied from `contentgun-assets`, same envelope and log fields |

## Things that will bite you

- **The tenants file is shared, and contentgun-assets is strict about it.** `contentgun-assets` refuses a key it does not know, at its start and at `POST /v1/admin/reload`. `publish = true` goes into a production file only once the deployed `assets` knows the key, which it does from 0.7.0 on. This service reads only `api_keys` and `publish` and ignores the rest; never make it strict, or the next new key of `assets` stops it.
- **The request that publishes is sent once.** `prepare()` does everything that may be repeated and leaves nothing visible; `publish()` sends the one request that is left, and nothing may repeat it, neither here nor in a caller. A lost answer can mean that the post is out.
- **`committed_at` decides what a restart may do.** The scheduler stores it, with the container, right before it sends that request. A target in `publishing` without it was never sent and is scheduled again; one with it is asked for at Instagram or becomes `unknown`. Nothing may come between storing it and sending, and nothing may be sent before it is stored.
- **After a failure, Instagram is asked, Facebook only about a reel.** A container with the status `PUBLISHED` means the post is out although `media_publish` failed; `Instagram.publish()` then returns None in place of the id. A reel has its video to ask for. For images Facebook has nothing, so an error with `unclear` stays unclear there.
- **A reel on Facebook is not out when the request that publishes it succeeds.** That answer is a receipt: Facebook goes on processing for minutes and can still refuse the video. So `Prepared.settles_later` leaves the target in `publishing`, with the id of the video as `container_id`, until `outcome()` reads that the last phase is through. That phase can also be through as a draft or with an error, see `NOT_OUT`.
- **A stop waits for the request that publishes, but not for a reel to come out.** `Scheduler.stop()` drops what is not sent yet, but `_send()` runs shielded in a task of its own until its outcome is stored. That can take minutes, so the container needs a longer `stop_grace_period` than the default of 10 seconds. The request that adds the comment runs the same way. The wait for a reel does not run that way: it can take half an hour, and the next start asks again.
- **The first comment, and on Facebook the label and the cover come after the post.** They need its id, and by Meta's docs a cover needs a video that is on a page. `_is_out()` stores them as `publishing` in the same step as `published`, so that a stop right after it does not lose them, and `_catch_up()` adds them at the next start. The label is an edit and may be repeated, and so is the cover. The comment is sent once, like the post, with `comment_committed_at` in the role of `committed_at`. The target stays `published` whatever becomes of them. Meta's docs leave open whether Facebook takes the label on a post of photos; a hidden carousel got it with v27.0 on 2026-12-25. A reel takes it with the request that publishes it.
- **Facebook fetches a video by its URL, but takes a cover as a file only.** So the service downloads the PNG and sends it on, without the token of the tenant in the first request. Instagram takes the URL of both.
- **The host for videos is another one.** `rupload.facebook.com` wants the token as `OAuth` in place of `Bearer`, the URL in the header `file_url`, and words its errors as `debug_info`. It refuses a host whose `robots.txt` shuts Facebook out, which it does not do for images. `files.contentgun.de` has no such file, and needs to let `facebookexternalhit` in if it ever gets one.
- **A video keeps its slot for minutes.** So videos have slots of their own in the scheduler, and no post with images waits for them.
- **Only what Facebook takes less of is checked here.** `contentgun-assets` checks the limits of Instagram at the upload, and tells the length and the size of a video with every keep. Meta's docs on reels ask for 9:16, its table of errors allows 9:16 to 16:9, and Facebook took a hidden reel in 16:9 with v27.0 on 2026-12-25.
- **The cover is the medium at position 0 of `post_media`.** `Post.media` leaves it out, `Post.files` has it.
- **A number that Meta leaves out is `null`, never 0.** Facebook drops `shares` until there is one. It can also name a metric more than once, for other periods as well, so only the entry with the period `lifetime` counts.
- **A slide on Instagram takes its image and its alt text, nothing else.** Caption, AI label, collaborators and place go on the container of the carousel; Meta supports none of them on a slide.
- **One service per database.** A second one would take what the first is publishing for the leftovers of a crash, and publish it again. `Store.hold()` locks `publish.lock` for that reason. Never `--workers`, never two containers on one volume.
- **Facebook wants the token of the page.** With the System User Token it refuses unpublished photos, and a carousel is made of those: "(#200) Unpublished posts must be posted to a page as the page itself". `as_page()` fetches the token of the page before every post, and it is never stored.
- **PNG and 20 images work, whatever Meta's docs say.** They name JPEG as the only format for Instagram, and one table still has 10 as the most slides. `scripts/try_meta.py` got PNG and 11 slides through with v27.0 on 2026-12-24, and a PNG as the cover of a reel a day later.
- **Meta reports its own failures as HTTP 400, too.** `GraphError.unclear` therefore goes by the code (-1, 1, 2) and not only by the HTTP status. A clear refusal means that nothing was published.
- **The token travels in the `Authorization` header only.** Meta also takes it as a query parameter, but httpx names the URL in its log lines and errors. `Graph.scrub()` removes the token and every URL from what Meta says, because it quotes a malformed token in full and the URL of a medium it could not fetch.
- **A sealed token belongs to its tenant.** The tenant is authenticated along with it, so a row copied to another tenant does not open. `TOKEN_KEY` is checked against every stored token at the start; a changed key stops it.
- **Without `publish_at` a post is public at once.** So the request refuses unknown fields and `null`: a misspelled field must not publish. Keep it that way for new fields.
- **The URL that `assets` returns is opaque.** Only the URL that comes in is checked, against `/o/<tenant>/`. What `POST /v1/files/keep` answers goes to Meta as it is, so that `assets` can move or convert the copies without a change here.
- **The service and the admin commands share the database file.** That works in WAL mode on a local volume, not on a network file system. Every call of `Store` is synchronous, so on the event loop nothing comes between a check and a write; keep an `await` out of there. Where one has to be, as in `Posts.change()`, `replace_post()` compares with what was read before.
- **Copying the database file is no backup.** The latest commits are in the `-wal` file next to it. `python -m app.admin backup <file>` writes one complete file while the service runs.
- **A released migration is never edited.** A change of the schema is a new entry in `MIGRATIONS`; `PRAGMA user_version` counts them.
- **Log lines are counted.** `bin/usage` in `contentgun-infra` goes by how a line starts and by its level. `Published tenant=` is reserved for the one line per published post and channel. A failure is a WARNING line with `tenant=`, `Not published` for a post and `Not added` for its label or comment; retries are INFO, so they do not count as errors.
- **Never log a token, `TOKEN_KEY`, the text of a post, a comment or an alt text, a mail address, a calendar URL or a media URL.** `app/meta.py` raises the logger of httpx to WARNING, and the scheduler names only the type of an error of smtplib, because its text can hold the address.
- **The tasks of the scheduler run in an empty context.** `POST /v1/posts` starts them for a post that is due, and they would write the id of that request into the lines of every other post they take along.
- **The tests pin their environment and have no network.** `tests/conftest.py` sets the variables before the app is imported and blocks the real transport of httpx; `tests/fake_graph.py` answers in place of Meta and `tests/fake_assets.py` in place of `contentgun-assets`. What they answer is taken from the docs of Meta and from the agreed contract; `scripts/try_meta.py` is the check against the real API of Meta.
- **The tests do not wait.** They set the clock, call `scheduler.tick()` and `await settled(client)`. The fixture `no_delays` takes the pauses out of `app/meta.py`; without it a failed request sleeps for real.

## Conventions

- Identifiers, comments, log lines and docs are English. The mails are German and English.
- Error envelope `{"ok": false, "error": "A full sentence."}`, error strings end with a period.
- Versioned paths `/v1/<resource>`; `/health` and the calendar feed stay unversioned.
- Bearer only; a key in a query parameter is never accepted.
- SQL stays portable, so that a move to Postgres is no rewrite: nothing that only SQLite has, besides the pragmas, `BEGIN IMMEDIATE` and the backup. Times are Unix seconds, ids are text.
- Dependencies are pinned with `==` in `requirements.txt`; dev-only tools live in `requirements-dev.txt`. The pins follow `contentgun-assets`.
- Changing an endpoint means updating `docs/README.md`; a setting goes into `README.md` and `.env.example`.
- Commits follow Conventional Commits (`feat:`, `fix:`, `chore:`).
- `bin/release` releases; the version lives in `app/__init__.py` only.
