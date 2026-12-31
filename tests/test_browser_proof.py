"""Fixture protocol and explicit no-browser behavior. No model or external traffic."""
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
import zipfile

from dawn import browser_proof as bp


class BrowserProofTests(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve()

    def fixture_manifest(self, **overrides):
        output=self.root/"manifest"
        output.mkdir(exist_ok=True)
        doc={"schema_version":1,"simulated":True,"acceptance_evidence":False,
             "fixture_sources":bp._app_hashes(),"status":"unavailable",
             "reason":"test fixture: no browser executable",
             "checks":[],"artifacts":[],"clip_scope":None}
        doc.update(overrides)
        (output/"status.json").write_text(json.dumps(doc))
        return output

    def test_local_http_fixture_has_expected_routes_and_no_file_access(self):
        try:
            with bp.fixture_server() as base:
                target=urlsplit(base)
                self.assertEqual(target.hostname,"127.0.0.1")
                conn=HTTPConnection(target.hostname,target.port,timeout=5)
                try:
                    conn.request("GET","/")
                    response=conn.getresponse()
                    self.assertEqual(response.status,200)
                    self.assertIn("default-src 'none'",response.getheader("Content-Security-Policy"))
                    self.assertIn(b"SYNTHETIC RECORDS",response.read())
                    for path in ("/app.js","/style.css"):
                        conn.request("GET",path)
                        response=conn.getresponse()
                        self.assertEqual(response.status,200)
                        self.assertTrue(response.read())
                    for path in ("/../browser_proof.py","/missing","/?x=1"):
                        conn.request("GET",path)
                        response=conn.getresponse()
                        self.assertEqual(response.status,404)
                        response.read()
                finally:
                    conn.close()
        except PermissionError as exc:
            self.skipTest(f"loopback bind unavailable in sandbox: {exc}")

    def test_unavailable_entrypoint_no_artifacts(self):
        output=self.root/"run"
        with patch.object(bp,"_find_browser",side_effect=bp.BrowserUnavailable("missing official executable")):
            result=bp.run_browser_proof(output)
        self.assertEqual(result["status"],"unavailable")
        self.assertFalse(result["acceptance_evidence"])
        self.assertEqual(result["checks"],[])
        self.assertEqual(result["artifacts"],[])
        self.assertIsNone(result["clip_scope"])
        self.assertEqual(list(output.iterdir()),[output/"status.json"])
        self.assertEqual(bp.validate_fixture_manifest(output),result)
        with self.assertRaises(FileExistsError):
            bp.run_browser_proof(output)

    def test_cannot_report_fake_checks_or_media_when_unavailable(self):
        for overrides in [
            {"artifacts":[{"path":"demo-15s.mp4","kind":"demo_video"}]},
            {"checks":[{"name":"initial_queue","outcome":"passed"}]},
            {"acceptance_evidence":True},
            {"simulated":False},
            {"fixture_sources":{}},
            {"reason":""},
        ]:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                bp.validate_fixture_manifest(self.fixture_manifest(**overrides))

    def test_passing_manifest_requires_all_named_assertions_and_actual_files(self):
        for checks in ([],[{"name":"initial_queue","outcome":"failed"}],
                       [{"name":"other","outcome":"passed"}]):
            with self.subTest(checks=checks),self.assertRaises(ValueError):
                bp.validate_fixture_manifest(self.fixture_manifest(status="passed",checks=checks))
        all_checks=[{"name":n,"outcome":"passed"} for n in bp._CHECKS]
        with self.assertRaises(ValueError):
            bp.validate_fixture_manifest(self.fixture_manifest(status="passed",checks=all_checks))

    def test_fake_trace_declared_as_recording_rejected(self):
        checks=[{"name":n,"outcome":"passed"} for n in bp._CHECKS]
        path=self.fixture_manifest(status="passed",checks=checks)
        # A well-formed archive of synthetic notes is NOT a browser trace.
        with zipfile.ZipFile(path/"trace.zip","w") as archive:
            archive.writestr("notes.txt","not a real recording")
        for name in ("capture.webm","demo-15s.mp4"):
            (path/name).write_bytes(b"fake video bytes")
        with self.assertRaises((ValueError,zipfile.BadZipFile)):
            bp.validate_fixture_manifest(path)

    def test_changed_manifest_artifact_and_symlink_fail_closed(self):
        path=self.fixture_manifest()
        (path/"status.json").unlink()
        other=self.root/"other.json";other.write_text("{}")
        (path/"status.json").symlink_to(other)
        with self.assertRaises(ValueError):
            bp.validate_fixture_manifest(path)

if __name__=="__main__":
    unittest.main()
