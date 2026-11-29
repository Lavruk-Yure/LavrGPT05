"""G05-08: ABI, метадані, межі дерева та ідентичність процесу."""

import ctypes
import unittest
from types import SimpleNamespace

from guardian.java_access_bridge import (
    ActionInfo, Actions, ContextInfo, JOBJECT, discover, select_target,
)
from guardian.process_monitor import ProcessIdentity


PATH = r'C:\Jts\ibgateway\1050\ibgateway.exe'


def node(name='', role='panel', children=0, action=False):
    info = ContextInfo()
    for field, text in (
        ('name', name), ('role_en_US', role),
        ('states_en_US', 'enabled,editable,private-value'),
    ):
        data = text.encode('utf-16-le')
        ctypes.memmove(getattr(info, field), data, len(data))
    info.childrenCount = children
    info.accessibleAction = action
    info.accessibleText = role in ('text', 'password text')
    return info


class FakeJAB:
    def __init__(self, nodes, children=None):
        self.nodes = nodes
        self.children = children or {}
        self.released = []
        self.action_queries = []

    def info(self, _vm, ref):
        return self.nodes[ref]

    def child(self, _vm, ref, index):
        return self.children.get((ref, index), 0)

    def release(self, _vm, ref):
        self.released.append(ref)

    def actions(self, _vm, ref):
        self.action_queries.append(ref)
        return ('click',)


class G0508Tests(unittest.TestCase):
    def test_abi(self):
        self.assertEqual(ctypes.sizeof(JOBJECT), 8)
        self.assertEqual(ctypes.sizeof(ContextInfo), 6188)
        self.assertEqual(ContextInfo.childrenCount.offset, 6148)
        self.assertEqual(ContextInfo.accessibleInterfaces.offset, 6184)
        self.assertEqual(ctypes.sizeof(ActionInfo), 512)
        self.assertEqual(ctypes.sizeof(Actions), 131076)

    def test_discovery_filters_metadata_and_releases(self):
        api = FakeJAB({
            1: node(children=3),
            2: node('Username', 'text'),
            3: node('private-value', 'text', action=True),
            4: node('Paper Log In', 'push button', action=True),
        }, {(1, 0): 2, (1, 1): 3, (1, 2): 4})
        result = discover(api, 1, 1)
        self.assertEqual(set(result), {'Username', 'Paper Log In'})
        self.assertNotIn('private-value', str(result))
        self.assertEqual(result['Username']['states'], ['editable', 'enabled'])
        self.assertEqual(api.action_queries, [4])
        self.assertEqual(api.released, [2, 3, 4, 1])

    def test_role_mismatch(self):
        api = FakeJAB({1: node('Password', 'text')})
        self.assertEqual(discover(api, 1, 1), {})
        self.assertEqual(api.released, [1])

    def test_duplicate_releases(self):
        api = FakeJAB({1: node(children=2), 2: node('Username', 'text'),
                       3: node('Username', 'text')}, {(1, 0): 2, (1, 1): 3})
        with self.assertRaisesRegex(RuntimeError, 'DUPLICATE_CONTROL'):
            discover(api, 1, 1)
        self.assertEqual(api.released, [2, 3, 1])

    def test_limit_releases(self):
        api = FakeJAB({1: node(children=1), 2: node()}, {(1, 0): 2})
        with self.assertRaisesRegex(RuntimeError, 'TREE_LIMIT'):
            discover(api, 1, 1, max_nodes=1)
        self.assertEqual(api.released, [2, 1])

    def test_child_failure_releases(self):
        api = FakeJAB({1: node(children=1)})
        with self.assertRaisesRegex(RuntimeError, 'CHILD_UNAVAILABLE'):
            discover(api, 1, 1)
        self.assertEqual(api.released, [1])

    def test_target_identity(self):
        target = ProcessIdentity(12, PATH, 2)
        backend = SimpleNamespace(session_id=2, snapshot=lambda: [target])
        self.assertEqual(select_target(backend, PATH), target)
        for entries in ([], [target, target], [ProcessIdentity(12, PATH, 3)],
                        [ProcessIdentity(12, r'C:\Other\ibgateway.exe', 2)]):
            with self.subTest(entries=entries):
                backend.snapshot = lambda values=tuple(entries): list(values)
                with self.assertRaises(RuntimeError):
                    select_target(backend, PATH)


if __name__ == '__main__':
    unittest.main()
