import warnings

from django.test.runner import DiscoverRunner


class GlidepathTestRunner(DiscoverRunner):
    """Turns Django's "naive datetime while time zone support is active"
    RuntimeWarning into an error for every test run (ADR-0011)."""

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        warnings.filterwarnings(
            'error', category=RuntimeWarning,
            message='.*received a naive datetime')
