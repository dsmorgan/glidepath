# Glidepath container image. All stages share one pinned base image:
#
#   build  installs the Python dependencies into /opt/venv
#   dev    what docker-compose.yml runs: source bind-mounted at /app, runs as
#          root, applies migrations and starts runserver on every start
#   prod   the default (last) stage, used by compose.prod.yml: gunicorn as a
#          non-root user, static files collected at build time, no source mount,
#          and migrations left to an explicit release step
#
# Dependabot bumps the digest (.github/dependabot.yml). To pin by hand:
#   docker buildx imagetools inspect python:3.12-slim
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH

WORKDIR /app


FROM base AS build

# No compilers: every dependency ships a manylinux wheel for CPython 3.12 on
# amd64 and arm64 (lxml included) or is pure Python. If a future dependency
# needs one, install it in this stage only; the final images copy just /opt/venv.
RUN python -m venv /opt/venv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt


FROM base AS dev

COPY --from=build /opt/venv /opt/venv
COPY . .
EXPOSE 8000
CMD ["sh", "-c", "python manage.py migrate && python manage.py runserver 0.0.0.0:8000"]


FROM base AS prod

# A fixed UID/GID, so volume ownership stays the same across rebuilds. /data
# holds the SQLite database (GLIDEPATH_DB_PATH below) and /backups is the
# scheduler's backup directory; a new named volume mounted at either takes this
# ownership. The home directory gives libraries such as
# yfinance somewhere writable for their caches.
RUN groupadd --system --gid 10001 glidepath \
    && useradd --system --uid 10001 --gid glidepath --create-home \
        --home-dir /home/glidepath --shell /usr/sbin/nologin glidepath \
    && install -d -o glidepath -g glidepath -m 0750 /data /backups

COPY --from=build /opt/venv /opt/venv
# The code stays owned by root, so the app can't modify itself.
COPY . .

# Runs with the development defaults (DEBUG on, a throwaway secret key). That is
# safe here: collectstatic only copies files, and nothing from this step's
# settings carries into the running container.
RUN python manage.py collectstatic --noinput

# GLIDEPATH_STATIC_COLLECTED tells settings.py to serve only the files collected
# above, without the finders.
ENV GLIDEPATH_DB_PATH=/data/db.sqlite3 \
    GLIDEPATH_STATIC_COLLECTED=1

USER glidepath
EXPOSE 8000

# The commit the image was built from, shown in the app (#150). Set it with
# --build-arg GLIDEPATH_BUILD_COMMIT=$(git rev-parse --short HEAD). Declared
# last so a new commit doesn't invalidate the layers above.
ARG GLIDEPATH_BUILD_COMMIT=
ENV GLIDEPATH_BUILD_COMMIT=$GLIDEPATH_BUILD_COMMIT

CMD ["gunicorn", "--config", "gunicorn.conf.py", "glidepath_project.wsgi"]
