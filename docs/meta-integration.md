# Facebook Page and Instagram publishing

SportFlux publishes to a Facebook Page and an Instagram professional account through Meta's
official Graph API, using the same approval → schedule → publish pipeline as X. Each platform is
a separate delivery (publish job), so one platform failing never blocks or duplicates another.

## Credentials

Set these in `.env`. Token values are never returned by the API, printed by the CLI or logged.

| Variable | What it is |
|---|---|
| `META_GRAPH_API_VERSION` | Graph API version used for every call, e.g. `v27.0` |
| `META_APP_ID` | Your Meta app. The check confirms each token was issued for it |
| `META_SYSTEM_USER_ACCESS_TOKEN` | Used only to inspect the other tokens (`debug_token`). Never used to post |
| `FACEBOOK_PAGE_ID` / `FACEBOOK_PAGE_ACCESS_TOKEN` | The Page, and a **Page** access token with `pages_manage_posts` and `pages_read_engagement` |
| `INSTAGRAM_ACCOUNT_ID` / `INSTAGRAM_ACCESS_TOKEN` | The Instagram professional account id and a token with `instagram_basic` and `instagram_content_publish` |
| `INSTAGRAM_GRAPH_HOST` | `auto` (default), `facebook` or `instagram` |

**Which host Instagram uses.** Tokens from Facebook Login or a system user start with `EAA` and
use `graph.facebook.com` with the Instagram account id. Tokens from Instagram Login start with `IG`
and use `graph.instagram.com`. `auto` chooses from the token.

## Check and connect

```bash
python -m app.cli meta-check     # read-only: token type, validity, expiry, permissions, account, quota
python -m app.cli meta-connect   # register the Page and Instagram account as publishing accounts
```

Over the API, with the `accounts_manage` permission:

* `GET /api/v1/integrations/meta/check` returns the same read-only report.
* `POST /api/v1/integrations/meta/connect` registers the accounts.

The registered accounts hold references to the environment tokens (`env:FACEBOOK_PAGE_ACCESS_TOKEN`),
not copies. To rotate a token, change `.env`, restart, then run `meta-connect` again.

The report flags the following:
* an invalid or expired token
* a token of the wrong type, for example a USER token where a PAGE token is needed
* missing permissions, or permissions that don't cover the configured account
* a token for a different app or account
* storage that Meta cannot reach

## Going live

Meta posts are **simulated** until the platform is listed in `PUBLISH_LIVE_PLATFORMS`, for example
`["x","facebook","instagram"]`.

* **Facebook** works with local storage, because the image bytes are uploaded directly.
* **Instagram** downloads the image from its URL, so it needs a public HTTPS link. You can provide one in either of two ways:
  * **Cloudinary:** set `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET` and, optionally,
    `CLOUDINARY_FOLDER`. At send time the image is uploaded once, with a signed and idempotent upload,
    and Instagram is given its `secure_url`. Your own storage is unchanged.
  * **Public S3-compatible storage:** `STORAGE_BACKEND=s3` with a public `S3_PUBLIC_ENDPOINT_URL`.

  If the Cloudinary upload fails, the delivery is rescheduled or failed with a clear reason, and
  nothing is sent to Instagram. `meta-check` also tests the Cloudinary credentials (read-only).
  Cards are rendered as PNG; a JPEG copy is made for Instagram automatically, because Instagram accepts JPEG only.

## What gets published

| Platform | Supported | Endpoints |
|---|---|---|
| Facebook | Text post; one image with caption (and alt text) | `POST /{page-id}/feed`, `POST /{page-id}/photos` |
| Instagram | One image with caption (and alt text) | `POST /{ig-user-id}/media` → `GET /{container-id}?fields=status_code` until `FINISHED` → `POST /{ig-user-id}/media_publish` |

Each platform uses its own caption from the approved revision. Carousels and Reels are not
enabled, because the publishing spec covers single-image posts only.

## Delivery states and errors

Each delivery moves through these states:

* `scheduled` and `queued`: pending
* `publishing`: processing
* `published`: done, with the remote post id and URL
* `failed`
* `unknown`: the result is unclear and must be reconciled

| Meta error | Becomes | What happens |
|---|---|---|
| 190 (expired or invalid token) | `TOKEN_EXPIRED` / `TOKEN_INVALID` | The delivery fails and the account is set to `auth_error`. Replace the token, then run `meta-connect` |
| 10, 200–299 (permission) | `PERMISSION_DENIED` | Same as above |
| 4, 17, 32, 613, 80001+, Instagram 2207042 (rate or publishing limit) | `RATE_LIMITED` | Retried later with exponential backoff, up to `PUBLISH_MAX_ATTEMPTS` |
| 506 (duplicate) | `DUPLICATE_POST` | Fails; not retried |
| 9004, 36000–36003, Instagram 2207xxx (media) | `MEDIA_INVALID` | Fails; fix the image |
| 1, 2, `is_transient` | Before sending: retried. After sending: `unknown` | Reconcile |
| Timeout or 5xx after the post request was sent | `unknown` | Reconcile |

**Never posted twice:**
* The post-creating request is never retried blindly.
* An `unknown` delivery cannot be retried; it must be reconciled first.
* Reconciling checks the Page feed, or the Instagram container status and recent media, for the
  exact caption before anything is marked published or failed.
* A revision can be scheduled only once per account.
* Publish requests need an `Idempotency-Key`.

Bounded in-request retries (0.5 s, then 1 s) apply only to safe calls: reads, status checks, and
creating an Instagram container. An unpublished container is invisible and expires.

## Tests

`tests/test_meta_integration.py` runs against a fake Graph API and never touches the network. It covers:
* each request's shape, and that the token is never in a URL
* the Instagram host choice
* the media rules
* error mapping
* backoff
* reconciliation
* the read-only check
* publishing to all three platforms
* partial failure
* permission and expired-token failures
* duplicate prevention
* timeout → reconcile
