"""create_requests must write requests.whole in one open, with the same content as row-by-row appends.

One open per study took hours on a busy NFS share, so 3-hour C-MOVE cycles ended before sending a request.
"""

import builtins
import csv
import os
import tempfile
import unittest
from unittest import mock

import scu


class RequestListSingleWriteTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name
        batch = os.path.join(self.dir, "batch.csv")
        with open(batch, "w", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["PatientID", "StudyInstanceUID", "StudyDate"])
            for i in range(50):
                writer.writerow([f"TEST{i}", f"1.2.3.{i}", f"2026{i % 12 + 1:02d}01"])
        self.config = {
            "request": {
                "elements": ["QueryRetrieveLevel=STUDY", "PatientID", "StudyInstanceUID", "StudyDate"],
                "elements_batch_file": batch,
            },
            "output": {"directory": self.dir},
        }
        self.whole = os.path.join(self.dir, "requests.whole")

    def test_one_open_and_same_bytes_as_appends(self):
        opens = []
        real_open = builtins.open

        def counting_open(path, *args, **kwargs):
            if path == self.whole:
                opens.append(path)
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", counting_open):
            requests = scu.create_requests(self.config)
        self.assertEqual(len(requests), 50)
        self.assertEqual(len(opens), 1)

        appended = os.path.join(self.dir, "appended.csv")
        for request in requests:
            scu.dict_to_csv(request, appended, request.keys())
        with open(self.whole, "rb") as a, open(appended, "rb") as b:
            self.assertEqual(a.read(), b.read())

    def test_rebuild_replaces_the_old_list(self):
        scu.create_requests(self.config)
        scu.create_requests(self.config)
        self.assertEqual(len(scu.request_from_csv(self.whole)), 50)


if __name__ == "__main__":
    unittest.main()
