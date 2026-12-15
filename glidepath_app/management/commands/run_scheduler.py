"""Run Glidepath's recurring jobs in a long-lived process.

Run it as a second container from the same image:
    python manage.py run_scheduler
It stops cleanly on SIGTERM or SIGINT after the current job finishes.
"""
import logging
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
        logging.basicConfig(level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        try:
            jobs = scheduler.build_jobs()
        except ValueError as exc:
            raise CommandError(str(exc))

        stop = threading.Event()

        def _stop(signum, frame):
            logging.getLogger("glidepath.scheduler").info(
                "Received signal %s; stopping after the current job.", signum)
            stop.set()

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)

        log = logging.getLogger("glidepath.scheduler")
        for job in jobs:
            log.info("Job %s: %s", job.name,
                     f"daily at {job.at:%H:%M}" if job.at else "disabled")
        scheduler.run_loop(jobs, stop, tick=options["tick"])
        log.info("Scheduler stopped.")
