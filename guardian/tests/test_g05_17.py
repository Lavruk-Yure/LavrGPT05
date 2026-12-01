"""G05-17: фільтрація метаданих, межі та звільнення посилань."""

import unittest
from types import SimpleNamespace

from guardian.jab_ready_probe import port_snapshot, probe_tree, safe_label
from guardian.tests.test_g05_08 import FakeJAB, node


class G0517Tests(unittest.TestCase):
    def test_allowlist(self):
        self.assertEqual(safe_label(" Connected "), "connected")
        self.assertEqual(safe_label("ON: usfarm"), "on: [redacted]")
        self.assertIsNone(safe_label("arbitrary user value"))

    def test_tree_metadata_only(self):
        api = FakeJAB(
            {1: node("private", "frame", children=3),
             2: node("Connection Status", "table"),
             3: node("connected", "label"),
             4: node("private value", "password text", action=True)},
            {(1, 0): 2, (1, 1): 3, (1, 2): 4},
        )
        count, hits = probe_tree(api, 1, 1)
        self.assertEqual(count, 4)
        self.assertEqual(len(hits), 3)
        self.assertTrue(hits[1][4])
        self.assertEqual(hits[2][2], "connected")
        self.assertNotIn("private", str(hits))
        self.assertEqual(api.released, [2, 3, 4, 1])
        self.assertEqual(api.action_queries, [])

    def test_missing_child_releases(self):
        api = FakeJAB({1: node(children=1)})
        with self.assertRaisesRegex(RuntimeError, "CHILD_UNAVAILABLE"):
            probe_tree(api, 1, 1)
        self.assertEqual(api.released, [1])

    def test_depth_limit_releases(self):
        api = FakeJAB({1: node(children=1), 2: node()}, {(1, 0): 2})
        with self.assertRaisesRegex(RuntimeError, "TREE_LIMIT"):
            probe_tree(api, 1, 1, max_depth=0)
        self.assertEqual(api.released, [2, 1])

    def test_ports(self):
        backend = SimpleNamespace(listener_status=lambda port, _pid: (
            "LISTENING_OWNED" if port == 4002 else "NOT_LISTENING"
        ))
        self.assertEqual(port_snapshot(backend, 1), (
            "NOT_LISTENING", "LISTENING_OWNED"
        ))

    def test_unknown_port(self):
        backend = SimpleNamespace(listener_status=lambda _port, _pid: "UNKNOWN")
        with self.assertRaisesRegex(RuntimeError, "PORT_STATUS_UNKNOWN"):
            port_snapshot(backend, 1)


if __name__ == "__main__":
    unittest.main()
