"""gunicorn settings for the production image (the Dockerfile's prod stage).

Override any of these without rebuilding through GUNICORN_CMD_ARGS, for
example GUNICORN_CMD_ARGS="--workers 1 --threads 8".
"""

bind = '0.0.0.0:8000'

# Sized for SQLite. SQLite allows one writer at a time; WAL mode lets reads run
# alongside it, and settings.py makes a writer wait up to 20 seconds for the
# lock. Two processes keep one CPU-heavy request (a Monte Carlo run) from
# stalling every other user, threads cover requests that wait on the network
# (price lookups), and eight concurrent requests in total keep writers from
# queueing on the lock. More workers would add lock contention, not throughput.
workers = 2
worker_class = 'gthread'
threads = 4

# With gthread workers, the worker's main loop sends the heartbeat while
# request threads run, so this never cuts off a slow request (a price refresh
# or a long simulation). It only restarts a worker whose main loop hangs.
timeout = 120
graceful_timeout = 30

# Heartbeat files on tmpfs, not the container's overlay filesystem.
worker_tmp_dir = '/dev/shm'

# Access and error logs to stdout/stderr, for `podman logs`.
accesslog = '-'
errorlog = '-'
