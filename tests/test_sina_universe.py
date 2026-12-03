"""Exercise the backup collector's Sina directory parser using synthetic responses."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from server.public_backup import collect


COUNT = "getHQNodeStockCount"
SIMPLE = "getHQNodeDataSimple"
FULL = "getHQNodeData"


def codes(n):
    return [f"sh{110001 + i:06d}" for i in range(n)]


class Fixture:
    def __init__(self, test, count, primary, *, secondary=None,
                 terminal=None, fail_at=None):
        self.test = test
        self.reported = count
        self.rows = {
            SIMPLE: list(primary),
            FULL: sorted(primary, reverse=True) if secondary is None else list(secondary),
        }
        self.terminal = terminal
        self.fail_at = fail_at
        self.calls = {COUNT: [], SIMPLE: [], FULL: []}

    def get(self, name, url, params=None):
        self.test.assertTrue(url.startswith(collect.SINA), url)
        endpoint = url[len(collect.SINA):]
        self.test.assertIn(endpoint, self.calls)
        self.test.assertEqual(params["node"], "hskzz_z")
        if endpoint == COUNT:
            self.calls[endpoint].append(None)
            return json.dumps(str(self.reported)).encode("ascii")
        page, size = int(params["page"]), int(params["num"])
        self.test.assertGreater(size, 0)
        self.test.assertEqual(params["sort"], "symbol")
        self.test.assertEqual(int(params["asc"]), int(endpoint == SIMPLE))
        if endpoint == SIMPLE:
            self.test.assertEqual(size, 80)
        self.calls[endpoint].append((page, size))
        if self.fail_at == (endpoint, page):
            raise requests.ConnectionError("synthetic request failure")
        # Catch an unbounded retry of a terminal or duplicate page without hanging.
        self.test.assertEqual(page, len(self.calls[endpoint]))
        self.test.assertLessEqual(page, len(self.rows[endpoint]) // size + 3)
        batch = self.rows[endpoint][(page - 1) * size : page * size]
        data = [{"symbol": symbol, "code": symbol[2:], "name": symbol} for symbol in batch]
        return json.dumps(data if batch else self.terminal, ensure_ascii=True).encode("ascii")

    def assert_terminal_fetched(self, endpoint):
        page, size = self.calls[endpoint][-1]
        self.test.assertGreaterEqual((page - 1) * size, len(self.rows[endpoint]))


class SinaUniverseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.capture = collect.Capture(Path(tmp.name), "2026-12-03")
        self.addCleanup(self.capture.http.close)

    def parse(self, fixture):
        with patch.object(self.capture, "get", side_effect=fixture.get):
            return self.capture.sina()

    def test_reported_321_observed_327_full_reverse_confirms_all_codes(self):
        raw = ["bj810011", *codes(326)]
        fixture = Fixture(self, 321, raw)
        result = self.parse(fixture)
        self.assertEqual(set(result), {collect.ascode(s) for s in raw[1:]})
        self.assertEqual(fixture.calls[COUNT], [None])
        for endpoint in (SIMPLE, FULL):
            fixture.assert_terminal_fetched(endpoint)
        self.assertEqual(fixture.calls[SIMPLE], [(i, 80) for i in range(1, 7)])

    def test_exact_multiple_requires_next_empty_page_for_null_and_empty_array(self):
        for terminal in (None, []):
            with self.subTest(terminal=terminal):
                fixture = Fixture(self, 160, codes(160), terminal=terminal)
                self.assertEqual(len(self.parse(fixture)), 160)
                self.assertEqual(fixture.calls[SIMPLE], [(1, 80), (2, 80), (3, 80)])

    def test_reverse_endpoint_different_set_fails_even_when_count_and_order_match(self):
        primary = codes(327)
        reverse = sorted([*primary[:-1], "sh119999"], reverse=True)
        fixture = Fixture(self, 321, primary, secondary=reverse)
        with self.assertRaises(ValueError):
            self.parse(fixture)
        self.assertTrue(fixture.calls[FULL])

    def test_both_sources_may_not_confirm_less_than_reported(self):
        with self.assertRaises(ValueError):
            self.parse(Fixture(self, 321, codes(320)))

    def test_primary_duplicate_in_or_across_pages_and_out_of_order_fail(self):
        for left, right, duplicate in [(4, 5, True), (79, 80, True), (79, 80, False)]:
            with self.subTest(left=left, right=right, duplicate=duplicate):
                primary = codes(166)
                if duplicate:
                    primary[right] = primary[left]
                else:
                    primary[right], primary[left] = primary[left], primary[right]
                with self.assertRaises(ValueError):
                    self.parse(Fixture(self, 166, primary))

    def test_secondary_descending_order_and_uniqueness_are_verified(self):
        primary = codes(327)
        for duplicate in (True, False):
            with self.subTest(duplicate=duplicate):
                reverse = list(reversed(primary))
                if duplicate:
                    reverse[80] = reverse[79]
                else:
                    reverse[79], reverse[80] = reverse[80], reverse[79]
                with self.assertRaises(ValueError):
                    self.parse(Fixture(self, 321, primary, secondary=reverse))

    def test_network_errors_in_either_endpoint_do_not_validate_a_partial_directory(self):
        for endpoint in (SIMPLE, FULL):
            with self.subTest(endpoint=endpoint):
                fixture = Fixture(self, 321, codes(327), fail_at=(endpoint, 2))
                with self.assertRaises((requests.RequestException, ValueError)):
                    self.parse(fixture)
                self.assertEqual(fixture.calls[endpoint][-1][0], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
