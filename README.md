# Glidepath

Glidepath is a Django web application for managing investment allocation rules (glide paths) based on retirement age. It provides portfolio management capabilities with OAuth2/OIDC authentication support.

## Overview

Glidepath allows users to:
- **Import and manage glidepath rules** from CSV files with asset class and category allocations
- **Visualize allocations** with interactive charts (stacked area and pie charts)
- **Export rules** back to CSV format
- **Manage investment accounts and portfolios** with account position tracking
- **Track fund data** with categorization and preference rankings
- **Authenticate securely** via OAuth2/OIDC (e.g., Authentik) or internal credentials
- **Multi-user support** with role-based access control (Administrator/User)

## Architecture

- **Backend**: Django 5.2 LTS with SQLite database
- **Frontend**: HTML/Tailwind CSS with HTMX for dynamic interactions
- **Authentication**: OAuth2/OIDC or local authentication
- **Deployment**: Docker/Podman with docker-compose

## Quick Start

### Prerequisites

- Docker and Docker Compose (or Podman and Podman Compose)
- Git

### Running the Application

1. **Clone the repository**:
   ```bash
   git clone <repository-url>
   cd glidepath
   ```

2. **Start the application**:
   ```bash
   docker-compose up --build
   ```

   The application will be available at `http://localhost:8000/`

   Database migrations apply automatically on startup.

3. **Create a user** (for internal authentication):
   ```bash
   ./scripts/manage_user.sh \
     --username john \
     --email john@example.com \
     --role user \
     --name "John Doe"
   ```

   For administrator access:
   ```bash
   ./scripts/manage_user.sh \
     --username admin \
     --email admin@example.com \
     --role admin \
     --name "System Administrator"
   ```

### Running Tests

```bash
docker-compose run --rm web python manage.py test
```

## Capabilities

### Rule Management
- Import CSV-based glidepath rules with:
  - Retirement age bands (from -100 to 100 years)
  - Asset class allocations (Stocks, Bonds, Crypto, Other)
  - Category-level breakdowns within each asset class
- Automatic validation:
  - Ensures age bands have no gaps or overlaps
  - Verifies allocations sum to 100%
- Export rules back to CSV format

### Portfolio Management
- Create and manage multiple portfolios per user
- Link portfolios to glidepath rulesets for target allocation tracking
- Specify retirement age and year born for allocation calculations
- Group account positions into portfolios

### Account Management
- Upload account position CSV files (Fidelity, E-Trade formats)
- Track holdings with real-time pricing data
- View portfolio analysis and allocation vs. target
- Map positions to asset categories

### Fund Database
- Maintain fund library with ticker symbols and names
- Categorize funds within asset categories
- Set preference rankings for fund recommendations

### Authentication & Security
- **OAuth2/OIDC Support**: Integrate with identity providers like Authentik, Okta, Azure AD
  - Automatic user provisioning
  - Multi-provider support
  - Secure token exchange
- **Local Authentication**: Internal user accounts with secure password hashing
- **Role-Based Access**: Administrator and User roles with appropriate permissions
- **Session Management**: Configurable session timeouts

## Configuration

### Environment variables

Glidepath reads its deployment settings from the environment. Local development
needs none of them: `docker-compose up` runs in development mode by default.
For a deployment, copy `.env.example` to `.env` next to `docker-compose.yml` and
fill it in. Compose reads `.env` and passes the values to the container.

| Variable | Default | Purpose |
|---|---|---|
| `GLIDEPATH_DEBUG` | `true` | Set `false` in production. Makes the secret key and allowed hosts required and marks cookies Secure. |
| `GLIDEPATH_SECRET_KEY` | dev-only key | Django secret key. Required when `GLIDEPATH_DEBUG=false`. |
| `GLIDEPATH_ALLOWED_HOSTS` | `localhost,127.0.0.1,[::1]` in development | Comma-separated host names or IPs the app answers to. Required when `GLIDEPATH_DEBUG=false`. |
| `GLIDEPATH_CSRF_TRUSTED_ORIGINS` | empty | Comma-separated origins, such as `https://glidepath.example.com`. |
| `GLIDEPATH_DB_PATH` | `db.sqlite3` in the source tree | SQLite file. In production, put it on a volume outside the source tree. |
| `GLIDEPATH_HSTS_SECONDS` | `0` | HSTS max-age in seconds. Off by default because the HTTPS proxy usually sends HSTS. |
| `GLIDEPATH_BIND` | `127.0.0.1` | Host address Compose publishes port 8000 on. |

An empty value counts as unset and gets the default.

> **Breaking change: set `GLIDEPATH_ALLOWED_HOSTS` before you upgrade.**
> The app used to accept any `Host` header. It now answers only to `localhost`,
> `127.0.0.1`, and `[::1]` unless you list more hosts. Any existing instance
> that you reach by host name or LAN IP, including through a reverse proxy,
> returns HTTP 400 "Bad Request" until `GLIDEPATH_ALLOWED_HOSTS` lists that
> name or IP. For production, also set `GLIDEPATH_DEBUG=false` and
> `GLIDEPATH_SECRET_KEY` in `.env`; with `GLIDEPATH_DEBUG=false`, the app
> refuses to start without the secret key and allowed hosts.

Run Glidepath behind an HTTPS reverse proxy that sets `X-Forwarded-Proto`.
`docker-compose.yml` publishes port 8000 on `127.0.0.1` by default, so only a
proxy on the same host can reach the app. Keep it that way in production:
Django trusts the `X-Forwarded-Proto` header from whoever connects.

To reach a development instance from other machines on your LAN over plain
http, publish on all interfaces and list the names or IPs you use to reach it.
Use this for development only:

```bash
GLIDEPATH_BIND=0.0.0.0 GLIDEPATH_ALLOWED_HOSTS=localhost,glidepath.lan,192.168.1.20 docker-compose up
```

You can put both variables in `.env` instead. The app never defaults to
accepting any host: links it builds, such as the bookmarklet submit URL and
the OIDC redirect URI, come from the request's `Host` header.

To check a production configuration, run `python manage.py check --deploy`
with the production environment set. Expect two warnings, both handled by the
proxy: `security.W004` (HSTS) and `security.W008` (HTTPS redirect).

### Backing up the database

The SQLite database runs in write-ahead logging (WAL) mode, so recent writes
can live in `db.sqlite3-wal` instead of the main file. Copying `db.sqlite3`
with `cp` while the app runs can produce an incomplete or corrupt backup. The
`backup_db` command uses SQLite's online backup API instead, which is safe
while the app runs:

```bash
GLIDEPATH_BACKUP_DIR=/backups python manage.py backup_db
# or: python manage.py backup_db --dest /backups
```

Each run writes `glidepath-YYYYMMDDTHHMMSSZ.sqlite3` (UTC) to the directory.
The command writes to a temporary name, runs `PRAGMA integrity_check` on the
copy, and only then renames it into place, so the directory never holds a
half-written backup. It exits non-zero on any failure. Files are created
private (mode `0600`, never briefly wider) because they contain your financial
data. A backup directory the command creates gets mode `0700`; an existing
directory keeps its mode, and the command logs a warning if it is group- or
world-writable.

Retention runs after every successful backup. It keeps the newest backup of
each of the last 14 days and of each of the last 12 months, deletes the rest,
and never deletes the file it just wrote. Set `GLIDEPATH_BACKUP_KEEP_DAILY`
and `GLIDEPATH_BACKUP_KEEP_MONTHLY` (or `--keep-daily` and `--keep-monthly`)
to change the counts. The command only touches files named like its own
backups.

| Variable | Default | Purpose |
|---|---|---|
| `GLIDEPATH_BACKUP_DIR` | none (required) | Directory for backups. |
| `GLIDEPATH_BACKUP_KEEP_DAILY` | `14` | Days to keep one backup for. |
| `GLIDEPATH_BACKUP_KEEP_MONTHLY` | `12` | Months to keep one backup for. |

#### Off-host storage

Point `GLIDEPATH_BACKUP_DIR` at a directory on another machine by mounting it
into the container. For example, mount an NFS or SMB share from your NAS on
the host (say at `/mnt/nas/glidepath-backups`), then bind-mount it:

```yaml
    volumes:
      - /mnt/nas/glidepath-backups:/backups
    environment:
      GLIDEPATH_BACKUP_DIR: /backups
```

With rootless podman, the container user must be able to write to the share
(for example, map the share's owner with `userns`/`--userns=keep-id`, or set
the share's permissions accordingly). Keep the *database* on a local disk,
not on the share: SQLite WAL locking does not work reliably over NFS or SMB.
Backups are single, self-contained files, so a network share is fine for
them. Check that the first scheduled backup appears on the share.

#### Restoring a backup

1. Stop the web container and the scheduler. Restoring over a running app is
   not safe.
2. Run the restore, pointing at the backup file:

   ```bash
   python manage.py restore_db --from /backups/glidepath-20261214T023000Z.sqlite3
   ```

   The command verifies the backup with `PRAGMA integrity_check`, saves a copy
   of the current database as `<db>.pre-restore-<time>Z`, removes stale
   `-wal`/`-shm` files, and replaces the database. It then prints the row count
   of each table. It refuses to run when the database looks in use; pass
   `--force` only when you know the app is stopped. An idle app that holds no
   open connection looks the same as a stopped app, so stopping the containers
   in step 1 is your safeguard.
3. Start the containers and sign in. Compare the row counts with what you
   expect.

To rehearse a restore without touching your real database, restore into a
scratch file, then inspect it:

```bash
python manage.py restore_db --from /backups/glidepath-20261214T023000Z.sqlite3 --to /tmp/scratch.sqlite3
GLIDEPATH_DB_PATH=/tmp/scratch.sqlite3 python manage.py migrate --check
```

The test suite runs this whole cycle (back up, restore into a fresh path,
compare row counts) in `glidepath_app/test_backup.py`.

On macOS, don't open the bind-mounted database from the host (with `sqlite3`
or a GUI tool) while the container runs. WAL relies on shared-memory locking
that doesn't work across the Docker Desktop file share. Stop the container
first, or run the backup inside the container.

For the same reason, keep `GLIDEPATH_DB_PATH` on a local disk, not on NFS or SMB.

### Scheduled jobs

`python manage.py run_scheduler` runs Glidepath's recurring jobs in a
long-running process. The container image has no cron, so run the scheduler as
a second container (a sidecar) from the same image, sharing the database
volume and the backup mount with the web container.

| Job | Default time | Runs |
|---|---|---|
| `BACKUP_DB` | `02:30` | `backup_db` |
| `CLEARSESSIONS` | `03:00` | `clearsessions` (removes expired sessions) |
| `CAPTURE_YEAR_END_VALUES` | `03:00` | `capture_year_end_values`, only on January 2 to 15. The command never overwrites an existing value, so the repeat runs only retry a failed one. |
| `REFRESH_FUND_PRICES` | `03:00` | `refresh_fund_prices` |

Times use Django's `TIME_ZONE` setting, not the container's clock: Django sets
the process time zone from it at startup. Defaults avoid the hour around
midnight, because `capture_year_end_values` picks the year from the current date. Set
`GLIDEPATH_SCHEDULE_<JOB>` to `HH:MM` (24-hour) to change a time, or to `off`
to disable a job, for example `GLIDEPATH_SCHEDULE_BACKUP_DB=01:15`.

The scheduler runs one job at a time and isolates each: a failing job logs the
exception and the other jobs and the loop keep going. If the scheduler is down
at a job's time, it doesn't catch up when it restarts; the next day's run
happens as usual. On SIGTERM (`podman stop`) it finishes the running job and
exits. Raise the stop timeout (`stop_grace_period`) if a backup of a large
database needs more than the 10-second default.

Compose sidecar (add it to your production compose file):

```yaml
  scheduler:
    image: glidepath:latest          # the same image as the web service
    command: ["python", "manage.py", "run_scheduler"]
    restart: unless-stopped
    environment:
      GLIDEPATH_DEBUG: ${GLIDEPATH_DEBUG:-}
      GLIDEPATH_SECRET_KEY: ${GLIDEPATH_SECRET_KEY:-}
      GLIDEPATH_ALLOWED_HOSTS: ${GLIDEPATH_ALLOWED_HOSTS:-}
      GLIDEPATH_DB_PATH: ${GLIDEPATH_DB_PATH:-}
      GLIDEPATH_BACKUP_DIR: /backups
      GLIDEPATH_JOB_PUSH_URL_BACKUP_DB: ${GLIDEPATH_JOB_PUSH_URL_BACKUP_DB:-}
      GLIDEPATH_JOB_PUSH_URL_REFRESH_FUND_PRICES: ${GLIDEPATH_JOB_PUSH_URL_REFRESH_FUND_PRICES:-}
    volumes:
      - glidepath-data:/data          # the same volume as the web service
      - /mnt/nas/glidepath-backups:/backups
```

#### Seeing failures

Every run logs its start, duration, and outcome (with the traceback on
failure) to the container's output, so `podman logs scheduler` shows it. For
alerts, create an Uptime Kuma "Push" monitor per job and set
`GLIDEPATH_JOB_PUSH_URL_<JOB>` (for example
`GLIDEPATH_JOB_PUSH_URL_BACKUP_DB`) to its push URL. After each run the
scheduler requests that URL with `?status=up&msg=OK` on success or
`?status=down&msg=<short error>` on failure, with a 5-second timeout. Set the
monitor's heartbeat interval to a bit over 24 hours: Kuma then alerts on a
`down` push and also when a push doesn't arrive at all (for example, when the
scheduler is not running). A failed push is logged and never stops a job. The
log omits the URL because it contains a secret token. Leave a job's variable
empty to skip pushing for it.

### OAuth2/OIDC Setup

To enable OAuth authentication:

1. Configure an identity provider (e.g., Authentik)
2. Create an OAuth2 application with:
   - Redirect URI: `https://your-domain/auth/idp/{provider-id}/oidc/callback`
   - Scopes: `openid profile email`

3. Add the provider in Glidepath Settings → Identity Providers with:
   - Authorization URL
   - Token URL
   - Client ID and Secret
   - JSON paths for extracting: identity (sub), email, name

### API Keys

Store API keys for financial data sources in Settings → API Settings:
- Alpha Vantage API Key
- Finnhub API Key
- Polygon.io API Key
- EODHD API Key

## Development

### Database Commands

```bash
# Apply migrations
docker-compose run --rm web python manage.py migrate

# Create migrations
docker-compose run --rm web python manage.py makemigrations

# Django shell
docker-compose run --rm web python manage.py shell

# View SQL for a migration
docker-compose run --rm web python manage.py sqlmigrate glidepath_app [migration_number]
```

### Common Tasks

```bash
# Restart the application
docker-compose restart

# View logs
docker-compose logs -f web

# Access the container shell
docker-compose run --rm web bash
```

## Project Structure

```
glidepath/
├── glidepath_project/       # Django project configuration
│   ├── settings.py         # Project settings
│   ├── urls.py             # URL routing
│   └── wsgi.py             # WSGI application
├── glidepath_app/          # Main application
│   ├── models.py           # Database models
│   ├── views.py            # View logic
│   ├── services.py         # Business logic
│   ├── forms.py            # Form definitions
│   ├── tests.py            # Unit tests
│   ├── middleware.py       # Authentication middleware
│   ├── templates/          # HTML templates
│   ├── static/             # Static assets
│   └── management/         # Management commands
├── scripts/                # Administration scripts
├── db.sqlite3             # SQLite database (local development)
├── docker-compose.yml     # Docker compose configuration
├── Dockerfile             # Container definition
└── manage.py              # Django management script
```

## Documentation

- See [CLAUDE.md](CLAUDE.md) for detailed technical documentation and architecture notes
- See [docs/adr/](docs/adr/README.md) for architecture decision records (ADRs): why Glidepath is built the way it is
- See [scripts/README.md](scripts/README.md) for user management scripts

## Troubleshooting

### OAuth Login Issues

If OAuth login is not working:
1. Check that the Identity Provider configuration matches your IdP settings
2. Verify the redirect URI matches exactly (protocol, domain, path)
3. Ensure `auto_provision_users` is enabled if you want automatic user creation
4. Check application logs for detailed error messages

### Database Issues

If you encounter database errors:
```bash
# Reset database (loses all data)
rm -f db.sqlite3 db.sqlite3-wal db.sqlite3-shm
docker-compose up --build
```

## Support

For issues and feature requests, please check the [documentation](CLAUDE.md) or create an issue in the repository.
