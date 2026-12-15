# Monitoring

Monitor two things: that the app answers, and that each scheduled job ran and
succeeded. Both fit Uptime Kuma. Glidepath needs no code changes for either.

## App health: an HTTP monitor

1. In Uptime Kuma, add a monitor of type **HTTP(s)**.
2. Set the URL to `https://<your domain>/healthz`: through your HTTPS proxy, so
   the monitor covers the proxy and tunnel as well as the app.
3. Set the interval to 60 seconds and leave the expected status at `200-299`.

`/healthz` needs no sign-in. It returns `ok` with HTTP 200 when the app can read
its database, and HTTP 503 when it can't (a missing, empty, or locked database,
or a first start before `migrate`). The body carries no version or error
detail. The host name in the URL must be in `GLIDEPATH_ALLOWED_HOSTS`, or the
app answers HTTP 400.

The monitor goes down during a release, between `stop` and `up`. Pause it, or
accept the short alert.

## Scheduled jobs: Push monitors

The scheduler runs four jobs: `BACKUP_DB`, `CLEARSESSIONS`,
`CAPTURE_YEAR_END_VALUES`, and `REFRESH_FUND_PRICES`. After each run it can
report the outcome to an Uptime Kuma Push monitor.

1. For each job you want to watch, add a monitor of type **Push**. Start with
   `BACKUP_DB` and `REFRESH_FUND_PRICES`: they are the ones that fail without
   anyone noticing.
2. Set the heartbeat interval to a bit over 24 hours (for example 26 hours).
   Kuma then alerts on a `down` push, and also when no push arrives at all, for
   example because the scheduler isn't running.
3. Copy the monitor's push URL into `.env` as
   `GLIDEPATH_JOB_PUSH_URL_<JOB>`, for example:

   ```text
   GLIDEPATH_JOB_PUSH_URL_BACKUP_DB=https://kuma.example.com/api/push/<token>?status=up&msg=OK&ping=
   ```

   You can paste the URL as Kuma shows it. The scheduler replaces `status` and
   `msg` with the job's result and keeps the other parameters.
4. Recreate the scheduler so it reads the new variables:

   ```bash
   podman compose -f compose.prod.yml up -d --force-recreate scheduler
   ```

`compose.prod.yml` already passes `GLIDEPATH_JOB_PUSH_URL_<JOB>` (and the
`GLIDEPATH_SCHEDULE_<JOB>` and `GLIDEPATH_JOB_TIMEOUT_<JOB>` variables) for all
four jobs to the scheduler, so you only edit `.env`. An empty or unset variable
turns the push off for that job.

`CAPTURE_YEAR_END_VALUES` runs only from January 8 to 21. Outside that window it
doesn't run, so don't create a daily Push monitor for it: the monitor would
alert every day for a job that isn't due.

A failed push is logged and never stops a job. The log omits push URLs, because
they contain a secret token. See
[Seeing failures](../../README.md#seeing-failures) for what each push reports.

## Checking by hand

```bash
podman compose -f compose.prod.yml ps
podman compose -f compose.prod.yml logs --tail 50 scheduler
```

`ps` shows whether `web` and `scheduler` run. The scheduler log shows each job's
start, duration, and outcome.
