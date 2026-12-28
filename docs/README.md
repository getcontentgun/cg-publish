# API reference

Base URL in development: `http://127.0.0.1:8050`; in production the routes under `/v1` and
`/connect` are on `https://api.contentgun.de`, the calendar on `https://files.contentgun.de`.

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `GET` | `/health` | no | Version of the service |
| `GET` | `/v1/channels` | key | The connected accounts of the tenant |
| `GET` | `/v1/channels/tiktok` | key | What the account on TikTok allows right now |
| `POST` | `/v1/posts` | key | Publishes a post, at once or at a planned time, answers `201` with the post |
| `GET` | `/v1/posts` | key | The posts of the tenant, by time and status |
| `GET` | `/v1/posts/<id>` | key | One post with its status on every channel |
| `GET` | `/v1/posts/<id>/insights` | key | The numbers of a post that is out, for every channel |
| `PATCH` | `/v1/posts/<id>` | key | Changes a post that is still scheduled |
| `DELETE` | `/v1/posts/<id>` | key | Cancels a post that is still scheduled |
| `GET` | `/c/<token>.ics` | the URL | The posts of a tenant as a calendar |
| `GET` | `/connect/<channel>/<secret>` | the URL | For browsers: the link that connects an account |
| `GET` | `/connect/<channel>/` | the URL | For browsers: where the platform sends them back to |

## Keys

`Authorization: Bearer <key>`, a key of a tenant, or `INTERNAL_KEY` together with
`X-Contentgun-Tenant: <tenant>`. A key in a query parameter is never accepted. Without a valid key
the answer is `401`; for a tenant without `publish = true`, `403` "Publishing is not enabled for
this tenant." on every route.

Errors always come as `{"ok": false, "error": "A full sentence."}`.

## GET /v1/channels

```json
{"ok": true, "channels": [
  {"channel": "instagram", "id": "17841400000000000", "name": "acme"},
  {"channel": "facebook", "id": "1234567890", "name": "Acme GmbH"},
  {"channel": "tiktok", "id": "-000X…", "name": "acme"},
  {"channel": "youtube", "id": "UCx…", "name": "Acme"},
  {"channel": "linkedin", "id": "78…", "name": "Jane Doe"}]}
```

`id` is the id at the platform. `name` is the user name on Instagram and TikTok, the name of the
page on Facebook, that of the channel on YouTube and that of the person on LinkedIn. The name on
YouTube is read anew every day, the others are those from the day on which the account was
connected. A page without a linked Instagram account has no channel `instagram`. A tenant that is
not connected gets an empty list; the [README](../README.md#connecting-a-tenant) shows how to
connect it.

The tokens of the accounts are in no answer.

## GET /v1/channels/tiktok

```json
{"ok": true, "channel": {"channel": "tiktok", "id": "-000X…", "name": "acme",
 "privacy": ["public", "friends", "private"], "comments": true, "duet": true, "stitch": false,
 "max_seconds": 600}}
```

What the account allows at this moment, which its owner decides in the app of TikTok. A client can
offer its [settings](#tiktok) by it, but need not ask before every post: the service does that by
itself when the post is due.

| Field | Meaning |
|---|---|
| `privacy` | Who may see a post with images. A private account has `followers` in place of `public` |
| `comments`, `duet`, `stitch` | `false` if the account has them switched off, for every post |
| `max_seconds` | How long a video of this account may be, or `null` if TikTok does not say |

Without a connected account, or without an app at TikTok, the answer is `404`. It is `502` when
TikTok refuses or does not answer within 20 seconds.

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
| `text` | What the post says, up to 20,000 characters, or less with some channels. Whitespace around it is removed |
| `channels` | One or more of `instagram`, `facebook`, `tiktok`, `youtube` and `linkedin`, each connected |
| `media` | 1 to 20 images in their order, or one video, or one PDF. One image makes a single post, several a carousel |
| `cover` | The picture that stands for a video before it plays, best in the format of the video. Without it, the platform takes a frame of the video. Only with a video |
| `publish_at` | When the post goes out, as ISO 8601 with the offset from UTC, up to `MAX_SCHEDULE_DAYS` ahead. **Without it the post is public at once** |
| `alt_texts` | What the images show, for people who cannot see them: one text per image in the same order, each up to 1000 characters, and `""` for an image without one. Only with images |
| `ai_generated` | `true` labels the post as made with AI |
| `collaborators` | Up to 3 user names on Instagram that are invited to publish the post with this account |
| `place_id` | The place of the post: the id of a Facebook page with an address, as text |
| `first_comment` | A comment that the account itself writes under the post, right after it is out. Up to 8000 characters, with Instagram up to 2200 and with LinkedIn up to 1250 |
| `tiktok` | Settings for TikTok, see [below](#tiktok). Only with this channel |
| `youtube` | Settings for YouTube, see [below](#youtube). Only with this channel |

`text`, `channels` and `media` are required. A field with another name is refused, so that a
misspelled `publish_at` does not publish at once, and so is `null`: leave out what a post does not
have.

An image in `media` is the URL of a PNG that this tenant rendered with `contentgun-assets` and
`"output": "url"`, and so is `cover`. A PDF comes from there as well, from `POST /v1/document`. A
video is the URL of an MP4 that this tenant uploaded there. Such a file lasts 24 hours, and the post
has to be created within that time. From then on `contentgun-assets` keeps a copy until 7 days after
the post is due.

### What each channel takes

| | `instagram` | `facebook` | `tiktok` | `youtube` | `linkedin` |
|---|---|---|---|---|---|
| One image | yes | yes | yes | no | yes |
| Several images | yes | yes | yes | no | as a PDF |
| A video | a reel | a reel | yes | yes | yes |
| A PDF | no | no | no | no | alone |
| Length of `text` | 2200 | 20,000 | 2200, with images 4000 | 5000 bytes | 3000 |
| `cover` | yes | yes | yes | yes | yes |
| `ai_generated` | yes | yes | yes | yes | no |
| `alt_texts` | yes | yes | no | no | yes |
| `first_comment` | yes | yes | no | yes | yes |
| `place_id` | yes | yes | no | no | no |
| `collaborators` | yes | no | no | no | no |

A channel that does not have a field gets the post without it. When a post goes to no channel that
has the field, it is refused with `400`. So is a post whose text or media do not fit one of its
channels: leave that channel out, or make a post of its own for it.

TikTok and LinkedIn count most emojis as two characters. For YouTube an umlaut is two bytes and most
emojis four, and the text may have no `<` and no `>`.

Meta sees the place and the collaborators only when the post is due. If it refuses them, a page
without an address for example, the post is `failed` on that channel.

Instagram takes images from 4:5 to 1.91:1, so no 9:16, and crops a whole carousel to the format of
its first image. It allows 30 hashtags and 20 mentions. The service leaves these three to Instagram,
which refuses the post when it is due.

### Videos

`contentgun-assets` checks the limits of Instagram when a video is uploaded. Some channels take
less, and with one of them, a video outside of its limits is refused with `400`:

| Channel | Format | Length | Shorter side |
|---|---|---|---|
| `facebook` | 9:16 to 16:9 | up to 90 seconds | at least 540 pixels |
| `tiktok` | | up to 600 seconds, for some accounts less | at least 360 pixels |
| `linkedin` | 1:2.4 to 2.4:1 | | |

A platform gets the video when the post is due and then works on it, so it appears some minutes
after `publish_at`. A video that the platform cannot use is `failed` on that channel, with the
reason.

On Instagram, a reel is in the feed as well. Facebook takes at most 30 reels in 24 hours. YouTube
makes a Short of a video that is upright or square and at most three minutes long, and nobody can
choose that.

### TikTok

```json
{"channels": ["tiktok"], "tiktok": {"comments": false, "cover_at": 2.5}}
```

What is not given has a default, so a post for TikTok works without `tiktok` as well:

| Field of `tiktok` | Default | Meaning |
|---|---|---|
| `privacy` | `public` | Who sees a post with images: `public`, `friends` (who follow each other), `followers` or `private` (only the account itself). **A video is public**, and TikTok lets no app choose anything else for it |
| `comments` | `true` | Others may comment |
| `duet`, `stitch` | `true` | Others may use the video in one of their own. Without effect on images |
| `own_brand` | `false` | Marks the post as advertising for the own brand |
| `paid_partnership` | `false` | Marks it as advertising for somebody else who pays for it. Not with `private` |
| `cover_at` | `null` | The second of the video whose picture becomes the cover, in place of `cover`. Only with a video |

`comments`, `duet` and `stitch` stay off when the account does not allow them. When the account does
not offer the `privacy` of a post, the post is `failed`. Both show only when the post is due;
`GET /v1/channels/tiktok` tells it before.

TikTok takes no PNG as an image, so `contentgun-assets` has to keep every image as JPEG as well. A
version that cannot do that yet, such as 0.9.0, makes a post with images and `tiktok` end in `400`.

TikTok fetches the media when the post is due, so also a post with images appears some minutes after
`publish_at`. It takes 6 posts per account in a minute and 15 in a day.

### YouTube

```json
{"channels": ["youtube"], "youtube": {"title": "Three ideas for January", "privacy": "unlisted"}}
```

What is not given has a default here, too:

| Field of `youtube` | Default | Meaning |
|---|---|---|
| `title` | the first line of `text` | The title of the video: one line of up to 100 characters without `<` and `>`. If the first line has more, the post is refused until it has a title |
| `privacy` | `public` | Who sees the video: `public`, `unlisted` (everyone who has its address) or `private` (only the channel itself) |
| `made_for_kids` | `false` | `true` for a video that is made for children, which the law in the US wants to be said |

`text` becomes the description of the video. A video that is `private` or made for children takes no
comments, so there it goes without the `first_comment`.

The `cover` comes once YouTube is done with the video, and only on a channel whose owner has
confirmed a phone number at YouTube.

### LinkedIn

A post goes to the profile of the person who has connected it, for everyone to see.

LinkedIn has no carousel of images, but it shows a PDF as one, page by page. So a carousel that is
meant for Instagram and for LinkedIn is two posts: one with the images, and one with the PDF, which
goes to LinkedIn alone. The first line of `text`, cut to 100 characters, is the title of the PDF.

A `#` in front of a word makes a hashtag. A name behind an `@` stays text and mentions nobody.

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
  "tiktok": null,
  "youtube": null,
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
`ai_label`, `cover` or `comment`. That takes seconds for one image, half a minute for one on
LinkedIn, and up to some minutes for a carousel, a video or anything on TikTok. A post that Meta is
not done with after about an hour is given up, and on the other channels after half an hour.
`tiktok` and `youtube` hold all settings for the channel, also those that were not given, and are
`null` in a post that does not go there.

| Status | When |
|---|---|
| `400` | A field is missing, unknown or malformed, a channel is not connected, no channel of the post has a field, the text is too long, the time has passed or is too far ahead, an image, a video or a PDF is not one of this tenant or has expired, or one of the channels does not take it |
| `409` | A post with the same text and the same media was created for one of the channels less than 10 minutes ago, whatever its other fields are. The sentence names its id |
| `503` | `contentgun-assets` does not answer. No post was created, so the request can be repeated |

After a request without an answer, sending the same one again is safe within these 10 minutes: it
makes no second post.

## The status of a target

Every channel of a post has a status of its own, and one that fails does not stop the others.

| Status | Meaning |
|---|---|
| `scheduled` | Waits for its time. The service looks every 30 seconds |
| `publishing` | Is being handed to the platform, or the platform is still working on it |
| `published` | Is out since `published_at`. `published_id` and `permalink` are there as well, unless the platform did not tell them |
| `failed` | Is not out, and `error` says why |
| `unknown` | May be out or not: the answer to the request that publishes was lost or unclear |
| `cancelled` | Was cancelled before its time |

`failed` and `unknown` are final. The service never repeats the request that publishes, because that
could show a post twice. It sends a mail to the address given when the account was connected; look
at the account, and create the post again if it is missing there.

TikTok tells the `published_id` some minutes after the post is out, and only that of a post with
`public`. The service waits five minutes for it. After that, asking for the
[numbers](#get-v1postsidinsights) of the post looks for it once more, and brings the `permalink`
along.

On YouTube, both become `null` again when the video is no longer there, which the service looks for
once a day, and when the channel was disconnected. YouTube does not allow to keep them. The post
stays `published`, without numbers from then on.

When the service was down at the planned time, it publishes the post up to
`LATE_TOLERANCE_MINUTES` late. After that the post is `failed`.

## The AI label, the cover and the first comment

Some things can only be added to a post that is out: the first comment, the cover of a video on
Facebook and YouTube, and the AI label of images on Facebook. Everywhere else, the cover and the
label go along with the post itself. In the target, `ai_label`, `cover` and `comment` tell what
became of them. They are `null` as long as the post is not out, and where there is nothing to add.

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
| `unknown` | May be there or not: the answer of the platform was lost or unclear |

The target stays `published` when one of them does not work out. The mail then says what is missing.
The service sends a comment only once, like the post, so add it by hand if it is missing there.

## GET /v1/posts

`{"ok": true, "posts": […]}`, sorted by `publish_at`. Without a filter these are all posts the
tenant has ever created.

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
numbers count from the time the post went out until now. The service asks the platforms for them
with every request and stores none. Meta and TikTok themselves can be up to 48 hours behind.

| Number | Meaning | Not told by |
|---|---|---|
| `views` | How often the post was shown or played | |
| `reach` | How many accounts have seen it | YouTube |
| `likes` | Likes, on Facebook all reactions | |
| `comments` | Comments, on Facebook with the replies to them | |
| `shares` | How often it was shared | YouTube |
| `saves` | How often it was saved | Facebook, YouTube |

`null` means that there is no number, which is not the same as `0`: Facebook leaves out `shares`
until there is one. When a platform does not answer or refuses, `error` says why and every number of
that channel is `null`. The other channels come all the same.

**LinkedIn tells no numbers** of the posts on a profile, so there `error` always says that. TikTok
has numbers of posts with `public` only.

## PATCH /v1/posts/&lt;id&gt;

Takes the fields of `POST /v1/posts`, at least one of them, and leaves the others as they are.
`cover`, `alt_texts`, `ai_generated`, `collaborators`, `place_id` and `first_comment` are removed
with an empty value: `[]`, `false` or `""`.

`tiktok` and `youtube` replace all settings for the channel, so give every one that is to stay. A
channel that is new in `channels` gets the defaults without them, and the settings of one that is no
longer there go away by themselves.

In `media` and `cover`, the URLs of the answer may stand next to new ones, to change the order for
example. An image that stays keeps its alt text, unless `alt_texts` comes along. To put images in
the place of a video, remove its cover in the same request, and `cover_at` from `tiktok`.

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

## GET /connect/&lt;channel&gt;/&lt;secret&gt;

The link that `python -m app.admin link` prints, for a browser. The channel is `tiktok`, `youtube`
or `linkedin`. It leads on to the page of the platform on which the owner of an account agrees. From
there they come back to `/connect/<channel>/`, where the service stores the account for the tenant.

Both answer with a small page in German and in English. A link that was used, was replaced or is
older than seven days is `404`. When the owner does not agree, switches a permission off or has no
channel on YouTube, or when the platform fails, the page says so and offers another try with the
same link.

## GET /health

```json
{"ok": true, "service": "contentgun-publish", "version": "0.1.0"}
```
