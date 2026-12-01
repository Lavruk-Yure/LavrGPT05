"""G05-20B2B2A: формат, відмови та нативний синтетичний IPC."""

import io
import os
import unittest
from pathlib import Path

from guardian.guardian_credentials import CredentialStore
from guardian.worker_ipc import (
    HEADER,
    PROFILE,
    TEST_PASSWORD,
    TEST_USER,
    exchange,
    make_frame,
    receive,
    wipe,
    worker_command,
)


def sample() -> bytearray:
    with CredentialStore() as store:
        store.put(PROFILE, bytearray(TEST_USER), bytearray(TEST_PASSWORD))
        return make_frame(store)


class FrameTests(unittest.TestCase):
    def test_roundtrip(self):
        self.assertIsNone(receive(io.BytesIO(sample())))

    def test_truncated(self):
        frame = sample()
        for length in (0, HEADER.size - 1, HEADER.size, len(frame) - 1):
            with self.subTest(length=length), self.assertRaises(ValueError):
                receive(io.BytesIO(frame[:length]))

    def test_extra_data(self):
        with self.assertRaisesRegex(ValueError, "IPC_EXTRA_DATA"):
            receive(io.BytesIO(sample() + b"!"))

    def test_invalid_header(self):
        for header in ((b"BAD!", 1, 1), (b"LGE1", 0, 1), (b"LGE1", 1, 129)):
            with self.subTest(header=header), self.assertRaises(ValueError):
                receive(io.BytesIO(HEADER.pack(*header)))

    def test_non_synthetic_rejected(self):
        with CredentialStore() as store:
            store.put(PROFILE, bytearray(b"other"), bytearray(b"other"))
            with self.assertRaisesRegex(ValueError, "SYNTHETIC_ONLY"):
                make_frame(store)
        frame = sample()
        frame[-1] ^= 1
        with self.assertRaisesRegex(ValueError, "SYNTHETIC_ONLY"):
            receive(io.BytesIO(frame))

    def test_wipe(self):
        frame = sample()
        wipe(frame)
        self.assertTrue(all(value == 0 for value in frame))

    def test_command_has_no_payload(self):
        command = worker_command(123)
        self.assertTrue(Path(command[0]).is_absolute())
        self.assertEqual(command[1], "-I")
        self.assertIn("123", command)
        for value in (TEST_USER, TEST_PASSWORD):
            self.assertNotIn(value.decode("ascii"), " ".join(command))


@unittest.skipUnless(os.name == "nt", "Native Windows")
class NativePipeTests(unittest.TestCase):
    def test_job_pipe_roundtrip(self):
        frame = sample()
        try:
            self.assertEqual(exchange(frame), 0)
        finally:
            wipe(frame)

    def test_job_pipe_truncated(self):
        frame = sample()[:-1]
        try:
            self.assertEqual(exchange(frame), 2)
        finally:
            wipe(frame)

    def test_job_pipe_extra(self):
        frame = sample() + b"!"
        try:
            self.assertEqual(exchange(frame), 2)
        finally:
            wipe(frame)


if __name__ == "__main__":
    unittest.main()
