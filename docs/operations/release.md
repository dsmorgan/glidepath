# Release recipe

Use this recipe to ship a new version to a host that runs `compose.prod.yml`.
It moves forward only: there is no rollback step. If a release goes wrong, you
fix it and ship the next release. The one safety net is the backup you take
before migrating, which lets you recover the data if a migration fails halfway.

The commands use `podman compose`; `docker compose` works the same way. Run
them from the checkout directory on your host. To move a host that still runs
`docker-compose.yml` onto `compose.prod.yml`, do the
[cut-over](cutover.md) once first.

## 1. Cut the release (on your development machine)

1. Open a pull request that sets `__version__` in
   `glidepath_project/__init__.py` to the new version (for example `0.2.0`),
   and merge it after CI passes.
2. Tag the merge commit and push the tag:

   ```bash
   git checkout main && git pull --ff-only
   git tag -a v0.2.0 -m "Glidepath 0.2.0"
   git push origin v0.2.0
   ```

## 2. Deploy (on your host)

1. Pull the release and confirm the checkout sits on the tag:

   ```bash
   git pull --ff-only
   git describe --tags --exact-match
   ```

   The command prints the tag you just pushed. If it prints an error, the
   checkout is not on a tagged commit: stop and find out why before you build.
2. Build the image. `GLIDEPATH_BUILD_COMMIT` records the commit in the image,
   so the app can show what it runs:

   ```bash
   GLIDEPATH_BUILD_COMMIT=$(git rev-parse --short HEAD) \
     podman compose -f compose.prod.yml build
   ```

3. Stop the app and the scheduler, so nothing writes while you back up and
   migrate:

   ```bash
   podman compose -f compose.prod.yml stop web scheduler
   ```

4. Back up the database to the data volume:

   ```bash
   podman compose -f compose.prod.yml run --rm web \
     python manage.py backup_db --dest /data/pre-upgrade
   ```

   The command fails with an error, instead of backing up an empty database,
   when `/data/db.sqlite3` doesn't exist. Note the file name it prints.
5. Apply the migrations:

   ```bash
   podman compose -f compose.prod.yml run --rm web python manage.py migrate
   ```

   If this step fails, don't start the app. Go to
   [If `migrate` fails](#if-migrate-fails).
6. Start the new version. `--force-recreate` matters: podman-compose recreates
   a container only when the compose file changes, so without it `up -d` keeps
   running the old image.

   ```bash
   podman compose -f compose.prod.yml up -d --force-recreate
   ```

## 3. Verify

1. Check the health endpoint. Use a host name from `GLIDEPATH_ALLOWED_HOSTS`;
   any other `Host` header gets HTTP 400. Use your `GLIDEPATH_BIND` address in
   place of `127.0.0.1` if you set one (`127.0.0.1` also works when it is
   `0.0.0.0`). Expect `ok`:

   ```bash
   curl -H 'Host: glidepath.example.com' http://127.0.0.1:8000/healthz
   ```

   Then check it through your HTTPS proxy: `https://<your domain>/healthz`.
2. Check the version. Sign in and read the footer of the Settings page, or hover
   over the logo. It shows the version and commit, such as `0.2.0 (a1b2c3d)`.
   Without signing in:

   ```bash
   podman compose -f compose.prod.yml exec web \
     env DJANGO_SETTINGS_MODULE=glidepath_project.settings python -c \
     "import django; django.setup(); from glidepath_app.version_info import version_string; print(version_string())"
   ```

   The version must match the tag, and the commit must match
   `git rev-parse --short HEAD`. If the commit is missing, the image was built
   without `GLIDEPATH_BUILD_COMMIT`.
3. Check that the scheduler started and lists its jobs:

   ```bash
   podman compose -f compose.prod.yml logs --tail 20 scheduler
   ```

4. Check your [monitors](monitoring.md): the `/healthz` monitor is up.

## If `migrate` fails

Migrations run one at a time. The failed one rolls back, but earlier ones in the
same run stay applied, so the database can be at a schema the old code doesn't
expect. The backup from step 4 is your way back to a consistent state.

1. Leave the app and the scheduler stopped. Read the error; note the migration
   it names.
2. Restore the backup from step 4:

   ```bash
   podman compose -f compose.prod.yml run --rm web \
     python manage.py restore_db --from /data/pre-upgrade/glidepath-<timestamp>.sqlite3
   ```

   Use the file name step 4 printed. `restore_db` verifies the backup, saves
   the current database next to it as `db.sqlite3.pre-restore-<time>Z`, and
   prints the row count of each table. If it reports that the database looks in
   use, make sure `web` and `scheduler` are stopped.
3. Fix forward. Fix the migration in the code, release a new version, and run
   this recipe again. Don't start the new image against the restored database
   until `migrate` succeeds. This project keeps no rollback path.

   If you need the app back up before the fix is ready, the restored database
   matches the schema of the image you ran before. As a stopgap, check out the
   previous tag, build, and start it, then return to `main` so the next
   `git pull --ff-only` works:

   ```bash
   git checkout <previous tag>
   GLIDEPATH_BUILD_COMMIT=$(git rev-parse --short HEAD) \
     podman compose -f compose.prod.yml build
   podman compose -f compose.prod.yml up -d --force-recreate
   git checkout main
   ```

## If the app starts but misbehaves

Don't restore the pre-upgrade backup unless you accept losing everything users
entered since step 6. Fix forward with a new release. If data is damaged, see
[Restoring a backup](../../README.md#restoring-a-backup).

## Housekeeping

- `/data/pre-upgrade` keeps the newest copy of each of the last 14 days and 12
  months. It lives on the data volume, so it doesn't replace the scheduled
  backups in `/backups` (see
  [Off-host storage](../../README.md#off-host-storage)).
- After a release that changes `compose.prod.yml`, `up -d --force-recreate`
  also recreates the scheduler with the new settings.
