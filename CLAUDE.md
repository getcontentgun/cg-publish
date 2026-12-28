# CLAUDE.md

## What this is

`contentgun-publish` is the publishing service of ContentGun: it puts finished cards, carousels and
videos on Instagram and Facebook through Meta's Graph API, on TikTok through the Accounts API of
TikTok API for Business, on YouTube through its Data API and on LinkedIn through its Posts API, at
once or at a planned time, and reads the numbers of what is out. It runs as the container `publish`
next to `assets`, `mcp` and `transcribe` on the server described in `contentgun-infra`. `README.md`
has the overview, the settings and the admin commands, `docs/README.md` the API. `docs/meta-token.md`
shows how to make the token of Meta, and `docs/tiktok-app.md`, `docs/youtube-app.md` and
`docs/linkedin-app.md` how to make the apps at the other platforms.

It is thin on purpose. One process, one SQLite file with the stdlib `sqlite3`, no ORM, no queue, no
SDK of a platform, no user interface but the pages under `/connect`. Keep it that way; a need for
more is a decision to discuss first.

## Layout

| Module | Role |
|---|---|
| `app/main.py` | `create_app()` and the lifespan, which opens the store and runs the scheduler |
| `app/config.py` | The settings, and `check()` for what the service cannot start without |
| `app/tenants.py`, `app/auth.py` | The tenants file read leniently, key checks, the switch `publish` |
| `app/crypto.py` | Seals and opens the tokens of the tenants |
| `app/store.py` | The schema, its migrations and every query |
| `app/channel.py` | What the channels share: the content of a post, `ChannelError`, requests, repeating, redacting, and `App`, the base of the apps to which the owner of an account agrees |
| `app/answers.py` | Reads the JSON of a platform without relying on its shape |
| `app/meta.py` | The Graph API: requests and their errors, the flows of Instagram and Facebook |
| `app/tiktok.py` | TikTok: the consent of the owner of an account, and the flow of a post |
| `app/youtube.py` | YouTube: the consent at Google, and the upload of a video in parts |
| `app/linkedin.py` | LinkedIn: the consent, and posts on the profile of a member |
| `app/files.py` | What kind a medium is, and reading it, whole or in parts, for a platform that does not fetch it itself |
| `app/assets.py` | The one request to `contentgun-assets`: keep a medium until a time, for TikTok as JPEG as well |
| `app/accounts.py` | Opens the account of a tenant with the token that its platform wants, and renews that token |
| `app/posts.py` | What may be created, changed and cancelled, and until when |
| `app/scheduler.py` | Takes what is due, publishes it, adds the AI label, the cover and the comment, settles what a crash left behind, sends the mails |
| `app/insights.py` | The numbers of a post on every channel it is out on |
| `app/consents.py` | Asks once a day about every channel on YouTube: whether its consent still counts, its name, and which videos are still there |
| `app/notify.py` | The mails: about a post that did not work out, or not in full, and about a consent that ends |
| `app/feed.py` | The calendar, written by hand after RFC 5545 |
| `app/admin.py` | The commands `connect`, `link`, `list`, `disconnect`, `delete`, `feed-url`, `backup` |
| `app/routers/` | The routes and the shape of their answers; `connect.py` has the pages on which an account is connected |
| `app/concurrency.py`, `app/times.py` | A few at a time, in order; times of requests, answers and people |
| `app/errors.py`, `app/logs.py`, `app/request_id.py` | Copied from `contentgun-assets`, same envelope and log fields |

## Things that will bite you

- **The tenants file is shared, and contentgun-assets is strict about it.** `contentgun-assets` refuses a key it does not know, at its start and at `POST /v1/admin/reload`. `publish = true` goes into a production file only once the deployed `assets` knows the key, which it does from 0.7.0 on. This service reads only `api_keys` and `publish` and ignores the rest; never make it strict, or the next new key of `assets` stops it.
- **The request that publishes is sent once.** `prepare()` does everything that may be repeated and leaves nothing visible; `publish()` sends the one request that is left, and nothing may repeat it, neither here nor in a caller. A lost answer can mean that the post is out.
- **`committed_at` decides what a restart may do.** The scheduler stores it, with the container, right before it sends that request. A target in `publishing` without it was never sent and is scheduled again; one with it is asked for, if the platform has named an id to ask with, or becomes `unknown`. Nothing may come between storing it and sending, and nothing may be sent before it is stored.
- **After a failure, Instagram is asked, Facebook only about a reel.** A container with the status `PUBLISHED` means the post is out although `media_publish` failed; `Instagram.publish()` then returns None in place of the id. A reel has its video to ask for. For images Facebook has nothing, so an error with `unclear` stays unclear there.
- **A reel on Facebook is not out when the request that publishes it succeeds.** That answer is a receipt: Facebook goes on processing for minutes and can still refuse the video. So `Prepared.settles_later` leaves the target in `publishing`, with the id of the video as `container_id`, until `outcome()` reads that the last phase is through. That phase can also be through as a draft or with an error, see `NOT_OUT`.
- **A stop waits for the request that publishes, but not for the platform to finish the post.** `Scheduler.stop()` drops what is not sent yet, but `_send()` runs shielded in a task of its own until its outcome is stored. With the last part of a video for YouTube that can take five minutes, so the container needs a `stop_grace_period` of 6 minutes in place of the default of 10 seconds. The request that adds the comment runs the same way. The wait for a video to come out does not run that way: it can take half an hour, and the next start asks again.
- **The first comment, the label on Facebook and the cover on Facebook and YouTube come after the post.** They need its id, and a cover needs a video that the platform is done with. `_is_out()` stores them as `publishing` in the same step as `published`, so that a stop right after it does not lose them, and `_catch_up()` adds them at the next start. The label is an edit and may be repeated, and so is the cover. The comment is sent once, like the post, with `comment_committed_at` in the role of `committed_at`. The target stays `published` whatever becomes of them. Meta's docs leave open whether Facebook takes the label on a post of photos; a hidden carousel got it with v27.0 on 2026-12-25. A reel takes it with the request that publishes it.
- **Facebook fetches a video by its URL, but takes a cover as a file only.** So the service downloads the PNG and sends it on, without the token of the tenant in the first request. Instagram takes the URL of both.
- **The host for videos is another one.** `rupload.facebook.com` wants the token as `OAuth` in place of `Bearer`, the URL in the header `file_url`, and words its errors as `debug_info`. It refuses a host whose `robots.txt` shuts Facebook out, which it does not do for images. `files.contentgun.de` has no such file, and needs to let `facebookexternalhit` in if it ever gets one.
- **A video keeps its slot for minutes, and so does every post on TikTok and LinkedIn.** So they have slots of their own in the scheduler, and no other post waits for them.
- **Only what a channel takes less of than Instagram is checked here.** `contentgun-assets` checks the limits of Instagram at the upload, and tells the length and the size of a video with every keep. `VIDEO_LIMITS` has the rest. Meta's docs on reels ask for 9:16, its table of errors allows 9:16 to 16:9, and Facebook took a hidden reel in 16:9 with v27.0 on 2026-12-25.
- **The cover is the medium at position 0 of `post_media`.** `Post.media` leaves it out, `Post.files` has it.
- **A number that a platform leaves out is `null`, never 0.** Facebook drops `shares` until there is one. It can also name a metric more than once, for other periods as well, so only the entry with the period `lifetime` counts.
- **A slide on Instagram takes its image and its alt text, nothing else.** Caption, AI label, collaborators and place go on the container of the carousel; Meta supports none of them on a slide.
- **One service per database.** A second one would take what the first is publishing for the leftovers of a crash, and publish it again. `Store.hold()` locks `publish.lock` for that reason. Never `--workers`, never two containers on one volume.
- **Facebook wants the token of the page.** With the System User Token it refuses unpublished photos, and a carousel is made of those: "(#200) Unpublished posts must be posted to a page as the page itself". `as_page()` fetches the token of the page before every post, and it is never stored.
- **TikTok has not been tried yet, and YouTube and LinkedIn only with a video.** Their modules, and the fakes of their tests, follow the docs of December 2026. There is no script like the one for Meta: the first real posts show what is wrong. A video with its cover went out on YouTube and on LinkedIn on 2026-12-28. So LinkedIn takes posts at `/rest` from an app with "Share on LinkedIn" alone, although the docs of that product name an older address. Comments it does not take there, see below.
- **TikTok has two ways to publish, and most of what is written about it means the other one.** This service uses the Accounts API at `business-api.tiktok.com`, not the Content Posting API of developers.tiktok.com, whose audit turns down tools for own accounts. Names, codes and limits differ.
- **A video on TikTok is public, always.** The Accounts API has a privacy for images only, so `posts.py` refuses any other for a video.
- **TikTok takes images as JPEG or WebP only.** So `contentgun-assets` is asked with `"jpeg": true` for a second copy, whose URL is `jpeg_url` of the medium. Only then: a version that does not know the field, such as 0.9.0, refuses the whole request, and the post is refused with a sentence that says so. As the cover of a video, TikTok takes the PNG.
- **An account on TikTok can allow less than when a post was planned.** `prepare()` asks for it. A privacy that is not on offer fails the post, while comments, duet and stitch just stay off.
- **TikTok and YouTube name the id to ask with only in their answer to the request that publishes.** So `_waits()` stores it as `container_id`, within the step that a stop waits for. If the answer is lost, there is nothing to ask TikTok for, and the target becomes `unknown`. YouTube's upload session still tells, as long as the service runs.
- **The id of a post on TikTok comes minutes after it is out, and only that of a public one.** The `share_id` is not that id. Without it there is no address and there are no numbers. `_with_id()` waits five minutes for it, and `app/insights.py` asks once more and stores it.
- **TikTok fetches media from a verified domain only, and follows no redirect.** So the kept copies have to stay on `files.contentgun.de` and be served from there directly.
- **TikTok reports failures with HTTP 200 as well.** The `code` in the body decides, for tokens too.
- **Take a refresh token of TikTok for used up once it was sent.** Every renewal brings a new one, and TikTok's docs do not say whether the one before still works. If it does not, two renewals at the same time, or one whose answer is not stored, end the connection, and the owner of the account has to agree again. So `Accounts` renews one at a time per account, in a task that nobody who waits for it can cancel, and `close()` waits for it at a stop. The admin commands never renew. YouTube's access token lasts an hour, so it is renewed with nearly every `open()`. LinkedIn has no refresh token for us at all.
- **On YouTube, the last part of the file publishes.** `prepare()` uploads the others, which may be repeated, and until the last one arrives nothing is on the channel. So nothing but `publish()` may send that one, and `parts_of()` keeps it short.
- **The address of an upload session is a secret.** Whoever has it can go on with the upload without a token. It is in `Prepared.path` only: not in the database, not in a log line, not in an error.
- **A video is never read as a whole.** It has up to 300 MB, and 16 of them can be under way at once. `files.read_part()` asks for ranges, and the storage has to answer with `206` and exactly that range. A proxy in front of it that ignores `Range` ends YouTube, and videos on LinkedIn.
- **YouTube counts for the whole project, not per tenant.** 100 videos a day, and 10,000 units for the rest. So `outcome()` does not ask more often than it has to.
- **What comes from YouTube has to be read anew within 30 days or deleted.** Its policies want that. `app/consents.py` does it for `account_id` and `name` in `grants`, and for `container_id`, `published_id` and `permalink` in `targets`. A new column with something from YouTube has to join them there. So a target on YouTube can be `published` without an id.
- **A consent that has ended deletes nothing for seven days.** The first refusal sets `ended_at`, and the mail with a new link goes out. The account and the ids of its videos are deleted at `Grant.kept_until`, so that one wrong answer of Google does not cost a tenant the addresses and numbers of all their videos. Only the reasons in `ENDED` of `app/youtube.py` and a missing channel are an end; a wrong secret or a used-up quota is none.
- **A post on LinkedIn has to be escaped, a comment must not be.** `as_little_text()` escapes what means something in LinkedIn's format for posts and writes out the hashtags. In a comment the backslashes would show.
- **A comment on LinkedIn goes to `/v2`, without `Linkedin-Version`.** LinkedIn's docs name `/rest` only, but there a comment needs `w_member_social_feed`, which comes with the Community Management API. The first real one, on 2026-12-28, got HTTP 403: "Not enough permissions to access: partnerApiSocialActions.CREATE". Others report that the older address takes `w_member_social`; none of our comments has gone through it yet. LinkedIn can switch it off without notice.
- **LinkedIn answers no question about a post on a profile.** The app may write there, but not read. So a lost answer is `unknown`, there are no numbers, and it does not tell when it is done with an image or a PDF: `PAUSE_S` is a guess. A video can be asked for.
- **`LINKEDIN_API_VERSION` runs out.** LinkedIn switches a version off after about a year, `202611` not before November 2027. After that every post there fails with HTTP 426.
- **A consent ends, on LinkedIn after 60 days.** The scheduler sends a mail a week before, with a new link. Every link replaces the one before it for the same tenant and channel, also when the mail did not go out and is tried again.
- **PNG and 20 images work at Meta, whatever its docs say.** They name JPEG as the only format for Instagram, and one table still has 10 as the most slides. `scripts/try_meta.py` got PNG and 11 slides through with v27.0 on 2026-12-24, and a PNG as the cover of a reel a day later.
- **Meta reports its own failures as HTTP 400, too.** `GraphError.unclear` therefore goes by the code (-1, 1, 2) and not only by the HTTP status. A clear refusal means that nothing was published.
- **The token travels in the `Authorization` header only.** Meta also takes it as a query parameter, but httpx names the URL in its log lines and errors. `Graph.scrub()` removes the token and every URL from what Meta says, because it quotes a malformed token in full and the URL of a medium it could not fetch.
- **A sealed token belongs to its tenant.** The tenant is authenticated along with it, so a row copied to another tenant does not open. `TOKEN_KEY` is checked against every stored token at the start; a changed key stops it.
- **Without `publish_at` a post is public at once.** So the request refuses unknown fields and `null`: a misspelled field must not publish. Keep it that way for new fields.
- **The URL that `assets` returns is opaque.** Only the URL that comes in is checked, against `/o/<tenant>/`. What `POST /v1/files/keep` answers goes to the platform as it is, so that `assets` can move or convert the copies without a change here.
- **The service and the admin commands share the database file.** That works in WAL mode on a local volume, not on a network file system. Every call of `Store` is synchronous, so on the event loop nothing comes between a check and a write; keep an `await` out of there. Where one has to be, as in `Posts.change()`, `replace_post()` compares with what was read before.
- **Copying the database file is no backup.** The latest commits are in the `-wal` file next to it. `python -m app.admin backup <file>` writes one complete file while the service runs.
- **What is deleted can still be read in the files of the database.** SQLite marks its space as free, and the `-wal` file has copies. So `delete` ends with `Store.compact()`, which writes the database anew and empties that file. A new table that names a tenant goes into `OF_A_TENANT`, or `delete` leaves it out.
- **A released migration is never edited.** A change of the schema is a new entry in `MIGRATIONS`; `PRAGMA user_version` counts them.
- **Log lines are counted.** `bin/usage` in `contentgun-infra` goes by how a line starts and by its level. `Published tenant=` is reserved for the one line per published post and channel. A failure is a WARNING line with `tenant=`, `Not published` for a post, `Not added` for its label or comment, `Not connected` for an account and `Not checked` for a channel on YouTube that could not be asked about; retries are INFO, so they do not count as errors.
- **`bin/backup` in `contentgun-infra` reads the copy itself.** It counts `connections.tenant`, `grants.tenant`, `posts`, and `targets.post_id` where `targets.status` is `scheduled`. If a migration renames one of them, that script fails and keeps no copy, so it has to change first.
- **Never log a token, `TOKEN_KEY`, the secret of an app, the code or the `state` of a consent, the text of a post, a comment or an alt text, a mail address, a calendar URL or a media URL.** `app/channel.py` raises the logger of httpx to WARNING, and the scheduler names only the type of an error of smtplib, because its text can hold the address.
- **The addresses under `/connect` are secrets.** Whoever has the secret of a link can connect an account of their own to the tenant, and on the way back the code of the platform is in the address as well. So no access log, no referrer, and neither of them in a log line. The address on the way back ends with a slash, because TikTok wants it to. `/connect/<channel>` without one has a route as well, or Starlette would redirect there with the code in the address.
- **TikTok and LinkedIn can skip their page for somebody who has agreed before.** Whoever is logged in there is connected at once, and that can be the wrong account. `disable_auto_auth` prevents it at TikTok. LinkedIn has nothing like that, so the last page names the account.
- **The tasks of the scheduler run in an empty context.** `POST /v1/posts` starts them for a post that is due, and they would write the id of that request into the lines of every other post they take along.
- **The tests pin their environment and have no network.** `tests/conftest.py` sets the variables before the app is imported and blocks the real transport of httpx. `tests/fake_graph.py`, `fake_tiktok.py`, `fake_youtube.py` and `fake_linkedin.py` answer in place of the platforms, all based on `fake_platform.py`, which also has the storage, and `fake_assets.py` in place of `contentgun-assets`. What they answer is taken from the docs of the platforms and from the agreed contract; `scripts/try_meta.py` is the check against the real API of Meta.
- **The tests do not wait.** They set the clock, call `scheduler.tick()` and `await settled(client)`. The fixture `no_delays` takes the pauses out of the modules of the platforms; without it a failed request sleeps for real.

## Conventions

- Identifiers, comments, log lines and docs are English. The mails and the pages under `/connect` are German and English.
- Error envelope `{"ok": false, "error": "A full sentence."}`, error strings end with a period.
- Versioned paths `/v1/<resource>`; `/health`, the calendar feed and `/connect` stay unversioned.
- Bearer only; a key in a query parameter is never accepted.
- SQL stays portable, so that a move to Postgres is no rewrite: nothing that only SQLite has, besides the pragmas, `BEGIN IMMEDIATE`, the backup and `compact()`. Times are Unix seconds, ids are text.
- Dependencies are pinned with `==` in `requirements.txt`; dev-only tools live in `requirements-dev.txt`. The pins follow `contentgun-assets`.
- Changing an endpoint means updating `docs/README.md`; a setting goes into `README.md` and `.env.example`.
- Commits follow Conventional Commits (`feat:`, `fix:`, `chore:`).
- `bin/release` releases; the version lives in `app/__init__.py` only.
