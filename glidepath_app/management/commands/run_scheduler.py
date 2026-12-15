"""Run Glidepath's recurring jobs in a long-lived process.

Run it as a second container from the same image:
    python manage.py run_scheduler
Each job runs as its own `python manage.py <command>` child process with a time
limit. On SIGTERM or SIGINT the scheduler waits up to
scheduler.STOP_GRACE_SECONDS for a running job to finish (without signaling
it), kills it if it is still running, and exits.
"""
import signal
import threading

from django.core.management.base import BaseCommand, CommandError

from glidepath_app import scheduler


class Command(BaseCommand):
    help = "Run the nightly backup, price refresh, session cleanup, and year-end capture on a schedule."

    def add_arguments(self, parser):
        parser.add_argument("--tick", type=float, default=15.0,
                            help="Seconds between schedule checks (default 15).")

    def handle(self, *args, **options):
        # Logging comes from the LOGGING setting (glidepath_app logger, console
        # handler). No basicConfig here: a root handler would print every
        # glidepath_app line twice.
        log = scheduler.logger
        try:
            jobs = scheduler.build_jobs()
        except ValueError as exc:
            raise CommandError(str(exc))

        stop = threading.Event()

        def _stop(signum, frame):
            log.info("Received signal %s; stopping (a running job gets up to %ds "
                     "to finish).", signum, scheduler.STOP_GRACE_SECONDS)
            stop.set()

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)

        for job in jobs:
            log.info("Job %s: %s", job.name,
                     f"daily at {job.at:%H:%M}, time limit {job.timeout:.0f}s"
                     if job.at else "disabled")
        scheduler.run_loop(jobs, stop, tick=options["tick"])
        log.info("Scheduler stopped.")
