# Cut over from `docker-compose.yml` to `compose.prod.yml`

Do this once, if your host runs the development stack (`docker-compose.yml`:
the dev image, your checkout bind-mounted at `/app`, the SQLite database in the
checkout). It moves your data into the production stack's volume
(`glidepath-prod_glidepath-data`), keeps the published port so your HTTPS
reverse proxy target doesn't change, and makes the production stack, not the
old one, start at boot. Expect a few minutes of downtime, plus one reboot to
test.

The commands use `podman compose` on rootless Podman; `docker compose` works the
same way, except that you skip the `podman unshare` steps and the systemd user
unit (use `restart: unless-stopped` with the Docker service enabled). Run
everything from the checkout directory.

## Before you start

- Your `.env` already has `GLIDEPATH_DEBUG=false`, `GLIDEPATH_SECRET_KEY`,
  `GLIDEPATH_ALLOWED_HOSTS`, `GLIDEPATH_CSRF_TRUSTED_ORIGINS`,
  `GLIDEPATH_ENCRYPTION_KEY`, and your `GLIDEPATH_BIND` value. The production
  stack reads the same file, so leave it as it is. Keep the same
  `GLIDEPATH_ENCRYPTION_KEY`: the database holds secrets encrypted with it.
- Check where the dev stack keeps its database: `grep GLIDEPATH_DB_PATH .env`.
  If that prints nothing, or a path under `/app`, the database is
  `db.sqlite3` in the checkout, and the steps work as written. If it prints a
  path outside `/app` (for example `/data/db.sqlite3`), the database lives only
  in the dev container's writable layer. Don't remove or recreate that
  container (`down`, `rm`, `up --force-recreate`, `build` followed by `up`) until
  you copy the file out. Do this after step 1, with the dev stack stopped:

  ```bash
  podman ps -a --format '{{.Names}}'         # find the dev web container
  podman cp <container>:<path from .env> ./db.sqlite3
  podman cp <container>:<path from .env>-wal ./db.sqlite3-wal   # if it exists
  podman cp <container>:<path from .env>-shm ./db.sqlite3-shm   # if it exists
  ```

  Then, in step 4, add `-e GLIDEPATH_DB_PATH=/app/db.sqlite3` to the `run`
  command, so `backup_db` reads the copy in the checkout.
- `podman compose version` names the provider it runs. With podman-compose,
  you need 1.0.6 or later: older versions ignore the project name in
  `compose.prod.yml` and would replace the dev stack's container. With
  docker-compose as the provider, the project name always works.
- You know the host's address for the checks below: `GLIDEPATH_BIND` from
  `.env`, or `127.0.0.1` if it is unset. The `curl` examples use `127.0.0.1`,
  which also works when the value is `0.0.0.0`.

## Steps

1. Stop the development stack first. Stopping it frees the published port and
   leaves no writer on the database. It also keeps the next step's `git pull`
   from reloading new code into a running dev server whose image may lack the
   new dependencies:

   ```bash
   podman compose stop
   ```

   Don't run `podman compose down -v` or delete the checkout's `db.sqlite3`.
   The file is your way back (see [If verification fails](#if-verification-fails)).
2. Pull the release you want and build both images. The production image is the
   one you will run. The dev image is only for the backup in step 4, and it
   needs the new dependencies:

   ```bash
   git pull --ff-only
   GLIDEPATH_BUILD_COMMIT=$(git rev-parse --short HEAD) \
     podman compose -f compose.prod.yml build
   podman compose build
   ```

3. Find and disable whatever starts the dev stack at boot. After a reboot it
   would bring up the old dev stack, with the old database, on the same port,
   and `/healthz` would still say `ok`: you would have two databases and no
   warning. Check each likely mechanism:

   ```bash
   systemctl --user list-unit-files | grep -i -e glidepath -e compose -e podman
   ls ~/.config/systemd/user
   crontab -l
   podman inspect --format '{{.Name}} {{.HostConfig.RestartPolicy.Name}}' $(podman ps -a -q)
   ```

   - A systemd user unit that names glidepath, the checkout, or the dev compose
     file (for example one made with `podman generate systemd`): run
     `systemctl --user disable --now <unit>`. Leave `podman-restart.service`
     enabled: it isn't specific to Glidepath, and it starts your other
     containers at boot too.
   - An `@reboot` line in `crontab -l` that runs `podman compose up`: remove
     it with `crontab -e`.
   - Nothing found, and the dev container's restart policy is `unless-stopped`
     or `always`: `podman-restart.service` starts it at boot. Keep that service
     enabled, because it also starts your other containers, and remove the dev
     containers instead:

     ```bash
     podman compose down
     ```

     Never add `-v`. The database is a file in the checkout, so `down` keeps
     it. If `GLIDEPATH_DB_PATH` points outside `/app`, copy the database out
     first, as [Before you start](#before-you-start) describes.

   Write down what you disabled, in case you need to go back.
4. Back up the database with `backup_db`, not `cp`. The database is in WAL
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
   step 12 anyway.

   If the dev image can't run the command, take the backup with the `sqlite3`
   command instead (install it if you must): `sqlite3 db.sqlite3 ".backup
   'cutover-backup/glidepath-manual.sqlite3'"`, after creating the folder.
5. Hand the backup to the production container's user. The production image
   runs as UID 10001, which under rootless Podman is not your UID on the host,
   and the backup is private (mode `0600`) to you. `podman unshare` runs a
   command inside your user namespace, where `chown` to 10001 picks the right
   host UID for you:

   ```bash
   podman unshare chown -R 10001:10001 cutover-backup
   podman unshare ls -ln cutover-backup
   ```

   The listing, which runs inside the namespace, shows owner `10001`. On Docker
   (or rootful Podman), run `sudo chown -R 10001:10001 cutover-backup` instead.
6. Restore the backup into the new volume. `restore_db` verifies the file, then
   writes `/data/db.sqlite3` as the right user, so you never copy files into the
   volume by hand. The `:Z` option relabels the folder for SELinux (Fedora,
   RHEL, CentOS); on a host without SELinux it does nothing:

   ```bash
   podman compose -f compose.prod.yml run --rm \
     -v "$PWD/cutover-backup":/cutover:ro,Z web \
     python manage.py restore_db --from /cutover/glidepath-<timestamp>.sqlite3
   ```

   Replace `<timestamp>` with the name from step 4. Expect `Restored ... (integrity ok)`
   and a row count for each table. Compare them with what you expect, such as
   the number of accounts.

   The first `run` creates the `glidepath-prod_glidepath-data` volume, and it
   takes the ownership of `/data` in the image (UID 10001).
7. Apply migrations explicitly. The production container never migrates on
   start:

   ```bash
   podman compose -f compose.prod.yml run --rm web python manage.py migrate
   ```

8. Start the production stack and verify. The published port and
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

   If any check fails, go to [If verification fails](#if-verification-fails).
9. Set up the production stack to start at boot. The `restart: unless-stopped`
   policy in `compose.prod.yml` doesn't survive a reboot on rootless Podman by
   itself: it needs your user's systemd instance to run without a login
   (linger) and `podman-restart.service` to start the containers, and on
   Podman 4.x that service may start only containers with
   `restart=always`. A systemd user unit that runs `podman compose up -d` doesn't
   depend on either behavior, and its `ExecStop` passes a stop timeout that
   podman-compose doesn't apply to the container itself, so a shutdown gives a
   running backup 60 seconds instead of 10. Keep `podman-restart.service`
   enabled for your other containers. The unit starts after it, so at shutdown
   systemd stops Glidepath first, with its 60 seconds, before
   `podman-restart.service` stops everything else.

   1. Create `~/.config/systemd/user/glidepath.service`. Replace
      `/path/to/glidepath` with your checkout. Check the paths with
      `command -v podman` and, if podman-compose is your provider,
      `command -v podman-compose`: systemd's user `PATH` is only
      `/usr/local/bin:/usr/bin`, so the unit adds `~/.local/bin` for a
      `pip install --user` copy.

      ```ini
      [Unit]
      Description=Glidepath (compose.prod.yml)
      Wants=podman-user-wait-network-online.service
      After=podman-user-wait-network-online.service podman-restart.service

      [Service]
      Type=oneshot
      RemainAfterExit=yes
      WorkingDirectory=/path/to/glidepath
      Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin
      ExecStart=/usr/bin/podman compose -f compose.prod.yml up -d
      ExecStop=/usr/bin/podman compose -f compose.prod.yml stop -t 60
      TimeoutStartSec=300
      TimeoutStopSec=120

      [Install]
      WantedBy=default.target
      ```

      The unit uses plain `up -d`, without `--force-recreate`: at boot it
      starts the containers that exist. You still use `--force-recreate` by
      hand when you release. `podman-user-wait-network-online.service` (Podman
      5 and later) holds the start until the network is up, so a
      `GLIDEPATH_BIND` LAN address exists before the port binds. On Podman 4.x,
      which doesn't ship it, delete the `Wants=` line and that name from
      `After=`.
   2. Let your user's services run at boot, and enable the unit:

      ```bash
      sudo loginctl enable-linger "$USER"
      systemctl --user daemon-reload
      systemctl --user enable glidepath.service
      ```

   3. Make systemd own the stack from now on. Stop the stack by hand, then start
      it through the unit, and check it:

      ```bash
      podman compose -f compose.prod.yml stop
      systemctl --user start glidepath.service
      systemctl --user status glidepath.service
      curl -H 'Host: glidepath.example.com' http://127.0.0.1:8000/healthz
      ```

10. Test with a reboot. This is the only way to know the boot path works:

    ```bash
    sudo systemctl reboot
    ```

    When the host is back, without logging in to the host's console (an SSH
    login would start your user session and hide a linger problem, so check
    from another machine first):

    1. `https://<your domain>/healthz` prints `ok` through your proxy.
    2. Log in and run `podman ps`: `web` and `scheduler` of the
       `glidepath-prod` project are running, and no dev container is.
    3. Sign in and check that your data is there, as in step 8.

    Don't rely on `systemctl --user status glidepath.service` alone:
    podman-compose 1.0.6 exits 0 from `up -d` even when a container fails to
    start, so the unit can show `active` with the stack down. The checks above
    are the real test.

    If the stack doesn't come back, run
    `journalctl --user -u glidepath.service -b` and
    `loginctl show-user "$USER" | grep Linger`; `Linger=yes` is required.
11. Once verification and the reboot test pass, make sure nothing can serve the
    old database by accident. Rename it, with its `-wal` and `-shm` files if
    they exist:

    ```bash
    mv db.sqlite3 db.sqlite3.pre-cutover
    mv db.sqlite3-wal db.sqlite3-wal.pre-cutover   # if it exists
    mv db.sqlite3-shm db.sqlite3-shm.pre-cutover   # if it exists
    ```

    The dev stack now starts with an empty database if anyone starts it, instead
    of serving stale data. Keep the renamed files for a few weeks, then delete
    them.
12. After a few days of stable running and a successful scheduled backup, remove
    the cut-over backup. The folder belongs to a subordinate UID now, so remove
    it from inside the user namespace:

    ```bash
    podman unshare rm -rf cutover-backup
    ```

    From now on, release with [the release recipe](release.md).

## If verification fails

Do this before step 11. Your original database is untouched in the checkout, so
you can go back to the development stack:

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

3. If step 3 or step 9 changed how the host starts things at boot, undo it: run
   `systemctl --user disable glidepath.service`, and re-enable what you
   disabled in step 3.

Anyone who entered data on the production stack before you went back loses it,
because the development stack reads the old file. If you went back late enough
for that to matter, don't go back: back up the production database
(`podman compose -f compose.prod.yml run --rm web python manage.py backup_db --dest /data/backups`),
and fix forward.

To try again, start again at step 1, which stops the dev stack you just
restarted. Before step 4, delete the old backup folder with `podman unshare rm
-rf cutover-backup`, so the new backup reuses the name that steps 5, 6, and 12
expect. `restore_db` over the volume's existing database works: it saves the
current file as `db.sqlite3.pre-restore-<time>Z` first, so nothing is lost.

## Notes

- **Image names.** The production image is `glidepath:latest`. The dev stack's
  image has a project-specific name, so the two never overwrite each other, and
  `scripts/manage_user.sh` keeps using the dev image. After the cut-over,
  create users with
  `podman compose -f compose.prod.yml run --rm web python manage.py manage_user ...`.
- **Both stacks publish the same port**, so only one runs at a time. That is why
  step 1 comes before step 8.
- **SELinux.** Named volumes need no `:Z`. You need it only for host folders you
  bind-mount, as in step 6. A host directory you set as
  `GLIDEPATH_BACKUP_MOUNT` needs a persistent SELinux label once; see the
  README's off-host backups section.
  Network shares can't be relabeled with `:Z`; see
  [Off-host storage](../../README.md#off-host-storage).
