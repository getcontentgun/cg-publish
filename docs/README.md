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
| `GET` | `/v1/posts/<id>/insights` | key | The numbers of a post that is out, for every channel |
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
 "publish_at": "2027-01-10T18:00:00+01:00",
 "alt_texts": ["Three light bulbs on a yellow card"],
 "first_comment": "All ten ideas: https://example.com/january"}
```

| Field | Meaning |
|---|---|
| `text` | The caption, up to 20,000 characters and with Instagram up to 2200. Whitespace around it is removed |
| `channels` | `instagram`, `facebook` or both, each connected |
| `media` | 1 to 20 images in their order, or one video. One image makes a single post, several a carousel, and a video a reel |
| `cover` | The picture that stands for a video before it plays, best in 9:16. Without it, Meta takes a frame of the video. Only with a video |
| `publish_at` | When the post goes out, as ISO 8601 with the offset from UTC, up to `MAX_SCHEDULE_DAYS` ahead. **Without it the post is public at once** |
| `alt_texts` | What the images show, for people who cannot see them: one text per image in the same order, each up to 1000 characters, and `""` for an image without one. Not with a video |
| `ai_generated` | `true` labels the post as made with AI |
| `collaborators` | Up to 3 user names on Instagram that are invited to publish the post with this account. Only with the channel `instagram`; Facebook has no such thing and gets the post without them |
| `place_id` | The place of the post: the id of a Facebook page with an address, as text |
| `first_comment` | A comment that the account itself writes under the post on every channel, right after it is out. Up to 8000 characters, and with Instagram up to 2200 |

`text`, `channels` and `media` are required. A field with another name is refused, so that a
misspelled `publish_at` does not publish at once, and so is `null`: leave out what a post does not
have.

Meta sees the place and the collaborators only when the post is due. If it refuses them, a page
without an address for example, the post is `failed` on that channel.

An image in `media` is the URL of a PNG that this tenant rendered with `contentgun-assets` and
`"output": "url"`, and so is `cover`. A video is the URL of an MP4 that this tenant uploaded there.
Such a file lasts 24 hours, and the post has to be created within that time. From then on
`contentgun-assets` keeps a copy until 7 days after the post is due.

Instagram takes images from 4:5 to 1.91:1, so no 9:16, and crops a whole carousel to the format of
its first image. It allows 30 hashtags and 20 mentions. The service leaves these three to Instagram,
which refuses the post when it is due.

### Videos

A video becomes a reel on both channels, on Instagram in the feed as well. `contentgun-assets`
checks the limits of Instagram when the video is uploaded. Facebook takes less: only from 9:16 to
16:9, at most 90 seconds and at least 540 pixels on the shorter side. With the channel `facebook`, a
video that is outside of that is refused with `400`. It can go to Instagram alone.

Meta gets a video when the post is due and then works on it, so a reel appears some minutes after
`publish_at`. A video that Meta cannot use is `failed` on that channel, with the reason. Facebook
takes at most 30 reels in 24 hours.

### The answer

The answer is `201` with the post:

```json
{"ok": true, "post": {
  "id": "po_8oZ…",
  "text": "Three ideas for January\n\nWhich one do you start with?",
  "publish_at": "2027-01-10T17:00:00Z",
  "media": ["https://files.contentgun.de/p/acme/Xk…/card_4x5_1a2b3c4d.png"],
  "cover": "",
  "alt_texts": ["Three light bulbs on a yellow card"],
  "ai_generated": false,
  "collaborators": [],
  "place_id": "",
  "first_comment": "All ten ideas: https://example.com/january",
  "targets": [
    {"channel": "instagram", "status": "scheduled", "published_at": null, "published_id": null,
     "permalink": null, "error": null, "ai_label": null, "cover": null, "comment": null},
    {"channel": "facebook", "status": "scheduled", "published_at": null, "published_id": null,
     "permalink": null, "error": null, "ai_label": null, "cover": null, "comment": null}],
  "created_at": "2027-01-04T09:12:44Z",
  "updated_at": "2027-01-04T09:12:44Z"}}
```

`media` and `cover` hold the kept copies. A post without `publish_at` comes back as `publishing`:
read it again until nothing in its targets is `publishing` any more, neither a target nor its
`ai_label`, `cover` or `comment`. That takes seconds for one image and up to some minutes for a
carousel or a video. A video that Meta is not done with after about an hour is given up.

| Status | When |
|---|---|
| `400` | A field is missing, unknown or malformed, a channel is not connected, the text is too long, the time has passed or is too far ahead, an image or a video is not one of this tenant or has expired, or Facebook does not take the video |
| `409` | A post with the same text and the same images or video was created for one of the channels less than 10 minutes ago, whatever its other fields are. The sentence names its id |
| `503` | `contentgun-assets` does not answer. No post was created, so the request can be repeated |

After a request without an answer, sending the same one again is safe within these 10 minutes: it
makes no second post.

## The status of a target

Every channel of a post has a status of its own, and one that fails does not stop the other.

| Status | Meaning |
|---|---|
| `scheduled` | Waits for its time. The service looks every 30 seconds |
| `publishing` | Is being handed to Meta, or Meta is still working on the video |
| `published` | Is out since `published_at`. `published_id` and `permalink` are there as well, unless Meta did not tell them |
| `failed` | Is not out, and `error` says why |
| `unknown` | May be out or not: the answer of Meta to the request that publishes was lost or unclear |
| `cancelled` | Was cancelled before its time |

`failed` and `unknown` are final. The service never repeats the request that publishes, because that
could show a post twice. It sends a mail to the address given to `connect`; look at the account, and
create the post again if it is missing there.

When the service was down at the planned time, it publishes the post up to
`LATE_TOLERANCE_MINUTES` late. After that the post is `failed`.

## The AI label, the cover and the first comment

Some things can only be added to a post that is out: the first comment, and on Facebook the AI label
of images and the cover of a video. The label of a video goes along with it, and Instagram takes
both with the post itself. In the target, `ai_label`, `cover` and `comment` tell what became of
them. They are `null` as long as the post is not out, and where there is nothing to add.

```json
{"channel": "facebook", "status": "published", "published_at": "2027-01-10T17:00:04Z",
 "published_id": "1234567890_122…", "permalink": "https://www.facebook.com/…", "error": null,
 "ai_label": null, "cover": null, "comment": {"status": "publishing", "error": null}}
```

| Status | Meaning |
|---|---|
| `publishing` | Is being added |
| `published` | Is there |
| `failed` | Is not there, and `error` says why |
| `unknown` | May be there or not: the answer of Meta was lost or unclear |

The target stays `published` when one of them does not work out. The mail then says what is missing.
The service sends a comment only once, like the post, so add it by hand if it is missing there.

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

## GET /v1/posts/&lt;id&gt;/insights

```json
{"ok": true, "insights": {"id": "po_8oZ…", "targets": [
  {"channel": "instagram", "views": 1520, "reach": 1103, "likes": 48, "comments": 5, "shares": 9,
   "saves": 12, "error": null},
  {"channel": "facebook", "views": 310, "reach": 280, "likes": 14, "comments": 0, "shares": null,
   "saves": null, "error": null}]}}
```

One entry for every channel the post is `published` on, so none for a post that is not out yet. The
numbers count from the time the post went out until now. The service asks Meta for them with every
request and stores none, and Meta itself can be up to 48 hours behind.

| Number | Meaning |
|---|---|
| `views` | How often the post was shown or played |
| `reach` | How many accounts have seen it |
| `likes` | Likes, on Facebook all reactions |
| `comments` | Comments, on Facebook with the replies to them |
| `shares` | How often it was shared |
| `saves` | How often it was saved. Facebook does not tell |

`null` means that Meta names no number, which is not the same as `0`: Facebook leaves out `shares`
until there is one. When Meta does not answer or refuses, `error` says why and every number of that
channel is `null`. The other channel comes all the same.

## PATCH /v1/posts/&lt;id&gt;

Takes the fields of `POST /v1/posts`, at least one of them, and leaves the others as they are. The
fields from `cover` to `first_comment` are removed with an empty value: `[]`, `false` or `""`.

In `media` and `cover`, the URLs of the answer may stand next to new ones, to change the order for
example. An image that stays keeps its alt text, unless `alt_texts` comes along. To put images in
the place of a video, remove its cover in the same request.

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
title, and the text, the first comment, the status per channel and the media in its description.
Cancelled posts are missing, and so are those due more than 90 days ago. The calendars ask for
changes when they see fit, Google after some hours.

A URL that is unknown or was replaced is `404`, and so is the one of a tenant without
`publish = true`.

## GET /health

```json
{"ok": true, "service": "contentgun-publish", "version": "0.1.0"}
```
