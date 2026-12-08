# Runbooks

Operational procedures for the AI Sports Media backend. In the commands below, `$API` is
`https://<host>/api/v1` and `$TOKEN` is a bearer token for a user with the role named in each step. Every
action listed here is recorded in `GET /audit-events`.

Check alerts first: `GET /dashboard` returns `alerts`, with codes `UNKNOWN_DELIVERIES`,
`SUSTAINED_FAILURES`, `QUEUE_LAG`, `SOURCE_STALE`, `TOKEN_EXPIRING` and `ACCOUNT_UNHEALTHY`.
`GET /health/integrations` shows source, account and queue status.

---

## 1. Unknown deliveries (`UNKNOWN_DELIVERIES`)

**What it means.** The system cannot tell whether a post went out. Causes include a provider timeout, a
5xx after the request was sent, or a worker that died while holding the lease (`expire-leases` runs every
60 s). An `unknown` job is never retried automatically, because a retry could post twice.

1. List the jobs: `GET /publish-jobs?state=unknown`.
2. Ask the provider: `POST /publish-jobs/{id}/reconcile` with body `{}` (role: publisher).
   - `resolved: true, state: published` means the post was found and its ID is now stored.
   - `resolved: true, state: failed` means the provider confirmed there is no such post. Use
     `POST /publish-jobs/{id}/retry` if it should still go out.
   - `resolved: false` means the provider could not confirm either way (common on X). Go to step 3.
3. Check the account on the platform yourself, then record what you found:
   - Post exists: `{"outcome": "published", "remote_post_id": "…", "remote_url": "…", "note": "checked manually"}`
   - Post absent: `{"outcome": "failed", "note": "checked timeline 14:05–14:20, no post"}`, then retry if wanted.
4. If many jobs go `unknown` at once, pause publishing (runbook 2) before investigating the provider.

## 2. Pausing publishing

Global kill switch (role: admin or publisher with `publishing:pause`):

```bash
curl -X POST $API/publishing/pause -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d '{"reason": "incident 42: provider errors"}'
```

- A pause stops new sends at preflight. A job that has already sent its request finishes normally.
- Queued jobs stay queued and are dispatched after `POST /publishing/resume`. To drop them, cancel them
  (`POST /publish-jobs/{id}/cancel`).
- To pause one account only: `POST /social-accounts/{id}/pause`. Disconnecting an account cancels its
  unsent jobs.
- If the API itself is unreachable, stop the worker that serves the `publish` queue (or the single
  `make run` process in local mode). Leases expire and those jobs become `unknown`, so follow runbook 1
  afterwards.

## 3. Token expiry and account errors (`TOKEN_EXPIRING`, `ACCOUNT_UNHEALTHY`)

- `TOKEN_EXPIRING` is raised 3 days before `expires_at`. Ask the account owner to reconnect:
  `POST /social-accounts/connect/{platform}` returns an authorisation URL. The owner approves it in the
  browser, and the callback stores new encrypted tokens in place.
- A job that fails with `TOKEN_EXPIRED`, or with any other auth-class error, puts the account into
  `auth_error` status. Further sends to that account are refused at preflight. Reconnect the account,
  then `POST /publish-jobs/{id}/retry` the failed jobs.
- Never paste tokens into tickets, chat or `PATCH` bodies. Credentials only enter the system through the
  OAuth callback or a `db:`/`env:` secret reference.

## 4. Backups and restore

PostgreSQL holds all state. Object storage holds rendered and uploaded media. Back up both.

```bash
set -a; . ./.env; set +a                 # load the POSTGRES_* settings
# nightly logical backup (keep ≥14 days, copy off-host)
mkdir -p var/backups
PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -h "$POSTGRES_HOST" -p "$POSTGRES_PORT" -U "$POSTGRES_USER" -Fc "$POSTGRES_DB" > var/backups/aisocial-$(date +%F).dump

# media: copy the storage folder (local mode) or mirror the bucket (s3 mode)
rsync -a var/storage/ var/backups/media/
```

Restore with the API, workers and scheduler stopped:

```bash
PGPASSWORD="$POSTGRES_PASSWORD" pg_restore -h "$POSTGRES_HOST" -p "$POSTGRES_PORT" -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists var/backups/aisocial-YYYY-MM-DD.dump
.venv/bin/alembic upgrade head           # brings the schema to head if the dump is older
make run                                 # then start workers/beat again if you use them
```

After a restore, publish jobs that were `sending` when the backup was taken may have been sent anyway.
Expired leases turn them into `unknown`. Reconcile them (runbook 1) before resuming publishing.

Test a restore into a scratch database at least once a quarter.

## 5. Stale sources and queue lag

- `SOURCE_STALE` means there has been no successful sync for 3 poll intervals. Run
  `POST /sources/{id}/test` to see the error; the source's `last_error` field also shows it. Licence or
  credential problems need the source owner. A temporary error recovers on the next scheduled sync.
- `QUEUE_LAG` means outbox events are not being dispatched. Check that `beat`, the workers and Redis
  are running. You can flush the outbox by hand with `.venv/bin/python -m app.cli relay`.
- Retention runs hourly. Restricted source text is purged once `retention_until` passes; the ID, hash and
  URL are kept so evidence links still work. Expired assets can no longer be published.

## 6. Corrections

If a post turns out to be wrong:

1. Fix the claim (`PATCH /claims/{id}`).
2. Write a corrected revision and get it approved through the normal process.
3. Call `POST /stories/{id}/corrections` with `prior_job_ids`, `corrected_revision_id`, `reason` and
   `action` (`new_post` or `reply`). This links the correction to the original deliveries.
4. Publish it with `POST /publish-jobs`, passing the returned `correction_id`.

---

## Go-live checklist

Complete every item before setting `PUBLISH_MODE=live` or `LLM_PROVIDER=anthropic`.

- [ ] The owner has given written authorisation for each social account, data licence, LLM spend limit and
      posting quota.
- [ ] Staging and prod use separate databases, buckets, Redis instances, LLM keys and social apps.
- [ ] `SECRET_KEY` and `ENCRYPTION_KEY` have been generated fresh per environment and stored in a secret
      manager, not in git.
- [ ] The X, Meta and Instagram apps have been reviewed and approved. Scopes, `META_GRAPH_VERSION`, media
      limits and rate limits have been checked against each developer console.
- [ ] `OAUTH_REDIRECT_ALLOWLIST` contains only the production callback URLs.
- [ ] `S3_PUBLIC_ENDPOINT_URL` is public HTTPS. `SIGNED_URL_TTL_SECONDS` is long enough to cover Instagram's
      media fetch.
- [ ] The API is served over HTTPS through a reverse proxy.
- [ ] A backup has been taken and a test restore has succeeded (runbook 4).
- [ ] The full flow has been run in staging against a test account on each platform, including one
      deliberate `unknown` that was then reconciled.
- [ ] Alerts from `/dashboard` are sent to an on-call channel.
- [ ] `AUTOMATION_AUTO_PUBLISH_ENABLED` stays `false` until the team has reviewed real-traffic results.
