"""Read-only operator isolation diagnostics and activation prerequisites.

This module imports explicitly SHA-pinned typed summaries. It does not run a
probe, read host settings, start Docker, connect a model, authenticate a
host, access credentials, or modify the existing strict readiness evaluator.
A known *redacted historical report* is recognized only by exact source bytes
plus a separately fixed, reviewed transcription. Arbitrary selected evidence
remains explicitly unverified and cannot become an actual observation.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path
import re
import stat

SCHEMA="dawn.operator.isolation-evidence.v1"
REPORT_SCHEMA="dawn.operator.diagnostic-report.v1"
KNOWN_SOURCE_SHA256="cfb8171d429346ee2cc3f497042af430b258155f8a044d735de960eb157df8da"
MAX_EVIDENCE_BYTES=64*1024
MAX_SOURCE_BYTES=256*1024
_SHA=re.compile(r"[0-9a-f]{64}\Z",re.ASCII)
_DATE=re.compile(r"20[0-9]{2}-[01][0-9]-[0-3][0-9]T[0-2][0-9]:[0-5][0-9]:[0-5][0-9]Z\Z",re.ASCII)
_TOP={"schema","origin","source_sha256","backend","observed_at_utc","scope","paired_ipv4","negative_network","constraints","cleanup"}
_PAIR={"before_echo","negative_outcome","after_echo","listener_order","negative_seen"}
_NET={"interface_count","extra_down_addressless","ipv4_route_count","ipv6_lo_only_no_gateway",
      "strict_exact_lo","narrow_interface_allowlist","four_unique_namespaces"}
_CONSTRAINTS={"nonroot_uid_gid","read_only_root_observed","no_effective_permitted_bounding_caps","no_new_privileges",
              "pre_config_checks_passed","pre_config_checks_total","post_config_checks_passed","post_config_checks_total"}
_ORIGINS={"redacted_report_summary","synthetic_fixture","unverified_probe"}

class EvidenceError(ValueError):
    """Closed, low-detail error; no selected raw content or path."""
def _fail(reason):raise EvidenceError(reason)
def digest(data):return sha256(data).hexdigest()
def canonical(value):return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=True,allow_nan=False).encode("ascii")
def _sha(x):return type(x) is str and _SHA.fullmatch(x) is not None
def _int(x,lo=0,hi=65536):return type(x) is int and lo<=x<=hi
def _tri(x):return x is None or type(x) is bool
def _exact(x,keys):return type(x) is dict and set(x)==keys

def known_summary():
    """Reviewed transcription of the exact redacted report, not raw logs.

    Values below map only to the report's actual fixture observations and
    deliberately omit its nonce, container identifiers, paths and addresses.
    """
    return {"schema":SCHEMA,"origin":"redacted_report_summary","source_sha256":KNOWN_SOURCE_SHA256,
            "backend":"macos-docker-desktop-arm64","observed_at_utc":"2026-12-31T13:31:12Z",
            "scope":"same_vm_private_ipv4_listener",
            "paired_ipv4":{"before_echo":True,"negative_outcome":"ENETUNREACH","after_echo":True,
                           "listener_order":["positive_before","positive_after"],"negative_seen":False},
            "negative_network":{"interface_count":10,"extra_down_addressless":9,"ipv4_route_count":0,
               "ipv6_lo_only_no_gateway":True,"strict_exact_lo":False,"narrow_interface_allowlist":False,"four_unique_namespaces":False},
            "constraints":{"nonroot_uid_gid":True,"read_only_root_observed":True,"no_effective_permitted_bounding_caps":True,
                           "no_new_privileges":True,"pre_config_checks_passed":17,"pre_config_checks_total":17,
                           "post_config_checks_passed":16,"post_config_checks_total":16},
            "cleanup":True}

def synthetic_summary():
    """Independent invented example; never an actual host observation."""
    x=known_summary()
    x.update(origin="synthetic_fixture",source_sha256=None,observed_at_utc=None)
    x["negative_network"].update(interface_count=1,extra_down_addressless=0,strict_exact_lo=True,
                                  narrow_interface_allowlist=True,four_unique_namespaces=True)
    return x

def _strict_document(data):
    if type(data) is not bytes or not 0<len(data)<=MAX_EVIDENCE_BYTES:_fail("evidence_size_limit")
    def pairs(rows):
        result={}
        for k,v in rows:
            if k in result:_fail("duplicate_evidence_key")
            result[k]=v
        return result
    def integer(s):
        if len(s)>12:_fail("invalid_evidence_number")
        return int(s)
    def bad(_):_fail("invalid_evidence_number")
    try:
        x=json.loads(data.decode("utf-8","strict"),object_pairs_hook=pairs,parse_int=integer,parse_float=bad,parse_constant=bad)
    except (ValueError,UnicodeError,RecursionError,OverflowError,TypeError):_fail("invalid_evidence_json")
    if not _exact(x,_TOP) or x["schema"]!=SCHEMA or type(x["origin"]) is not str or x["origin"] not in _ORIGINS:_fail("invalid_evidence_schema")
    if x["origin"]=="redacted_report_summary":
        if not _sha(x["source_sha256"]):_fail("source_report_pin_required")
    elif x["source_sha256"] is not None:_fail("unexpected_source_report_pin")
    if type(x["backend"]) is not str or x["backend"] not in ("macos-docker-desktop-arm64","linux-bubblewrap-x86_64","unknown"):_fail("invalid_backend")
    if type(x["scope"]) is not str or x["scope"] not in ("same_vm_private_ipv4_listener","unknown"):_fail("invalid_probe_scope")
    if x["observed_at_utc"] is not None and (type(x["observed_at_utc"]) is not str or not _DATE.fullmatch(x["observed_at_utc"])):_fail("invalid_observation_time")
    a=x["paired_ipv4"];n=x["negative_network"];c=x["constraints"]
    if not _exact(a,_PAIR) or not _exact(n,_NET) or not _exact(c,_CONSTRAINTS) or not _tri(x["cleanup"]):_fail("invalid_evidence_shape")
    if not all(_tri(a[k]) for k in ("before_echo","after_echo","negative_seen")) or type(a["negative_outcome"]) is not str or a["negative_outcome"] not in ("ENETUNREACH","connected","timeout","other_error","unknown"):_fail("invalid_pair_shape")
    order=a["listener_order"]
    if order is not None:
        if type(order) is not list or len(order)>3 or any(type(v) is not str or v not in ("positive_before","negative","positive_after") for v in order) or len(set(order))!=len(order):_fail("invalid_listener_order")
        if a["negative_seen"] is not None and a["negative_seen"]!=("negative" in order):_fail("inconsistent_listener_observation")
    for k in ("interface_count","extra_down_addressless","ipv4_route_count"):
        if n[k] is not None and not _int(n[k]):_fail("invalid_network_measurement")
    if not all(_tri(n[k]) for k in _NET-{"interface_count","extra_down_addressless","ipv4_route_count"}):_fail("invalid_network_flag")
    if n["interface_count"] is not None and n["extra_down_addressless"] is not None and n["extra_down_addressless"]>n["interface_count"]:_fail("invalid_interface_count")
    if n["strict_exact_lo"] is True and (n["interface_count"]!=1 or n["extra_down_addressless"]!=0):_fail("inconsistent_exact_loopback")
    if not all(_tri(c[k]) for k in ("nonroot_uid_gid","read_only_root_observed","no_effective_permitted_bounding_caps","no_new_privileges")):_fail("invalid_constraint_flag")
    for pair in (("pre_config_checks_passed","pre_config_checks_total"),("post_config_checks_passed","post_config_checks_total")):
        passed,total=(c[k] for k in pair)
        if not (passed is None and total is None or _int(passed,0,1024) and _int(total,1,1024) and passed<=total):_fail("invalid_configuration_check_count")
    # No separate source file is ever inferred from a document field or a path.
    return json.loads(canonical(x))

def _read_regular(path,limit):
    f=Path(path)
    try:
        if f.is_symlink():_fail("linked_selected_file")
        fd=os.open(f,os.O_RDONLY|getattr(os,"O_NOFOLLOW",0)|getattr(os,"O_NONBLOCK",0))
        with os.fdopen(fd,"rb") as stream:
            meta=os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_size>limit:_fail("selected_file_limit")
            value=stream.read(limit+1)
    except OSError:_fail("selected_file_unavailable")
    if len(value)>limit:_fail("selected_file_limit")
    return value

def _validate_pins(evidence_bytes,expected_sha256,source_bytes,source_sha256):
    if not _sha(expected_sha256):_fail("invalid_expected_evidence_sha256")
    if type(evidence_bytes) is not bytes or len(evidence_bytes)>MAX_EVIDENCE_BYTES or digest(evidence_bytes)!=expected_sha256:
        _fail("evidence_sha256_mismatch")
    x=_strict_document(evidence_bytes)
    if x["origin"]=="redacted_report_summary":
        if not _sha(source_sha256) or source_sha256!=x["source_sha256"] or type(source_bytes) is not bytes or not 0<len(source_bytes)<=MAX_SOURCE_BYTES or digest(source_bytes)!=source_sha256:
            _fail("source_report_sha256_mismatch")
        if source_sha256==KNOWN_SOURCE_SHA256:
            if canonical(x)!=canonical(known_summary()):_fail("recognized_source_transcription_mismatch")
            return x,"recognized_historical_redacted_report"
        return x,"unverified_selected_summary"
    if source_bytes is not None or source_sha256 is not None:_fail("unexpected_source_report")
    return x,"synthetic_fixture" if x["origin"]=="synthetic_fixture" else "unverified_selected_summary"

@dataclass(frozen=True)
class Boundary:
    boundary_id:str
    label:str
    status:str
    observation:str
    next_step:str

def _row(k,label,status,observation,next_step):return Boundary(k,label,status,observation,next_step)
def _evidence_status(provenance,actual_status):
    if provenance=="recognized_historical_redacted_report":return actual_status
    if provenance=="synthetic_fixture":return "FIXTURE_ONLY"
    return "UNVERIFIED"
def _number(x):return "Unknown" if x is None else str(x)
def _booltext(x):return "unknown" if x is None else "reported yes" if x is True else "reported no"

def _pair_status(x):
    a=x["paired_ipv4"]
    if x["scope"]!="same_vm_private_ipv4_listener":return "UNKNOWN"
    if a["negative_outcome"]=="connected" or a["negative_seen"] is True:return "CONTRADICTORY"
    if (a["before_echo"] is True and a["after_echo"] is True and a["negative_outcome"]=="ENETUNREACH" and
            a["listener_order"]==["positive_before","positive_after"] and a["negative_seen"] is False):
        return "OBSERVED_DENIED"
    return "UNKNOWN"

def _boundaries(x,provenance):
    a=x["paired_ipv4"];n=x["negative_network"];c=x["constraints"]
    pair=_pair_status(x)
    pair_text=("Positive echo before and after; negative client ENETUNREACH; listener saw only the two positives." if pair=="OBSERVED_DENIED"
              else "Selected pair reports a connection or contradictory listener observation." if pair=="CONTRADICTORY"
              else "Complete paired control and denial observation is not established.")
    if provenance!="recognized_historical_redacted_report":pair_text="Fixture/unverified declaration: "+pair_text
    rows=[_row("same_vm_ipv4_peer","Same-VM IPv4 peer",_evidence_status(provenance,pair),pair_text,
               "Preserve the exact paired observation; do not generalize it to host, IPv6 or external egress.")]
    rows.append(_row("network_shape","Observed network shape",_evidence_status(provenance,"OBSERVED_LIMITED" if n["ipv4_route_count"]==0 and n["ipv6_lo_only_no_gateway"] is True else "UNKNOWN"),
        f"Interface count {_number(n['interface_count'])}; down/addressless extras {_number(n['extra_down_addressless'])}; IPv4 route count {_number(n['ipv4_route_count'])}; IPv6 only lo with no gateway: {_booltext(n['ipv6_lo_only_no_gateway'])}.",
        "Verify each required boundary with a separately controlled probe; route enumeration is not delivery or egress proof."))
    rows.append(_row("strict_loopback","Frozen exact-lo readiness rule",
        "STRICT_GATE_HOLD",
        "Reported exact-lo check: "+_booltext(n["strict_exact_lo"])+". The prior rule is unchanged; no readiness promotion is possible from this importer.",
        "Keep the existing strict gate blocked; any future supported profile requires separate independent review and actual evidence."))
    rows.append(_row("interface_inventory","Additional interface inventory",
        _evidence_status(provenance,"CHECK_FAILED" if n["narrow_interface_allowlist"] is False else "UNKNOWN"),
        "Narrow allowlist: "+_booltext(n["narrow_interface_allowlist"])+". Absence of usable addresses is not an exact interface inventory PASS.",
        "Document and review exact fallback interfaces and their semantics without weakening the current gate."))
    rows.append(_row("namespace_identity","Simultaneous network namespaces",
        _evidence_status(provenance,"CHECK_FAILED" if n["four_unique_namespaces"] is False else "UNKNOWN"),
        "Four unique concurrent identities: "+_booltext(n["four_unique_namespaces"])+". The selected report does not establish simultaneous uniqueness.",
        "Collect independently bound, simultaneous namespace observations before interpreting reuse."))
    limited=all(c[k] is True for k in ("nonroot_uid_gid","read_only_root_observed","no_effective_permitted_bounding_caps","no_new_privileges"))
    rows.append(_row("container_restrictions","Own fixture container restrictions",_evidence_status(provenance,"OBSERVED_LIMITED" if limited else "UNKNOWN"),
        f"Non-root: {_booltext(c['nonroot_uid_gid'])}; read-only root: {_booltext(c['read_only_root_observed'])}; no capabilities: {_booltext(c['no_effective_permitted_bounding_caps'])}; no-new-privileges: {_booltext(c['no_new_privileges'])}; pre-start checks {_number(c['pre_config_checks_passed'])}/{_number(c['pre_config_checks_total'])}; after-run checks {_number(c['post_config_checks_passed'])}/{_number(c['post_config_checks_total'])}.",
        "Independently verify exact real runtime binary, image, mounts, no host secrets, process limits and command controls."))
    rows.append(_row("fixture_cleanup","Own fixture cleanup",_evidence_status(provenance,"OBSERVED_LIMITED" if x["cleanup"] is True else "UNKNOWN"),
         "Exact temporary test objects cleanup: "+_booltext(x["cleanup"])+". This is not a real agent stop or reconciliation proof.",
         "Require actual supervised stop evidence and durable reconciliation for a real worker."))
    unknown=(
        ("mac_host_loopback","Mac host / loopback","Not measured by the selected same-VM probe.","Separately authorize a narrowly scoped own listener test with positive and negative control."),
        ("ipv6_peer","IPv6 peer","No IPv6 peer connection test was performed.","Define a separate paired local IPv6 observer and exact boundary evidence."),
        ("external_egress_dns","External egress / DNS","Not tested; no external request was made.","Design and separately authorize a safe supported egress/DNS verification boundary."),
        ("host_files","Host filesystem and secrets","No real-provider mount or host secret boundary is established.","Verify no protected host files or credentials are mounted or inherited by a real worker."),
        ("real_codex","Real Codex adapter","No real model, provider session, or protected runtime was connected.","Verify the official adapter and native approvals on explicitly authorized isolated fixtures first."),
        ("real_telegram","Real Telegram transport","No actual bot, recipient, webhook, polling, or delivery was observed.","Establish authenticated owner/recipient binding, protected credential storage and receipt observation."),
        ("supervisor_anchor","Independent supervisor / recovery anchor","No deployed independent CAS or egress fence is evidenced.","Verify exact protected supervisor, independent durability and old-holder/egress fencing before real effects."),
        ("source_auth","Evidence provenance / freshness","Selected report is not raw logs or signed host attestation, and is not current host state.","Collect authenticated independently selected observations with a bounded fresh runtime identity.")
    )
    rows.extend(_row(k,label,"UNKNOWN",o,s) for k,label,o,s in unknown)
    return rows

def _checklist():
    # Fixed non-operational steps, no credential solicitation or live commands.
    return {"codex":[
        {"id":"codex-isolation","status":"MISSING","label":"Verify host sandbox and exact runtime","requirement":"Positive isolation evidence across all required boundaries; frozen exact-lo gate or independently reviewed replacement profile."},
        {"id":"codex-adapter","status":"UNKNOWN","label":"Verify supported native provider adapter","requirement":"Exact installed compatible runtime, authenticated session identity, typed event correlation and protected command boundary."},
        {"id":"codex-approvals","status":"UNKNOWN","label":"Preserve native approval decisions","requirement":"Explicit owner policy plus native provider gate; never synthesize an approval from a local receipt, log or model output."},
        {"id":"codex-secrets","status":"UNKNOWN","label":"Protect credentials and host files","requirement":"Use a protected trusted credential boundary outside untrusted task output; no secrets in reports or inherited mounts."},
        {"id":"codex-recovery","status":"UNKNOWN","label":"Prove stopping and recovery","requirement":"Independent supervisor, actual process identity, durable reservation/reconciliation and externally enforced fencing."},
        {"id":"codex-benchmark","status":"UNKNOWN","label":"Run a separately authorized controlled rehearsal","requirement":"Explicitly selected non-sensitive fixture, verified budget, actual acceptance proof and supervised failure/stop checks; no paid model automatically."}],
     "telegram":[
        {"id":"telegram-owner","status":"UNKNOWN","label":"Authenticate owner and opted-in chat","requirement":"Verified intended recipient and owner, explicit opt-in, authenticated callback scope; no raw chat identifiers in report."},
        {"id":"telegram-secrets","status":"UNKNOWN","label":"Protect transport credentials","requirement":"Trusted secret storage/ingress outside task output and public reports; never ask for a bot token in this diagnostic."},
        {"id":"telegram-egress","status":"UNKNOWN","label":"Enforce separate egress and effects barrier","requirement":"Independently fenced transport; no real send or callback while authority remains ambiguous."},
        {"id":"telegram-anchor","status":"MISSING","label":"Deploy independent durable recovery anchor","requirement":"Protected CAS and permanent scope reservations across failure domains, exclusive authority, old-holder fencing and anti-rollback storage."},
        {"id":"telegram-receipt","status":"UNKNOWN","label":"Verify delivery versus reservation","requirement":"An exact independently observed delivery receipt for a separately authorized test send; reservation is not delivery."},
        {"id":"telegram-end-to-end","status":"UNKNOWN","label":"Verify authenticated control and recovery","requirement":"Opt-in end-to-end digest and callback/stop/rollback preview, with actual provider or Git actions requiring their own authority."}]}

def diagnose(evidence_bytes,expected_sha256,*,source_bytes=None,source_sha256=None):
    """Explicit selected offline diagnostic. Output never authorizes activity."""
    x,provenance=_validate_pins(evidence_bytes,expected_sha256,source_bytes,source_sha256)
    return {"schema":REPORT_SCHEMA,"mode":"offline_operator_diagnostic","version":"0.5.2",
            "decision":"HOLD","live_ready":False,"authorized":False,"provider_connected":False,"telegram_connected":False,
            "current_host_verified":False,"source_authenticated":False,"probe_executed_by_importer":False,
            "provenance":provenance,"evidence_pin_verified":True,"source_pin_verified":source_bytes is not None,
            "backend":x["backend"],"scope":x["scope"],"observed_at_utc":x["observed_at_utc"] if provenance=="recognized_historical_redacted_report" else None,
            "boundaries":[row.__dict__ for row in _boundaries(x,provenance)],"prerequisites":_checklist(),
            "decision_note":"HOLD: selected historical or synthetic evidence is not activation, current host proof, authorization or deployed provider/Telegram transport.",
            "next_action":"Keep live execution and Telegram disabled. Independently verify the listed missing boundaries; do not weaken the existing exact-lo readiness policy."}

_STYLE=r"""
:root{color-scheme:dark;--bg:#090d13;--panel:#101723;--panel2:#131e2a;--line:#263344;--text:#f0f4f7;--muted:#a6b3c4;--green:#7cddb1;--amber:#ffcc75;--red:#ffaaaa;--blue:#a8c7ff;--max:1220px}
*{box-sizing:border-box}html{scroll-behavior:smooth}body{margin:0;background:radial-gradient(ellipse at 75% -20%,#1a2b3c 0,transparent 46%),var(--bg);color:var(--text);font-family:system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;line-height:1.48;overflow-wrap:anywhere}
a{color:var(--text)}.shell{max-width:var(--max);margin:auto;padding:30px 36px 72px}
.top{display:flex;align-items:center;justify-content:space-between;gap:16px;border-bottom:1px solid var(--line);padding-bottom:20px}.brand{font-weight:800;letter-spacing:.16em;font-size:20px}.subbrand{color:var(--muted);font-size:12px;letter-spacing:.11em;margin-top:3px;text-transform:uppercase}
.brandmark{display:inline-block;height:12px;width:12px;background:var(--green);border-radius:2px;transform:rotate(45deg);margin-right:12px;box-shadow:0 0 17px #7cddb144}
.nav{display:flex;flex-wrap:wrap;gap:7px}.nav a{display:inline-flex;align-items:center;justify-content:center;min-height:44px;padding:8px 13px;border-radius:8px;font-size:13px;color:var(--muted);text-decoration:none;border:1px solid var(--line)}.nav a:hover,.nav a:focus-visible{outline:2px solid var(--blue);color:var(--text)}
.hero{padding:34px 0 20px;display:grid;grid-template-columns:1.6fr 1fr;gap:22px}.eyebrow{font-size:11px;letter-spacing:.13em;text-transform:uppercase;font-weight:800;color:var(--green)}h1{font-size:clamp(32px,4vw,52px);line-height:1.04;letter-spacing:-.05em;margin:12px 0 14px}.hero p{font-size:16px;color:var(--muted);max-width:66ch;margin:0}.hold-card{background:linear-gradient(145deg,#302518,#17171c);border:1px solid #67512e;border-radius:16px;padding:22px}.decision{color:var(--amber);font-size:40px;font-weight:800;letter-spacing:.05em;margin:3px 0 8px}.hold-card p{font-size:13px;line-height:1.55;color:#e8d5b1}.tag{display:inline-flex;gap:7px;align-items:center;padding:4px 9px;border:1px solid #4c4436;border-radius:50px;color:#f6d59b;font-size:11px;font-weight:650}
.meta{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:0 0 32px}.metric{background:var(--panel);border:1px solid var(--line);border-radius:13px;padding:15px;min-width:0}.metric-k{font-size:11px;color:var(--muted);font-weight:700;letter-spacing:.06em;text-transform:uppercase}.metric-v{font-size:15px;font-weight:700;margin-top:8px;line-height:1.35}.metric small{display:block;margin-top:8px;color:var(--muted);font-size:12px}
h2{font-size:25px;letter-spacing:-.03em;margin:3px 0 6px}section{scroll-margin-top:16px;margin-bottom:34px}.intro{color:var(--muted);font-size:14px;margin:0 0 14px}.boundary{border:1px solid var(--line);border-radius:13px;background:var(--panel);padding:15px 17px;min-width:0}.boundaries{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.row-head{display:flex;gap:10px;align-items:flex-start;justify-content:space-between;flex-wrap:wrap}.label{font-weight:750;line-height:1.25;max-width:100%}.pill{display:inline-flex;align-items:center;border-radius:25px;min-height:22px;padding:3px 9px;font-size:10px;font-weight:800;letter-spacing:.035em;border:1px solid currentColor;white-space:normal;line-height:1.25}.observed-denied,.observed-limited{color:var(--green);background:#123125}.strict-gate-hold,.check-failed,.contradictory{color:var(--amber);background:#33271c}.unknown,.unverified,.fixture-only{color:var(--blue);background:#1a2a42}.boundary p{margin:11px 0 0;font-size:13px;color:#d7e0eb}.next{border-top:1px solid var(--line);padding-top:10px;color:var(--muted)!important;font-size:12px!important}.next b{color:#b9d6fd}.boundary:first-child{border-color:#426756;background:linear-gradient(135deg,#10251e,#121b24)}
.tasks{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}.taskgroup{margin:0;border:1px solid var(--line);background:var(--panel);border-radius:15px;padding:15px 17px;min-width:0}.taskgroup summary{cursor:pointer;min-height:44px;display:flex;align-items:center;gap:10px;font-weight:750;font-size:17px;color:#e3ebf6;list-style:none}.taskgroup summary:before{content:"+";font-size:19px;color:var(--green);width:16px}.taskgroup[open] summary:before{content:"−"}.taskgroup summary:focus-visible{outline:2px solid var(--blue);border-radius:6px}.task{padding:12px 0;border-top:1px solid var(--line)}.task p{font-size:12.5px;color:var(--muted);margin:7px 0 0}.task .label{font-size:14px}.missing{color:var(--amber);background:#33271c}.callout{border:1px solid #5f5134;background:#2b2319;border-radius:14px;color:#e7d9bd;padding:20px;margin-bottom:16px}.callout b{color:var(--amber)}.foot{border-top:1px solid var(--line);padding-top:20px;font-size:12px;color:var(--muted)}.foot span{color:var(--green)}
@media(max-width:900px){.hero{grid-template-columns:1fr}.meta{grid-template-columns:repeat(2,minmax(0,1fr))}.shell{padding:23px 24px 48px}}
@media(max-width:600px){.shell{padding:15px 12px 42px}.top{align-items:flex-start;flex-direction:column;padding-bottom:17px}.nav{width:100%}.nav a{min-width:44px;padding:7px 11px}.hero{padding-top:25px;gap:16px}.hold-card{padding:16px}.meta{gap:7px}.metric{padding:11px}.metric-v{font-size:14px}.boundaries,.tasks{grid-template-columns:1fr}.boundary,.taskgroup{padding:13px}.row-head{gap:8px}.intro{font-size:13px}.label{font-size:14px}.pill{font-size:10px}.decision{font-size:35px}}
@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}}
"""
_LABELS={"OBSERVED_DENIED":"Observed denial","OBSERVED_LIMITED":"Observed, scoped","STRICT_GATE_HOLD":"Strict gate HOLD","CHECK_FAILED":"Check failed",
         "CONTRADICTORY":"Contradiction","UNKNOWN":"Unknown","UNVERIFIED":"Unverified","FIXTURE_ONLY":"Fixture only","MISSING":"Missing"}
_PROVENANCE={"recognized_historical_redacted_report":"Recognized historical redacted report","synthetic_fixture":"Synthetic fixture only",
             "unverified_selected_summary":"Unverified selected summary"}
def _pill(status):
    if status not in _LABELS:_fail("invalid_render_status")
    return '<span class="pill '+status.lower().replace("_","-")+'">'+escape(_LABELS[status])+"</span>"
def _render_html(report):
    # Presentation never interprets a stored JSON report as trusted input.
    if (type(report) is not dict or report.get("schema")!=REPORT_SCHEMA or report.get("decision")!="HOLD" or
            any(report.get(k) is not False for k in ("live_ready","authorized","provider_connected","telegram_connected",
                  "current_host_verified","source_authenticated","probe_executed_by_importer"))):_fail("invalid_render_report")
    if report["provenance"] not in _PROVENANCE:_fail("invalid_render_provenance")
    boundaries=report["boundaries"];pair=boundaries[0]
    cards=[
        ("Same-VM IPv4 peer",_LABELS[pair["status"]],"Selected evidence only"),
        ("Strict readiness","HOLD","Exact-lo rule unchanged"),
        ("Native provider","Not connected","Codex prerequisites unresolved"),
        ("Telegram","Not connected","No real bot or delivery")]
    meta="".join('<div class="metric"><div class="metric-k">'+escape(k)+'</div><div class="metric-v">'+escape(v)+
                 '</div><small>'+escape(detail)+'</small></div>' for k,v,detail in cards)
    rows="".join('<article class="boundary"><div class="row-head"><div class="label">'+escape(row["label"])+"</div>"+
                 _pill(row["status"])+'</div><p>'+escape(row["observation"])+'</p><p class="next"><b>Next evidence:</b> '+escape(row["next_step"])+"</p></article>"
                 for row in boundaries)
    groups=[]
    for key,title in (("codex","Codex / real provider"),("telegram","Telegram / mobile control")):
        tasks="".join('<div class="task"><div class="row-head"><div class="label">'+escape(r["label"])+"</div>"+_pill(r["status"])+"</div><p>"+escape(r["requirement"])+"</p></div>"
                      for r in report["prerequisites"][key])
        groups.append('<details class="taskgroup" open><summary>'+escape(title)+"</summary>"+tasks+"</details>")
    source=_PROVENANCE[report["provenance"]]
    date=report["observed_at_utc"] or "No trusted observation time"
    provenance="SHA-pinned typed selection · "+source+" · "+date
    return """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>DAWN — Operator preflight</title><style>"""+_STYLE+"""</style></head><body><main class="shell">
<header class="top"><div><div class="brand"><span class="brandmark"></span>DAWN</div><div class="subbrand">Operator preflight · 0.5.2 offline</div></div>
<nav class="nav" aria-label="Report sections"><a href="#boundaries">Boundaries</a><a href="#prerequisites">Prerequisites</a><a href="#basis">Evidence basis</a></nav></header>
<section class="hero" aria-labelledby="hero"><div><div class="eyebrow">Readiness / isolation diagnostics</div><h1 id="hero">Before the night shift.</h1><p>Review independently selected isolation evidence, see what is still missing, and keep real agent activation blocked until the actual boundaries are verified.</p></div>
<div class="hold-card"><span class="tag">LIVE EXECUTION DISABLED</span><div class="decision">HOLD</div><p>"""+escape(report["decision_note"])+"""</p></div></section>
<div class="meta">"""+meta+"""</div>
<section id="boundaries"><div class="eyebrow">Independent boundary status</div><h2>What was actually established?</h2><p class="intro">"""+escape(provenance)+""" · Status applies only to the described fixture. Historical or selected evidence is never current host authority.</p><div class="boundaries">"""+rows+"""</div></section>
<section id="prerequisites"><div class="eyebrow">Actionable activation checklist</div><h2>What is missing before live use?</h2><p class="intro">No provider or Telegram account is connected by this report. Complete prerequisites require separate trusted evidence and authorization.</p><div class="tasks">"""+''.join(groups)+"""</div></section>
<section id="basis"><div class="eyebrow">Evidence and scope</div><h2>Keep the boundary intact.</h2><div class="callout"><b>Next:</b> """+escape(report["next_action"])+"""</div>
<p class="intro">Exact selected digests are validated by the importer, not by this static HTML. The source is a redacted summary, a synthetic fixture, or an unverified selected record; no raw logs, addresses, credentials or live controls appear here. The companion JSON report exports the same diagnostic facts.</p></section>
<footer class="foot"><span>DAWN v0.5.2</span> · Read-only offline operator report · No actual host authentication, current readiness, provider dispatch or Telegram delivery.</footer></main></body></html>"""

def _export_report(report,output):
    html=_render_html(report).encode("utf-8")
    raw=(json.dumps(report,sort_keys=True,indent=2,ensure_ascii=True,allow_nan=False)+"\n").encode("ascii")
    data={"operator-report.json":raw,"readiness.html":html}
    manifest={"schema":"dawn.operator.export-manifest.v1","decision":"HOLD","mode":"offline_operator_diagnostic",
              "files":{k:{"sha256":digest(v),"size_bytes":len(v)} for k,v in data.items()}}
    data["manifest.json"]=canonical(manifest)
    out=Path(output)
    if out.exists() or out.is_symlink() or not out.parent.is_dir():_fail("output_directory_not_fresh")
    try:out.mkdir()
    except OSError:_fail("output_directory_not_fresh")
    created=[]
    try:
        for name,content in data.items():
            p=out/name
            with p.open("xb") as f:created.append(p);f.write(content)
    except BaseException:
        for p in reversed(created):
            try:p.unlink()
            except OSError:pass
        try:out.rmdir()
        except OSError:pass
        raise
    return manifest

def export_diagnostic(evidence_bytes,expected_sha256,output,*,source_bytes=None,source_sha256=None):
    """Export exact selected evidence's redacted report; not a report import."""
    return _export_report(diagnose(evidence_bytes,expected_sha256,source_bytes=source_bytes,source_sha256=source_sha256),output)

def main(argv=None):
    parser=argparse.ArgumentParser(description="DAWN v0.5.2 explicit SHA-pinned offline operator preflight.")
    subs=parser.add_subparsers(dest="op",required=True)
    demo=subs.add_parser("demo",help="original synthetic-only example");demo.add_argument("--output",required=True)
    inspect=subs.add_parser("inspect",help="select exact bounded typed evidence and optional separately pinned report")
    inspect.add_argument("--evidence",required=True);inspect.add_argument("--evidence-sha256",required=True)
    inspect.add_argument("--source-report");inspect.add_argument("--source-report-sha256");inspect.add_argument("--output",required=True)
    args=parser.parse_args(argv)
    try:
        if args.op=="demo":
            data=canonical(synthetic_summary());result=export_diagnostic(data,digest(data),args.output)
        else:
            source=None if args.source_report is None else _read_regular(args.source_report,MAX_SOURCE_BYTES)
            data=_read_regular(args.evidence,MAX_EVIDENCE_BYTES)
            result=export_diagnostic(data,args.evidence_sha256,args.output,source_bytes=source,source_sha256=args.source_report_sha256)
    except EvidenceError as e:
        print(json.dumps({"schema":"dawn.operator.selection-hold.v1","decision":"HOLD","authorized":False,
                          "live_ready":False,"reason":str(e)},sort_keys=True));return 2
    except (ValueError,OSError,TypeError,KeyError,AttributeError,OverflowError,RecursionError):
        print(json.dumps({"schema":"dawn.operator.selection-hold.v1","decision":"HOLD","authorized":False,
                          "live_ready":False,"reason":"operator_evidence_unavailable"},sort_keys=True));return 2
    print(json.dumps(result,sort_keys=True,indent=2,ensure_ascii=True));return 0

if __name__=="__main__":raise SystemExit(main())
