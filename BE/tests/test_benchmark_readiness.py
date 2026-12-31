"""Synthetic, data-free tests for readiness envelope v1."""
import io
import json
from pathlib import Path
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from evaluation.scripts import benchmark_readiness as readiness


def example():
    identity = {
        key: readiness.METRIC if key == "metric_version" else
        f"{i:040x}" if key in ("code_sha", "tree_sha") else f"{i:064x}"
        for i, key in enumerate(readiness.IDENTITY, 1)
    }
    limits = {
        "python": "3.11.0", "torch": "2.10.0", "cpu_threads": 4,
        "ram_available_bytes": 8 * 2**30, "disk_free_bytes": 20 * 2**30,
        "requires_gpu": False, "requires_generator": True,
    }
    receipt = {"verdict": "PASS", "attestor": "fixture-reviewer",
               "code_sha": identity["code_sha"],
               "protocol_manifest_sha256": identity["protocol_manifest_sha256"]}
    attestations = {key: dict(receipt, ref=f"receipt:{key}") for key in readiness.ATTESTATIONS}
    for field, keys in readiness.LINKED_IDENTITIES.items():
        attestations[field].update({key: identity[key] for key in keys})
    attestations["frozen_configuration"].update(
        resource_minimums=dict(limits),
        track="whole_system",
        arm_config_sha256="c" * 64,
        model_role_applicability={"embedder": "required", "reranker": "required", "generator": "required"},
    )
    attestations["local_generator"] = dict(receipt, ref="receipt:local-generator")
    models = {
        role: {"model_id": "invented-org/fixture-" + role, "revision": "a" * 40,
               "files_manifest_sha256": "b" * 64, "format": "safetensors"}
        for role in ("embedder", "reranker", "generator")
    }
    return {
        "schema_version": 1, "expected": identity, "observed": dict(identity),
        "identity_provenance": {
            key: {"expected_ref": f"lock:{key}", "observed_ref": f"receipt:{key}",
                  "observed_mode": "attested"} for key in identity
        },
        "resource_minimums": limits,
        "host": {"python": "3.12.5", "torch": "2.10.0+cpu", "cpu_threads": 8,
                 "ram_available_bytes": 12 * 2**30, "disk_free_bytes": 30 * 2**30},
        "expected_models": models,
        "observed_models": {role: dict(pin, trust_remote_code=False) for role, pin in models.items()},
        "attestations": attestations,
    }


class ReadinessTests(unittest.TestCase):
    def check(self, envelope, key, status, reason, **kwargs):
        result = readiness.assess(envelope, **kwargs)
        found = {g["name"]: (g["status"], g["reason"]) for g in result["gates"]}
        self.assertEqual(found[key], (status, reason))
        self.assertEqual(result["benchmark_status"], "BENCHMARK NOT RUN")
        if status in ("FAIL", "PENDING"):
            self.assertEqual(result["readiness"], "BLOCKED")
        return result

    def test_complete_fixture_is_only_ready_for_review(self):
        result = self.check(example(), "gpu", "N/A", "NOT_REQUIRED_BY_LOCK")
        self.assertEqual(result["readiness"], "READY_FOR_REVIEW")
        self.assertNotIn("SUCCESS", json.dumps(result))
        self.assertIn("| gpu | N/A |", readiness.markdown(result))

    def test_coherent_scope_qrels_and_index_bindings_pass(self):
        e = example()
        for key in ("independent_scope", "annotation_readiness", "index_embedding_parity"):
            with self.subTest(key=key):
                self.check(e, key, "PASS", "ATTESTED_LINK_MATCH")

    def test_matching_envelope_hashes_do_not_hide_a_different_scope_split(self):
        e = example()
        self.assertEqual(e["expected"], e["observed"])
        e["attestations"]["independent_scope"]["dataset_split_manifest_sha256"] = "f" * 64
        self.check(e, "independent_scope", "FAIL", "EMBEDDED_LINK_CONFLICT")

    def test_missing_approved_scope_link_blocks(self):
        e = example()
        del e["attestations"]["independent_scope"]["dataset_split_manifest_sha256"]
        self.check(e, "independent_scope", "PENDING", "EMBEDDED_LINK_UNVERIFIED")

    def test_qrels_and_index_bindings_do_not_fall_back_to_top_level_hashes(self):
        for field, key in (("annotation_readiness", "dataset_split_manifest_sha256"),
                           ("index_embedding_parity", "corpus_manifest_sha256")):
            with self.subTest(field=field):
                e = example()
                e["attestations"][field][key] = "f" * 64
                self.check(e, field, "FAIL", "EMBEDDED_LINK_CONFLICT")
                e["attestations"][field][key] = None
                self.check(e, field, "PENDING", "EMBEDDED_LINK_UNVERIFIED")

    def test_untyped_scope_link_is_invalid(self):
        e = example()
        e["attestations"]["independent_scope"]["dataset_split_manifest_sha256"] = "fixture:dev"
        self.check(e, "independent_scope", "FAIL", "EMBEDDED_LINK_FORMAT")

    def test_missing_identity_is_not_inferred_from_the_lock(self):
        e = example()
        del e["observed"]["dataset_split_manifest_sha256"]
        self.check(e, "dataset_split_manifest_sha256", "PENDING", "IDENTITY_MISSING")

    def test_index_checksum_mismatch(self):
        e = example()
        e["observed"]["index_manifest_sha256"] = "f" * 64
        self.check(e, "index_manifest_sha256", "FAIL", "IDENTITY_MISMATCH")

    def test_invalid_and_zero_digests(self):
        for value in ("a" * 63, "A" * 64, "0" * 64, "../invented"):
            with self.subTest(value=value):
                e = example()
                e["observed"]["qrels_manifest_sha256"] = value
                self.check(e, "qrels_manifest_sha256", "FAIL", "IDENTITY_FORMAT")

    def test_historical_and_unknown_metrics_rejected(self):
        for v in ("occurrence-credit-v1", "unknown"):
            with self.subTest(metric=v):
                e = example()
                e["expected"]["metric_version"] = e["observed"]["metric_version"] = v
                self.check(e, "metric_version", "FAIL", "METRIC_NOT_APPROVED_FOR_NEW_RUN")

    def test_lock_copy_is_not_observation(self):
        e = example()
        p = e["identity_provenance"]["code_sha"]
        p["observed_ref"] = p["expected_ref"]
        self.check(e, "code_sha", "FAIL", "OBSERVATION_IS_LOCK_COPY")

    def test_recomputed_digest_uses_injected_logical_probe_only(self):
        e = example()
        key = "authorized_scope_sha256"
        e["identity_provenance"][key]["observed_mode"] = "recomputed"
        self.check(e, key, "PENDING", "RECOMPUTATION_UNVERIFIED")
        source = {key: e["observed"][key]}
        self.check(e, key, "PASS", "IDENTITY_MATCH", digest_probe=source.get)
        self.check(e, key, "FAIL", "OBSERVATION_CONFLICT", digest_probe=lambda k: "b" * 64)
        with patch.object(Path, "read_bytes", side_effect=AssertionError("unexpected read")):
            self.check(e, key, "PASS", "IDENTITY_MATCH", digest_probe=source.get)

    def test_model_and_scope_failures_are_blocking(self):
        for key in ("model_cache", "model_revision", "model_checksums", "loader_safety",
                    "independent_scope", "offline_isolation"):
            with self.subTest(key=key):
                e = example()
                e["attestations"][key]["verdict"] = "FAIL"
                self.check(e, key, "FAIL", "EVIDENCE_NOT_CLEARED")

    def test_model_revision_checksum_cache_and_loader(self):
        for key, value, reason in (
            ("revision", "c" * 40, "MODEL_PIN_MISMATCH"),
            ("files_manifest_sha256", "c" * 64, "MODEL_PIN_MISMATCH"),
            ("trust_remote_code", True, "MODEL_LOADER_UNSAFE"),
        ):
            with self.subTest(key=key):
                e = example()
                e["observed_models"]["embedder"][key] = value
                self.check(e, "model_inventory", "FAIL", reason)
        e = example()
        e["observed_models"] = {}
        self.check(e, "model_inventory", "PENDING", "MODEL_CACHE_MISSING")

    def test_bin_loader_requires_opt_in_weights_only_and_torch_floor(self):
        e = example()
        e["expected_models"]["embedder"].update(format="bin", allow_eval_bin=True)
        e["observed_models"]["embedder"].update(format="bin", weights_only=True)
        e["host"]["torch"] = "2.9.1"
        self.check(e, "model_inventory", "FAIL", "MODEL_LOADER_UNSAFE")
        e["host"]["torch"] = "2.10.0+cpu"
        self.check(e, "model_inventory", "PASS", "MODEL_PINS_MATCH")
        e["observed_models"]["embedder"]["weights_only"] = False
        self.check(e, "model_inventory", "FAIL", "MODEL_LOADER_UNSAFE")

    def test_unconfirmed_annotation_and_runtime_mapping(self):
        for key in ("annotation_readiness", "runtime_mapping", "cor03"):
            with self.subTest(key=key):
                e = example()
                del e["attestations"][key]
                self.check(e, key, "PENDING", "RECEIPT_MISSING")

    def test_cor03_must_match_exact_code_and_protocol(self):
        for key, value in (("code_sha", "d" * 40), ("protocol_manifest_sha256", "e" * 64)):
            with self.subTest(key=key):
                e = example()
                e["attestations"]["cor03"][key] = value
                self.check(e, "cor03", "FAIL", "RECEIPT_WRONG_LOCK")

    def test_complete_approved_whole_system_covers_all_required_roles(self):
        e = example()
        result = self.check(e, "model_role_coverage", "PASS", "MODEL_POLICY_APPROVED_FOR_LOCK")
        self.assertEqual(result["readiness"], "READY_FOR_REVIEW")
        self.check(e, "local_generator", "PASS", "ATTESTED_FOR_LOCK")

    def test_equal_but_incomplete_model_lists_block(self):
        e = example()
        for side in ("expected_models", "observed_models"):
            del e[side]["reranker"]
            del e[side]["generator"]
        self.assertEqual(set(e["expected_models"]), set(e["observed_models"]))
        self.check(e, "model_inventory", "PENDING", "MODEL_REQUIRED_PIN_MISSING")

    def test_resource_flag_cannot_make_whole_system_generator_not_applicable(self):
        e = example()
        e["resource_minimums"]["requires_generator"] = False
        e["attestations"]["frozen_configuration"]["resource_minimums"] = dict(e["resource_minimums"])
        self.check(e, "model_role_coverage", "FAIL", "MODEL_POLICY_RESOURCE_CONFLICT")
        self.check(e, "local_generator", "FAIL", "MODEL_ROLE_COVERAGE_UNVERIFIED")

    def test_retrieval_only_generator_na_requires_explicit_approved_policy(self):
        e = example()
        e["resource_minimums"]["requires_generator"] = False
        config = e["attestations"]["frozen_configuration"]
        config["resource_minimums"] = dict(e["resource_minimums"])
        config["track"] = "retrieval_only"
        roles = config["model_role_applicability"]
        del roles["generator"]
        del e["attestations"]["local_generator"]
        for side in ("expected_models", "observed_models"):
            del e[side]["generator"]
        self.check(e, "model_role_coverage", "PENDING", "MODEL_ROLE_APPLICABILITY_MISSING")
        roles["generator"] = "N/A"
        result = self.check(e, "local_generator", "N/A", "NOT_REQUIRED_BY_LOCK")
        self.assertEqual(result["readiness"], "READY_FOR_REVIEW")
        config["verdict"] = "PENDING"
        self.check(e, "model_role_coverage", "PENDING", "MODEL_POLICY_UNAPPROVED")

    def test_unapproved_extra_role_and_wrong_track_are_contradictions(self):
        e = example()
        e["expected_models"]["rogue"] = e["expected_models"]["embedder"]
        self.check(e, "model_inventory", "FAIL", "UNAPPROVED_MODEL_ROLE")
        e = example()
        e["attestations"]["frozen_configuration"]["track"] = "retrieval_only"
        self.check(e, "model_role_coverage", "FAIL", "MODEL_POLICY_TRACK_CONFLICT")

    def test_below_minimum_and_bad_resource_types(self):
        e = example()
        e["host"]["disk_free_bytes"] = 1
        self.check(e, "disk_free_bytes", "FAIL", "RESOURCE_BELOW_MINIMUM")
        e["host"]["ram_available_bytes"] = True
        self.check(e, "ram_available_bytes", "FAIL", "RESOURCE_FORMAT")
        e["host"]["torch"] = "2.10.0rc1"
        self.check(e, "torch", "FAIL", "RESOURCE_FORMAT")

    def test_resource_minima_cannot_change_without_attestation(self):
        e = example()
        e["resource_minimums"]["disk_free_bytes"] -= 1
        self.check(e, "resource_lock", "PENDING", "RESOURCE_MINIMUMS_UNVERIFIED")

    def test_generator_requires_evidence_not_a_binary_probe(self):
        e = example()
        del e["attestations"]["local_generator"]
        self.check(e, "local_generator", "PENDING", "RECEIPT_MISSING")

    def test_local_host_uses_injected_readonly_os_and_package_metadata(self):
        import types
        def read_metadata(path):
            return {"/proc/meminfo": "MemAvailable: 8192 kB\n",
                    "/sys/fs/cgroup/cpu.max": "200000 100000",
                    "/sys/fs/cgroup/memory.max": "4194304",
                    "/sys/fs/cgroup/memory.current": "1048576"}[str(path)]
        with (patch.object(readiness.os, "name", "posix"),
              patch.object(readiness.os, "sched_getaffinity", return_value=set(range(8)), create=True),
              patch.object(readiness.metadata, "version", return_value="2.10.0+cpu"),
              patch.object(readiness.shutil, "disk_usage", return_value=types.SimpleNamespace(free=100)),
              patch.object(Path, "read_text", read_metadata)):
            self.assertEqual(readiness.local_host(), {
                "python": readiness.platform.python_version(), "torch": "2.10.0+cpu",
                "cpu_threads": 2, "ram_available_bytes": 3145728, "disk_free_bytes": 100,
            })

    def cli(self, raw, mode):
        stdout = io.StringIO()
        with (patch.object(readiness.sys, "stdin", io.TextIOWrapper(io.BytesIO(raw))),
              patch.object(readiness, "local_host", side_effect=AssertionError("unexpected probe")),
              redirect_stdout(stdout)):
            code = readiness.main(["--format", mode])
        return code, stdout.getvalue()

    def test_cli_renders_same_gates_without_host_or_model_access(self):
        e = example()
        e["attestations"]["cor03"] = None
        raw = json.dumps(e).encode()
        jcode, data = self.cli(raw, "json")
        mcode, summary = self.cli(raw, "markdown")
        self.assertEqual((jcode, mcode), (2, 2))
        self.assertEqual(summary.strip(), readiness.markdown(json.loads(data)))

    def test_duplicate_keys_oversize_and_non_finite_input_fail_closed(self):
        for raw in (b'{"schema_version":1,"schema_version":1}', b"x" * (readiness.MAX_INPUT + 1),
                    b'{"schema_version":1,"host":{"x":NaN}}'):
            with self.subTest(size=len(raw)):
                code, out = self.cli(raw, "json")
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out)["gates"][0]["reason"], "ENVELOPE_UNREADABLE")


if __name__ == "__main__":
    unittest.main()
