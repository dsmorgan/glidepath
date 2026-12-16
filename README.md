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
- Upload up to 10 account position CSV files at once (Fidelity positions, E-Trade, NYSaves; the source is detected from each file's contents; at most 1 MB per file and 5 MB per upload; Fidelity transaction histories are refused)
- Import NY 529 (NYSaves) holdings with a bookmarklet; see [Importing NYSaves holdings](#importing-nysaves-holdings)
- Import every Fidelity account from the Positions page with a bookmarklet (not yet tested on the real page); see [Importing Fidelity holdings with a bookmarklet](#importing-fidelity-holdings-with-a-bookmarklet)
- Track holdings with real-time pricing data
- View portfolio analysis and allocation vs. target
- Map positions to asset categories

### Fund Database
- Maintain fund library with ticker symbols and names
- Categorize funds within asset categories
- Set preference rankings for fund recommendations

### Authentication & Security
- **Django's auth framework** ([ADR-0008](docs/adr/0008-django-auth-authlib-oidc.md)): sessions, password hashing, and per-request account checks
- **OpenID Connect sign-in** through Authlib with identity providers such as Authentik, Okta, or Azure AD
  - Verified ID tokens (signature, issuer, audience, nonce, expiry) and PKCE
  - Users link a provider from Settings after confirming it's them; nothing links by email
  - Optional automatic provisioning for verified email addresses
  - Several providers at once
- **Local Authentication**: Internal user accounts with secure password hashing
- **Login throttling**: five failed attempts for one username from one address lock that pair out for 15 minutes; 50 failures for one username from any addresses within an hour lock the username on browsers it hasn't signed in from
- **Role-Based Access**: Administrator and User roles with appropriate permissions
- **Session Management**: Configurable session timeouts; a password change signs out your other sessions
- **Bookmarklet import tokens**: stored only as a hash, expire after 90 days, revocable, and each good only for one source's import (NYSaves or Fidelity)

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
| `GLIDEPATH_BASE_URL` | empty (the request's host in development) | The site's public URL, such as `https://glidepath.example.com`. Builds the OIDC redirect URI and the bookmarklet submit URL. With `GLIDEPATH_DEBUG=false`, OIDC sign-in and the Send bookmarklet stay off until you set it. |
| `GLIDEPATH_IMPORT_TOKEN_DAYS` | `90` | Days a bookmarklet import token stays valid after you create it, from 1 to 365. Changing it affects only tokens created afterward. |
| `GLIDEPATH_TRUSTED_PROXY_COUNT` | `0` | How many reverse proxies append to `X-Forwarded-For`, usually `1`. Login throttling uses the client address the outermost proxy saw. |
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
accepting any host. Links that leave the site, the bookmarklet submit URL and
the OIDC redirect URI, come from `GLIDEPATH_BASE_URL`, never from the `Host`
header; development without it falls back to the request's host.

Login throttling counts failed sign-ins per username and client IP; an IPv6
client counts as its /64. Wrong current passwords on the Settings page (link,
unlink, password change) count too, and five of them in one session sign that
session out. Separately, 50 failures for one username from any mix of
addresses within an hour lock that username until the oldest of them is an
hour old; guesses made while it's locked don't extend the lock.

That username-wide lock doesn't apply to a session that's already signed in,
or to a browser the user signed in from before. Each successful sign-in gives
the browser a `glidepath_device` cookie (signed, HttpOnly, 90 days) tied to
the user's password and provider link, so changing the password, an admin
reset, or linking or unlinking a provider voids every such cookie (the
browser that made the change gets a new one). A cookie that carries 10 failed
sign-ins within the hour stops counting. Signing out keeps the cookie: it
grants nothing without the password. A new browser can still be locked out
for the hour, and someone who keeps guessing can keep renewing that, so keep
a linked identity provider or shell access to run the reset command. The
username and address limits are checked before each guess and recorded after
it, so a burst of simultaneous guesses can pass a limit by up to the number
of requests the server handles at once (8 with the shipped gunicorn settings:
2 workers × 4 threads). The per-session and device-cookie caps reserve each
attempt first and hold exactly. Behind a
proxy, every request arrives from the proxy's address, so set
`GLIDEPATH_TRUSTED_PROXY_COUNT` to the number of proxies that append to
`X-Forwarded-For` (`1` for a single HTTPS proxy). Left at `0`, a lockout
applies to that username from every address. Never set it higher than the
real count: a client could then choose the address it is counted under. To
clear a lockout early, run `python manage.py axes_reset_username <username>`.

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
checkout (`db.sqlite3`), which `compose.prod.yml` doesn't see. Follow the
[cut-over guide](docs/operations/cutover.md) to move it over once.

For day-to-day operation, see [docs/operations/](docs/operations/): the
[release recipe](docs/operations/release.md), the
[cut-over guide](docs/operations/cutover.md), and
[monitoring](docs/operations/monitoring.md).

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

Release note (generic bookmarklet endpoint, #128, ADR-0016): run `migrate`
(migration 0042 allows one import token per source). Existing NYSaves Send
bookmarklets and tokens keep working unchanged. Fidelity has its own token,
created on the Fidelity import page; a NYSaves token doesn't work there.

Release note (bookmarklet import tokens, #104): **create a new import token
and drag the Send bookmarklet again.** Migration 0040 deletes the old import
tokens instead of carrying them over: they were stored in plaintext, so
database backups taken before this release hold them, and they must stop
working. Until you replace it, an old Send bookmarklet gets "Import token not
accepted". On the NYSaves import page (Accounts → **Use the NYSaves
bookmarklet**), enter your current password, choose
**Create token**, and drag the new **Send 529 → Glidepath** button to your
bookmarks bar. New tokens last 90 days (`GLIDEPATH_IMPORT_TOKEN_DAYS`). The
Copy as CSV bookmarklet needs no token and keeps working. From now on,
changing your password also revokes your import token. OIDC sign-in now
also refuses a provider whose client secret can't be decrypted or whose
discovery document lists a non-https endpoint.

Release note (Django auth, ADR-0008, #103): Glidepath now signs users in with
Django's auth framework and verifies OIDC ID tokens with Authlib. Migration
0039 keeps every user, password hash, role, disabled flag, and provider link
in place, and deletes all sessions, so **everyone signs in once after the
upgrade**. Before you upgrade:

- Set `GLIDEPATH_BASE_URL` and `GLIDEPATH_TRUSTED_PROXY_COUNT` in `.env` (see
  [Environment variables](#environment-variables)).
- Note each identity provider's issuer URL. The migration drops the stored
  authorization URL, token URL, and identity path; Glidepath reads endpoints
  from the issuer's discovery document instead. Providers stay off the login
  page until an admin enters the issuer in Settings → Identity Providers. The
  callback URL registered with the provider stays the same.
- Users are now matched only on the provider's `sub` claim. A user whose
  provider's old identity path was `sub` signs in as before. Anyone else, and
  anyone who used to be linked by email, signs in with a local password and
  links the provider from Settings. An admin sets a temporary password for
  users who have none.
- The logout link is now a button that sends a POST request.

Release note (time zone, ADR-0011): Glidepath now runs in `America/New_York`
with aware datetimes stored in UTC. Migration 0033 converts every stored
timestamp once, from the old naive Chicago time to UTC, and can't be run
twice. Back up the database first, stop both `web` and the scheduler, then
run `migrate`. The dev compose stack runs `migrate` on every start, so on that
setup take the backup before `up`.

If you upgrade from a release without encrypted secrets, first generate
`GLIDEPATH_ENCRYPTION_KEY` and add it to `.env` (see
[Encrypted secrets](#encrypted-secrets)). The `migrate` step below then
encrypts the stored secrets in place; without the key it refuses to run.

```bash
git pull --ff-only
GLIDEPATH_BUILD_COMMIT=$(git rev-parse --short HEAD) podman compose -f compose.prod.yml build

# Stop the app and the scheduler, then back up the database before migrating.
podman compose -f compose.prod.yml stop web scheduler
podman compose -f compose.prod.yml run --rm web python manage.py backup_db --dest /data/pre-upgrade
podman compose -f compose.prod.yml run --rm web python manage.py migrate

# --force-recreate starts the new image, not the old one.
podman compose -f compose.prod.yml up -d --force-recreate
curl -H 'Host: glidepath.example.com' http://127.0.0.1:8000/healthz
```

The [release recipe](docs/operations/release.md) adds tagging, version checks,
and what to do when `migrate` fails.

`backup_db` fails with an error when `/data/db.sqlite3` doesn't exist, instead
of backing up a new, empty database, and it checks the copy before keeping it
(see [Backing up the database](#backing-up-the-database)). The copy lands in
`/data/pre-upgrade` on the volume, so you can restore it with `restore_db` if a
migration goes wrong. It doesn't replace off-host backups. Retention keeps the
newest copy of each of the last 14 days and 12 months in that directory.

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
with `cp` while the app runs can produce an incomplete or corrupt backup. The
`backup_db` command uses SQLite's online backup API instead, which is safe
while the app runs:

```bash
GLIDEPATH_BACKUP_DIR=/backups python manage.py backup_db
# or: python manage.py backup_db --dest /backups
```

Each run writes `glidepath-YYYYMMDDTHHMMSSZ.sqlite3` (UTC) to the directory.
The command takes the snapshot into a `.staging` file next to the database
and runs `PRAGMA integrity_check` on it there. It then copies the bytes to a
temporary `.partial` name in the backup directory, flushes them to disk, reads
them back to compare size and SHA-256, and only then renames the file into
place and deletes the staging file. SQLite never opens a file in the backup
directory, because SQLite locking can fail on network shares, and the
directory never holds a half-written backup under a backup's name. The staging
file needs as much free space next to the database as the database itself. It exits
non-zero on any failure, including a missing database file: the error names
the path it looked for and `GLIDEPATH_DB_PATH`. Files are created private (mode
`0600`, never briefly wider) because they contain your financial data. A backup
directory the command creates gets mode `0700`; an existing directory keeps its
mode, and the command logs a warning if it is group- or world-writable.

If a backup run is killed (for example, by its time limit), its `.partial` or
`.staging` file stays behind. Each one is a full copy of your data, so the next
run deletes any `.partial` files in the backup directory and `.staging` files
next to the database that are older than an hour, and logs each one.

Retention runs after every successful backup. It keeps the newest backup of
each of the last 14 days and of each of the last 12 months, deletes the rest,
and never deletes the file it just wrote. Set `GLIDEPATH_BACKUP_KEEP_DAILY`
and `GLIDEPATH_BACKUP_KEEP_MONTHLY` (or `--keep-daily` and `--keep-monthly`)
to change the counts. The daily count must be at least 1 and the monthly count
at least 0; the command refuses other values before it writes anything. It only
touches files named like its own backups.

| Variable | Default | Purpose |
|---|---|---|
| `GLIDEPATH_BACKUP_DIR` | none (required) | Directory for backups. |
| `GLIDEPATH_BACKUP_KEEP_DAILY` | `14` | Days to keep one backup for (1 or more). |
| `GLIDEPATH_BACKUP_KEEP_MONTHLY` | `12` | Months to keep one backup for (0 or more). |

#### Off-host storage

Point `GLIDEPATH_BACKUP_DIR` at a directory on another machine: mount an NFS or
SMB share from your NAS on the host (say at `/mnt/nas/glidepath-backups`),
then bind-mount it into the scheduler container by setting this in `.env`
(`compose.prod.yml` mounts it at `/backups`, where the scheduler writes):

```bash
GLIDEPATH_BACKUP_MOUNT=/mnt/nas/glidepath-backups
```

Then recreate the scheduler:
`podman compose -f compose.prod.yml up -d --force-recreate scheduler`.

If the directory is local to the host (not a network share) and SELinux is
enforcing, the compose file doesn't relabel it. Label it once, in a way that
survives a full relabel, and hand it to the container user (UID 10001):

```bash
sudo mkdir -p /srv/glidepath-backups
sudo chown "$USER": /srv/glidepath-backups
sudo semanage fcontext -a -t container_file_t '/srv/glidepath-backups(/.*)?'
sudo restorecon -R /srv/glidepath-backups
podman unshare chown -R 10001:10001 /srv/glidepath-backups
```

With Docker or rootful Podman, use `sudo chown -R 10001:10001` on the folder
instead of the last two `chown` lines.

Keep the *database* on a local disk, not on the share: SQLite WAL locking does
not work reliably over NFS or SMB. Backups are single, self-contained files, so
a network share is fine for them.

The production image runs as UID 10001 (group 10001), and that user must be
able to write to the share.

- **Docker, or rootful Podman:** container UID 10001 is host UID 10001. Make
  the share writable by UID 10001.
- **Rootless Podman:** container UIDs map to your user's subordinate UIDs, so
  container UID 10001 is some other UID on the host. Find it:

  ```bash
  podman unshare cat /proc/self/uid_map
  ```

  The output looks like this:

  ```text
           0       1000          1
           1     100000      65536
  ```

  The second line maps container UID 1 to host UID 100000, so container UID
  10001 is host UID 100000 + 10001 - 1 = 110000. Work out the group the same
  way from `podman unshare cat /proc/self/gid_map`. Make the share writable by
  that host UID.

How you grant that depends on the share:

- **SMB (CIFS):** the mount options decide the owner the client presents. Mount
  with `uid=` and `gid=` set to the UID and GID from above, and private modes:

  ```text
  //nas.example.com/glidepath-backups  /mnt/nas/glidepath-backups  cifs  credentials=/etc/glidepath-backups.cred,uid=110000,gid=110000,file_mode=0600,dir_mode=0700,_netdev  0  0
  ```

- **NFS:** with `sec=sys`, the server checks the numeric UID of each write. On
  the NAS, make the export's directory owned by that numeric UID and GID
  (for example `110000:110000`, mode `0700`). This works with `root_squash`,
  because the container's writes arrive as UID 110000, not as root. Mount it
  `soft` with a timeout, so an unreachable NAS fails the backup with an I/O
  error instead of hanging it:

  ```text
  nas.example.com:/volume1/glidepath-backups  /mnt/nas/glidepath-backups  nfs  soft,timeo=150,retrans=3,_netdev  0  0
  ```

  `timeo` is in tenths of a second. Over TCP, each retry waits longer than the
  one before (15, 30, 45, then 60 seconds), so a stalled write fails after
  about 150 seconds. Each job also has a time limit, but a process stuck in a
  `hard`-mounted NFS call can ignore even a kill signal. While it is stuck,
  the backup's read transaction stays open, so the live database's `-wal` file
  keeps growing until the process ends.

Don't use `--userns=keep-id` for this: it maps your host user to its own UID
inside the container, not to 10001, and changes how the other container UIDs
map, so the scheduler's UID 10001 would no longer own the files on the shared
`glidepath-data` volume. Don't use the `U` volume option on
a network share either: it changes the owner of the files, which NFS with
`root_squash` and SMB mounts refuse.

On hosts with SELinux enforcing (Fedora, RHEL), containers can't use NFS or SMB
mounts by default, and `:Z` can't relabel a network share. Either turn on the
boolean for the share type, or mount the share with a container label. Verify
on your host: names and defaults vary between policy versions.

```bash
sudo setsebool -P virt_use_nfs 1     # NFS
sudo setsebool -P virt_use_samba 1   # SMB
# or add this mount option instead:
#   context="system_u:object_r:container_file_t:s0"
```

After setting it up, check that the first scheduled backup appears on the
share, or run one by hand:
`podman compose -f compose.prod.yml run --rm scheduler python manage.py backup_db`.

#### Restoring a backup

The steps use the production compose file, `compose.prod.yml`, and its
`scheduler` service (see [Scheduled jobs](#scheduled-jobs)). Run restore
commands through the `scheduler` service: it has the `/backups` mount, and
`web` doesn't.

1. Stop the web container and the scheduler. `restore_db` can detect an app
   that holds the database open in a transaction, but not one that is running
   and idle, so stopping both containers is your safeguard.

   ```bash
   podman compose -f compose.prod.yml stop web scheduler
   ```

2. Restore the backup file:

   ```bash
   podman compose -f compose.prod.yml run --rm scheduler \
     python manage.py restore_db --from /backups/glidepath-20261214T023000Z.sqlite3
   ```

   The command copies the backup next to the database and verifies that copy
   with `PRAGMA integrity_check` (SQLite never opens the file on the share).
   Next it saves the current database as `<db>.pre-restore-<time>Z`, removes
   stale `-wal`/`-shm` files, replaces the database, and prints the row count
   of each table. It refuses to run when the database looks in use; pass
   `--force` only when you know both containers are stopped.

   A restore briefly needs free space on the data volume of about 4 times the
   database size: the verified copy of the backup, the staged database, and
   the saved current database (a raw copy and a consistent one) all sit next
   to the database for a moment. A backup run that was killed can also leave
   a `.staging` file there, a full copy of the database, until the next backup
   run deletes it.

   If the current database is corrupt, `restore_db` can't check whether it is
   in use, so it asks for `--force`. (When the database or its directory isn't
   writable by the user running the command, `restore_db` says so instead and
   stops, even with `--force`.) With `--force`, it keeps the corrupt
   file's raw bytes, and any `-wal`/`-shm` files beside it, under the
   `.pre-restore-<time>Z` name (with `-wal`/`-shm` added), then restores.

3. Apply migrations. A backup from an older release has an older schema, and
   the web container doesn't migrate on start. On a current backup this does
   nothing.

   ```bash
   podman compose -f compose.prod.yml run --rm scheduler python manage.py migrate
   ```

4. Start the containers, sign in, and compare the row counts with what you
   expect:

   ```bash
   podman compose -f compose.prod.yml up -d --force-recreate
   ```

Outside containers, run the same `python manage.py` commands directly.

To rehearse a restore without touching your real database, restore into a
scratch file and check it. Both commands run in one container, because `/tmp`
doesn't survive `run --rm`. You don't need to stop the app for this.

```bash
podman compose -f compose.prod.yml run --rm scheduler sh -c '
  python manage.py restore_db --from /backups/glidepath-20261214T023000Z.sqlite3 --to /tmp/scratch.sqlite3 &&
  GLIDEPATH_DB_PATH=/tmp/scratch.sqlite3 python manage.py migrate --check'
```

`migrate --check` exits non-zero when the backup predates a migration in the
running release. For an older backup that's expected: it means a real restore
needs step 3.

The test suite runs this whole cycle (back up, restore into a fresh path,
compare row counts) in `glidepath_app/test_backup.py`, along with restores over
corrupt databases.

On macOS, don't open the bind-mounted database from the host (with `sqlite3`
or a GUI tool) while the container runs. WAL relies on shared-memory locking
that doesn't work across the Docker Desktop file share. Stop the container
first, or run the backup inside the container.

For the same reason, keep `GLIDEPATH_DB_PATH` on a local disk, not on NFS or SMB.

### Scheduled jobs

`python manage.py run_scheduler` runs Glidepath's recurring jobs in a
long-running process. The container image has no cron, so run the scheduler as
a second container (a sidecar, the `scheduler` service in `compose.prod.yml`) from the same image, sharing the database
volume with the web container and adding the backup mount.

| Job | Default time | Time limit | Runs |
|---|---|---|---|
| `BACKUP_DB` | `02:30` | 1800 s | `backup_db` |
| `CLEARSESSIONS` | `03:00` | 600 s | `clearsessions` (removes expired sessions) |
| `CAPTURE_YEAR_END_VALUES` | `03:00` | 600 s | `capture_year_end_values`, only on January 8 to 21 (see below) |
| `REFRESH_FUND_PRICES` | `03:00` | 900 s | `refresh_fund_prices` |

`capture_year_end_values` records last year's December 31 value for each
account. Uploads are position exports valued on the day you upload them, not
statements, so it uses the upload closest to midnight on January 1: the
newest one on or before December 31, or the earliest January one if that is
closer (or the only one). If that upload has no usable value for the account
(blank, zero, negative, or unparseable), it tries the next-closest one, and
reports an account with none as "no usable value"; each upload it passes over
for a total of zero or less gets a log line (masked account, upload id) and a
count in the summary. Next to each account value it records one value per
holding from the same upload (not pending activity, blank symbols, or
holdings of zero or less), so a portfolio that holds part of an account gets
that part's history (ADR-0015). It never overwrites a value it already
recorded.

After upgrading to the release with ADR-0015, run
`python manage.py capture_year_end_values --year 2025 --holdings-only` once
(in the scheduler container) to add 2025 holding values from uploads within 7
days of that year end. It changes no account value and records nothing for
accounts without one. For older years, a portfolio that holds part of an
account uses the account value, marked approximate, when nothing shows what
the account held that year; when a year-end upload shows other holdings it
shows no value and flags the year. Enter holding values (account number and
symbol together) on the History page or by CSV to fill those in.

- **January 8 to 20:** an account whose best upload is more than 7 days from
  the year end is skipped, with a log line saying it is waiting for a closer
  upload. Upload your positions in the first week of January and the next run
  records them.
- **January 21, the last run:** records the best available upload, however far
  from the year end. Running the command by hand with `--final` or `--year`
  does the same.

Whenever a run records a value more than 7 days from the year end, it logs a
warning naming each account (account numbers masked to their last 4
characters) and exits non-zero with only a count, so the job's push reports
`down` without any account details. Check that value
on the History page and correct it if needed.

You can also capture from the History page: **Capture year-end values from
uploads** (or the January banner on Home and History) shows, per account,
which upload it would use, its distance from Dec 31, the value and holding
values, and why it would skip the rest. Nothing is recorded until you
confirm, and the confirm refuses if anything changed since the preview (a
new upload, another capture). It follows the same rules as the scheduled
run; until January 21 a waiting account, and at any time an account left out
of a newer export, is recorded only when you tick **Record anyway** for it.
Before January 8, when the scheduled capture starts, every account needs
that tick: an export you upload in the first week of January may be closer
to Dec 31, and a recorded value is never replaced. You can also pick any
earlier year with an upload in that year or the following January; those
take the best available upload, however far from Dec 31, with a warning on
each value more than 7 days away.

`refresh_fund_prices` fails for a provider when the provider has active funds
and the scrape updated none of them, which usually means the price page
changed.

A refreshed 529 unit price newer than your last import revalues those
holdings (units × price) everywhere Glidepath shows a current value, and each
value shows the date of the price behind it (ADR-0014). A price with no
date, dated after today, or more than 25% away from the imported price
doesn't revalue anything; the last two show a warning. If a price really
moved more than 25%, an admin accepts it under "Price changes to accept" on
the Virtual Funds page; the refresh messages and the nightly job's output name
the funds that wait. An admin can revoke an accepted price under "Accepted
prices" on the same page. Brokerage holdings keep the values from their last
export.

Job times follow Django's `TIME_ZONE` setting, which is `America/New_York`
(ADR-0011), not the container's clock. Defaults avoid the hour
around midnight, because `capture_year_end_values` picks the year from the
current date. Set `GLIDEPATH_SCHEDULE_<JOB>` to `HH:MM` (24-hour) to change a
time, or to `off` to disable a job, for example
`GLIDEPATH_SCHEDULE_BACKUP_DB=01:15`. Set
`GLIDEPATH_JOB_TIMEOUT_<JOB>` to a number of seconds to change a time limit.

The scheduler runs one job at a time, each as its own
`python manage.py <command>` process. A job that fails, crashes, or runs past
its time limit (for example, on a hung network mount) doesn't stop the others:
the scheduler kills it if needed, logs the failure, sends a `down` push, and
moves on. If the scheduler is down at a job's time, it doesn't catch up when it
restarts; the next day's run happens as usual.

On SIGTERM (`podman compose stop`), the scheduler lets a running job finish:
it waits up to 45 seconds, kills the job if it is still running, and exits. It
doesn't pass the signal on, because a management command has no SIGTERM
handler and would stop at once (for a backup, leaving a `.partial` file and a
`down` push). `podman stop` signals only the scheduler, not its job. The
container runtime must wait longer than that before it kills the scheduler (its
default is 10 seconds). `compose.prod.yml` sets `stop_grace_period: 60s`.
Docker Compose applies it to the container. podman-compose applies it only to
`podman compose stop` and `down`, not to the container itself, so a plain
`podman stop`, a container restart, or a reboot still kills a running backup
after 10 seconds. On Podman, stop the stack with `podman compose stop` or with
the systemd unit in [the cut-over guide](docs/operations/cutover.md), which
passes `-t 60`. A killed backup leaves a `.partial` file that the next run
deletes.

`compose.prod.yml` already defines the sidecar as the `scheduler` service. It
uses the image the `web` service builds and the same `glidepath-data` volume
(named `glidepath-prod_glidepath-data` on the host), so build first. It takes
the settings it needs from `.env` (including `GLIDEPATH_SCHEDULE_<JOB>`,
`GLIDEPATH_JOB_TIMEOUT_<JOB>`, and `GLIDEPATH_JOB_PUSH_URL_<JOB>` for the four
jobs), publishes no port, and sets `stop_grace_period` to `60s`. It writes backups to `/backups`, which is the `glidepath-backups`
volume on this host's disk unless you set `GLIDEPATH_BACKUP_MOUNT` in `.env` to
a host directory, such as a mounted network share (see
[Off-host storage](#off-host-storage)).

Start both containers and watch the scheduler's log:

```bash
podman compose -f compose.prod.yml up -d --force-recreate
podman compose -f compose.prod.yml logs scheduler
```

#### Seeing failures

Every run logs its start, duration, and outcome (with the job's output and
error output) to the container's log. The scheduler and the jobs it runs
write internal IDs (user id, upload id) to logs, job output, and push
messages, never usernames, email addresses, names, account numbers, or
filenames; sign-in logs carry user and provider ids only. For alerts, create an Uptime Kuma "Push" monitor per job and set
`GLIDEPATH_JOB_PUSH_URL_<JOB>` (for example `GLIDEPATH_JOB_PUSH_URL_BACKUP_DB`)
to its push URL. You can paste the URL as
Kuma shows it, with `?status=up&msg=OK&ping=`: after each run the scheduler
sets `status` to `up` or `down` and `msg` to `OK` or a fixed category
(`failed`, `timeout`, `stopped`, `signal`, or `start failed`), followed by the exception
class name when there is one, for example `failed (CommandError)`. The message
never includes exception text or job output; read the container log for
those. The scheduler replaces the `status` and `msg` values in the URL and
keeps the other parameters. Each push has a
5-second timeout. Set the monitor's heartbeat interval to a bit over 24 hours:
Kuma then alerts on a `down` push and also when a push doesn't arrive at all
(for example, when the scheduler isn't running). A failed push is logged and
never stops a job. The log omits the URL because it contains a secret token.
Leave a job's variable empty to skip pushing for it.

### OAuth2/OIDC Setup

Glidepath signs users in with OpenID Connect through Authlib
([ADR-0008](docs/adr/0008-django-auth-authlib-oidc.md)). It reads the
provider's endpoints and signing keys from its discovery document, uses PKCE,
and checks the ID token's signature, issuer, audience, nonce, and expiry.

1. Set `GLIDEPATH_BASE_URL`. The redirect URI is built from it.
2. In Glidepath, add the provider in Settings → Identity Providers with its
   issuer URL, client ID and secret, scopes (`openid email profile`), and the
   claims that hold the email and name (usually `email` and `name`).
3. Copy the callback URL the provider page shows, for example
   `https://glidepath.example.com/auth/idp/<provider-id>/oidc/callback`, and
   register it with your identity provider (for example, an Authentik OAuth2
   provider).

How sign-in finds the account:

- Glidepath matches a user on the provider plus the ID token's `sub` claim.
- To use a provider with an existing account, sign in with your password,
  then on the Settings page enter your current password and choose **Link**.
  Users without a local password must have signed in within the last 10
  minutes. Glidepath never links an account by email, admins included. Keep
  at least one admin with a local password in case the provider is down.
- Settings shows the linked provider. Linking another provider replaces the
  link, and **Unlink** removes it; both ask for your current password. Users
  who sign in only through the provider can't unlink it.
- With **Auto Provision Users** on, a person with no account gets a regular
  user, if the provider says the email is verified and no account uses it.
- Admins can remove a link on the user's edit page.

Every failed sign-in shows the same message. The container log records the
reason with user and provider ids only.

Glidepath sends the client secret only over https: sign-in fails if the
issuer or the discovery document's authorization, token, JWKS, or userinfo
endpoint is plain http, or if any request to the provider redirects to an
http URL (both allowed with `GLIDEPATH_DEBUG=true`, for a local test
provider). It also fails, instead of sending an empty secret, when the stored
client secret can't be decrypted with `GLIDEPATH_ENCRYPTION_KEY`.

### Importing NYSaves holdings

NYSaves has no export, so the NYSaves import page (Accounts → **Use the NYSaves
bookmarklet**) offers
two bookmarklets that read holdings from the NYSaves account page in your
browser:

- **Send 529 → Glidepath** posts the holdings straight to Glidepath. It needs
  `GLIDEPATH_BASE_URL` on https and an import token.
- **Copy 529 as CSV** copies a CSV to your clipboard to upload on the Accounts
  page. It needs no token and works with a local Glidepath.

If the page shows no account number (NYSaves changed its layout, or you're not
on an account's holdings view), both bookmarklets stop with a message, and
Glidepath refuses the import. Send bookmarklets you dragged earlier lack that
check, but Glidepath still refuses their import, so you don't need to drag them
again. A NYSaves CSV upload with a blank Account Number on any row is refused
as a whole.

The import token lets the Send bookmarklet import holdings into one account,
and do nothing else:

- To create one, enter your current password (or, without a local password,
  sign in again within the last 10 minutes) and choose **Create token**. The
  page then shows the Send bookmarklet with the token inside; drag it to your
  bookmarks bar right away. Glidepath stores only a SHA-256 hash of the token
  and can't show it again.
- A token expires `GLIDEPATH_IMPORT_TOKEN_DAYS` (default 90) days after you
  create it. The page shows when it expires, warns during the last 14 days,
  and shows when it was last used.
- **Replace token** creates a new one and retires the old bookmarklet.
  **Revoke token** stops it at once, without a password.
- An admin working as another user (the user selector) creates that user's
  token with the admin's own password, and imports land in that user's
  account. That token stops working if the admin is demoted, disabled, or
  deleted.
- Changing your password revokes your token, and so does an admin resetting
  it (in the user form, with `manage_user`, or with `manage.py
  changepassword`). For an admin, it also revokes
  the tokens they created for other users.
- A disabled user's token stops working. Logs record token and user ids,
  never the token.

### Importing Fidelity holdings with a bookmarklet

The Fidelity import page (Accounts → **Fidelity**, at `/import/fidelity/`)
offers a **Send Fidelity → Glidepath** bookmarklet. On Fidelity's Positions
page for all accounts, it reads each account's positions, shows the accounts
and position counts it found, and after you choose **OK** sends them in one
import. Each account's positions become its current holdings, valued as of
the import; sending again the same day replaces that import. When your
latest Fidelity CSV upload has accounts the page didn't include, the
confirmation lists their last 4 digits; those accounts keep their earlier
holdings. Glidepath refuses the whole import when an account number already
belongs to another institution in your Glidepath data, so check that you're
on the right site.

It needs its own import token, created on the Fidelity page the same way as
the NYSaves one; a token works only for the source it was created for.

**It hasn't been tested on Fidelity's real page yet.** It looks for a table
with Symbol, Quantity and Current Value columns and rows naming each account
number, and it sends nothing when it can't find them. It then offers to copy
a page outline (the column names and the shape of the first rows, with every
letter and digit replaced) that helps fix it. Until it works, download
Fidelity's positions CSV and upload it on the Accounts page.

To change a bookmarklet, edit `glidepath_app/static/bookmarklets/<name>.js`,
run `python manage.py build_bookmarklets`, and commit both the source and
`built/<name>.txt`; the tests fail when they don't match.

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
│   ├── auth.py             # Sign-in helpers (throttling, base URL)
│   ├── oidc.py             # OIDC sign-in and account linking (Authlib)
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
- See [docs/operations/](docs/operations/release.md) for the release recipe, the cut-over from `docker-compose.yml`, and monitoring
- See [scripts/README.md](scripts/README.md) for user management scripts

## Troubleshooting

### OAuth Login Issues

If OIDC sign-in is not working:
1. Check that `GLIDEPATH_BASE_URL` is set and that the callback URL registered
   with the provider matches it exactly (scheme, host, and path, with no
   trailing slash)
2. Check that the issuer URL matches the `issuer` in the provider's
   `/.well-known/openid-configuration` document exactly
3. Read the container log: each failure names the reason, such as "the email
   belongs to an existing account" (link it from Settings) or "the email is
   not verified"
4. Ensure `auto_provision_users` is enabled if you want automatic user creation

If a local sign-in keeps failing with the right password, the account may be
locked out: after five failures from one address (wait 15 minutes), or after
50 from any addresses within an hour (wait up to an hour, or sign in from a
browser you've used before). Or run
`python manage.py axes_reset_username <username>`.

### Database Issues

If you encounter database errors:
```bash
# Reset database (loses all data)
rm -f db.sqlite3 db.sqlite3-wal db.sqlite3-shm
docker-compose up --build --force-recreate
```

## Support

For issues and feature requests, please check the [documentation](CLAUDE.md) or create an issue in the repository.
