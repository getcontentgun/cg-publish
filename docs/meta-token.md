# The token of Meta

The service publishes with a System User Token of Meta, one per tenant, for the Facebook page and
the Instagram account linked to it. Making one takes an app, a system user and then the token.

You need full control of a business portfolio that holds the page and the Instagram account, and the
account has to be a professional one. The labels below are those of the English interface, with the
German ones in brackets. The pictures show the German interface of August 2026.

## Permissions

In the order of Meta's list:

| Permission | For |
|---|---|
| `instagram_basic` | publishing |
| `instagram_content_publish` | publishing |
| `instagram_manage_comments` | the first comment |
| `instagram_manage_insights` | the numbers of posts |
| `pages_manage_engagement` | the first comment, the cover of a video |
| `pages_manage_posts` | publishing |
| `pages_read_engagement` | publishing |
| `pages_read_user_content` | the first comment, the cover of a video |
| `pages_show_list` | publishing |
| `publish_video` | not used |
| `read_insights` | the numbers of posts |

The permissions are fixed once the token is made, so one that is missing takes a new token. By
Meta's guide to reels, a video needs no other permissions than an image. `publish_video` is described
for live video only, but another guide of Meta asks for it, so it is in the list to be on the safe
side.

## 1. Create an app

1. Open [developers.facebook.com/apps/creation](https://developers.facebook.com/apps/creation/) and
   enter a name and a contact address.
2. Among the use cases (Anwendungsfälle), filter by **Other** (Sonstige), scroll all the way down
   and select **Other** (Sonstige) there.

   <img src="images/meta-token/app-use-case.png" width="700" alt="The use cases, filtered by Sonstige, with the option Sonstige at the end selected">

3. Select the type **Business**. It cannot be changed later.

   <img src="images/meta-token/app-type.png" width="700" alt="The app types, with Business selected">

4. Select the business portfolio and create the app.

An app of this type offers every permission and has no development mode. Meta has announced that
the option **Other** goes away. Without it, select the use cases **Manage everything on your Page**
(Alles auf deiner Seite verwalten) and **Manage messaging & content on Instagram** (Messaging und
Content auf Instagram verwalten), and add the permissions from above to them. All are there but
`publish_video`, which belongs to the use case for live video. Such an app has to be published: what
it posts in development mode is visible only to people with a role in the app.

## 2. Create a system user

1. In the settings of the business portfolio, open
   [Users > System users](https://business.facebook.com/latest/settings/system_users)
   (Nutzer > Systemnutzer) and click **Add** (Hinzufügen).
2. Enter a name and select the role **Admin**. By Meta's docs **Employee** is enough and keeps the
   token away from the other assets of the portfolio, but only Admin has been tried.

   <img src="images/meta-token/system-user-create.png" width="400" alt="The dialog for a new system user, with a name and the role Admin">

3. Assign three assets to the user, each with full control (Uneingeschränkter Zugriff): the Facebook
   page, the Instagram account and the app.

   <img src="images/meta-token/system-user-assets.png" width="600" alt="A system user with a Facebook page, an app and an Instagram account, each with full control">

## 3. Generate the token

1. Select the system user, click **Generate token** (Token generieren) and select the app.
2. Let the token expire **Never** (Nie). The service does not renew it, so with a token for 60 days
   it would stop publishing after that time.

   <img src="images/meta-token/token-expiry.png" width="600" alt="The expiry of the token, with Nie selected">

3. Tick the permissions from above and generate the token. `business_management`, which is ticked in
   the picture, is not needed.

   <img src="images/meta-token/token-permissions.png" width="600" alt="The list of permissions in the dialog, with a search field">

   When a permission is missing from the list, the app is not assigned to the system user yet, or
   the use cases of the app lack it.

4. Copy the token into a password manager. Meta shows it only once.

Older tokens of the user stay valid. Leave **Revoke tokens** (Tokens widerrufen) alone as long as
another service uses one of them: Meta's docs do not say which tokens the button ends.

## 4. Check the token

This sends an image and a carousel to Meta with every field, without making any of them visible. It
starts with the permissions of the token, with what its user may do on the page and with the numbers
of the latest posts:

```
.venv/bin/python scripts/try_meta.py 1234567890 https://example.com/1.png https://example.com/2.png
```

The number is the id of the Facebook page, which the settings of the business portfolio show under
**Accounts > Pages** (Konten > Seiten). The images can be any two cards that Meta can reach, and
`--video` with the address of an MP4 tries a reel as well.

With more than one app, this tells which one a token belongs to:

```
.venv/bin/python -c 'import getpass, httpx
token = getpass.getpass("Token: ").strip()
print(httpx.get("https://graph.facebook.com/app", params={"fields": "name,id"}, headers={"Authorization": f"Bearer {token}"}).text)'
```

Both ask for the token without showing it. Never put a token into a URL to test it, as many guides
do: it would stay in the history of the browser.

Then [connect the tenant](../README.md#connecting-a-tenant) with it.
