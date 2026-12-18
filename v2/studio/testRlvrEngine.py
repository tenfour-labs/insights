"""Deterministic unit tests for Phase 6 RL Studio, ExperimentContract, Clean-Room Packaging, and Ed25519 Capabilities."""

from __future__ import annotations

import json
import sys
import tempfile
import os
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
V2_ROOT = HERE.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

from studio import rlvrEngine as re6  # noqa: E402


class TestRlvrEngine(unittest.TestCase):
    def test_experiment_contract_validation_blocks_local_only_on_remote_backend(self) -> None:
        valid = re6.validate_experiment_contract(
            {
                "mode": "guided",
                "question": "Does 50-step Tinker RLVR improve houseStyleAllPass over base?",
                "baseModel": "Qwen/Qwen3.5-4B",
                "backend": "tinker",
                "budgetCapUsd": 12.5,
                "steps": 50,
            }
        )
        self.assertEqual(valid["dataClass"], "cloudSafe")
        self.assertEqual(len(valid["contractSha256"]), 64)

        with self.assertRaises(ValueError):
            re6.validate_experiment_contract(
                {
                    "mode": "researcher",
                    "question": "Attempt leaking localOnly traces to remote backend",
                    "baseModel": "Qwen/Qwen3.5-4B",
                    "backend": "fireworks",
                    "dataClass": "localOnly",
                }
            )

    def test_clean_room_package_drops_secrets_pii_tombstones_and_blocks_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bench = root / "bench"
            cs = bench / "cloudSafe"
            cs.mkdir(parents=True)
            m_dir = root / "manifest"
            m_dir.mkdir()

            rows = [
                # Clean row
                {"id": "ok1", "messages": [{"role": "user", "content": "Write a sorting function."}, {"role": "assistant", "content": "Use sorted()."}]},
                # Secret hit row -> must drop
                {"id": "sec1", "messages": [{"role": "user", "content": "Use key sk-ant-api03-abcdefghijklmnopqrstuvwxyz1234"}]},
                # PII hit row -> must drop
                {"id": "pii1", "messages": [{"role": "user", "content": "Ping 192.168.1.10 or /Users/example/foo"}]},
                # Tombstoned row -> must drop
                {"id": "tomb1", "messages": [{"role": "user", "content": "Clean text but tombstoned id"}]},
            ]
            (cs / "train.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            (cs / "valid.jsonl").write_text(json.dumps(rows[0]) + "\n", encoding="utf-8")
            (cs / "test.jsonl").write_text(json.dumps(rows[0]) + "\n", encoding="utf-8")

            # Stale tombstones must fail closed!
            (m_dir / "tombstones.json").write_text(json.dumps({"outboundReady": False, "stale": True}), encoding="utf-8")
            blocked = re6.build_cloud_safe_package(
                benchmark_dir=bench,
                packages_dir=root / "pkgs",
                manifest_dir=m_dir,
            )
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked["code"], "tombstones_stale")

            # Ready tombstones -> clean package keeps ONLY ok1
            (m_dir / "tombstones.json").write_text(
                json.dumps({"outboundReady": True, "stale": False, "excludedEventIds": ["tomb1"]}),
                encoding="utf-8",
            )
            res = re6.build_cloud_safe_package(
                benchmark_dir=bench,
                packages_dir=root / "pkgs",
                manifest_dir=m_dir,
            )
            self.assertTrue(res["ok"])
            mf = res["manifest"]
            self.assertTrue(mf["outboundCertified"])
            self.assertEqual(mf["counts"]["train"], 1)
            self.assertEqual(mf["dropped"]["secret_hit"], 1)
            self.assertEqual(mf["dropped"]["pii_hit"], 1)
            self.assertEqual(mf["dropped"]["tombstone"], 1)

    def test_signing_keys_need_no_openssl_program(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"PATH": tmp}):
            auth = re6.CapabilityAuthority(db_path=Path(tmp) / "studio.sqlite", keys_dir=Path(tmp) / "keys")
            signature = auth._sign_ed25519(b"payload")
            self.assertTrue(auth._verify_ed25519(b"payload", signature))
            self.assertFalse(auth._verify_ed25519(b"changed", signature))
            self.assertEqual(auth.priv_path.stat().st_mode & 0o777, 0o600)

    def test_ed25519_single_use_capability_tamper_mismatch_and_replay_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            auth = re6.CapabilityAuthority(db_path=root / "studio.sqlite", keys_dir=root / "keys")
            contract = re6.validate_experiment_contract(
                {
                    "mode": "builder",
                    "question": "Verify Ed25519 single-use capability before dispatch",
                    "baseModel": "Qwen/Qwen3.5-4B",
                    "backend": "tinker",
                    "budgetCapUsd": 10.0,
                    "steps": 50,
                }
            )
            cap = auth.issue_capability(contract=contract, split_set_sha256="abc123")

            # 1. Tampered payload fails Ed25519 signature verification
            tampered = {
                "payload": {**cap["payload"], "budgetCapUsd": 9999.0},
                "signatureHex": cap["signatureHex"],
            }
            r_tamp = auth.verify_and_consume(capability=tampered, expected_split_set_sha256="abc123")
            self.assertFalse(r_tamp["ok"])
            self.assertEqual(r_tamp["code"], "invalid_signature")

            # 2. Wrong manifest hash rejected before consumption
            r_hash = auth.verify_and_consume(capability=cap, expected_split_set_sha256="different_hash")
            self.assertFalse(r_hash["ok"])
            self.assertEqual(r_hash["code"], "manifest_hash_mismatch")

            # 3. Valid verify & consume succeeds once
            r_ok = auth.verify_and_consume(capability=cap, expected_split_set_sha256="abc123")
            self.assertTrue(r_ok["ok"])

            # 4. Replay of the exact same signed token rejected atomically!
            r_replay = auth.verify_and_consume(capability=cap, expected_split_set_sha256="abc123")
            self.assertFalse(r_replay["ok"])
            self.assertEqual(r_replay["code"], "capability_already_consumed")

    def test_stage_rlvr_run_generates_backend_bundles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bench = root / "bench"
            cs = bench / "cloudSafe"
            cs.mkdir(parents=True)
            m_dir = root / "manifest"
            m_dir.mkdir()
            (m_dir / "tombstones.json").write_text(json.dumps({"outboundReady": True, "stale": False}), encoding="utf-8")
            row = {"id": "ok1", "messages": [{"role": "user", "content": "Explain binary search briefly."}]}
            for s in ("train", "valid", "test"):
                (cs / f"{s}.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

            svc = re6.RlvrService(
                db_path=root / "studio.sqlite",
                benchmark_dir=bench,
                packages_dir=root / "pkgs",
                keys_dir=root / "keys",
                manifest_dir=m_dir,
            )
            for backend, expected_file in (
                ("tinker", "tinker_job.py"),
                ("prime_intellect", "prime_rlvr.toml"),
                ("fireworks", "fireworks_rft_job.json"),
            ):
                staged = svc.stage_rlvr_run(
                    contract_input={
                        "mode": "researcher",
                        "question": f"Test {backend} clean-room RLVR bundle generation",
                        "baseModel": "Qwen/Qwen3.5-4B",
                        "backend": backend,
                        "budgetCapUsd": 15.0,
                        "steps": 50,
                    },
                    verify_and_consume_now=True,
                )
                self.assertTrue(staged["ok"], staged)
                self.assertEqual(staged["status"], "verified_dispatched_dryrun")
                self.assertTrue((Path(staged["bundleDir"]) / expected_file).is_file())
                self.assertTrue((Path(staged["bundleDir"]) / "capability.ed25519.json").is_file())

    def test_messages_only_cloud_safe_rows_require_provenance_index_and_enforce_prior_turn_tombstones(self) -> None:
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bench = root / "bench"
            cs = bench / "cloudSafe"
            cs.mkdir(parents=True)
            m_dir = root / "manifest"
            m_dir.mkdir()
            (m_dir / "tombstones.json").write_text(
                json.dumps({"outboundReady": True, "stale": False, "excludedEventIds": ["h_prior_tomb"]}),
                encoding="utf-8",
            )

            row_ok = {"messages": [{"role": "user", "content": "Explain binary search briefly."}, {"role": "assistant", "content": "Split sorted input in half each step."}]}
            row_prior_tomb = {
                "messages": [
                    {"role": "user", "content": "Earlier prompt from tombstoned turn."},
                    {"role": "assistant", "content": "Earlier reply."},
                    {"role": "user", "content": "Follow-up prompt cleanly phrased."},
                    {"role": "assistant", "content": "Follow-up reply."},
                ]
            }
            l_ok = json.dumps(row_ok, ensure_ascii=False)
            l_pt = json.dumps(row_prior_tomb, ensure_ascii=False)
            (cs / "train.jsonl").write_text(f"{l_ok}\n{l_pt}\n", encoding="utf-8")
            (cs / "valid.jsonl").write_text(f"{l_ok}\n", encoding="utf-8")
            (cs / "test.jsonl").write_text(f"{l_ok}\n", encoding="utf-8")

            # 1. Without provenanceIndex.jsonl, messages-only export must FAIL CLOSED!
            no_prov = re6.build_cloud_safe_package(
                benchmark_dir=bench,
                packages_dir=root / "pkgs_noprov",
                manifest_dir=m_dir,
            )
            self.assertFalse(no_prov["ok"])
            self.assertEqual(no_prov["code"], "unverified_lineage")

            # 2. With valid provenanceIndex.jsonl, row referencing tombstoned prior turn h_prior_tomb is dropped!
            prov_rows = [
                {
                    "id": "h_ok",
                    "split": "train",
                    "cloudSafeOrdinal": 0,
                    "rowSha256": hashlib.sha256(l_ok.encode("utf-8")).hexdigest(),
                    "sessionId": "s1",
                    "turnKey": "codex:s1:1",
                    "contributingEventIds": ["h_ok"],
                    "contributingSessionIds": ["s1"],
                    "contributingTurnKeys": ["codex:s1:1"],
                    "dataClass": "cloudSafe",
                    "buildVersion": "bv_test_1",
                },
                {
                    "id": "h_followup",
                    "split": "train",
                    "cloudSafeOrdinal": 1,
                    "rowSha256": hashlib.sha256(l_pt.encode("utf-8")).hexdigest(),
                    "sessionId": "s2",
                    "turnKey": "codex:s2:2",
                    "contributingEventIds": ["h_prior_tomb", "h_followup"],
                    "contributingSessionIds": ["s2"],
                    "contributingTurnKeys": ["codex:s2:1", "codex:s2:2"],
                    "dataClass": "cloudSafe",
                    "buildVersion": "bv_test_1",
                },
                {
                    "id": "h_ok_v",
                    "split": "valid",
                    "cloudSafeOrdinal": 0,
                    "rowSha256": hashlib.sha256(l_ok.encode("utf-8")).hexdigest(),
                    "sessionId": "s3",
                    "turnKey": "codex:s3:1",
                    "contributingEventIds": ["h_ok_v"],
                    "contributingSessionIds": ["s3"],
                    "contributingTurnKeys": ["codex:s3:1"],
                    "dataClass": "cloudSafe",
                    "buildVersion": "bv_test_1",
                },
                {
                    "id": "h_ok_t",
                    "split": "test",
                    "cloudSafeOrdinal": 0,
                    "rowSha256": hashlib.sha256(l_ok.encode("utf-8")).hexdigest(),
                    "sessionId": "s4",
                    "turnKey": "codex:s4:1",
                    "contributingEventIds": ["h_ok_t"],
                    "contributingSessionIds": ["s4"],
                    "contributingTurnKeys": ["codex:s4:1"],
                    "dataClass": "cloudSafe",
                    "buildVersion": "bv_test_1",
                },
            ]
            (bench / "provenanceIndex.jsonl").write_text(
                "\n".join(json.dumps(r) for r in prov_rows) + "\n", encoding="utf-8"
            )
            ok_pkg = re6.build_cloud_safe_package(
                benchmark_dir=bench,
                packages_dir=root / "pkgs",
                manifest_dir=m_dir,
            )
            self.assertTrue(ok_pkg["ok"], ok_pkg)
            self.assertTrue(ok_pkg["manifest"]["lineageVerified"])
            self.assertEqual(ok_pkg["manifest"]["counts"]["train"], 1)
            self.assertEqual(ok_pkg["manifest"]["dropped"]["tombstone"], 1)
            pkg_dir = Path(ok_pkg["packageDir"])
            self.assertTrue((pkg_dir / "packageLineage.jsonl").is_file())

            # 3. Tampered rowSha256 in provenanceIndex must fail closed!
            prov_rows[0]["rowSha256"] = "0" * 64
            (bench / "provenanceIndex.jsonl").write_text(
                "\n".join(json.dumps(r) for r in prov_rows) + "\n", encoding="utf-8"
            )
            bad_hash = re6.build_cloud_safe_package(
                benchmark_dir=bench,
                packages_dir=root / "pkgs_badhash",
                manifest_dir=m_dir,
            )
            self.assertFalse(bad_hash["ok"])
            self.assertEqual(bad_hash["code"], "unverified_lineage")

    def test_stage_rlvr_run_refuses_missing_package_id_tampered_bytes_and_late_tombstones(self) -> None:
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bench = root / "bench"
            cs = bench / "cloudSafe"
            cs.mkdir(parents=True)
            m_dir = root / "manifest"
            m_dir.mkdir()
            (m_dir / "tombstones.json").write_text(
                json.dumps({"outboundReady": True, "stale": False, "excludedEventIds": []}),
                encoding="utf-8",
            )
            row = {"messages": [{"role": "user", "content": "Explain binary search briefly."}]}
            line = json.dumps(row, ensure_ascii=False)
            h = hashlib.sha256(line.encode("utf-8")).hexdigest()
            prov = []
            for sp, eid in (("train", "e_tr"), ("valid", "e_va"), ("test", "e_te")):
                (cs / f"{sp}.jsonl").write_text(line + "\n", encoding="utf-8")
                prov.append({
                    "id": eid,
                    "split": sp,
                    "cloudSafeOrdinal": 0,
                    "rowSha256": h,
                    "sessionId": f"s_{sp}",
                    "turnKey": f"codex:s_{sp}:1",
                    "contributingEventIds": [eid],
                    "contributingSessionIds": [f"s_{sp}"],
                    "contributingTurnKeys": [f"codex:s_{sp}:1"],
                    "dataClass": "cloudSafe",
                    "buildVersion": "bv_stage",
                })
            (bench / "provenanceIndex.jsonl").write_text("\n".join(json.dumps(r) for r in prov) + "\n", encoding="utf-8")

            svc = re6.RlvrService(
                db_path=root / "studio.sqlite",
                benchmark_dir=bench,
                packages_dir=root / "pkgs",
                keys_dir=root / "keys",
                manifest_dir=m_dir,
            )
            contract = {
                "mode": "researcher",
                "question": "Verify strict package lookup and digest recheck",
                "baseModel": "Qwen/Qwen3.5-4B",
                "backend": "tinker",
                "budgetCapUsd": 15.0,
                "steps": 50,
            }

            # 1. Explicit nonexistent package_id must return 404 package_not_found (never silently create one)
            missing = svc.stage_rlvr_run(contract_input=contract, package_id="cs_nonexistent")
            self.assertFalse(missing["ok"])
            self.assertEqual(missing["status"], 404)
            self.assertEqual(missing["code"], "package_not_found")
            self.assertEqual(svc.list_packages(), [])

            # 2. Build package cleanly, then add a late tombstone -> stage_rlvr_run must refuse!
            created = svc.create_clean_package()
            self.assertTrue(created["ok"], created)
            pid = created["manifest"]["packageId"]
            (m_dir / "tombstones.json").write_text(
                json.dumps({"outboundReady": True, "stale": False, "excludedEventIds": ["e_tr"]}),
                encoding="utf-8",
            )
            tomb_blocked = svc.stage_rlvr_run(contract_input=contract, package_id=pid)
            self.assertFalse(tomb_blocked["ok"])
            self.assertEqual(tomb_blocked["code"], "package_contains_tombstoned_source")

            # 3. Restore clean tombstones, then tamper with 1 byte of train.jsonl on disk -> must fail closed!
            (m_dir / "tombstones.json").write_text(
                json.dumps({"outboundReady": True, "stale": False, "excludedEventIds": []}),
                encoding="utf-8",
            )
            pkg_train = Path(created["packageDir"]) / "train.jsonl"
            pkg_train.write_text(pkg_train.read_text(encoding="utf-8") + " ", encoding="utf-8")
            tampered = svc.stage_rlvr_run(contract_input=contract, package_id=pid)
            self.assertFalse(tampered["ok"])
            self.assertEqual(tampered["code"], "package_digest_mismatch")

    def test_missing_lineage_fails_closed_private_zdr_allowed_and_real_dispatch_loops(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bench = root / "bench"
            cs = bench / "cloudSafe"
            cs.mkdir(parents=True)
            m_dir = root / "manifest"
            m_dir.mkdir()
            (m_dir / "tombstones.json").write_text(json.dumps({"outboundReady": True, "stale": False}), encoding="utf-8")
            row = {"id": "ok1", "messages": [{"role": "user", "content": "Explain B-trees briefly."}, {"role": "assistant", "content": "Balanced search trees."}]}
            for s in ("train", "valid", "test"):
                (cs / f"{s}.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

            # privateZdr dataClass is allowed on remote ZDR backends
            c_zdr = re6.validate_experiment_contract(
                {
                    "mode": "researcher",
                    "question": "Validate privateZdr contract on Tinker ZDR backend",
                    "baseModel": "Qwen/Qwen4-35B-A3B",
                    "backend": "tinker",
                    "dataClass": "privateZdr",
                    "budgetCapUsd": 500.0,
                    "steps": 320,
                }
            )
            self.assertEqual(c_zdr["dataClass"], "privateZdr")

            svc = re6.RlvrService(
                db_path=root / "studio.sqlite",
                benchmark_dir=bench,
                packages_dir=root / "pkgs",
                keys_dir=root / "keys",
                manifest_dir=m_dir,
            )
            created = svc.create_clean_package()
            self.assertTrue(created["ok"])
            pid = created["manifest"]["packageId"]

            # Tinker dispatch script now contains real forward_backward + optim_step loop; Fireworks avoids removed firectl rftj
            st_tinker = svc.stage_rlvr_run(contract_input=c_zdr, package_id=pid)
            self.assertTrue(st_tinker["ok"], st_tinker)
            tinker_src = (Path(st_tinker["bundleDir"]) / "tinker_job.py").read_text(encoding="utf-8")
            self.assertIn("forward_backward", tinker_src)
            self.assertIn("optim_step", tinker_src)

            st_fw = svc.stage_rlvr_run(
                contract_input={
                    "mode": "researcher",
                    "question": "Validate Fireworks Training API migration off firectl rftj",
                    "baseModel": "accounts/fireworks/models/qwen3p8-27b",
                    "backend": "fireworks",
                    "dataClass": "privateZdr",
                    "budgetCapUsd": 100.0,
                    "steps": 50,
                },
                package_id=pid,
            )
            self.assertTrue(st_fw["ok"], st_fw)
            self.assertNotIn("firectl create rftj", st_fw["cliCommand"])
            self.assertTrue((Path(st_fw["bundleDir"]) / "fireworks_training_job.py").is_file())

            # Deleting packageLineage.jsonl must FAIL CLOSED with unverified_lineage
            (Path(created["packageDir"]) / "packageLineage.jsonl").unlink()
            blocked = svc.stage_rlvr_run(contract_input=c_zdr, package_id=pid)
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked["code"], "unverified_lineage")


if __name__ == "__main__":
    unittest.main()
