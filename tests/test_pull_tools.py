"""Tools for long pulls (tools/): resume list, study selection, disk check, tmp sweep."""
import os
import subprocess
import sys
import tempfile
import unittest

import pandas as pd
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import make_pending  # noqa: E402
import reorganize_tmp  # noqa: E402
import select_studies  # noqa: E402
import verify_on_disk  # noqa: E402

REPO = os.path.join(os.path.dirname(__file__), "..")


def write_completed(out, uids):
    with open(os.path.join(out, "requests.completed"), "w") as f:
        f.write("elements,model\n")
        for u in uids:
            f.write(f"\"['PatientID=1', 'QueryRetrieveLevel=STUDY', 'StudyInstanceUID={u}']\",study\n")


def store(out, pid, uid):
    os.makedirs(os.path.join(out, pid, uid, "S"), exist_ok=True)
    open(os.path.join(out, pid, uid, "S", "x.dcm"), "w").close()


class MakePending(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.master = os.path.join(self.d, "master.csv")
        self.pending = os.path.join(self.d, "pending.csv")
        pd.DataFrame({"PatientID": ["1", "2", "3"], "StudyInstanceUID": ["1.1", "1.2", "1.3"],
                      "StudyDate": ["20260101", "20260102", "20260103"], "PatientName": ["A^B", "C^D", "E^F"],
                      "StudyDescription": ["", "CORO", ""]}).to_csv(self.master, index=False)

    def run_it(self):
        return make_pending.main(["--out-dir", self.d, "--master", self.master, "--pending", self.pending])

    def test_done_studies_survive_the_library_deleting_requests_completed(self):
        store(self.d, "1", "1.1")
        store(self.d, "2", "1.2")
        write_completed(self.d, ["1.1"])
        self.assertEqual(self.run_it(), 0)
        os.remove(os.path.join(self.d, "requests.completed"))  # what main.py does at the next start
        write_completed(self.d, ["1.2"])
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(open(os.path.join(self.d, "done_studies.txt")).read().split(), ["1.1", "1.2"])
        self.assertEqual(list(pd.read_csv(self.pending, dtype=str).StudyInstanceUID), ["1.3"])
        self.assertTrue(os.path.exists(os.path.join(self.d, "done_studies.txt.bak")))

    def test_pending_file_keeps_only_key_columns(self):
        self.run_it()
        self.assertEqual(list(pd.read_csv(self.pending).columns), ["PatientID", "StudyInstanceUID", "StudyDate"])

    def test_exit_1_when_nothing_is_pending(self):
        for pid, uid in (("1", "1.1"), ("2", "1.2"), ("3", "1.3")):
            store(self.d, pid, uid)
        write_completed(self.d, ["1.1", "1.2", "1.3"])
        self.assertEqual(self.run_it(), 1)

    def test_completed_without_files_stays_pending(self):
        store(self.d, "1", "1.1")
        os.makedirs(os.path.join(self.d, "2", "1.2"))  # empty folder
        write_completed(self.d, ["1.1", "1.2", "1.3"])
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(list(pd.read_csv(self.pending, dtype=str).StudyInstanceUID), ["1.2", "1.3"])

    def test_recheck_removes_old_done_studies_without_files(self):
        store(self.d, "1", "1.1")
        open(os.path.join(self.d, "done_studies.txt"), "w").write("1.1\n1.2\n")
        self.run_it()
        self.assertEqual(open(os.path.join(self.d, "done_studies.txt")).read().split(), ["1.1", "1.2"])
        make_pending.main(["--out-dir", self.d, "--master", self.master, "--pending", self.pending, "--recheck"])
        self.assertEqual(open(os.path.join(self.d, "done_studies.txt")).read().split(), ["1.1"])


class SelectStudies(unittest.TestCase):
    def test_blank_descriptions_kept_by_accession_prefix_or_report_patient(self):
        d = pd.DataFrame({
            "PatientID": ["1", "2", "3", "4", "5", "6"],
            "StudyInstanceUID": ["1.1", "1.2", "1.3", "1.4", "1.5", "*"],
            "AccessionNumber": ["HE1", "FJ2", "HE3", "XX4", "HE5", "HE6"],
            "StudyDescription": ["CORONAROGRAPHIE", None, None, None, "ANGIO PERIPH", None],
        })
        kept, out = select_studies.select(d, include="CORO|ANGIO", exclude="PERIPH", blank_prefixes=["HE"], patients=["2"])
        self.assertEqual(sorted(kept.StudyInstanceUID), ["1.1", "1.2", "1.3"])
        self.assertEqual(sorted(out.StudyInstanceUID), ["1.4", "1.5"])  # the wildcard row is dropped


def dicom_file(path, pid="P1", study=None, rows=4, truncate=False):
    meta = FileMetaDataset()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.12.1"
    meta.MediaStorageSOPInstanceUID = generate_uid()
    ds = Dataset()
    ds.file_meta = meta
    ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID = pid, study or generate_uid(), generate_uid()
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    ds.Rows = ds.Columns = rows
    ds.BitsAllocated, ds.SamplesPerPixel = 8, 1
    ds.PixelData = bytes(rows * rows // (2 if truncate else 1))
    try:
        ds.save_as(path, enforce_file_format=True)  # pydicom >= 3
    except TypeError:
        ds.is_little_endian, ds.is_implicit_VR = True, False
        ds.save_as(path, write_like_original=False)  # pydicom 2.x
    return ds


class ReorganizeTmp(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.d, "tmp"))

    def test_complete_files_move_truncated_and_conflicting_ones_stay(self):
        good = dicom_file(os.path.join(self.d, "tmp", "a.dcm"))
        dicom_file(os.path.join(self.d, "tmp", "b.dcm"), truncate=True)
        counts = reorganize_tmp.run(self.d, "PatientID/StudyInstanceUID/SeriesInstanceUID", "SOPInstanceUID", 0, 1)
        self.assertEqual(counts, {"moved": 1, "truncated": 1})
        dest = os.path.join(self.d, good.PatientID, good.StudyInstanceUID, good.SeriesInstanceUID, good.SOPInstanceUID + ".dcm")
        self.assertTrue(os.path.exists(dest))
        self.assertTrue(os.path.exists(os.path.join(self.d, "tmp", "b.dcm")))

    def test_recent_files_are_left_for_the_live_writer(self):
        dicom_file(os.path.join(self.d, "tmp", "a.dcm"))
        self.assertEqual(reorganize_tmp.run(self.d, "PatientID/StudyInstanceUID", "SOPInstanceUID", 900, 1), {})

    def test_file_moved_by_a_live_writer_after_the_listing_is_skipped(self):
        self.assertEqual(reorganize_tmp.age(os.path.join(self.d, "tmp", "gone.dcm"), 0), -1)


class VerifyOnDisk(unittest.TestCase):
    def test_done_studies_without_files_are_reported(self):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "P1", "1.1", "S"))
        open(os.path.join(d, "P1", "1.1", "S", "x.dcm"), "w").close()
        os.makedirs(os.path.join(d, "P2", "1.2"))  # empty folder
        open(os.path.join(d, "done_studies.txt"), "w").write("1.1\n1.2\n1.3\n")
        self.assertEqual(verify_on_disk.main(["--out-dir", d]), 1)
        self.assertEqual(open(os.path.join(d, "done_but_missing.txt")).read().split(), ["1.2", "1.3"])


class CmoveLoop(unittest.TestCase):
    def test_stop_flag_ends_the_loop_before_any_cycle(self):
        d = tempfile.mkdtemp()
        open(os.path.join(d, "STOP"), "w").close()
        env = dict(os.environ, OUT=d, CONFIG=os.path.join(d, "never-used.yml"), MASTER="m.csv", PENDING="p.csv")
        r = subprocess.run(["bash", os.path.join(REPO, "tools", "cmove_loop.sh")], env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertIn("STOP flag present", r.stdout)

    def test_scripts_parse(self):
        for s in ("cmove_loop.sh", "pull_status.sh"):
            self.assertEqual(subprocess.run(["bash", "-n", os.path.join(REPO, "tools", s)]).returncode, 0, s)


if __name__ == "__main__":
    unittest.main()
