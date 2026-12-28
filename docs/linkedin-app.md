# The app at LinkedIn

The service publishes on LinkedIn through an app that ContentGun makes there, one for all tenants.
The person behind a profile agrees in the browser that this app posts for them. That needs no
approval by LinkedIn, so it works at once.

It is for the profiles of people only. For the page of a company LinkedIn wants another app, with
its Community Management API, and gives that to registered organizations after two reviews.

This guide follows LinkedIn's docs of December 2026, and the app was made with it on December 27,
2026. Since then a label can have got another name.

## 1. Create the app

An app belongs to the LinkedIn page of a company, and stays with it for good. So take the page of
the company that runs ContentGun, or create one first.

1. On [developer.linkedin.com](https://developer.linkedin.com), open **My apps** and click
   **Create app**.
2. Enter `ContentGun` as its name, select the page of the company, and enter the address of the
   privacy policy. Upload the logo: people see it together with the name when they agree.
3. Accept the terms and click **Create app**.
4. Open the **Settings** of the app, click **Verify** and then **Generate URL**. A super admin of
   the page has to open that address within 30 days and approve the app.

## 2. Add the permissions

Under **Products**, add these two. LinkedIn gives them to every app:

| Product | Permissions | For |
|---|---|---|
| **Share on LinkedIn** | `w_member_social` | posts and comments |
| **Sign In with LinkedIn using OpenID Connect** | `openid`, `profile` | the name and the id of the person |

## 3. Enter the address that leads back

Under **Auth**, add this as a redirect URL:

```
https://api.contentgun.de/connect/linkedin/
```

It is `PUBLIC_API_URL` of the service with `/connect/linkedin/` behind it, and has to match to the
letter.

## 4. Give the service its key

**Auth** also shows the **Client ID** and the **Client Secret**. They go into the settings of the
service, in production into `publish.env`:

```
PUBLIC_API_URL=https://api.contentgun.de
LINKEDIN_CLIENT_ID=
LINKEDIN_CLIENT_SECRET=
```

Then [connect the profile](../README.md#tiktok-youtube-and-linkedin). LinkedIn asks only once:
whoever has agreed before and is still logged in there is sent back at once. So open the link in the
browser of the person whose profile it is to be, and look at the name on the page at the end.

With another app later, every profile has to be connected again: the consent belongs to the app that
it was given to.

## What to expect

- **The first post is public at once.** LinkedIn could show it to the contacts of the person only,
  but the service has no setting for that.
- The consent lasts 60 days, and LinkedIn renews it for selected partners only. A week before it
  ends, the service sends a mail with a new link. Opening it is enough, as long as the person is
  logged in at LinkedIn.
- Only the person can end the consent, in the settings of LinkedIn under
  **Data privacy > Permitted Services**. `disconnect` deletes the token in the service, but LinkedIn
  has no way to end it from there.
- A person has 150 requests a day, counted from midnight UTC. A post with an image takes three or
  four, one with a video more, since the service asks until LinkedIn is done with it.
- The first comment goes through an older address of LinkedIn's API. The current one wants the
  permission `w_member_social_feed` for it, which comes with the Community Management API only.
  LinkedIn can switch the older one off without notice. Then a post still goes out, and a mail
  says that its comment did not.

## The version of the API

LinkedIn brings out a version of its API every month and switches each off after a year at the
earliest. The service names the one in `LINKEDIN_API_VERSION`, by default `202611`, so that of
November 2026. Set a newer one before November 2027, by
[LinkedIn's list](https://learn.microsoft.com/en-us/linkedin/marketing/versioning), and look at the
next post. When the version is gone, every post on LinkedIn fails with a sentence that names this
setting.
