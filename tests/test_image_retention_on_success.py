"""A finished image retrieval must not leave identified instances behind.

The storage receiver writes each accepted object under the output temp
directory and queues anonymization and the move onto the study tree. These
tests fail while a retrieval that reports success can return before that work
finishes, so the temp directory still holds the original identifiers and the
study tree does not. They pass once every successful return drains that work
first, including an object already taken off the queue and an object stored by
a caller other than the archive.
"""

import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import yaml
from pydicom import dcmread
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid

ROOT = Path(__file__).resolve().parents[1]
ANON_DELAY = 5
ORIGINAL_NAME = "DOE^JANE"
ORIGINAL_ID = "PID-RETAIN-001"
INJECTED_NAME = "INJECTED^CASE"
INJECTED_ID = "PID-INJECTED-002"
ANON_NAME = "ANON"
ANON_ID = "ANON"


def _free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _instance(patient_name, patient_id, study_uid, series_uid):
    ds = Dataset()
    ds.PatientName = patient_name
    ds.PatientID = patient_id
    ds.StudyInstanceUID = study_uid
    ds.SeriesInstanceUID = series_uid
    ds.SOPInstanceUID = generate_uid()
    ds.SOPClassUID = CTImageStorage
    ds.Modality = "CT"
    ds.Rows = 1
    ds.Columns = 1
    ds.BitsAllocated = 8
    ds.BitsStored = 8
    ds.HighBit = 7
    ds.PixelRepresentation = 0
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.PixelData = b"\x00"
    return _with_transfer_syntax(ds)


def _write_workspace(tmp_path, instances, injected, wait_until_anon_starts):
    out = tmp_path / "out"
    out.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tool = tmp_path / "DicomAnonymizerTool"
    tool.mkdir()
    (tool / "DAT.jar").write_bytes(b"")
    script = tmp_path / "anon.script"
    lut = tmp_path / "lut.properties"
    script.write_text("anon\n")
    lut.write_text("lut\n")
    started = tmp_path / "anon-started"
    (bin_dir / "java").write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import os
            import sys
            import time

            args = sys.argv[1:]
            src = args[args.index("-in") + 1]
            open(os.environ["ANON_STARTED_FLAG"], "a").close()
            time.sleep(float(os.environ["ANON_DELAY"]))
            from pydicom import dcmread

            ds = dcmread(src)
            ds.PatientName = os.environ["ANON_NAME"]
            ds.PatientID = os.environ["ANON_ID"]
            ds.save_as(src)
            """
        )
    )
    (bin_dir / "java").chmod(0o755)

    manifest = []
    for ds in instances:
        manifest.append(
            {
                "sop": str(ds.SOPInstanceUID),
                "patient_name": str(ds.PatientName),
                "patient_id": str(ds.PatientID),
            }
        )
    if injected is not None:
        manifest.append(
            {
                "sop": str(injected.SOPInstanceUID),
                "patient_name": str(injected.PatientName),
                "patient_id": str(injected.PatientID),
            }
        )

    study = instances[0]
    studies = tmp_path / "studies.csv"
    studies.write_text(
        "PatientID,StudyInstanceUID,StudyDate,AccessionNumber\n"
        f"{study.PatientID},{study.StudyInstanceUID},20200102,ACC-RETAIN\n"
    )

    archive_port = _free_port()
    storage_port = _free_port()
    config = {
        "common": {
            "pacs": {"hostname": "127.0.0.1", "port": archive_port, "aet": "ARCHIVE"},
            "local": {"port": storage_port, "aet": "LOCAL_AET"},
            "schedule": {"enabled": False, "start_time": "00:00", "end_time": "00:01", "timezone": "UTC"},
            "output": {"directory": str(out)},
        },
        "c-move": {
            "threads": 1,
            "throttle_time": 0,
            "model": "study",
            "elements_batch_file": str(studies),
            "elements": ["PatientID=*", "StudyInstanceUID=*", "QueryRetrieveLevel=STUDY"],
            "output": {
                "directory": str(out),
                "database_file": "database.csv",
                "directory_structure": "PatientID/StudyInstanceUID/SeriesInstanceUID",
                "filename": "SOPInstanceUID",
                "decompress": False,
            },
            "anonymization": {
                "enabled": True,
                "script": str(script),
                "lookup_table": str(lut),
            },
        },
    }
    config_path = tmp_path / "retrieval.yml"
    config_path.write_text(yaml.safe_dump(config))
    payload = tmp_path / "payload.json"
    payload.write_text(
        json.dumps(
            {
                "config": str(config_path),
                "archive_port": archive_port,
                "storage_port": storage_port,
                "instances": [ds.to_json() for ds in instances],
                "injected": None if injected is None else injected.to_json(),
                "wait_until_anon_starts": wait_until_anon_starts,
                "started_flag": str(started),
            }
        )
    )
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    return out, payload, manifest_path, started


def _run_retrieval(tmp_path, payload):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PATH"] = str(tmp_path / "bin") + os.pathsep + env.get("PATH", "")
    env["ANON_STARTED_FLAG"] = str(tmp_path / "anon-started")
    env["ANON_DELAY"] = str(ANON_DELAY)
    env["ANON_NAME"] = ANON_NAME
    env["ANON_ID"] = ANON_ID
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    log = tmp_path / "retrieval.log"
    started = time.monotonic()
    with log.open("w") as handle:
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__)), "--retrieve", str(payload)],
            cwd=tmp_path,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        timed_out = False
        try:
            return_code = proc.wait(timeout=ANON_DELAY * 8 + 20)
        except subprocess.TimeoutExpired:
            timed_out = True
            return_code = None
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if timed_out:
            proc.wait(timeout=5)
    elapsed = time.monotonic() - started
    output = log.read_text(errors="replace")
    if timed_out:
        raise AssertionError(
            "retrieval did not return within the anonymizer delay\n" + output[-4000:]
        )
    return return_code, elapsed, output


def _dicom_files(root):
    return sorted(path for path in Path(root).rglob("*.dcm") if path.is_file())


def _assert_finished(out, manifest_path, return_code, elapsed, output):
    manifest = json.loads(manifest_path.read_text())
    files = _dicom_files(out)
    described = []
    for path in files:
        ds = dcmread(path)
        described.append(
            f"{path.relative_to(out)} PatientName={ds.PatientName} PatientID={ds.PatientID}"
        )
    detail = (
        f"return={return_code} elapsed={elapsed:.1f}s\n"
        + "\n".join(described)
        + "\n--- log ---\n"
        + output[-4000:]
    )
    if return_code != 0:
        raise AssertionError("retrieval did not return success\n" + detail)
    names = set(os.listdir(out))
    if "BATCH PROCESSING STATISTICS" not in output or "Successful:          1" not in output:
        raise AssertionError("retrieval did not report the job complete\n" + detail)
    if "requests.completed" not in names or "requests.failed" in names:
        raise AssertionError("retrieval did not record the study complete\n" + detail)

    by_sop = {}
    for path in files:
        ds = dcmread(path)
        by_sop.setdefault(str(ds.SOPInstanceUID), []).append((path, ds))

    tmp_files = [path for path in files if "tmp" in path.relative_to(out).parts]
    if tmp_files:
        raise AssertionError("identified instances are still in the temp folder\n" + detail)

    originals = (ORIGINAL_NAME, ORIGINAL_ID, INJECTED_NAME, INJECTED_ID)
    for path, ds in ((path, dcmread(path)) for path in files):
        text = f"{ds.PatientName}|{ds.PatientID}"
        if any(token in text for token in originals):
            raise AssertionError("an accepted instance still carries its original identifiers\n" + detail)

    for item in manifest:
        matches = by_sop.get(item["sop"], [])
        if len(matches) != 1:
            raise AssertionError(
                f"accepted instance {item['sop']} was not moved into the study tree once\n" + detail
            )
        _path, ds = matches[0]
        if str(ds.PatientName) != ANON_NAME or str(ds.PatientID) != ANON_ID:
            raise AssertionError("moved instance was not anonymized\n" + detail)


def test_successful_retrieval_does_not_leave_identified_images(tmp_path):
    study = generate_uid()
    series = generate_uid()
    instances = [
        _instance(ORIGINAL_NAME, ORIGINAL_ID, study, series),
        _instance(ORIGINAL_NAME, ORIGINAL_ID, study, series),
        _instance(ORIGINAL_NAME, ORIGINAL_ID, study, series),
    ]
    injected = _instance(INJECTED_NAME, INJECTED_ID, generate_uid(), generate_uid())
    out, payload, manifest, _started = _write_workspace(
        tmp_path, instances, injected, wait_until_anon_starts=False
    )
    return_code, elapsed, output = _run_retrieval(tmp_path, payload)
    _assert_finished(out, manifest, return_code, elapsed, output)


def test_in_flight_anonymization_finishes_before_success_returns(tmp_path):
    instance = _instance(ORIGINAL_NAME, ORIGINAL_ID, generate_uid(), generate_uid())
    out, payload, manifest, _started = _write_workspace(
        tmp_path, [instance], None, wait_until_anon_starts=True
    )
    return_code, elapsed, output = _run_retrieval(tmp_path, payload)
    _assert_finished(out, manifest, return_code, elapsed, output)


def _retrieve(payload_path):
    import pydicom.uid as uid

    if not hasattr(uid, "PILSupportedCompressedPixelTransferSyntaxes"):
        uid.PILSupportedCompressedPixelTransferSyntaxes = []

    from pynetdicom import AE, build_context, evt
    from pynetdicom.sop_class import StudyRootQueryRetrieveInformationModelMove, Verification

    from common import pydicombatch

    payload = json.loads(Path(payload_path).read_text())
    instances = [_restore(raw) for raw in payload["instances"]]
    injected = None if payload["injected"] is None else _restore(payload["injected"])
    storage_port = payload["storage_port"]
    started_flag = Path(payload["started_flag"])

    def handle_echo(event):
        return 0x0000

    def handle_move(event):
        if injected is not None:
            _store_outsider(storage_port, injected)
        yield (
            "127.0.0.1",
            storage_port,
            {"contexts": [build_context(CTImageStorage, ExplicitVRLittleEndian)]},
        )
        yield len(instances)
        for ds in instances:
            yield 0xFF00, ds
        if payload["wait_until_anon_starts"]:
            deadline = time.monotonic() + ANON_DELAY
            while not started_flag.exists():
                if time.monotonic() > deadline:
                    raise RuntimeError("anonymizer did not start before the move completed")
                time.sleep(0.05)

    archive = AE(ae_title="ARCHIVE")
    archive.add_supported_context(Verification)
    archive.add_supported_context(StudyRootQueryRetrieveInformationModelMove)
    listener = archive.start_server(
        ("127.0.0.1", payload["archive_port"]),
        block=False,
        evt_handlers=[(evt.EVT_C_ECHO, handle_echo), (evt.EVT_C_MOVE, handle_move)],
    )
    try:
        pydicombatch(payload["config"], "c-move")
    finally:
        listener.shutdown()


def _with_transfer_syntax(ds):
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = ds.SOPClassUID
    ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    return ds


def _restore(raw):
    return _with_transfer_syntax(Dataset.from_json(raw))


def _store_outsider(storage_port, dataset):
    from pynetdicom import AE

    outsider = AE(ae_title="OTHER")
    outsider.add_requested_context(CTImageStorage, ExplicitVRLittleEndian)
    assoc = outsider.associate("127.0.0.1", storage_port, ae_title="LOCAL_AET")
    try:
        if not assoc.is_established:
            raise RuntimeError("storage listener refused a store from a caller other than the archive")
        status = assoc.send_c_store(dataset)
        if status is None or status.Status != 0x0000:
            raise RuntimeError("storage listener did not accept the outsider object")
    finally:
        if assoc.is_established:
            assoc.release()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--retrieve":
        _retrieve(sys.argv[2])
    else:
        sys.exit("usage: test_image_retention_on_success.py --retrieve PAYLOAD")
