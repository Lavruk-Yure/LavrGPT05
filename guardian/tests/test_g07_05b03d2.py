"""G07-05B-03D2 TEST_ONLY: контракт argv і межі чотирьох workers."""

import argparse
import ctypes
import io
import ntpath
import os
import sys
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from guardian import active_auth_executor as gateway_auth
from guardian import native_recovery as gateway_probe
from guardian import tws_active_recovery as tws_auth
from guardian import tws_native_recovery as tws_probe
from guardian.auth_state_machine import Observation
from guardian.guardian_credentials import CredentialStore
from guardian.process_identity import IdentityGuard, NativeIdentity
from guardian.process_monitor import ProcessIdentity
from guardian.recovery_coexistence import BrokerCoexistence
from guardian.recovery_native_session import GATEWAY, TWS
from guardian.recovery_worker_context import (
    add_worker_context,
    command_context,
    worker_context,
)
from guardian.windows_backend import WindowsBackend
from guardian.worker_job import BOOL

PATHS = {
    GATEWAY: r"C:\Jts\ibgateway.exe",
    TWS: r"C:\Jts\tws.exe",
    "LGE": r"D:\LGE\LGE.exe",
}


class Fixture:
    def __init__(self, profile, present=True):
        self.profile = profile
        self.other = TWS if profile == GATEWAY else GATEWAY
        self.parent_pid, self.child_pid = 10, 11
        self.entries = []
        self.identities = {
            1: NativeIdentity(1, r"C:\Guardian.exe", 2, 1, b"user"),
            2: NativeIdentity(2, r"C:\Python.exe", 2, 2, b"user"),
        }
        self.api = Mock()
        self.api.inventory.side_effect = self.inventory
        self.api.parent_pids.return_value = {10: 8, 11: 10}
        self.identity = Mock()
        self.identity.read.side_effect = self.identities.__getitem__
        if present:
            self.add(10, "LGE")
            self.add(11, "LGE")
        self.add(20, profile)
        self.guard = IdentityGuard(
            self.identity, profile, PATHS[profile], 20, owner_pid=1
        )
        self.context = BrokerCoexistence(
            profile,
            PATHS,
            api=self.api,
            identity_api=self.identity,
            session_provider=lambda: 2,
            owner_pid=1,
        )

    def add(self, pid, profile):
        path = PATHS[profile]
        self.entries.append(ProcessIdentity(pid, path, 2))
        self.identities[pid] = NativeIdentity(pid, path, 2, pid, b"user")

    def inventory(self, names):
        return [
            entry
            for entry in self.entries
            if ntpath.basename(entry.executable).casefold() in names
        ]

    def backend(self, paths):
        return WindowsBackend(paths, api=self.api, session_provider=lambda: 2)

    def args(self):
        parser = argparse.ArgumentParser()
        add_worker_context(parser)
        result = parser.parse_args(command_context(self.context, self.guard, PATHS))
        result.owner = result.owner_pid = 1
        result.owner_created = 1
        result.pid = result.created = 20
        result.gateway = PATHS[GATEWAY]
        result.tws = PATHS[TWS]
        result.lge = PATHS["LGE"]
        result.worker = 123
        result.fence = "fixture-fence"
        return result

    def verify_worker(self, args):
        result = worker_context(
            args, self.guard, self.backend([PATHS[self.profile]]), self.identity
        )
        if result is None:
            raise AssertionError("MISSING_WORKER_CONTEXT")
        return result

    def reuse_lge_pid(self):
        self.identities[11] = replace(self.identities[11], created=99)


class WorkerContextTests(unittest.TestCase):
    def test_roundtrip_and_legacy_for_both_profiles(self):
        for profile in (GATEWAY, TWS):
            for present in (False, True):
                with self.subTest(profile=profile, present=present):
                    model = Fixture(profile, present)
                    args = model.args()
                    self.assertEqual(model.verify_worker(args)(), model.guard.target)
                    context = args.test_coexistence
                    if not isinstance(context, list):
                        raise AssertionError("MISSING_TEST_COEXISTENCE")
                    self.assertEqual(
                        context[-4:],
                        ["10", "10", "11", "11"] if present else ["0", "0", "0", "0"],
                    )
                    legacy_args = argparse.Namespace(
                        **{**vars(args), "test_coexistence": None},
                    )
                    self.assertIsNone(
                        worker_context(
                            legacy_args,
                            model.guard,
                            model.backend([PATHS[profile]]),
                            model.identity,
                        )
                    )

    def test_invalid_stamp_and_paths_block(self):
        for profile in (GATEWAY, TWS):
            model = Fixture(profile)
            for stamp in (
                ["0", "0", "11", "11"],
                ["10", "10", "10", "11"],
                ["10", "-1", "11", "11"],
                ["10", "10", "11", "10"],
                ["0", "0", "0", "0"],
            ):
                args = model.args()
                args.test_coexistence[-4:] = stamp
                with self.assertRaises(RuntimeError):
                    model.verify_worker(args)
            args = model.args()
            args.test_coexistence[1] = r"C:\Other\LGE.exe"
            with self.assertRaisesRegex(RuntimeError, "COEXISTENCE_PATH_MISMATCH"):
                model.verify_worker(args)
            args = model.args()
            model.reuse_lge_pid()
            with self.assertRaisesRegex(RuntimeError, "LGE_STAMP_CHANGED"):
                model.verify_worker(args)

    def test_rechecks_group_and_other_broker(self):
        for profile in (GATEWAY, TWS):
            model = Fixture(profile)
            verify = model.verify_worker(model.args())
            model.add(30, model.other)
            with self.assertRaisesRegex(RuntimeError, "BROKER_CONTEXT_CONFLICT"):
                verify()
            model.entries.pop()
            model.reuse_lge_pid()
            with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
                verify()

    def test_passive_workers_recheck_before_ui(self):
        for profile, module in ((GATEWAY, gateway_probe), (TWS, tws_probe)):
            for changed in (False, True):
                with self.subTest(profile=profile, changed=changed):
                    model = Fixture(profile)
                    args = model.args()

                    def probe(*items):
                        verify = items[-1]
                        if changed:
                            model.reuse_lge_pid()
                        verify()
                        return Observation.CONNECTED

                    replacements = dict(
                        WindowsIdentityAPI=Mock(return_value=model.identity),
                        WindowsBackend=model.backend,
                        target_windows=Mock(return_value=(99,)),
                        observe_window=probe,
                    )
                    jab_name = "NativeJAB" if profile == GATEWAY else "PaperJAB"
                    replacements[jab_name] = Mock()
                    with patch.multiple(module, **replacements), patch.object(
                        os,
                        "getppid",
                        return_value=1,
                    ), patch.object(os, "getpid", return_value=2):
                        if changed:
                            with self.assertRaisesRegex(
                                RuntimeError,
                                "IDENTITY_CHANGED",
                            ):
                                module.worker(args)
                        else:
                            self.assertEqual(module.worker(args), Observation.CONNECTED)

    def test_active_workers_block_changed_group_before_input(self):
        for profile, module in ((GATEWAY, gateway_auth), (TWS, tws_auth)):
            with self.subTest(profile=profile):
                model = Fixture(profile)
                args = model.args()
                job = Mock()

                def in_job(_process, _job, member):
                    ctypes.cast(member, ctypes.POINTER(BOOL)).contents.value = 1
                    return True

                job.in_job.side_effect = in_job

                def changed_window(_pid):
                    model.reuse_lge_pid()
                    return 99 if profile == GATEWAY else (99,)

                replacements = dict(
                    WindowsIdentityAPI=Mock(return_value=model.identity),
                    WindowsBackend=model.backend,
                    JobAPI=Mock(return_value=job),
                    PaperJAB=Mock(),
                )
                if profile == GATEWAY:
                    replacements.update(
                        login_window=changed_window,
                        receive_active=Mock(),
                        require_pending=Mock(),
                    )
                else:
                    replacements.update(
                        target_windows=changed_window,
                        receive_frame=Mock(),
                        PendingReader=Mock(),
                    )
                with patch.multiple(module, **replacements), patch.object(
                    os,
                    "getppid",
                    return_value=1,
                ), patch.object(os, "getpid", return_value=2), patch.dict(
                    sys.modules,
                    {"msvcrt": Mock()},
                ), CredentialStore() as store:
                    with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
                        if profile == GATEWAY:
                            module.run_action(args, io.BytesIO(), store)
                        else:
                            module.worker(args)
                    receiver = (
                        "receive_active" if profile == GATEWAY else "receive_frame"
                    )
                    replacements[receiver].assert_not_called()


if __name__ == "__main__":
    unittest.main()
