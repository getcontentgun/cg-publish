# API reference

Base URL in development: `http://127.0.0.1:8050`; in production the routes under `/v1` are on
`https://api.contentgun.de`, the calendar on `https://files.contentgun.de`.

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `GET` | `/health` | no | Version of the service |
| `GET` | `/v1/channels` | key | The connected accounts of the tenant |
| `POST` | `/v1/posts` | key | Publishes a post, at once or at a planned time, answers `201` with the post |
| `GET` | `/v1/posts` | key | The posts of the tenant, by time and status |
| `GET` | `/v1/posts/<id>` | key | One post with its status on every channel |
| `PATCH` | `/v1/posts/<id>` | key | Changes a post that is still scheduled |
| `DELETE` | `/v1/posts/<id>` | key | Cancels a post that is still scheduled |
| `GET` | `/c/<token>.ics` | the URL | The posts of a tenant as a calendar |

## Keys

`Authorization: Bearer <key>`, a key of a tenant, or `INTERNAL_KEY` together with
`X-Contentgun-Tenant: <tenant>`. A key in a query parameter is never accepted. Without a valid key
the answer is `401`; for a tenant without `publish = true`, `403` "Publishing is not enabled for this
tenant." on every route.

Errors always come as `{"ok": false, "error": "A full sentence."}`.

## GET /v1/channels

```json
{"ok": true, "channels": [
  {"channel": "instagram", "id": "17841400000000000", "name": "acme"},
  {"channel": "facebook", "id": "1234567890", "name": "Acme GmbH"}]}
```

`id` is the id at Meta, `name` the user name on Instagram and the name of the page on Facebook. A
page without a linked Instagram account has the one channel `facebook`. A tenant that is not
connected gets an empty list; `python -m app.admin connect` connects it, see the
[README](../README.md).

The token of the accounts is in no answer.

## POST /v1/posts

```json
{"text": "Three ideas for January\n\nWhich one do you start with?",
 "channels": ["instagram", "facebook"],
 "media": ["https://files.contentgun.de/o/acme/Xk…/card_4x5_1a2b3c4d.png"],
 "publish_at": "2027-01-10T18:00:00+01:00"}
```

| Field | Meaning |
|---|---|
| `text` | The caption, up to 20,000 characters and with Instagram up to 2200. Whitespace around it is removed |
| `channels` | `instagram`, `facebook` or both, each connected |
| `media` | 1 to 20 images in their order. One makes a single post, several a carousel |
| `publish_at` | When the post goes out, as ISO 8601 with the offset from UTC, up to `MAX_SCHEDULE_DAYS` ahead. **Without it the post is public at once** |

A field with another name is refused, so that a misspelled `publish_at` does not publish at once.

An entry of `media` is the URL of a PNG that this tenant rendered with `contentgun-assets` and
`"output": "url"`. Such an output lasts 24 hours, and the post has to be created within that time.
From then on `contentgun-assets` keeps a copy until 7 days after the post is due.

Instagram takes images from 4:5 to 1.91:1, so no 9:16, and crops a whole carousel to the format of
its first image. It allows 30 hashtags and 20 mentions. The service leaves these three to Instagram,
which refuses the post when it is due.

The answer is `201` with the post:

```json
{"ok": true, "post": {
  "id": "po_8oZ…",
  "text": "Three ideas for January\n\nWhich one do you start with?",
  "publish_at": "2027-01-10T17:00:00Z",
  "media": ["https://files.contentgun.de/p/acme/Yb…/card_4x5_1a2b3c4d.png"],
  "targets": [
    {"channel": "instagram", "status": "scheduled", "published_at": null, "published_id": null,
     "permalink": null, "error": null},
    {"channel": "facebook", "status": "scheduled", "published_at": null, "published_id": null,
     "permalink": null, "error": null}],
  "created_at": "2027-01-04T09:12:44Z",
  "updated_at": "2027-01-04T09:12:44Z"}}
```

`media` holds the kept copies. A post without `publish_at` comes back as `publishing`: read it again
until every target has an outcome, which takes seconds for one image and up to some minutes for a
carousel.

| Status | When |
|---|---|
| `400` | A field is missing, unknown or malformed, a channel is not connected, the text is too long, the time has passed or is too far ahead, or an image is no output of the tenant or has expired |
| `409` | A post with the same text and images was created for one of the channels less than 10 minutes ago. The sentence names its id |
| `503` | `contentgun-assets` does not answer. No post was created, so the request can be repeated |

After a request without an answer, sending the same one again is safe within these 10 minutes: it
makes no second post.

## The status of a target

Every channel of a post has a status of its own, and one that fails does not stop the other.

| Status | Meaning |
|---|---|
| `scheduled` | Waits for its time. The service looks every 30 seconds |
| `publishing` | Is being handed to Meta |
| `published` | Is out since `published_at`. `published_id` and `permalink` are there as well, unless Meta did not tell them |
| `failed` | Is not out, and `error` says why |
| `unknown` | May be out or not: the answer of Meta to the request that publishes was lost or unclear |
| `cancelled` | Was cancelled before its time |

`failed` and `unknown` are final. The service never repeats the request that publishes, because that
could show a post twice. It sends a mail to the address given to `connect`; look at the account, and
create the post again if it is missing there.

When the service was down at the planned time, it publishes the post up to
`LATE_TOLERANCE_MINUTES` late. After that the post is `failed`.

## GET /v1/posts

`{"ok": true, "posts": […]}`, sorted by `publish_at`. Without a filter these are all posts the tenant
has ever created.

| Query | Meaning |
|---|---|
| `from` | Posts due at this time or later, as ISO 8601 with an offset |
| `to` | Posts due before this time |
| `status` | Posts with this status on at least one channel |

## GET /v1/posts/&lt;id&gt;

`{"ok": true, "post": {…}}`. An unknown id and a post of another tenant are both `404`.

## PATCH /v1/posts/&lt;id&gt;

Takes the fields of `POST /v1/posts`, at least one of them, and leaves the others as they are. In
`media`, the URLs of the answer may stand next to new outputs, to change the order for example.

It works as long as every target is `scheduled` and the post is due in more than a minute.
Otherwise the answer is `409`, and so it is when the post changed while the request was in progress.

## DELETE /v1/posts/&lt;id&gt;

Cancels the post, as long as every target is `scheduled`, and answers with it. Otherwise `409`. The
post stays in the list with the status `cancelled`.

## GET /c/&lt;token&gt;.ics

The calendar for Apple Calendar, Google Calendar and Outlook, without a key: whoever has the URL can
read it, scripts of other websites included. `python -m app.admin feed-url <tenant>` prints the URL,
and with `--rotate` replaces it.

It holds one event of 15 minutes per post, with the first line of the text and the channels as its
title, and the text, the status per channel and the images in its description. Cancelled posts are
missing, and so are those due more than 90 days ago. The calendars ask for changes when they see
fit, Google after some hours.

A URL that is unknown or was replaced is `404`, and so is the one of a tenant without
`publish = true`.

## GET /health

```json
{"ok": true, "service": "contentgun-publish", "version": "0.1.0"}
```
