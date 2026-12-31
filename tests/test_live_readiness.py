"""Inert synthetic validator fixtures, not host sandbox or provider evidence."""
from dataclasses import replace
import unittest

from dawn.live_readiness import (Backend, Binding, Observation, Phase, Source, Status,
                                  binding_fingerprint, evaluate, required_checks)


def binding(backend=Backend.MAC_DOCKER):
    return Binding(backend, "arm64" if backend is Backend.MAC_DOCKER else "x86_64",
                   "run-1", "task-1", "epoch-local", "nonce-fresh",
                   "a"*64, "b"*40, "c"*64, "d"*64, "e"*64,
                   "f"*64 if backend is Backend.MAC_DOCKER else None)


def fixture(b):
    key = binding_fingerprint(b)
    phases = (Phase.CONFIG, Phase.PROBE, Phase.CLEANUP)
    sources = (Source.SUPERVISOR, Source.FIXED_LOCAL_PROBE, Source.SUPERVISOR)
    return tuple(Observation(p, s, key, i+1, 1000+i,
        tuple((check, True) for check in required_checks(b.backend, p)),
        ("lo",) if p is Phase.PROBE else None,
        1 if p is Phase.PROBE else None, 0 if p is Phase.PROBE else None)
        for i, (p, s) in enumerate(zip(phases, sources)))


class ValidatorTests(unittest.TestCase):
    def validate(self, b, rows):
        return evaluate(b, rows, now_ms=1010)

    def test_both_good_fixture_reports_are_never_live_or_authorized(self):
        for backend in Backend:
            b=binding(backend)
            result=self.validate(b, fixture(b))
            self.assertEqual(result.status, Status.FIXTURE_ONLY)
            self.assertTrue(result.fixture_verified)
            self.assertFalse(result.live_ready)
            self.assertFalse(result.authorization)

    def test_real_mac_network_failure_shape_even_if_every_other_check_claims_pass(self):
        b=binding(); c,p,z=fixture(b)
        result=self.validate(b,(c,replace(p, interfaces=None, interface_count=10, exit_code=1),z))
        self.assertEqual(result.status,Status.BLOCKED)
        self.assertEqual(result.observed_interface_count,10)
        self.assertFalse(result.fixture_verified)
        self.assertIn("network_interface_isolation_unverified",result.reasons)
        self.assertIn("fixture_exit_not_successful",result.reasons)

    def test_extra_missing_duplicate_and_miscounted_interfaces(self):
        b=binding(); c,p,z=fixture(b)
        for names,count in ((("lo","eth0"),2),((),0),(("lo","lo"),2),
                            (None,1),(("lo",),2),(("lo",),True),(("eth0",),1)):
            with self.subTest(names=names,count=count):
                r=self.validate(b,(c,replace(p,interfaces=names,interface_count=count),z))
                self.assertFalse(r.fixture_verified)
                self.assertIn("network_interface_isolation_unverified",r.reasons)

    def test_provider_synthetic_or_plain_string_source_cannot_claim_kernel_probe(self):
        b=binding(); c,p,z=fixture(b)
        for source in (Source.PROVIDER, Source.SYNTHETIC, Source.UNKNOWN,
                       Source.SUPERVISOR, "fixed-local-probe"):
            r=self.validate(b,(c,replace(p,source=source),z))
            self.assertEqual(r.status,Status.BLOCKED)
            self.assertIn("wrong_phase_or_source",r.reasons)

    def test_stale_checkout_head_policy_runtime_image_nonce_or_epoch_never_reused(self):
        b=binding(); rows=fixture(b)
        for patch in ({"head":"1"*40},{"checkout_sha256":"1"*64},{"policy_sha256":"1"*64},
                      {"runtime_sha256":"1"*64},{"fixture_sha256":"1"*64},
                      {"image_sha256":"1"*64},{"probe_nonce":"other"},{"supervisor_epoch":"other"},
                      {"run_id":"fresh-run"},{"task_id":"other-task"}):
            with self.subTest(patch=patch):
                r=self.validate(replace(b,**patch),rows)
                self.assertFalse(r.fixture_verified)
                self.assertIn("foreign_or_stale_binding",r.reasons)

    def test_missing_seal_arch_and_image_identity_block(self):
        for b in (replace(binding(),checkout_sha256=""),replace(binding(),image_sha256=None),
                  replace(binding(),host_arch="x86_64"),replace(binding(),head="HEAD"),
                  replace(binding(Backend.LINUX_BUBBLEWRAP),image_sha256="1"*64),
                  replace(binding(Backend.LINUX_BUBBLEWRAP),host_arch="arm64")):
            r=self.validate(b,())
            self.assertEqual(r.reasons,("invalid_binding",))
            self.assertFalse(r.live_ready)

    def test_phase_and_sequence_duplicates_gaps_or_missing_cleanup_block(self):
        b=binding(); c,p,z=fixture(b)
        for rows in ((c,p),(c,c,z),(p,c,z),(c,replace(p,seq=3),z),
                     (c,replace(p,seq=True),z),(c,p,z,z)):
            r=self.validate(b,rows)
            self.assertFalse(r.fixture_verified)
        self.assertIn("fixture_lifecycle_incomplete",self.validate(b,(c,p)).reasons)

    def test_missing_unknown_duplicate_invalid_and_false_config_checks(self):
        b=binding(); c,p,z=fixture(b)
        first=c.checks[0][0]
        for checks in (c.checks[:-1],c.checks+(("made_up",True),),
                       ((first,True),)*len(c.checks),
                       ((first,1),*c.checks[1:]),((first,False),*c.checks[1:])):
            r=self.validate(b,(replace(c,checks=checks),p,z))
            self.assertFalse(r.fixture_verified)

    def test_cleanup_and_failed_linux_launch_cannot_be_counted(self):
        b=binding(Backend.LINUX_BUBBLEWRAP); c,p,z=fixture(b)
        r=self.validate(b,(c,replace(p,exit_code=None,interfaces=None,interface_count=None),z))
        self.assertFalse(r.fixture_verified)
        r=self.validate(b,(c,p,replace(z,checks=tuple((k,k!="cleanup_confirmed")
                                                    for k,_ in z.checks))))
        self.assertIn("failed_check:cleanup_confirmed",r.reasons)

    def test_freshness_requires_local_epoch_and_monotonic_order(self):
        b=binding(); c,p,z=fixture(b)
        for rows in ((c,replace(p,observed_ms=900),z),
                     (c,replace(p,observed_ms=2000),z),
                     (replace(c,observed_ms=-1),p,z)):
            self.assertIn("stale_or_unordered_observation",self.validate(b,rows).reasons)
        self.assertFalse(evaluate(b,(c,p,z),now_ms=90_000).fixture_verified)
        self.assertFalse(evaluate(b,(c,p,z),now_ms=True).fixture_verified)

    def test_probe_fields_are_never_accepted_from_config_or_cleanup(self):
        b=binding();c,p,z=fixture(b)
        self.assertFalse(self.validate(b,(replace(c,interfaces=("lo",)),p,z)).fixture_verified)
        self.assertFalse(self.validate(b,(c,p,replace(z,exit_code=0))).fixture_verified)

    def test_actual_head_and_sources_are_opaque_and_fixed(self):
        self.assertFalse(hasattr(Status,"READY"))
        b=binding(); r=self.validate(b,fixture(b))
        self.assertFalse(r.authorization)
        with self.assertRaises(ValueError):
            replace(r,live_ready=True) # field cannot be supplied by caller
