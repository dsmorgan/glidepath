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
- **Frontend**: HTML with Tailwind CSS (compiled by `scripts/build_css.sh`) and vendored HTMX; no third-party assets load at runtime
- **Authentication**: OAuth2/OIDC or local authentication
- **Deployment**: Docker/Podman. `docker-compose.yml` for development, `compose.prod.yml` (gunicorn, non-root) for production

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
   docker-compose up --build --force-recreate
   ```

   The application will be available at `http://localhost:8000/`

   Keep `--force-recreate` whenever you rebuild. podman-compose recreates a
   container only when the compose file changes, so without it a rebuilt image
   doesn't replace the running container.

   This is the development setup: it mounts your checkout into the container
   and applies database migrations automatically on every start. For a
   production deployment, see [Running in production](#running-in-production).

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
| `GLIDEPATH_DEBUG` | `true` (`false` in `compose.prod.yml`) | Set `false` in production. Makes the secret key, encryption key, and allowed hosts required and marks cookies Secure. |
| `GLIDEPATH_SECRET_KEY` | dev-only key | Django secret key. Required when `GLIDEPATH_DEBUG=false`. |
| `GLIDEPATH_ENCRYPTION_KEY` | public dev-only key | Encrypts stored secrets in the database. Required when `GLIDEPATH_DEBUG=false`. See [Encrypted secrets](#encrypted-secrets). |
| `GLIDEPATH_ALLOWED_HOSTS` | `localhost,127.0.0.1,[::1]` in development | Comma-separated host names or IPs the app answers to. Required when `GLIDEPATH_DEBUG=false`. |
| `GLIDEPATH_CSRF_TRUSTED_ORIGINS` | empty | Comma-separated origins, such as `https://glidepath.example.com`. |
| `GLIDEPATH_DB_PATH` | `db.sqlite3` in the source tree | SQLite file. `compose.prod.yml` fixes it at `/data/db.sqlite3` on a named volume and ignores the `.env` value. |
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

### Encrypted secrets

Glidepath encrypts the secrets it stores, the OIDC client secrets and the
market-data API keys, with `GLIDEPATH_ENCRYPTION_KEY`, so a copy of the
database file alone yields no usable credentials. The settings pages never
show a stored secret again: they show whether one is set, and you can replace
it or (for API keys) clear it.

Generate a key and add it to `.env`:

```bash
python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
```

- **Production requires it.** With `GLIDEPATH_DEBUG=false`, the app (and
  `manage.py migrate`) refuses to start without a valid key.
- **Development doesn't.** Without a key, the app encrypts with a public
  development key, stores those values with an `enc-dev:` prefix, logs a
  warning, and shows a red "Development encryption key in use" banner on the
  Settings page. That protects nothing. Compose runs in development mode when
  `GLIDEPATH_DEBUG` is unset, so set a real key before you store real
  credentials.
- **Moving off the development key.** Once you set `GLIDEPATH_ENCRYPTION_KEY`,
  `enc-dev:` values read as "Unreadable" until you run
  `python manage.py reencrypt_secrets --from-development-key`, which moves
  them to the real key. The Settings banner stays up until you do.
- **Store the key apart from database backups.** A backup is useful only
  together with the key, and the key must not travel with the backup.
- **If you lose the key**, the stored secrets can't be recovered. Set a new
  key, then enter the client secrets and API keys again in Settings. The
  settings pages mark secrets the current key can't decrypt as "Unreadable".
- **To rotate the key**, put the new key first and the old one after it,
  comma-separated (`GLIDEPATH_ENCRYPTION_KEY=new,old`), and restart. Run
  `python manage.py reencrypt_secrets` to re-encrypt everything with the new
  key, then remove the old key and restart again. The command changes nothing
  if any value can't be decrypted.
- **`dumpdata` and `loaddata`** carry the stored ciphertext, never plaintext.
  A dump is usable only with the same key.

Upgrading from a release without encryption: set `GLIDEPATH_ENCRYPTION_KEY`
first. Migration `0032_encrypt_existing_secrets` encrypts the existing
plaintext values in place when `migrate` runs: on start with
`docker-compose.yml`, or in the upgrade steps with `compose.prod.yml` (see
[Running in production](#running-in-production)).

### Running in production

`compose.prod.yml` runs the production image: the `prod` stage of the
`Dockerfile`. Compared with the development setup, it:

- Runs gunicorn (2 worker processes with 4 threads each, sized for SQLite; see
  `gunicorn.conf.py`) as the non-root user `glidepath` (UID 10001).
- Carries the code and the collected, compressed static files in the image. It
  mounts no source.
- Keeps the database at `/data/db.sqlite3` on the named volume
  `glidepath-prod_glidepath-data`.
- Never runs migrations on start. You run them as a release step, after a
  backup.
- Reads the same `.env` file, and treats an unset `GLIDEPATH_DEBUG` as `false`.

`compose.prod.yml` runs as its own compose project, `glidepath-prod`, so its
commands never touch a container that `docker-compose.yml` started. Both
publish port 8000, so you can't run both at once: starting one while the other
runs fails with a port conflict.

> **Warning:** podman-compose before 1.0.6 ignores the project name. With an
> older version, `compose.prod.yml` takes over the development stack's `web`
> container and replaces it with one on an empty database volume, and
> `/healthz` still reports `ok` once you migrate. Run `podman compose version`
> and upgrade podman-compose before you use `compose.prod.yml`.

An existing deployment that runs `docker-compose.yml` keeps its database in the
checkout (`db.sqlite3`), which `compose.prod.yml` doesn't see. Moving an
existing deployment over needs its own steps, which aren't covered here.

The examples use `podman compose`; `docker compose` works the same way. Always
start with `up -d --force-recreate`: podman-compose recreates a container only
when the compose file changes, so a plain `up -d` after a build keeps running
the old image.

#### First start

1. Fill in `.env` as described in [Environment variables](#environment-variables),
   including `GLIDEPATH_ENCRYPTION_KEY`. Generate the key (see
   [Encrypted secrets](#encrypted-secrets)) and store a copy apart from your
   database backups:

   ```bash
   python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
   ```

   Without it, `migrate` and the app refuse to start.
2. Build the image. `GLIDEPATH_BUILD_COMMIT` records the commit in the image,
   so the app can show what it runs:

   ```bash
   GLIDEPATH_BUILD_COMMIT=$(git rev-parse --short HEAD) podman compose -f compose.prod.yml build
   ```

3. Create the database schema and your first administrator:

   ```bash
   podman compose -f compose.prod.yml run --rm web python manage.py migrate
   podman compose -f compose.prod.yml run --rm web python manage.py manage_user \
     --username admin --email admin@example.com --role admin
   ```

4. Start the app and check that it answers. Use a host name from
   `GLIDEPATH_ALLOWED_HOSTS`; any other `Host` header gets HTTP 400:

   ```bash
   podman compose -f compose.prod.yml up -d --force-recreate
   curl -H 'Host: glidepath.example.com' http://127.0.0.1:8000/healthz
   ```

   `/healthz` needs no login and returns `ok` with HTTP 200 when the app can
   read its database. It returns HTTP 503 when it can't, including before the
   first `migrate`. Point an uptime monitor at it through the proxy:
   `https://glidepath.example.com/healthz`.

#### Upgrade

If you upgrade from a release without encrypted secrets, first generate
`GLIDEPATH_ENCRYPTION_KEY` and add it to `.env` (see
[Encrypted secrets](#encrypted-secrets)). The `migrate` step below then
encrypts the stored secrets in place; without the key it refuses to run.

```bash
git pull
GLIDEPATH_BUILD_COMMIT=$(git rev-parse --short HEAD) podman compose -f compose.prod.yml build

# Stop the app, then back up the database before migrating.
podman compose -f compose.prod.yml stop web
podman compose -f compose.prod.yml run --rm web python -c \
  "import sqlite3, time; sqlite3.connect('file:/data/db.sqlite3?mode=ro', uri=True).backup(sqlite3.connect(time.strftime('/data/pre-upgrade-%Y%m%d-%H%M%S.sqlite3')))"
podman compose -f compose.prod.yml run --rm web python manage.py migrate

# --force-recreate starts the new image, not the old one.
podman compose -f compose.prod.yml up -d --force-recreate
curl -H 'Host: glidepath.example.com' http://127.0.0.1:8000/healthz
```

The backup opens the database read-only (`mode=ro`), so a wrong path fails
with an error instead of backing up a new, empty database. The copy lands next
to the database on the volume, so you can restore it if a migration goes
wrong. It doesn't replace off-host backups, and the copies accumulate: one per
upgrade. Delete old ones by hand for now.

#### Database volume

A new named volume takes the ownership of `/data` in the image, so the non-root
`glidepath` user can write to it. That holds under Docker and under rootless
Podman, and Podman applies the SELinux label to named volumes itself. You don't
need `:Z` or `U` options.

If you replace the named volume with a host directory, the container user
needs write access to it. With Podman, mount it as
`/srv/glidepath:/data:Z,U`: `Z` relabels it for SELinux and `U` changes its
owner to the container user. With Docker, run `chown 10001:10001` on the
directory.

#### Tuning gunicorn

Override any setting in `gunicorn.conf.py` without a rebuild through
`GUNICORN_CMD_ARGS`, for example `GUNICORN_CMD_ARGS="--workers 1 --threads 8"`.
Add it under `environment:` in `compose.prod.yml`. Keep the total number of
concurrent requests small: SQLite allows only one writer at a time.

### Backing up the database

The SQLite database runs in write-ahead logging (WAL) mode, so recent writes
can live in `db.sqlite3-wal` instead of the main file. Copying `db.sqlite3`
with `cp` while the app runs can produce an incomplete or corrupt backup. Use
SQLite's online backup instead, which is safe while the app runs:

```bash
sqlite3 db.sqlite3 ".backup /path/to/backup.sqlite3"
```

On macOS, don't open the bind-mounted database from the host (with `sqlite3`
or a GUI tool) while the container runs. WAL relies on shared-memory locking
that doesn't work across the Docker Desktop file share. Stop the container
first, or run the backup inside the container (the image has Python but not
the `sqlite3` command):

```bash
docker-compose exec web python -c "import sqlite3; sqlite3.connect('db.sqlite3').backup(sqlite3.connect('backup.sqlite3'))"
```

For the same reason, keep `GLIDEPATH_DB_PATH` on a local disk, not on NFS or SMB.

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

Store API keys for financial data sources in Settings → API Settings (stored
encrypted; see [Encrypted secrets](#encrypted-secrets)):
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
├── docker-compose.yml     # Development compose file (source mounted, auto-migrate)
├── compose.prod.yml       # Production compose file (prod image, named volume)
├── Dockerfile             # Image stages: build, dev, prod
├── gunicorn.conf.py       # gunicorn settings for the prod image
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
docker-compose up --build --force-recreate
```

## Support

For issues and feature requests, please check the [documentation](CLAUDE.md) or create an issue in the repository.
