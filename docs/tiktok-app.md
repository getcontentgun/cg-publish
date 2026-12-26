# The app at TikTok

The service publishes on TikTok through an app that ContentGun registers there, one for all tenants.
The owner of each account agrees in the browser that this app publishes for them. Making it takes an
account for developers, an application and a verified domain.

It is an app for the Accounts API, which belongs to
[TikTok API for Business](https://business-api.tiktok.com/portal). TikTok has another way to
publish, the Content Posting API at developers.tiktok.com, and most guides mean that one. The
service does not use it: for public posts it wants an audit, which turns down tools for the own
accounts of a company.

This guide follows TikTok's docs of December 2026. Nobody has gone through it yet, so a label can be
called something else in the portal.

## What TikTok checks

| What | How long it takes |
|---|---|
| The developer, step 1 | Up to three business days |
| The application for the Accounts API, step 2 | TikTok's docs do not say. One developer [reports](https://github.com/gitroomhq/postiz-app/issues/1563) two days |
| The app, step 3 | Two to three business days |

There is no test mode. Before the app is approved nothing can be posted, and from then on posts are
public.

## What you need

- The legal name of the company that runs ContentGun, written the same everywhere: in the profile of
  the developer, in the application and in its registration document. In the report above, an app
  was turned down because they differed.
- A mail address on the domain of the company. TikTok turns down personal ones.
- A website on the same domain that is finished and shows the company and the product to everybody,
  without a login. TikTok turns down personal websites, and those on a domain of somebody else.
- The registration document of the company.
- A logo as JPG or PNG, at most 512 x 512 pixels.
- A recording of the screen, one to two minutes long. It should show ContentGun the way a customer
  uses it: how an account is connected, how a post is made, looked at and planned, and the post when
  it is out. TikTok cannot be in it yet. YouTube and LinkedIn are connected in the browser as well
  and need no approval, so take one of them.

The recording and the document are what the report names. TikTok's docs do not list the questions of
the application.

## 1. Register as a developer

1. Sign up at the [portal](https://business-api.tiktok.com/portal). TikTok recommends an address
   that belongs to the team and not to one person.
2. Click **Become a Developer**, enter the name and the mail address and confirm it with the code.
3. Select **Technology Company**, and enter the name and the website of the company.
4. As **Primary Developer Location**, select where the developers are.
5. The form asks how the API will be used. TikTok wants this in detail, for example:

   > ContentGun is a product with which companies create cards, carousels and videos for social
   > media and publish them on their own accounts, at once or at a planned time. We are the company
   > that develops and runs it. We want to use the Accounts API so that our customers can connect
   > their own TikTok account and publish their own posts there with ContentGun.

## 2. Apply for the Accounts API

Since March 2026, TikTok wants
[this form](https://bytedance.sg.larkoffice.com/share/base/form/shrlgu4WEvtSXpEDLcCw56u4Rfc) before
an app asks for the Accounts API. By the report, it asks for the name of the company and of the app,
the mail address of the account from step 1, the website, the registration document, the use case,
the recording, the type of the developer and how many accounts there will be.

TikTok allows the API to "manage the organic presence of brands or creators' owned accounts", and
names publishing videos and photos first. It also names partners who offer that within their own
platform, which is what ContentGun does. Its list of
[what is allowed](https://business-api.tiktok.com/portal/docs?id=1737944384433218) rules out two
things: rankings of creators, and downloading or moving content from TikTok. A use case for the
form:

> Our customers plan and publish their own videos and photo posts on their own TikTok accounts, next
> to their other channels, in one calendar. Each of them connects the account on TikTok's page and
> can end that at any time. We read the numbers of the posts published this way and show them to the
> customer. We do not download content, rank creators or run ads.

## 3. Create the app

1. Under **My Apps**, click **Create an App** and enter a name. The owners of the accounts see it
   when they agree, so take `ContentGun`.
2. **App description** wants two things: under **Intended Uses** the use case from above, and under
   **Developer App Access Controls** that the customers of ContentGun use the app, each with their
   own account.
3. **Advertiser redirect URL** is for ads. The service does not use it, but the form wants one:
   enter the address from the last point of this list.
4. Under **Scope of permission**, open **TikTok Accounts** and select these four:

   | Permission | For |
   |---|---|
   | **Account User** | the name of the account |
   | **Get Account Media** | the address and the numbers of a post |
   | **Account Post Content > Video Publish** | videos, what the account allows and what became of a post |
   | **Account Post Content > Photo Publish** | posts with images |

5. Click **Confirm**. **My Apps** shows under **Verification Status** what came of it. An app that
   was turned down can be changed and sent in again.
6. Under **My Apps > App Detail > Basic Information**, upload the logo. Without it, the page on
   which the owners agree shows an error.
7. Enter the **TikTok account holder redirect URL** there:

   ```
   https://api.contentgun.de/connect/tiktok/
   ```

   It is `PUBLIC_API_URL` of the service with `/connect/tiktok/` behind it. TikTok wants it with the
   slash at the end.

## 4. Verify the domain

TikTok fetches images and videos from a verified domain only. The portal has no page for that, so it
takes two requests with the **App ID** and the **Secret**, both from **Basic Information**. This
asks for them:

```
printf 'App ID: '; read -r APP_ID; printf 'Secret: '; read -rs APP_SECRET; echo
```

In the same terminal, this adds `contentgun.de`, which covers `files.contentgun.de` as well:

```
curl -sS -H "Content-Type: application/json" -d @- https://business-api.tiktok.com/open_api/v1.3/business/property/add/ <<EOF
{"app_id": "$APP_ID", "secret": "$APP_SECRET", "url_property_meta": {"property_type": 1, "url": "contentgun.de"}}
EOF
```

The answer holds a `signature`. Put it into a `TXT` record of `contentgun.de`, next to those that
are there already. Once the record is public, let TikTok check it:

```
curl -sS -H "Content-Type: application/json" -d @- https://business-api.tiktok.com/open_api/v1.3/business/property/verify/ <<EOF
{"app_id": "$APP_ID", "secret": "$APP_SECRET", "url_property_meta": {"property_type": 1, "url": "contentgun.de"}}
EOF
```

A `property_status` of `1` means that the domain is verified, `2` that TikTok did not find the
record. Without a verified domain, every post fails with a sentence about TikTok's rules for the
ownership of URLs.

## 5. Give the service its key

In the settings of the service, in production in `publish.env`:

```
PUBLIC_API_URL=https://api.contentgun.de
TIKTOK_CLIENT_ID=
TIKTOK_CLIENT_SECRET=
```

The id is the **App ID**. Then [connect the account](../README.md#tiktok-youtube-and-linkedin).

With another app later, every account has to be connected again: the consent belongs to the app that
it was given to.

## What to expect

- **The first video is public at once.** TikTok lets no app choose anything else for a video, so
  take one that may be seen. A post with images can be `private`.
- Until the app is approved, TikTok refuses what the service asks for, and the error says "TikTok
  has not approved ContentGun's app for this yet."
- An account takes 6 posts in a minute and 15 in a day.
- A video needs 3 seconds to 10 minutes, 23 to 60 frames per second, at least 360 pixels on each
  side and at most 1 GB.
- The consent lasts a year. A week before it ends, the service sends a mail with a new link.
- The numbers of a post are a day or two behind.
