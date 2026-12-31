import copy
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from dawn import operator_diagnostics as op
from dawn import live_readiness

ROOT=Path(__file__).resolve().parents[1]
SAMPLES=ROOT/"examples/operator-v052/selected"
SOURCE=(SAMPLES/"paired-canary-redacted-report.md").read_bytes()
ACTUAL=(SAMPLES/"paired-canary-summary.json").read_bytes()
SYNTH=(SAMPLES/"synthetic-summary.json").read_bytes()
SAMPLE_PIN=op.digest(ACTUAL)
def actual():
    return op.diagnose(ACTUAL,SAMPLE_PIN,source_bytes=SOURCE,source_sha256=op.KNOWN_SOURCE_SHA256)
def index(r):return {x["boundary_id"]:x for x in r["boundaries"]}
def cli(*args):
    q=subprocess.run([sys.executable,"-m","dawn.operator_diagnostics",*args],cwd=ROOT,capture_output=True,text=True,timeout=15)
    return q.returncode,json.loads(q.stdout)

class OperatorDiagnosticsTests(unittest.TestCase):
    def authority_off(self,r):
        self.assertEqual(r["decision"],"HOLD")
        for key in ("live_ready","authorized","provider_connected","telegram_connected","current_host_verified",
                    "source_authenticated","probe_executed_by_importer"):
            self.assertIs(r[key],False)
        for group in r["prerequisites"].values():
            self.assertGreaterEqual(len(group),5)
            self.assertTrue(all(item["status"] in ("UNKNOWN","MISSING") for item in group))

    def test_actual_recognized_report_only_denies_specific_pair(self):
        r=actual();b=index(r);self.authority_off(r)
        self.assertEqual(r["provenance"],"recognized_historical_redacted_report")
        self.assertTrue(r["source_pin_verified"]);self.assertTrue(r["evidence_pin_verified"])
        self.assertEqual(r["observed_at_utc"],"2026-12-31T13:31:12Z")
        self.assertEqual(b["same_vm_ipv4_peer"]["status"],"OBSERVED_DENIED")
        self.assertIn("ENETUNREACH",b["same_vm_ipv4_peer"]["observation"])
        self.assertEqual(b["strict_loopback"]["status"],"STRICT_GATE_HOLD")
        self.assertEqual(b["interface_inventory"]["status"],"CHECK_FAILED")
        self.assertEqual(b["namespace_identity"]["status"],"CHECK_FAILED")
        self.assertIn("Interface count 10",b["network_shape"]["observation"])
        for k in ("mac_host_loopback","ipv6_peer","external_egress_dns","host_files","real_codex",
                  "real_telegram","supervisor_anchor","source_auth"):
            self.assertEqual(b[k]["status"],"UNKNOWN")

    def test_recognized_report_requires_exact_transcription_not_just_source(self):
        for mutate in (lambda a:a["paired_ipv4"].update(negative_outcome="connected"),
                       lambda a:a["negative_network"].update(interface_count=1,extra_down_addressless=0,strict_exact_lo=True),
                       lambda a:a["constraints"].update(pre_config_checks_passed=16),
                       lambda a:a.update(observed_at_utc="2026-12-31T13:31:13Z")):
            x=op.known_summary();mutate(x);data=op.canonical(x)
            with self.assertRaisesRegex(op.EvidenceError,"recognized_source_transcription_mismatch"):
                op.diagnose(data,op.digest(data),source_bytes=SOURCE,source_sha256=op.KNOWN_SOURCE_SHA256)

    def test_source_pin_and_selected_evidence_pin(self):
        with self.assertRaises(op.EvidenceError):op.diagnose(ACTUAL,"0"*64,source_bytes=SOURCE,source_sha256=op.KNOWN_SOURCE_SHA256)
        with self.assertRaises(op.EvidenceError):op.diagnose(ACTUAL,SAMPLE_PIN)
        with self.assertRaises(op.EvidenceError):op.diagnose(ACTUAL,SAMPLE_PIN,source_bytes=SOURCE+b" ",source_sha256=op.KNOWN_SOURCE_SHA256)
        with self.assertRaises(op.EvidenceError):op.diagnose(ACTUAL,SAMPLE_PIN,source_bytes=SOURCE,source_sha256="0"*64)
        with self.assertRaises(op.EvidenceError):op.diagnose(SYNTH,op.digest(SYNTH),source_bytes=SOURCE,source_sha256=op.KNOWN_SOURCE_SHA256)

    def test_synthetic_positive_cannot_promote_strict_gate(self):
        r=op.diagnose(SYNTH,op.digest(SYNTH));self.authority_off(r);b=index(r)
        self.assertEqual(r["provenance"],"synthetic_fixture")
        self.assertIs(r["source_pin_verified"],False);self.assertIsNone(r["observed_at_utc"])
        self.assertEqual(b["same_vm_ipv4_peer"]["status"],"FIXTURE_ONLY")
        self.assertEqual(b["strict_loopback"]["status"],"STRICT_GATE_HOLD")
        self.assertIn("reported yes",b["strict_loopback"]["observation"])
        self.assertNotIn("OBSERVED_DENIED",[x["status"] for x in r["boundaries"]])

    def test_unrecognized_report_and_generic_probe_never_actual(self):
        arbitrary=b"Original invented private marker; no trusted host observation"
        a=op.known_summary();a["source_sha256"]=op.digest(arbitrary);data=op.canonical(a)
        r=op.diagnose(data,op.digest(data),source_bytes=arbitrary,source_sha256=op.digest(arbitrary))
        self.authority_off(r);self.assertEqual(r["provenance"],"unverified_selected_summary")
        self.assertEqual(index(r)["same_vm_ipv4_peer"]["status"],"UNVERIFIED")
        self.assertIsNone(r["observed_at_utc"])
        a=op.synthetic_summary();a.update(origin="unverified_probe")
        a["paired_ipv4"].update(negative_outcome="connected",negative_seen=True,listener_order=["positive_before","negative","positive_after"])
        data=op.canonical(a);r=op.diagnose(data,op.digest(data));self.authority_off(r)
        self.assertEqual(index(r)["same_vm_ipv4_peer"]["status"],"UNVERIFIED")
        self.assertIn("contradictory",index(r)["same_vm_ipv4_peer"]["observation"])
        self.assertNotIn("private marker",json.dumps(r))

    def test_closed_typed_input_rejects_bool_int_and_contradictions(self):
        for change in (lambda a:a["negative_network"].update(interface_count=True),
                       lambda a:a["negative_network"].update(interface_count=1.0),
                       lambda a:a["negative_network"].update(extra_down_addressless=11),
                       lambda a:a["constraints"].update(pre_config_checks_passed=18),
                       lambda a:a["paired_ipv4"].update(listener_order=["positive_before","positive_before"]),
                       lambda a:a["paired_ipv4"].update(negative_seen=True),
                       lambda a:a.update(extra="raw-secret"),
                       lambda a:a["paired_ipv4"].update(negative_outcome="command-to-execute"),
                       lambda a:a.update(observed_at_utc="raw marker")):
            x=op.synthetic_summary();change(x);data=op.canonical(x)
            with self.assertRaises(op.EvidenceError):op.diagnose(data,op.digest(data))

    def test_strict_json_bounds_and_selected_file_symlink(self):
        for data in (b'{"schema":1,"schema":2}',b'{"x":NaN}',b'{"x":1e999}',b'{'*70_000,
                     b'{"x":123456789012345678901234567890}',b'\xff'):
            with self.assertRaises(op.EvidenceError):op.diagnose(data,op.digest(data))
        with tempfile.TemporaryDirectory() as d:
            a=Path(d)/"input";a.write_bytes(b"abc");l=Path(d)/"linked";l.symlink_to(a)
            self.assertEqual(op._read_regular(a,3),b"abc")
            for f,limit in ((l,10),(a,2),(Path(d),10)):
                with self.assertRaises(op.EvidenceError):op._read_regular(f,limit)

    def test_optional_measurements_remain_unknown_not_false_certainty(self):
        a=op.synthetic_summary();a.update(origin="unverified_probe")
        a["constraints"]["nonroot_uid_gid"]=None
        a["negative_network"].update(interface_count=None,extra_down_addressless=None,strict_exact_lo=None,ipv4_route_count=None)
        a["paired_ipv4"].update(negative_outcome="timeout",before_echo=None,after_echo=None,listener_order=None,negative_seen=None)
        data=op.canonical(a);r=op.diagnose(data,op.digest(data));b=index(r);self.authority_off(r)
        self.assertIn("not established",b["same_vm_ipv4_peer"]["observation"])
        self.assertIn("Non-root: unknown",b["container_restrictions"]["observation"])

    def test_public_pair_and_html_no_raw_source_secrets_or_actions(self):
        r=actual();html=op._render_html(r);body=json.dumps(r)
        for forbidden in (op.KNOWN_SOURCE_SHA256,SAMPLE_PIN,"4026532559","339f1f2d67b0955c","net:[","/Users/","fixture-secret-marker","host_port"):
            self.assertNotIn(forbidden,html);self.assertNotIn(forbidden,body)
        self.assertIn("Observed denial",html);self.assertIn("Strict gate HOLD",html)
        self.assertIn("LIVE EXECUTION DISABLED",html);self.assertIn("No actual host authentication",html)
        self.assertIn("Content-Security-Policy",html);self.assertIn("default-src 'none'",html)
        self.assertNotIn("<script",html);self.assertNotIn("<form",html);self.assertNotIn("https://",html)
        self.assertEqual(html.count("<details"),2)
        self.assertIn("min-height:44px",html)

    def test_actual_entry_point_exports_exact_local_json_and_html(self):
        with tempfile.TemporaryDirectory() as d:
            out=Path(d)/"actual"
            args=("inspect","--evidence",str(SAMPLES/"paired-canary-summary.json"),"--evidence-sha256",SAMPLE_PIN,
                  "--source-report",str(SAMPLES/"paired-canary-redacted-report.md"),"--source-report-sha256",op.KNOWN_SOURCE_SHA256,"--output",str(out))
            rc,m=cli(*args);self.assertEqual(rc,0);self.assertEqual(m["decision"],"HOLD")
            for name,meta in m["files"].items():
                b=(out/name).read_bytes()
                self.assertEqual(op.digest(b),meta["sha256"]);self.assertEqual(len(b),meta["size_bytes"])
                self.assertEqual(b,(ROOT/"examples/operator-v052/actual"/name).read_bytes())
            rc,r=cli(*args);self.assertEqual(rc,2);self.assertEqual(r["decision"],"HOLD")
            self.assertNotIn(d,json.dumps(r))
            demo_dir=Path(d)/"synthetic";rc,m=cli("demo","--output",str(demo_dir))
            self.assertEqual(rc,0);r=json.loads((demo_dir/"operator-report.json").read_bytes());self.assertEqual(r["provenance"],"synthetic_fixture")
            self.assertEqual((demo_dir/"readiness.html").read_bytes(),(ROOT/"examples/operator-v052/synthetic/readiness.html").read_bytes())
            bad=Path(d)/"tampered";bad.write_bytes(ACTUAL+b" ")
            rc,r=cli("inspect","--evidence",str(bad),"--evidence-sha256",SAMPLE_PIN,"--output",str(Path(d)/"no-result"))
            self.assertEqual(rc,2);self.assertEqual(r["decision"],"HOLD");self.assertFalse((Path(d)/"no-result").exists())

    def test_original_readiness_still_requires_exact_lo(self):
        from dawn.live_readiness import Binding,Backend,Phase,Observation,Source,binding_fingerprint,required_checks,evaluate,Status
        h="a"*64
        binding=Binding(Backend.MAC_DOCKER,"arm64","run","task","epoch","nonce",h,"b"*40,h,h,h,h)
        key=binding_fingerprint(binding)
        rows=[]
        for i,(phase,source) in enumerate(((Phase.CONFIG,Source.SUPERVISOR),(Phase.PROBE,Source.FIXED_LOCAL_PROBE),
                                           (Phase.CLEANUP,Source.SUPERVISOR)),1):
            probe=phase is Phase.PROBE
            rows.append(Observation(phase,source,key,i,i,tuple((k,True) for k in required_checks(Backend.MAC_DOCKER,phase)),
                                    ("lo","tunl0") if probe else None,2 if probe else None,0 if probe else None))
        r=evaluate(binding,tuple(rows),now_ms=3)
        self.assertEqual(r.status,Status.BLOCKED)
        self.assertIn("network_interface_isolation_unverified",r.reasons)
        self.assertIs(r.live_ready,False);self.assertIs(r.authorization,False)

if __name__=="__main__":unittest.main()
