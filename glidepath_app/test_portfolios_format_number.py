import re
import shutil
import subprocess
import unittest
from pathlib import Path

from django.test import SimpleTestCase

TEMPLATE = Path(__file__).parent / "templates" / "glidepath_app" / "portfolios.html"


def _function_source():
    text = TEMPLATE.read_text()
    start = text.index("function formatNumber(")
    depth, i = 0, text.index("{", start)
    for j in range(i, len(text)):
        depth += {"{": 1, "}": -1}.get(text[j], 0)
        if depth == 0:
            return text[start:j + 1]


class FormatNumberTemplateTests(SimpleTestCase):
    def test_single_definition(self):
        # A second definition silently overrides the first (function hoisting).
        self.assertEqual(len(re.findall(r"function\s+formatNumber\s*\(", TEMPLATE.read_text())), 1)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_commas_only_in_integer_part(self):
        script = _function_source() + """
        const out = [formatNumber(123.4567), formatNumber(1234567.891), formatNumber(1234.5, 2),
                     formatNumber('1234567', 2), formatNumber(12), formatNumber(0, 2)];
        console.log(JSON.stringify(out));
        """
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        self.assertEqual(
            result.stdout.strip(),
            '["123.4567","1,234,567.891","1,234.50","1,234,567.00","12","0.00"]',
        )
