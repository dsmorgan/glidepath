# Cut over from `docker-compose.yml` to `compose.prod.yml`

Do this once, if your host runs the development stack (`docker-compose.yml`:
the dev image, your checkout bind-mounted at `/app`, the SQLite database in the
checkout). It moves your data into the production stack's volume
(`glidepath-prod_glidepath-data`) and keeps the published port, so your HTTPS
reverse proxy target doesn't change. Expect a few minutes of downtime.

The commands use `podman compose` on rootless Podman; `docker compose` works the
same way, except that you skip the `podman unshare` steps. Run everything from
the checkout directory.

## Before you start

- Your `.env` already has `GLIDEPATH_DEBUG=false`, `GLIDEPATH_SECRET_KEY`,
  `GLIDEPATH_ALLOWED_HOSTS`, `GLIDEPATH_CSRF_TRUSTED_ORIGINS`,
  `GLIDEPATH_ENCRYPTION_KEY`, and your `GLIDEPATH_BIND` value. The production
  stack reads the same file, so leave it as it is. Keep the same
  `GLIDEPATH_ENCRYPTION_KEY`: the database holds secrets encrypted with it.
- `.env` doesn't set `GLIDEPATH_DB_PATH`. If it does, the database is not at
  `db.sqlite3` in the checkout: use that path in step 3 instead.
- `podman compose version` reports podman-compose 1.0.6 or later. Older
  versions ignore the project name in `compose.prod.yml` and would replace the
  dev stack's container.
- You have the release you want: `git pull --ff-only`.

## Steps

1. Build the production image. This doesn't touch the running stack:

   ```bash
   GLIDEPATH_BUILD_COMMIT=$(git rev-parse --short HEAD) \
     podman compose -f compose.prod.yml build
   ```

2. Stop the development stack. Stopping it first leaves no writer on the
   database, and frees the published port:

   ```bash
   podman compose stop
   ```

   Don't run `podman compose down -v` or delete the checkout's `db.sqlite3`.
   The file is your way back (see [If verification fails](#if-verification-fails)).
3. Back up the database with `backup_db`, not `cp`. The database is in WAL
   mode, so recent writes can sit in `db.sqlite3-wal`, and a plain copy of
   `db.sqlite3` can miss them. `backup_db` uses SQLite's backup API, which folds
   the `-wal` file in and checks the copy. Run it in the dev container, which
   mounts the checkout:

   ```bash
   podman compose run --rm web python manage.py backup_db --dest /app/cutover-backup
   ls cutover-backup
   ```

   The command fails with an error if the database file doesn't exist. Note the
   file name, `glidepath-<timestamp>.sqlite3`. `cutover-backup` holds your
   financial data. Git ignores `*.sqlite3` files, but delete the folder in
   step 8 anyway.
4. Hand the backup to the production container's user. The production image
   runs as UID 10001, which under rootless Podman is not your UID on the host,
   and the backup is private (mode `0600`) to you. `podman unshare` runs a
   command inside your user namespace, where `chown` to 10001 picks the right
   host UID for you:

   ```bash
   podman unshare chown -R 10001:10001 cutover-backup
   ```

   On Docker (or rootful Podman), run `sudo chown -R 10001:10001 cutover-backup`
   instead.
5. Restore the backup into the new volume. `restore_db` verifies the file, then
   writes `/data/db.sqlite3` as the right user, so you never copy files into the
   volume by hand. The `:Z` option relabels the folder for SELinux (Fedora,
   RHEL, CentOS); on a host without SELinux it does nothing:

   ```bash
   podman compose -f compose.prod.yml run --rm \
     -v "$PWD/cutover-backup":/cutover:ro,Z web \
     python manage.py restore_db --from /cutover/glidepath-<timestamp>.sqlite3
   ```

   Replace `<timestamp>` with the name from step 3. Expect `Restored ... (integrity ok)`
   and a row count for each table. Compare them with what you expect, such as
   the number of accounts.

   The first `run` creates the `glidepath-prod_glidepath-data` volume, and it
   takes the ownership of `/data` in the image (UID 10001).
6. Apply migrations explicitly. The production container never migrates on
   start:

   ```bash
   podman compose -f compose.prod.yml run --rm web python manage.py migrate
   ```

7. Start the production stack and verify. The published port and
   `GLIDEPATH_BIND` are the same as before, so the proxy target needs no change:

   ```bash
   podman compose -f compose.prod.yml up -d --force-recreate
   curl -H 'Host: glidepath.example.com' http://127.0.0.1:8000/healthz
   ```

   Then check, in this order:

   1. The curl command prints `ok`. Use a host name from
      `GLIDEPATH_ALLOWED_HOSTS`.
   2. `https://<your domain>/healthz` prints `ok` through your proxy.
   3. You can sign in, and your accounts, uploads, and rules are there. The
      Settings page footer shows the version and commit you built.
   4. `podman compose -f compose.prod.yml logs scheduler` lists the four jobs.
      Then set up [monitoring](monitoring.md).
8. After you have run on the production stack for a few days and a scheduled
   backup has succeeded, clean up. The backup folder belongs to a subordinate
   UID now, so remove it from inside the user namespace:

   ```bash
   podman unshare rm -rf cutover-backup
   ```

   Keep the checkout's `db.sqlite3` (and `-wal`/`-shm`) until you no longer
   want a way back, then delete them. They stop being updated once you cut over.
   From now on, release with [the release recipe](release.md).

## If verification fails

Your original database is untouched in the checkout, so you can go back to the
development stack:

1. Stop and remove the production containers. This keeps the volume, so you can
   investigate:

   ```bash
   podman compose -f compose.prod.yml down
   ```

2. Start the development stack again. It reads `db.sqlite3` in the checkout and
   publishes the same port:

   ```bash
   podman compose up -d --force-recreate
   curl -H 'Host: glidepath.example.com' http://127.0.0.1:8000/healthz
   ```

Anyone who entered data on the production stack before you went back loses it,
because the development stack reads the old file. If you went back late enough
for that to matter, don't go back: back up the production database
(`podman compose -f compose.prod.yml run --rm web python manage.py backup_db --dest /data/backups`),
and fix forward.

To retry later, remove the half-set-up volume first so step 5 starts clean:
`podman volume rm glidepath-prod_glidepath-data`. Check the volume's name with
`podman volume ls` before you remove it.

## Notes

- **Image names.** The production image is `glidepath:latest`. The dev stack's
  image has a project-specific name, so the two never overwrite each other, and
  `scripts/manage_user.sh` keeps using the dev image. After the cut-over,
  create users with
  `podman compose -f compose.prod.yml run --rm web python manage.py manage_user ...`.
- **Both stacks publish the same port**, so only one runs at a time. That is why
  step 2 comes before step 7.
- **SELinux.** Named volumes need no `:Z`. You need it only for host folders you
  bind-mount, as in step 5. Network shares can't be relabeled with `:Z`; see
  [Off-host storage](../../README.md#off-host-storage).
