# The app at Google for YouTube

The service publishes on YouTube through a project that ContentGun makes in the Google Cloud, one
for all tenants. The owner of each channel agrees in the browser that this app publishes for them.

It works at once, also for public videos. Older guides say that the uploads of an unchecked project
stay private; YouTube [ended that](https://developers.google.com/youtube/v3/revision_history) on
November 2, 2026. Google checks the app later, when it is to lose a warning page and the limit of
100 people: see [Google's check](#googles-check).

This guide follows Google's docs of December 2026, and the project was made with it on December 28,
2026. The console speaks the language of the account, so its labels can read differently.

## 1. Make the project

1. Log in with an account that belongs to the company, and
   [create a project](https://console.cloud.google.com/projectcreate) named `contentgun`.
2. Select it at the top of the console. Every link below opens the project that is selected there.
3. Enable two APIs in it: the
   [YouTube Data API v3](https://console.cloud.google.com/apis/library/youtube.googleapis.com) and
   the
   [YouTube Analytics API](https://console.cloud.google.com/apis/library/youtubeanalytics.googleapis.com).

## 2. Describe the app

1. Open **Google Auth platform >
   [Branding](https://console.developers.google.com/auth/branding)** and click **Get Started**.
2. Enter `ContentGun` as the name of the app and select an address for support. Google offers the
   address of the account and the Google Groups that it manages, and whoever connects a channel sees
   it. Select **External** as the audience, enter an address at which Google can reach the company,
   and create it.
3. Back under **Branding**, add `contentgun.de` to the authorized domains. Then enter the addresses
   of the website, of its privacy policy and of its terms, and save. Google requires all three. What
   the last two have to say is [below](#googles-check).

   ```
   https://contentgun.de/
   https://contentgun.de/datenschutz/
   https://contentgun.de/nutzungsbedingungen/
   ```
4. Under **[Audience](https://console.developers.google.com/auth/audience)**, click **Publish
   app**, so that the status is **In production**. In **Testing**, every consent ends after seven
   days, and only people who are entered there can agree. Once the app is published, the console
   says that it has to be verified. That stops nothing: it means the name, which is
   [step 5](#5-have-the-name-checked), and [Google's check](#googles-check) of the permissions,
   which can wait.
5. Confirm `contentgun.de` as a domain in the
   [Search Console](https://search.google.com/search-console), with the account that made the
   project. Google
   [wants that](https://developers.google.com/identity/protocols/oauth2/production-readiness/brand-verification)
   before it checks the name, from an account that is an owner or editor of the project. It takes a
   `TXT` record of `contentgun.de`, next to those that are there already.

## 3. Add the permissions

Under **[Data Access](https://console.developers.google.com/auth/scopes)**, click **Add or remove
scopes**, enter these two under **Manually add scopes** and add them to the table. Then click
**Update**, and **Save** on the page behind it:

| Scope | For |
|---|---|
| `https://www.googleapis.com/auth/youtube.force-ssl` | uploading a video, its cover, the first comment and the numbers |
| `https://www.googleapis.com/auth/yt-analytics.readonly` | not used yet. YouTube tells only there how often a video was shared, and with it the owners need not agree once more when the service reads that |

They have to be the same as those the service asks for, or Google shows its warning page also after
the check.

## 4. Create the client

1. Under **[Clients](https://console.developers.google.com/auth/clients)**, click **Create
   client** and select **Web application**.
2. Under **Authorized redirect URIs**, enter:

   ```
   https://api.contentgun.de/connect/youtube/
   ```

   It is `PUBLIC_API_URL` of the service with `/connect/youtube/` behind it, and has to match to the
   letter.
3. Create it and copy the client id and the secret into a password manager. Google shows the secret
   only now.

It can take from five minutes to a few hours until Google knows the address.

## 5. Have the name checked

Until then, people see the domain in place of the name when they agree. Do it after everything
above, because nothing under **Branding** can be changed while Google checks it.

1. Under **[Branding](https://console.developers.google.com/auth/branding)**, click **Verify
   Branding**. The button is there only for an app that is **External** and **In production**, and
   once everything is saved. Google usually needs a few minutes.
2. Click **Publish branding**, within seven days.

## 6. Give the service its key

In the settings of the service, in production in `publish.env`:

```
PUBLIC_API_URL=https://api.contentgun.de
YOUTUBE_CLIENT_ID=
YOUTUBE_CLIENT_SECRET=
```

Then [connect the channel](../README.md#tiktok-youtube-and-linkedin). Google first warns that it has
not checked the app; the way on is under **Advanced**. After that, the owner selects the account or
the channel and has to leave every permission ticked.

With another client later, every channel has to be connected again: the consent belongs to the
client that it was given to.

## What to expect

- The first video can be `unlisted` or `private`, so nobody has to see it.
- A video gets its cover only on a channel whose owner has
  [confirmed a phone number](https://www.youtube.com/verify). Without it the video goes out all the
  same, and the mail says that its cover is missing.
- Google counts for the whole project, so for all tenants together: 100 videos a day, and 10,000
  units for everything else. A cover and a comment take 50 units each, a look at the state of a
  video or at its numbers takes one. That is enough for about 70 videos a day with both. The
  [daily look](#youtubes-rules-for-stored-data) at a channel takes one unit, and one more for every
  50 videos. The day begins at midnight in California. More has to be applied for.
- Google ends a consent that nobody has used for six months. It also deletes a client after that
  time, and writes 30 days before. YouTube can cut off a project after 90 days without use. The daily
  look uses all three, so this matters only while no channel is connected.

## YouTube's rules for stored data

YouTube's [policies](https://developers.google.com/youtube/terms/developer-policies) hold from the
first connected channel on. Of what the service stores, they mean the name and the id of a channel,
and the ids and addresses of its videos. The service follows them by itself:

| What YouTube wants | What the service does |
|---|---|
| After 30 days, what is stored has to be read anew or deleted | Once a day it reads the name of the channel, and asks which of its videos are still there. Of one that is gone it deletes the id and the address |
| When the owner has ended the consent at Google, everything has to be deleted within 30 days, and the service has to find that out | The same look shows it. The one given to `--notify` gets a mail with a new link, and seven days later the service deletes the channel, and the ids and addresses of its videos. If the owner agrees again before that, they stay |
| When the owner has ended the consent here, or asks for it, everything has to be deleted within seven days | `python -m app.admin disconnect <tenant> youtube` ends the consent at Google and deletes the channel, and the service deletes the ids and addresses within a minute. `python -m app.admin delete <tenant>` deletes everything about the tenant |

None of this changes anything on YouTube. The posts stay in ContentGun, too, but without an address
and without numbers. A tenant for whom publishing is switched off is no exception: what is stored
counts, not what is published.

Two things are left to do by hand:

- When a look fails for another reason, such as a wrong secret, the log says `Not checked`, and the
  next one follows a day later. Nothing is deleted then. If that goes on for 30 days, disconnect the
  channel.
- A backup holds the same data. Delete it after 30 days.

## Google's check

Both permissions are ones that Google calls sensitive. Until it has checked the app, everybody who
connects a channel sees the warning page, and no more than 100 people can agree, counted over the
whole life of the project. For the first customers that is enough. By Google's docs the check can
take several months, so apply for it in time. That goes in the **Verification Center** of the Google
Auth platform, once the branding is published. Google wants:

- **A website** at `contentgun.de` that says what ContentGun does, without a login, and links its
  privacy policy.
- **Terms** that say that whoever uses ContentGun with YouTube agrees to
  [YouTube's terms](https://www.youtube.com/t/terms), with that link.
- **A privacy policy** that says that ContentGun uses the YouTube API Services, links
  [Google's privacy policy](http://www.google.com/policies/privacy), and says what ContentGun reads,
  stores and passes on: the name and the id of the channel, the sealed tokens, and the videos, texts
  and numbers of the posts. It has to name an address for questions, say how to have the data
  deleted, and that access can be ended
  [at Google](https://security.google.com/settings/security/permissions) at any time.
- **A reason for each permission**, and why a smaller one is not enough. `youtube.upload` alone can
  neither comment nor read numbers. `yt-analytics.readonly` has to be in use by then, so either
  build the shares into the numbers or remove it, here and in `SCOPES` of `app/youtube.py`.
- **A video on YouTube** that shows the whole way: the link, Google's page with every permission and
  in English, the post, and the video on the channel.
