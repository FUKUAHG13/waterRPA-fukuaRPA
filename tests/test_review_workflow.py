"""审查收尾工具的真实拒绝边界；文件与 Git 对象均由测试自建。"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from scripts.check_review_workflow import (
    PENDING_FIELDS,
    REVISION,
    InvalidRecord,
    check_delivery,
    check_handoff,
    check_preimplementation_gate,
    check_report,
    check_report_preflight,
    check_review_start,
    check_test_log,
    read_json,
    read_report,
    verify_backup,
)
from scripts.test_impact import plan_impacted_tests


def manifest_digest(manifest):
    return hashlib.sha256(json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def manifest_record(commit, files):
    manifest = [{"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                for path, data in sorted(files.items())]
    return {"backup_commit": commit, "manifest": manifest, "raw_manifest_sha256": manifest_digest(manifest)}


class ReviewFixture:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="fukua-review-guard-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.report = self.root / "08_修复复验.md"
        self.ledger = self.root / "ledger.md"
        self.ledger.write_text("| `RM-20261012-368` | 未执行 |\n", encoding="utf-8")
        self.meta = {
            "workflow_schema": "fukuarpa-review-flow-v2",
            "review_rules_revision": "2026-10-15", "report_schema": "fukuarpa-review-v3",
            "verification_status": "draft", "authority_status": "working",
            "workflow_status": "repair_verification_passed", "next_action": "delivery_closeout",
            "executing_role": "B", "executing_task": "independent-review-task-002",
            "implementation_task": "implementation-task-001", "entry_mode": "user_handoff",
            "authorization_source": "测试自有需求", "handoff_file": str(self.report),
            "repair_verification_status": "passed", "required_gate_status": "passed",
            "delivery_status": "pending", "transferred_ids": ["RM-20261012-368"],
            "release_readiness": "not_evaluated",
            "independent_review_execution_status": "completed",
            "independent_review_identity_source": "测试自有独立任务记录",
            "reasoning_parameter_support": "available",
            "service_tier_parameter_support": "unavailable",
            "independent_review_configured_reasoning_effort": "max",
        }

    def write_report(self, meta=None, path=None, *, body=""):
        meta = self.meta if meta is None else meta
        path = self.report if path is None else path
        action = meta["next_action"]
        display = "提示词 " + action[7:].upper() if action.startswith("prompt_") else action
        text = "# 测试自有记录\n\n```yaml\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False)
        text += (f"```\n\n{body}流程状态：{meta['workflow_status']}\n下一步使用：{display}\n"
                 f"下一步交接文件：@file:{meta['handoff_file']}\n")
        path.write_text(text, encoding="utf-8")
        return path


class ReviewWorkflowTests(ReviewFixture, unittest.TestCase):
    def arbitration_record(self, result):
        meta = {**self.meta, "workflow_stage": "rework_arbitration", "executing_role": "C",
                "executing_task": "independent-arbitration-task-003", "arbitration_status": result,
                "workflow_status": "rework_dispute_resolved", "next_action": "prompt_9"}
        del meta["repair_verification_status"]
        if result == "blocked":
            meta.update(workflow_status="rework_factual_dispute", next_action="environment_required",
                        required_gate_status="blocked", blocked_ids=["GATE-EXAMPLE-001"])
        elif result == "maintainer_decision_required":
            meta.update(workflow_status="maintainer_decision_required", next_action="maintainer_decision",
                        maintainer_decision_ids=["DEC-EXAMPLE-001"])
        else:
            field = "action_required_ids" if result == "action_required" else "no_action_required_ids"
            meta[field] = ["FR-EXAMPLE-001"]
        return meta

    def test_c_arbitration_routes_use_c_results_including_blocked(self):
        for result in ("blocked", "action_required", "no_action_required", "maintainer_decision_required"):
            with self.subTest(result=result):
                self.write_report(self.arbitration_record(result))
                check_report(self.report, self.ledger)

    def test_c_arbitration_cannot_bypass_result_ids_or_b_requirements(self):
        for result, field in [("blocked", "blocked_ids"), ("action_required", "action_required_ids"),
                              ("no_action_required", "no_action_required_ids"),
                              ("maintainer_decision_required", "maintainer_decision_ids")]:
            with self.subTest(result=result):
                meta = self.arbitration_record(result)
                meta[field] = []
                self.write_report(meta)
                with self.assertRaises(InvalidRecord):
                    check_report(self.report, self.ledger)
        meta = self.arbitration_record("blocked")
        for extra in ({"arbitration_status": "invalid"}, {"rework_verification_status": "factual_dispute"},
                      {"workflow_stage": "rework_verification"}):
            self.write_report({**meta, **extra})
            with self.assertRaises(InvalidRecord):
                check_report(self.report, self.ledger)
        for result in (None, "blocked"):
            meta = {**self.meta, "workflow_status": "rework_factual_dispute", "next_action": "prompt_10b",
                    "unresolved_dispute_ids": ["FR-EXAMPLE-001"]}
            del meta["repair_verification_status"]
            if result is not None:
                meta["rework_verification_status"] = result
            self.write_report(meta)
            with self.assertRaises(InvalidRecord):
                check_report(self.report, self.ledger)

    def test_nonpassing_status_values_and_route_mismatches_are_rejected(self):
        base = {**self.meta, "workflow_status": "repair_changes_required", "next_action": "prompt_9",
                "repair_verification_status": "changes_required", "blocking_rework_ids": ["FR-EXAMPLE-001"]}
        for field in ("delivery_status", "independent_review_execution_status", "required_gate_status",
                      "repair_verification_status", "rework_verification_status"):
            with self.subTest(field=field):
                self.write_report({**base, field: "invalid"})
                with self.assertRaisesRegex(InvalidRecord, "枚举|路由"):
                    check_report(self.report, self.ledger)
        self.write_report({**base, "repair_verification_status": "blocked", "blocking_rework_ids": []})
        with self.assertRaisesRegex(InvalidRecord, "路由|返修"):
            check_report(self.report, self.ledger)
        self.write_report({**base, "blocking_rework_ids": []})
        with self.assertRaisesRegex(InvalidRecord, "返修"):
            check_report(self.report, self.ledger)
        for field, result, status, action, ids in [
            ("rework_verification_status", "changes_required", "rework_changes_required", "prompt_9", {"changes_required_ids": ["FR-EXAMPLE-001"]}),
            ("rework_verification_status", "blocked", "rework_verification_blocked", "environment_required", {"blocked_ids": ["GATE-EXAMPLE-001"]}),
            ("rework_verification_status", "factual_dispute", "rework_factual_dispute", "prompt_10b", {"unresolved_dispute_ids": ["FR-EXAMPLE-001"]}),
        ]:
            with self.subTest(status=status):
                meta = {**self.meta, "workflow_status": status, "next_action": action, field: result, **ids}
                del meta["repair_verification_status"]
                self.write_report(meta)
                check_report(self.report, self.ledger)

    def test_legal_failure_and_blocked_routes_remain_usable(self):
        base = {**self.meta, "required_gate_status": "blocked"}
        for status, result, action, extra in [
            ("repair_changes_required", "changes_required", "prompt_9", {"blocking_rework_ids": ["FR-EXAMPLE-001"]}),
            ("repair_verification_blocked", "blocked", "environment_required", {"blocked_ids": ["GATE-EXAMPLE-001"]}),
        ]:
            with self.subTest(status=status):
                self.write_report({**base, "workflow_status": status, "repair_verification_status": result,
                                   "next_action": action, **extra})
                check_report(self.report, self.ledger)
        self.write_report({**base, "workflow_status": "repair_verification_blocked",
                           "repair_verification_status": "blocked", "next_action": "environment_required"})
        with self.assertRaisesRegex(InvalidRecord, "阻塞"):
            check_report(self.report, self.ledger)

    def test_standard_unittest_expected_failures_and_skips_are_accepted(self):
        for with_skip in (False, True):
            source = ("import unittest\nclass T(unittest.TestCase):\n"
                      " def test_ok(self): self.assertTrue(True)\n"
                      " @unittest.expectedFailure\n def test_expected(self): self.fail('expected')\n")
            if with_skip:
                source += " @unittest.skip('test fixture')\n def test_skipped(self): self.fail('skipped')\n"
            source += "unittest.main()\n"
            result = subprocess.run([sys.executable, "-X", "utf8", "-c", source], capture_output=True,
                                    text=True, encoding="utf-8", timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(check_test_log(result.stderr, "unittest", 0), 3 if with_skip else 2)
        with self.assertRaises(InvalidRecord):
            check_test_log("Ran 2 tests in 0.1s\nOK (nonsense=1)", "unittest", 0)

    def test_unittest_uses_the_last_run_summary_when_child_prints_its_own(self):
        failure = (
            "Ran 1 test in 0.001s\r\n\r\nOK\r\nchild process finished\r\n"
            "Ran 3 tests in 0.1s\r\n\r\nFAILED (failures=1, skipped=1)\r\n"
        )
        success = (
            "Ran 1 test in 0.001s\n\nFAILED (failures=1)\nchild process finished\n"
            "Ran 4 tests in 0.2s\n\nOK (skipped=1, expected failures=1)\n"
            "Ran post-test diagnostic\nRan 2 setup probes\nRan 2 tests in a sandbox\nREAL_EXIT=0\n"
        )
        self.assertEqual(check_test_log(failure, "unittest", 1, 1), 3)
        self.assertEqual(check_test_log(success, "unittest", 0), 4)
        with self.assertRaisesRegex(InvalidRecord, "退出码"):
            check_test_log(failure, "unittest", 1)
        with self.assertRaises(InvalidRecord):
            check_test_log(failure, "unittest", 0)

    def test_unittest_rejects_a_missing_or_inconsistent_final_status(self):
        child_output = "Ran 1 test in 0.001s\n\nOK\n"
        final_count = "Ran 3 tests in 0.1s\n\n"
        for status_line, exit_code in [
            ("", 0),
            ("未确认最终结果\nOK\n", 0),
            ("FAILED (skipped=2)\n", 1),
        ]:
            with self.subTest(status_line=status_line), self.assertRaises(InvalidRecord):
                check_test_log(child_output + final_count + status_line, "unittest", exit_code, exit_code)

    def test_unittest_cannot_reuse_a_child_summary_after_a_truncated_outer_header(self):
        child_output = "Ran 1 test in 0.001s\r\n\r\nOK\r\n..\r\n"
        separator = "-" * 70
        for ending in [separator[:69], separator, separator + "\r\nRa",
                       separator + "\r\nRan 2 tes", separator + "\r\nRan 2 tests in ",
                       "Ran 2 tests in ", "Ran 2 tests in 0."]:
            with self.subTest(ending=ending), self.assertRaisesRegex(InvalidRecord, "缺少完整"):
                check_test_log(child_output + ending, "unittest", 0)

    def test_dev_dependency_changes_keep_conservative_full_selection(self):
        plan = plan_impacted_tests(["requirements-dev.txt"])
        self.assertTrue(plan.full_suite)
        self.assertIn("tests.test_review_workflow", plan.modules)

    def test_passed_review_cannot_omit_independent_execution(self):
        self.meta.pop("independent_review_execution_status")
        self.write_report()
        with self.assertRaisesRegex(InvalidRecord, "独立复核完成"):
            check_report(self.report, self.ledger)

    def test_duplicate_json_backup_keys_are_rejected(self):
        record = self.root / "backup.json"
        record.write_text('{"backup_commit":"first","backup_commit":"second"}', encoding="utf-8")
        with self.assertRaisesRegex(InvalidRecord, "重复键"):
            read_json(record)

    def test_passed_review_returns_to_a_without_being_delivery_complete(self):
        self.write_report()
        self.assertEqual(check_report(self.report, self.ledger)["delivery_status"], "pending")
        self.meta["next_action"] = "stop"
        self.write_report()
        with self.assertRaisesRegex(InvalidRecord, "路由|回交"):
            check_report(self.report, self.ledger)

    def pending_closeout_record(self):
        meta = {**self.meta, "workflow_status": "implementation_waiting_for_verification",
                "next_action": "delivery_closeout", "executing_role": "A",
                "executing_task": "implementation-task-001", "entry_mode": "same_role_continuation",
                "implementation_status": "implemented_pending_verification", "required_gate_status": "blocked"}
        del meta["repair_verification_status"]
        return meta

    def blocked_closeout_record(self):
        meta = {**self.pending_closeout_record(), "workflow_status": "delivery_blocked", "next_action": "stop",
                "delivery_status": "blocked", "unmet_required_gate_ids": ["GATE-CURRENT-001"],
                "stop_reason": "本阶段必需的隔离环境不可用，未宣告复验通过。",
                "resume_condition": "环境就绪后由原 A 补证，再交原 B 定向核实。"}
        self.ledger.write_text("| `RM-20261012-368` | 未执行 |\n| `GATE-CURRENT-001` | 受阻 |\n", encoding="utf-8")
        return meta

    def test_a_pending_closeout_is_valid_in_both_cli_forms(self):
        self.write_report(self.pending_closeout_record())
        self.assertEqual(check_report(self.report, self.ledger)["delivery_status"], "pending")
        script = Path(__file__).resolve().parents[1] / "scripts/check_review_workflow.py"
        for args in ([str(self.report), "--ledger", str(self.ledger)],
                     ["--ledger", str(self.ledger), str(self.report)]):
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, "-B", "-X", "utf8", str(script), "report", *args],
                                        capture_output=True, text=True, encoding="utf-8", timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertIn("机械校验通过", result.stdout)

    def test_pending_closeout_cannot_become_passed_complete_or_b_owned(self):
        base = self.pending_closeout_record()
        for extra in ({"executing_role": "B"}, {"executing_role": "C"},
                      {"delivery_status": "complete"}, {"delivery_status": "blocked"},
                      {"delivery_status": None}, {"next_action": "stop"},
                      {"repair_verification_status": "passed"}):
            with self.subTest(extra=extra):
                self.write_report({**base, **extra})
                with self.assertRaises(InvalidRecord):
                    check_report(self.report, self.ledger)

    def test_blocked_stop_preserves_current_gate_and_supports_either_id_bucket(self):
        base = self.blocked_closeout_record()
        for ids in ({"unmet_required_gate_ids": ["GATE-CURRENT-001"], "blocked_ids": []},
                    {"unmet_required_gate_ids": [], "blocked_ids": ["GATE-CURRENT-001"]}):
            with self.subTest(ids=ids):
                self.write_report({**base, **ids})
                meta = check_report(self.report, self.ledger)
                self.assertEqual(meta["required_gate_status"], "blocked")
                self.assertEqual(meta["delivery_status"], "blocked")
                self.assertNotIn("repair_verification_status", meta)

    def test_blocked_stop_requires_a_truthful_status_reason_and_resume_condition(self):
        base = self.blocked_closeout_record()
        invalid = [{"executing_role": "B"}, {"delivery_status": "complete"},
                   {"required_gate_status": "passed"}, {"required_gate_status": "not_evaluated"},
                   {"unmet_required_gate_ids": [], "blocked_ids": []}, {"release_readiness": "ready"}]
        invalid += [{field: value} for field in ("stop_reason", "resume_condition") for value in (None, "", "  ")]
        for extra in invalid:
            with self.subTest(extra=extra):
                self.write_report({**base, **extra})
                with self.assertRaises(InvalidRecord):
                    check_report(self.report, self.ledger)

    def test_blocked_stop_ids_need_actual_ledger_registration(self):
        meta = self.blocked_closeout_record()
        self.write_report(meta)
        with self.assertRaises(InvalidRecord):
            check_report(self.report)
        self.ledger.write_text("| `RM-20261012-368` | 未执行 |\n正文提到 GATE-CURRENT-001。\n", encoding="utf-8")
        with self.assertRaisesRegex(InvalidRecord, "漏登"):
            check_report(self.report, self.ledger)

    def test_invalid_report_enum_and_duplicate_yaml_are_rejected(self):
        self.meta["verification_status"] = "working"
        self.write_report()
        with self.assertRaisesRegex(InvalidRecord, "枚举"):
            check_report(self.report, self.ledger)
        text = self.report.read_text(encoding="utf-8").replace(
            "```yaml\n", "```yaml\nnext_action: stop\n", 1)
        self.report.write_text(text, encoding="utf-8")
        with self.assertRaisesRegex(InvalidRecord, "唯一"):
            check_report(self.report, self.ledger)

    def test_footer_cannot_disagree_with_header(self):
        self.write_report()
        self.report.write_text(self.report.read_text(encoding="utf-8").replace(
            "下一步使用：delivery_closeout", "下一步使用：stop"), encoding="utf-8")
        with self.assertRaisesRegex(InvalidRecord, "三行"):
            check_report(self.report, self.ledger)

    def test_unknown_workflow_status_cannot_pass_even_with_matching_footer(self):
        self.meta["workflow_status"] = "anything_done"
        self.write_report()
        with self.assertRaisesRegex(InvalidRecord, "路由"):
            check_report(self.report, self.ledger)

    def test_body_mentions_are_not_ledger_registration(self):
        self.write_report()
        self.ledger.write_text("正文提到 RM-20261012-368，但没有登记行。", encoding="utf-8")
        with self.assertRaisesRegex(InvalidRecord, "漏登"):
            check_report(self.report, self.ledger)

    def test_passed_record_cannot_drop_blocking_gate(self):
        self.meta["unmet_required_gate_ids"] = ["GATE-SOURCE-S11"]
        self.write_report()
        with self.assertRaisesRegex(InvalidRecord, "阻塞"):
            check_report(self.report, self.ledger)

    def test_completed_report_accepts_optional_model_metadata(self):
        cases = (
            {},
            {"required_independent_review_model": "gpt-6.1-sol",
             "model_parameter_support": "available",
             "independent_review_configured_model": "gpt-6.1-sol",
             "independent_review_model": "unknown"},
            {"model_parameter_support": "available",
             "independent_review_configured_model": "gpt-6.2-sol",
             "independent_review_model": "gpt-6.2-sol"},
            {"independent_review_model": "external-platform-reviewer"},
        )
        for model_metadata in cases:
            with self.subTest(model_metadata=model_metadata):
                report = self.write_report({**self.meta, **model_metadata})
                check_report(report, self.ledger)

    def test_completed_report_checks_available_reasoning_and_service_tier(self):
        for overrides, parameter in (
            ({"independent_review_configured_reasoning_effort": "low"}, "reasoning"),
            ({"service_tier_parameter_support": "available",
              "independent_review_configured_service_tier": "default"}, "service_tier"),
        ):
            with self.subTest(parameter=parameter):
                report = self.write_report({**self.meta, **overrides})
                with self.assertRaisesRegex(InvalidRecord, parameter):
                    check_report(report, self.ledger)

    def test_test_results_require_nonzero_execution_and_real_summary(self):
        for runner, text in [("pytest", ""), ("pytest", "no tests ran in 0.01s"),
                             ("pytest", "3 skipped in 0.1s"), ("unittest", "Ran 0 tests in 0.0s\nOK"),
                             ("unittest", "Ran 2 tests in 0.0s\nOK (skipped=2)")]:
            with self.subTest(runner=runner, text=text), self.assertRaises(InvalidRecord):
                check_test_log(text, runner, 0)
        self.assertEqual(check_test_log("25 passed, 3 skipped in 2.0s", "pytest", 0), 25)
        self.assertEqual(check_test_log("Ran 28 tests in 2.0s\r\nOK (skipped=3)\r\n", "unittest", 0), 28)

    def test_failure_and_subfailure_cannot_be_hidden_by_exit_zero(self):
        with self.assertRaises(InvalidRecord):
            check_test_log("1 failed, 25 passed in 2.0s", "pytest", 0)
        with self.assertRaises(InvalidRecord):
            check_test_log("SUBFAILED test_a\n25 passed, 1 subtests failed in 2.0s", "pytest", 0)
        self.assertEqual(check_test_log("1 failed, 25 passed in 2.0s", "pytest", 1, 1), 26)

    def test_cli_invalid_input_returns_nonzero(self):
        self.write_report()
        self.meta["verification_status"] = "working"
        self.write_report()
        script = Path(__file__).resolve().parents[1] / "scripts/check_review_workflow.py"
        result = subprocess.run([sys.executable, "-X", "utf8", str(script), "report", str(self.report),
                                 "--ledger", str(self.ledger)], capture_output=True, text=True,
                                encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, 1)
        self.assertIn("校验未通过", result.stderr)

    def test_real_source_paths_select_this_guard(self):
        for path in ["scripts/check_review_workflow.py", "AGENTS.md", "docs/代码审查基准.md",
                     "docs/代码审查模板.md", "docs/开发备份与恢复规范.md"]:
            with self.subTest(path=path):
                self.assertIn("tests.test_review_workflow", plan_impacted_tests([path]).modules)


class RawBackupTests(ReviewFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "objects.git"
        subprocess.run(["git", "init", "--bare", str(self.repo)], capture_output=True, check=True, timeout=15)

    def git(self, *args, data=None):
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Review guard",
                               "-c", "user.email=review-test@example.invalid", *args], input=data,
                              capture_output=True, check=True, timeout=15).stdout

    def commit(self, data, parent=None):
        oid = self.git("hash-object", "-w", "--stdin", data=data).decode().strip()
        tree = self.git("mktree", data=f"100644 blob {oid}\talpha.txt\n".encode()).decode().strip()
        args = ["commit-tree", tree]
        if parent:
            args += ["-p", parent]
        return self.git(*args, data=b"test-only\n").decode().strip()

    def test_git_commit_presence_cannot_replace_raw_byte_match(self):
        commit = self.commit(b"one\ntwo\n")
        record = manifest_record(commit, {"alpha.txt": b"one\r\ntwo\r\n"})
        with self.assertRaisesRegex(InvalidRecord, "原始字节"):
            verify_backup(record, self.repo)
        record = manifest_record(commit, {"alpha.txt": b"one\ntwo\n"})
        self.assertEqual(verify_backup(record, self.repo), 1)

    def test_raw_binary_backup_and_manifest_integrity(self):
        data = b"\x00\xff\r\n\x01"
        commit = self.commit(data)
        record = manifest_record(commit, {"alpha.txt": data})
        self.assertEqual(verify_backup(record, self.repo), 1)
        record["raw_manifest_sha256"] = "0" * 64
        with self.assertRaisesRegex(InvalidRecord, "总指纹"):
            verify_backup(record, self.repo)

    def test_missing_file_or_duplicate_path_cannot_pass(self):
        commit = self.commit(b"one")
        record = manifest_record(commit, {"other.txt": b"one"})
        with self.assertRaisesRegex(InvalidRecord, "文件集"):
            verify_backup(record, self.repo)
        record = manifest_record(commit, {"../escape": b"one"})
        with self.assertRaisesRegex(InvalidRecord, "安全"):
            verify_backup(record, self.repo)

    def legacy_delivery(self):
        commit = self.commit(b"legacy\r\n")
        record = manifest_record(commit, {"alpha.txt": b"legacy\r\n"})
        record.update(checkpoint_kind="development", backup_status="verified",
                      remote_retrieved_commit=commit, verified_at="2026-10-15")
        (self.root / "backup.json").write_text(json.dumps(record), encoding="utf-8")
        self.meta.update(review_rules_revision="2026-10-09", next_action="stop", reviewed_commit=commit)
        self.write_report()
        delivery = self.root / "11_交付收尾.md"
        meta = {**self.meta, "review_rules_revision": "2026-10-15", "executing_role": "A",
                "executing_task": "implementation-task-001", "workflow_status": "delivery_complete",
                "entry_mode": "review_result_return",
                "delivery_status": "complete", "handoff_file": str(delivery),
                "review_report": self.report.name, "backup_record": "backup.json"}
        del meta["repair_verification_status"]
        self.write_report(meta, delivery)
        return delivery, meta

    def test_complete_legacy_evidence_can_close_without_rewriting_history(self):
        delivery, delivery_meta = self.legacy_delivery()
        original = self.report.read_bytes()
        self.assertEqual(check_delivery(delivery, self.repo, self.ledger), 1)
        self.assertEqual(self.report.read_bytes(), original)
        with self.assertRaisesRegex(InvalidRecord, "历史报告"):
            check_report(self.report, self.ledger)
        for field in ("executing_task", "implementation_task", "reviewed_commit"):
            with self.subTest(field=field):
                meta = {**self.meta, field: "unknown"}
                self.write_report(meta)
                with self.assertRaises(InvalidRecord):
                    check_delivery(delivery, self.repo, self.ledger)
        for extra in ({"authority_status": "superseded"},
                      {"evidence_correction_status": "pending_targeted_verification"}):
            self.write_report({**self.meta, **extra})
            with self.assertRaisesRegex(InvalidRecord, "取代|补核"):
                check_delivery(delivery, self.repo, self.ledger)
        self.write_report({**self.meta, "implementation_task": "unknown"})
        self.write_report({**delivery_meta, "executing_task": "unknown"}, delivery)
        with self.assertRaisesRegex(InvalidRecord, "身份未知"):
            check_delivery(delivery, self.repo, self.ledger)

    def test_explicit_legacy_mapping_requires_bound_report_and_evidence(self):
        delivery, meta = self.legacy_delivery()
        resolved = {key: self.meta[key] for key in ("executing_task", "implementation_task", "reviewed_commit")}
        self.meta.update(executing_task="unknown", implementation_task="unknown", reviewed_commit="旧记录文本")
        self.write_report()
        original = self.report.read_bytes()
        evidence = self.root / "evidence.txt"
        evidence.write_text("测试自有任务与原始对象比对证据；只供合成夹具", encoding="utf-8")
        mapping = {**resolved, "review_report_sha256": hashlib.sha256(original).hexdigest(),
                   "identity_evidence": evidence.name, "object_evidence": evidence.name}
        path = self.root / "legacy_mapping.json"
        path.write_text(json.dumps(mapping), encoding="utf-8")
        meta["legacy_review_mapping"] = path.name
        self.write_report(meta, delivery)
        self.assertEqual(check_delivery(delivery, self.repo, self.ledger), 1)
        self.assertEqual(self.report.read_bytes(), original)
        mapping["review_report_sha256"] = "0" * 64
        path.write_text(json.dumps(mapping), encoding="utf-8")
        with self.assertRaisesRegex(InvalidRecord, "旧报告.*指纹"):
            check_delivery(delivery, self.repo, self.ledger)
        mapping["review_report_sha256"] = hashlib.sha256(original).hexdigest()
        mapping["identity_evidence"] = "missing.txt"
        path.write_text(json.dumps(mapping), encoding="utf-8")
        with self.assertRaises(InvalidRecord):
            check_delivery(delivery, self.repo, self.ledger)

    def test_delivery_requires_same_reviewed_tree_and_original_a(self):
        reviewed = self.commit(b"one\r\n")
        checkpoint = self.commit(b"one\r\n", parent=reviewed)
        record = manifest_record(checkpoint, {"alpha.txt": b"one\r\n"})
        record.update(checkpoint_kind="development", backup_status="verified",
                      remote_retrieved_commit=checkpoint, verified_at="2026-10-15")
        (self.root / "backup.json").write_text(json.dumps(record), encoding="utf-8")
        self.meta["reviewed_commit"] = reviewed
        self.write_report()
        delivery = self.root / "11_交付收尾.md"
        meta = {**self.meta, "executing_role": "A", "executing_task": "implementation-task-001",
                "entry_mode": "review_result_return",
                "workflow_status": "delivery_complete", "next_action": "stop", "delivery_status": "complete",
                "handoff_file": str(delivery), "review_report": self.report.name, "backup_record": "backup.json"}
        del meta["repair_verification_status"]
        self.write_report(meta, delivery)
        self.assertEqual(check_delivery(delivery, self.repo, self.ledger), 1)
        meta["executing_task"] = self.meta["executing_task"]
        self.write_report(meta, delivery)
        with self.assertRaisesRegex(InvalidRecord, "B 不得"):
            check_delivery(delivery, self.repo, self.ledger)
        meta["executing_task"] = "implementation-task-001"
        self.write_report(meta, delivery)
        record["backup_commit"] = self.commit(b"changed")
        record["remote_retrieved_commit"] = record["backup_commit"]
        (self.root / "backup.json").write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(InvalidRecord, "源码树"):
            check_delivery(delivery, self.repo, self.ledger)

    def test_complete_delivery_checks_a_current_gates_and_all_failure_buckets(self):
        delivery, base = self.legacy_delivery()
        invalid = [{"required_gate_status": value} for value in (None, "blocked", "not_evaluated")]
        invalid += [{field: ["GATE-CURRENT-001"]} for field in
                    ("unmet_required_gate_ids", "blocking_rework_ids", "changes_required_ids",
                     "new_regression_ids", "blocked_ids", "unresolved_dispute_ids")]
        for extra in invalid:
            with self.subTest(extra=extra):
                self.write_report({**base, **extra}, delivery)
                with self.assertRaises(InvalidRecord):
                    check_delivery(delivery, self.repo, self.ledger)

    def test_release_only_blocker_can_remain_open_after_same_tree_delivery(self):
        delivery, meta = self.legacy_delivery()
        self.ledger.write_text("| `RM-20261012-368` | 未执行 |\n| `GATE-RELEASE-001` | 发布前必需 |\n", encoding="utf-8")
        # 同时验证当前规则的 B 通过记录，避免只靠历史兼容路径证明三态分离。
        self.meta.update(review_rules_revision="2026-10-15", next_action="delivery_closeout",
                         release_readiness="blocked", pending_release_gate_ids=["GATE-RELEASE-001"])
        self.write_report()
        meta.update(release_readiness="blocked", pending_release_gate_ids=["GATE-RELEASE-001"])
        self.write_report(meta, delivery)
        self.assertEqual(check_delivery(delivery, self.repo, self.ledger), 1)
        observed = check_report(delivery, self.ledger)
        self.assertEqual(observed["required_gate_status"], "passed")
        self.assertEqual(observed["release_readiness"], "blocked")
        self.assertEqual(observed["pending_release_gate_ids"], ["GATE-RELEASE-001"])

    def test_blocked_stop_never_passes_complete_delivery_validation(self):
        delivery, meta = self.legacy_delivery()
        meta.update(workflow_status="delivery_blocked", delivery_status="blocked",
                    required_gate_status="blocked", unmet_required_gate_ids=["GATE-CURRENT-001"],
                    stop_reason="原 B 的必要验证受环境阻塞。", resume_condition="环境恢复后交原 B 定向补核。")
        self.ledger.write_text("| `RM-20261012-368` | 未执行 |\n| `GATE-CURRENT-001` | 受阻 |\n", encoding="utf-8")
        self.write_report(meta, delivery)
        self.assertEqual(check_report(delivery, self.ledger)["delivery_status"], "blocked")
        with self.assertRaisesRegex(InvalidRecord, "仅校验 complete"):
            check_delivery(delivery, self.repo, self.ledger)

    def current_delivery(self, *, local=False, no_changes=False, finalization=True, revision="2026-12-02"):
        body_data = b"body\r\n"
        final_data = b"version and log finalized\r\n" if finalization else body_data
        body_commit = None if local else self.commit(body_data)
        final_commit = self.commit(final_data, parent=body_commit) if finalization and not local else body_commit
        body_record = manifest_record(body_commit, {"alpha.txt": body_data})
        backup = manifest_record(final_commit, {"alpha.txt": final_data})
        backup_path = self.root / "backup.json"
        if local:
            self.repo = self.root / "local-repo"
            subprocess.run(["git", "init", str(self.repo)], capture_output=True, check=True, timeout=15)
            backup_path = self.repo / ".scratch/archive/backup.json"
            snapshot = backup_path.parent / "snapshot"
            snapshot.mkdir(parents=True)
            (snapshot / "alpha.txt").write_bytes(final_data)
            backup.update(backup_status="local_only", checkpoint_kind="none", snapshot_dir="snapshot")
        else:
            backup.update(backup_status="verified", checkpoint_kind="development",
                          remote_retrieved_commit=final_commit, verified_at="2026-11-30")
        backup_path.write_text(json.dumps(backup), encoding="utf-8")
        self.ledger.write_text("| RM-20261012-368 | 未执行 |\n| GATE-RELEASE-001 | 发布前必需 |\n", encoding="utf-8")
        body = {**self.meta, "review_rules_revision": revision, "report_id": "REVIEW-20261130-001",
                "release_readiness": "blocked", "pending_release_gate_ids": ["GATE-RELEASE-001"],
                "reviewed_raw_manifest_sha256": body_record["raw_manifest_sha256"],
                "finalization_required": finalization}
        if finalization:
            body_file = self.root / "body.json"
            body_file.write_text(json.dumps(body_record), encoding="utf-8")
            body["reviewed_manifest_record"] = body_file.name
        if no_changes:
            body.update(workflow_status="review_no_changes_verified", workflow_stage="issue_verification")
            del body["repair_verification_status"]
            del body["finalization_required"]
        self.write_report(body)
        review_path = self.report
        final_review = None
        if finalization:
            review_path = self.root / "12_B_最终增量.md"
            final_review = {**body, "workflow_stage": "final_increment_review", "workflow_status": "final_increment_passed",
                            "handoff_file": str(review_path), "previous_verified_handoff": self.report.name,
                            "body_reviewed_raw_manifest_sha256": body["reviewed_raw_manifest_sha256"],
                            "reviewed_raw_manifest_sha256": backup["raw_manifest_sha256"]}
            del final_review["repair_verification_status"]
            del final_review["finalization_required"]
            del final_review["reviewed_manifest_record"]
            self.write_report(final_review, review_path)
        delivery = self.root / "11_交付收尾.md"
        meta = {"workflow_schema": body["workflow_schema"], "review_rules_revision": revision, "report_id": body["report_id"],
                "executing_role": "A", "executing_task": body["implementation_task"],
                "workflow_stage": "delivery", "workflow_status": "delivery_local_only" if local else "delivery_complete",
                "next_action": "stop", "delivery_status": "local_only" if local else "complete",
                "entry_mode": "review_result_return", "authorization_source": "测试自有授权", "handoff_file": str(delivery),
                "required_gate_status": "passed", "review_report": review_path.name, "backup_record": str(backup_path),
                "release_readiness": "blocked", "pending_release_gate_ids": ["GATE-RELEASE-001"]}
        if local:
            meta["local_only_reason"] = "测试维护者明确禁止提交与推送"
        self.write_report(meta, delivery)
        return delivery, meta, review_path, final_review, body, backup

    def inherited_delivery(self):
        delivery, meta, _, _, _, _ = self.current_delivery(
            local=True, no_changes=True, finalization=False, revision="2026-12-05",
        )
        carried = {field: ["FR-PRIOR-001"] for field in PENDING_FIELDS}
        with self.ledger.open("a", encoding="utf-8") as stream:
            stream.write("| FR-PRIOR-001 | 上轮待办 |\n")
        previous = self.root / "上轮原 A 交验.md"
        prior_meta = {**meta, **carried, "review_rules_revision": "2026-12-02",
                      "report_id": "REVIEW-20261129-001", "handoff_file": str(previous)}
        self.write_report(prior_meta, previous)
        # The old artifact's byte fingerprint includes its line endings.
        previous.write_bytes(previous.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        fingerprint = hashlib.sha256(previous.read_bytes()).hexdigest()
        carried["pending_release_gate_ids"] += meta["pending_release_gate_ids"]
        return delivery, {**meta, **carried, "previous_delivery_sha256": fingerprint}, previous

    def test_new_draft_and_zero_change_delivery_require_the_pinned_previous_report(self):
        delivery, meta, previous = self.inherited_delivery()
        self.write_report(meta, delivery)
        draft = self.root / "初审.md"
        draft_meta = {**meta, "entry_mode": "user_handoff", "workflow_stage": "draft_review",
                      "workflow_status": "draft_created", "next_action": "prompt_2",
                      "handoff_file": str(draft)}
        self.write_report(draft_meta, draft)
        with self.assertRaisesRegex(InvalidRecord, "--previous-delivery"):
            check_report(draft, self.ledger)
        with self.assertRaisesRegex(InvalidRecord, "--previous-delivery"):
            check_delivery(delivery, self.repo, self.ledger)
        for kind, path, extra in (
            ("report", draft, []), ("delivery", delivery, ["--repo", str(self.repo)]),
        ):
            with self.subTest(kind=kind):
                command = [sys.executable, "-B", str(Path(__file__).resolve().parents[1]
                           / "scripts" / "check_review_workflow.py"), kind, str(path), *extra,
                           "--ledger", str(self.ledger), "--previous-delivery", str(previous)]
                result = subprocess.run(command, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
        self.write_report({**draft_meta, "pending_evidence_ids": []}, draft)
        with self.assertRaisesRegex(InvalidRecord, "pending_evidence_ids=FR-PRIOR-001"):
            check_report(draft, self.ledger, previous_delivery=previous)
        self.assertEqual(check_delivery(delivery, self.repo, self.ledger, previous_delivery=previous), 1)

    def test_delivery_cannot_silently_drop_any_inherited_field(self):
        delivery, meta, previous = self.inherited_delivery()
        for field in PENDING_FIELDS:
            with self.subTest(field=field):
                remaining = [item for item in meta[field] if item != "FR-PRIOR-001"]
                self.write_report({**meta, field: remaining}, delivery)
                with self.assertRaisesRegex(InvalidRecord, f"{field}=FR-PRIOR-001"):
                    check_delivery(delivery, self.repo, self.ledger, previous_delivery=previous)

    def test_inherited_disposition_is_exact_and_requires_a_separate_file(self):
        delivery, meta, previous = self.inherited_delivery()
        proof = self.root / "有权角色结论.md"
        proof.write_text("核对原证据后关闭 FR-PRIOR-001 的该项补证。", encoding="utf-8")
        entry = {"field": "pending_evidence_ids", "id": "FR-PRIOR-001", "evidence": str(proof)}
        for entries, message in (
            ([entry, entry], "处置重复"),
            ([{**entry, "field": "pending_risk_ids"}], "不对应缺项"),
            ([{**entry, "evidence": str(delivery)}], "缺少独立处置依据"),
            ([{**entry, "evidence": str(self.root / "absent.md")}], "缺少独立处置依据"),
        ):
            with self.subTest(entries=entries):
                self.write_report({**meta, "pending_evidence_ids": [], "inherited_pending_dispositions": entries},
                                  delivery)
                with self.assertRaisesRegex(InvalidRecord, message):
                    check_delivery(delivery, self.repo, self.ledger, previous_delivery=previous)
        self.write_report({**meta, "pending_evidence_ids": [], "inherited_pending_dispositions": [entry]}, delivery)
        self.assertEqual(check_delivery(delivery, self.repo, self.ledger, previous_delivery=previous), 1)

    def test_cross_round_source_must_match_original_bytes_and_be_another_a_delivery(self):
        delivery, meta, previous = self.inherited_delivery()
        self.write_report(meta, delivery)
        previous.write_bytes(previous.read_bytes() + b"\r\n")
        with self.assertRaisesRegex(InvalidRecord, "原字节 SHA-256"):
            check_delivery(delivery, self.repo, self.ledger, previous_delivery=previous)
        same_round = {**meta, "handoff_file": str(previous), "review_rules_revision": "2026-12-02"}
        self.write_report(same_round, previous)
        fingerprint = hashlib.sha256(previous.read_bytes()).hexdigest()
        self.write_report({**meta, "previous_delivery_sha256": fingerprint}, delivery)
        with self.assertRaisesRegex(InvalidRecord, "另一轮有效的原 A 交验"):
            check_delivery(delivery, self.repo, self.ledger, previous_delivery=previous)

    def test_current_a_report_rejects_a_review_task_in_implementation_task(self):
        delivery, meta, _, _, body, _ = self.current_delivery(local=True)
        for identity in (None, meta["executing_task"]):
            with self.subTest(identity=identity):
                self.write_report({**meta, "implementation_task": identity}, delivery)
                check_delivery(delivery, self.repo, self.ledger)
        self.write_report({**meta, "implementation_task": body["executing_task"]}, delivery)
        with self.assertRaisesRegex(InvalidRecord, "implementation_task"):
            check_report(delivery, self.ledger)
        with self.assertRaisesRegex(InvalidRecord, "implementation_task"):
            check_delivery(delivery, self.repo, self.ledger)

    def test_previous_manual_delivery_keeps_its_existing_actor_contract(self):
        delivery, meta, _, _, body, _ = self.current_delivery(local=True, revision="2026-11-30")
        self.write_report({**meta, "implementation_task": body["executing_task"]}, delivery)
        check_delivery(delivery, self.repo, self.ledger)

    def test_delivery_rejects_manual_revisions_mixed_within_one_round(self):
        delivery, _, review_path, final, body, _ = self.current_delivery(local=True)
        self.write_report({**body, "review_rules_revision": "2026-11-30"})
        with self.assertRaisesRegex(InvalidRecord, "同轮主体"):
            check_delivery(delivery, self.repo, self.ledger)
        self.write_report(body)
        self.write_report({**final, "review_rules_revision": "2026-11-30"}, review_path)
        with self.assertRaisesRegex(InvalidRecord, "同轮同修订"):
            check_delivery(delivery, self.repo, self.ledger)

    def test_final_increment_can_change_tree_and_omit_or_change_model(self):
        delivery, _, review_path, final_review, body, backup = self.current_delivery()
        self.assertNotEqual(body["reviewed_raw_manifest_sha256"], backup["raw_manifest_sha256"])
        body["independent_review_model"] = "一个临时选用的型号"
        self.write_report(body)
        for extras in ({}, {"independent_review_model": "unknown"}, {"independent_review_model": "another-model"}):
            with self.subTest(extras=extras):
                self.write_report({**final_review, **extras}, review_path)
                self.assertEqual(check_delivery(delivery, self.repo, self.ledger), 1)

    def test_current_delivery_cannot_bypass_final_increment_or_reuse_wrong_object(self):
        delivery, meta, review_path, final_review, body, backup = self.current_delivery()
        cases = (
            ({"review_report": self.report.name}, "最终增量"),
            ({"legacy_review_mapping": "legacy.json"}, "旧映射"),
            ({"pending_release_gate_ids": []}, "发布待办"),
            ({"release_readiness": "ready"}, "发布 ready"),
            ({"release_readiness": "ready", "pending_release_gate_ids": []}, "发布状态"),
            ({"required_gate_status": "blocked"}, "必需门禁"),
            ({"review_rules_revision": "2026-10-15"}, "当前交付规则"),
        )
        for changes, error in cases:
            with self.subTest(changes=changes):
                self.write_report({**meta, **changes}, delivery)
                with self.assertRaisesRegex(InvalidRecord, error):
                    check_delivery(delivery, self.repo, self.ledger)
        self.write_report(meta, delivery)
        for changes, error in (
            ({"executing_task": "new-reviewer"}, "原 B"),
            ({"authority_status": "superseded"}, "取代"),
            ({"pending_release_gate_ids": []}, "发布待办"),
            ({"report_id": "REVIEW-20261130-002"}, "同轮"),
            ({"reviewed_raw_manifest_sha256": "f" * 64}, "最终清单不一致"),
            ({"body_reviewed_raw_manifest_sha256": backup["raw_manifest_sha256"]}, "主体对象相同"),
        ):
            with self.subTest(changes=changes):
                self.write_report({**final_review, **changes}, review_path)
                with self.assertRaisesRegex(InvalidRecord, error):
                    check_delivery(delivery, self.repo, self.ledger)
        self.write_report(final_review, review_path)
        for changes, error in (
            ({"finalization_required": None}, "是否需要最终增量"),
            ({"review_rules_revision": "2026-10-15"}, "主体通过"),
            ({"reviewed_raw_manifest_sha256": "e" * 64}, "主体对象不一致"),
            ({"release_readiness": "not_evaluated"}, "发布状态"),
        ):
            with self.subTest(changes=changes):
                self.write_report({**body, **changes})
                with self.assertRaisesRegex(InvalidRecord, error):
                    check_delivery(delivery, self.repo, self.ledger)

    def test_zero_change_can_reuse_checkpoint_without_a_new_commit(self):
        delivery, _, _, _, body, _ = self.current_delivery(no_changes=True, finalization=False)
        self.assertEqual(check_delivery(delivery, self.repo, self.ledger), 1)
        for extra in ({"finalization_required": True}, {"accepted_change_ids": ["FR-001"]}):
            self.write_report({**body, **extra})
            with self.assertRaisesRegex(InvalidRecord, "零修改"):
                check_delivery(delivery, self.repo, self.ledger)

    def test_b_can_explicitly_bind_an_already_final_body(self):
        delivery, _, _, _, _, _ = self.current_delivery(finalization=False)
        self.assertEqual(check_delivery(delivery, self.repo, self.ledger), 1)

    def test_local_only_requires_actual_final_bytes_and_explicit_limit(self):
        delivery, meta, _, _, _, backup = self.current_delivery(local=True)
        self.assertEqual(check_delivery(delivery, self.repo, self.ledger), 1)
        self.write_report({**meta, "local_only_reason": None}, delivery)
        with self.assertRaisesRegex(InvalidRecord, "限权来源"):
            check_delivery(delivery, self.repo, self.ledger)
        self.write_report(meta, delivery)
        backup_path = Path(meta["backup_record"])
        snapshot = backup_path.parent / "snapshot"
        data = (snapshot / "alpha.txt").read_bytes()
        (snapshot / "alpha.txt").write_bytes(data.replace(b"\r\n", b"\n"))
        with self.assertRaisesRegex(InvalidRecord, "原始字节"):
            check_delivery(delivery, self.repo, self.ledger)
        (snapshot / "alpha.txt").write_bytes(data)
        (snapshot / "extra.txt").touch()
        with self.assertRaisesRegex(InvalidRecord, "文件集"):
            check_delivery(delivery, self.repo, self.ledger)
        backup_path.write_text(json.dumps({**backup, "snapshot_dir": "../escape"}), encoding="utf-8")
        with self.assertRaisesRegex(InvalidRecord, "归档内"):
            check_delivery(delivery, self.repo, self.ledger)

    def test_local_only_cannot_point_to_disposable_task_directory(self):
        delivery, meta, _, _, _, backup = self.current_delivery(local=True)
        backup_path = Path(meta["backup_record"])
        task_dir = self.repo / ".scratch/tasks"
        (task_dir / "snapshot").mkdir(parents=True)
        data = (backup_path.parent / "snapshot" / "alpha.txt").read_bytes()
        (task_dir / "snapshot" / "alpha.txt").write_bytes(data)
        outside = task_dir / backup_path.name
        outside.write_text(json.dumps(backup), encoding="utf-8")
        self.write_report({**meta, "backup_record": str(outside)}, delivery)
        with self.assertRaisesRegex(InvalidRecord, "项目 .scratch/archive"):
            check_delivery(delivery, self.repo, self.ledger)

    def test_local_only_archive_alias_is_not_an_independent_final_copy(self):
        delivery, meta, _, _, _, backup = self.current_delivery(local=True)
        backup_path = Path(meta["backup_record"])
        alias = backup_path.parent / "alias"
        snapshot = backup_path.parent / "snapshot"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(snapshot)],
                           capture_output=True, check=True, timeout=15)
        else:
            alias.symlink_to(snapshot, target_is_directory=True)
        backup_path.write_text(json.dumps({**backup, "snapshot_dir": alias.name}), encoding="utf-8")
        with self.assertRaisesRegex(InvalidRecord, "本机副本目录无效"):
            check_delivery(delivery, self.repo, self.ledger)

    def test_current_delivery_rejects_noncanonical_manifests_on_either_side(self):
        delivery, meta, review_path, final_review, body, backup = self.current_delivery()
        manifest = [{**backup["manifest"][0], "label": "同字节的附加信息"}]
        embellished = {**backup, "manifest": manifest, "raw_manifest_sha256": manifest_digest(manifest)}
        backup_path = Path(meta["backup_record"])
        backup_path.write_text(json.dumps(embellished), encoding="utf-8")
        self.write_report({**final_review, "reviewed_raw_manifest_sha256": embellished["raw_manifest_sha256"]},
                          review_path)
        with self.assertRaisesRegex(InvalidRecord, "只允许 path/size/sha256"):
            check_delivery(delivery, self.repo, self.ledger)
        self.assertEqual(verify_backup(embellished, self.repo), 1)
        backup_path.write_text(json.dumps(backup), encoding="utf-8")
        body_path = self.root / body["reviewed_manifest_record"]
        body_path.write_text(json.dumps(embellished), encoding="utf-8")
        self.write_report({**body, "reviewed_raw_manifest_sha256": embellished["raw_manifest_sha256"]})
        self.write_report({**final_review, "body_reviewed_raw_manifest_sha256": embellished["raw_manifest_sha256"]},
                          review_path)
        with self.assertRaisesRegex(InvalidRecord, "只允许 path/size/sha256"):
            check_delivery(delivery, self.repo, self.ledger)
        manifest = [{**backup["manifest"][0], "path": "z.txt"}, *backup["manifest"]]
        unsorted = {**backup, "manifest": manifest, "raw_manifest_sha256": manifest_digest(manifest)}
        with self.assertRaisesRegex(InvalidRecord, "升序"):
            verify_backup(unsorted, self.repo, canonical=True)


class ManualReviewRoutesTests(ReviewFixture, unittest.TestCase):
    def manual_report(self, stage, status, action, **extra):
        metadata = {**self.meta, "review_rules_revision": "2026-12-05", "workflow_stage": stage,
                    "workflow_status": status, "next_action": action, **extra}
        del metadata["repair_verification_status"]
        return self.write_report(metadata)

    def test_plan_review_has_its_own_results_and_rejects_old_dispute_route(self):
        for status, action, extra in (
            ("plan_review_passed", "implement_plan", {}),
            ("plan_changes_required", "revise_plan",
             {"required_gate_status": "blocked", "changes_required_ids": ["PLAN-001"]}),
            ("plan_review_blocked", "environment_required",
             {"required_gate_status": "blocked", "blocked_ids": ["GATE-PLAN-001"]}),
        ):
            with self.subTest(status=status):
                path = self.manual_report("plan_review", status, action, **extra)
                self.assertEqual(check_report(path, self.ledger)["workflow_status"], status)
        for status, action, extra in (
            ("review_disputes_remaining", "prompt_4", {}),
            ("plan_review_passed", "implement_plan", {"executing_role": "A"}),
            ("plan_review_passed", "implement_plan", {"changes_required_ids": ["PLAN-001"]}),
            ("plan_review_passed", "implement_plan", {"review_rules_revision": "2026-10-15"}),
            ("plan_changes_required", "revise_plan", {"required_gate_status": "blocked"}),
            ("plan_review_blocked", "maintainer_decision", {"required_gate_status": "blocked"}),
        ):
            with self.subTest(status=status, extra=extra):
                path = self.manual_report("plan_review", status, action, **extra)
                with self.assertRaises(InvalidRecord):
                    check_report(path, self.ledger)

    def test_manual_handoffs_keep_supplement_and_finalization_pending(self):
        path = self.manual_report("issue_verification", "review_evidence_required", "supplement_evidence",
                                  required_gate_status="blocked", pending_evidence_ids=["RM-20261012-368"])
        self.assertEqual(check_report(path, self.ledger)["next_action"], "supplement_evidence")
        path = self.manual_report("final_increment_preparation", "final_increment_ready", "verify_final_increment",
                                  executing_role="A", entry_mode="review_result_return",
                                  executing_task=self.meta["implementation_task"],
                                  review_rules_revision="2026-12-01",
                                  final_raw_manifest_sha256="e" * 64)
        self.assertEqual(check_report(path, self.ledger)["delivery_status"], "pending")
        path = self.manual_report("final_increment_preparation", "final_increment_ready", "verify_final_increment",
                                  executing_role="A", delivery_status="complete", final_raw_manifest_sha256="e" * 64)
        with self.assertRaisesRegex(InvalidRecord, "必须 pending"):
            check_report(path, self.ledger)

    def test_new_final_increment_requires_a_task_for_original_b(self):
        body = self.root / "08_主体报告.md"
        round_id = "REVIEW-20261202-004"
        final = "e" * 64
        original_b = self.meta["executing_task"]
        original_a = self.meta["implementation_task"]
        source = {
            **self.meta, "review_rules_revision": "2026-12-05", "workflow_stage": "repair_verification",
            "report_id": round_id, "handoff_file": str(body), "finalization_required": True,
            "reviewed_raw_manifest_sha256": "b" * 64, "reviewed_manifest_record": "IMP_backup_record.json",
        }
        self.write_report(source, body)
        path = self.manual_report(
            "final_increment_preparation", "final_increment_ready", "verify_final_increment",
            executing_role="A", executing_task=original_a, entry_mode="review_result_return",
            report_id=round_id, source_handoff_file=str(body), final_raw_manifest_sha256=final,
        )
        initial = path.read_text(encoding="utf-8")
        with self.assertRaisesRegex(InvalidRecord, "任务单"):
            check_report(path, self.ledger)
        block = (
            "\n## 发给原 B：最终增量核对\n\n"
            "```text\n"
            f"{round_id}\n原 A {original_a}，原 B {original_b}\n"
            f"核对最终指纹 {final}，并向原 A 生成回传任务单。\n"
            "```\n"
        )
        path.write_text(initial.replace("\n流程状态：", block + "\n流程状态："), encoding="utf-8")
        self.assertEqual(check_report(path, self.ledger)["next_action"], "verify_final_increment")
        self.write_report({**source, "executing_task": "replacement-b"}, body)
        with self.assertRaisesRegex(InvalidRecord, "最终增量任务单缺少"):
            check_report(path, self.ledger)
        self.write_report({**source, "review_rules_revision": "2026-12-01"}, body)
        with self.assertRaisesRegex(InvalidRecord, "同轮同修订"):
            check_report(path, self.ledger)
        self.write_report({**source, "required_gate_status": "blocked"}, body)
        with self.assertRaisesRegex(InvalidRecord, "必需门禁"):
            check_report(path, self.ledger)
        body.write_bytes(path.read_bytes())
        with self.assertRaisesRegex(InvalidRecord, "同轮同修订"):
            check_report(path, self.ledger)

    def test_a_b_admission_gates_and_old_plan_bypass(self):
        self.ledger.write_text("| RM-20261012-368 | 未执行 |\n| FR-002 | 待补证 |\n| PLAN-001 | 修订 |\n",
                               encoding="utf-8")
        path = self.manual_report("issue_verification", "independent_review_complete", "draft_plan",
                                  accepted_change_ids=["FR-001"], pending_evidence_ids=["FR-002"])
        self.assertEqual(check_report(path, self.ledger)["next_action"], "draft_plan")
        for extra, error in (({}, "缺少成立"), ({"accepted_change_ids": ["FR-001"],
                                                "required_gate_status": "blocked"}, "必需门禁"),
                             ({"accepted_change_ids": ["FR-002"], "pending_evidence_ids": ["FR-002"]}, "同时待修改")):
            with self.subTest(extra=extra):
                path = self.manual_report("issue_verification", "independent_review_complete", "draft_plan", **extra)
                with self.assertRaisesRegex(InvalidRecord, error):
                    check_report(path, self.ledger)
        for readiness, error in (("ready", "发布 ready"), ("blocked", "同时移交发布")):
            path = self.manual_report("plan_review", "plan_changes_required", "revise_plan",
                                      required_gate_status="blocked", changes_required_ids=["PLAN-001"],
                                      release_readiness=readiness, pending_release_gate_ids=["PLAN-001"])
            with self.assertRaisesRegex(InvalidRecord, error):
                check_report(path, self.ledger)
        for stage in (None, "implementation", "implementation_plan"):
            path = self.manual_report(stage, "implementation_plan_ready", "prompt_7")
            with self.assertRaisesRegex(InvalidRecord, "实际阶段"):
                check_report(path, self.ledger)

    def test_current_ledger_matches_exact_leading_qualified_id(self):
        self.ledger.write_text(
            "| RM-20261012-368 | 未执行 |\n"
            "| `REVIEW-20261125-001/FR-RISK-006`（索引；关联 `NB8-001`） | 历史项 |\n"
            "| RM-001～RM-007 | 历史范围 |\n"
            "| `RM-008` ～ `RM-010` | 带反引号的历史范围 |\n",
            encoding="utf-8",
        )
        valid = "REVIEW-20261125-001/FR-RISK-006"
        path = self.manual_report("issue_verification", "review_evidence_required", "supplement_evidence",
                                  required_gate_status="blocked", pending_evidence_ids=[valid])
        check_report(path, self.ledger)
        for wrong in ("REVIEW-20261129-001/FR-RISK-006", "FR-RISK-006", "REVIEW-20261125-001",
                      "NB8-001", "RM-007", "RM-008"):
            with self.subTest(wrong=wrong):
                path = self.manual_report("issue_verification", "review_evidence_required", "supplement_evidence",
                                          required_gate_status="blocked", pending_evidence_ids=[wrong])
                with self.assertRaisesRegex(InvalidRecord, "统一清单漏登"):
                    check_report(path, self.ledger)


class ReviewPreflightTests(ReviewFixture, unittest.TestCase):
    def test_stale_plan_revision_cannot_restart_current_implementation(self):
        first = self.root / "B-revise.md"
        approved = self.root / "B-approved.md"
        meta = {
            **self.meta, "review_rules_revision": "2026-12-05", "workflow_stage": "plan_review",
            "report_id": "REVIEW-20261205-002", "workflow_status": "plan_review_passed",
            "next_action": "implement_plan",
        }
        del meta["repair_verification_status"]
        self.write_report({
            **meta, "workflow_status": "plan_changes_required", "next_action": "revise_plan",
            "handoff_file": str(first), "required_gate_status": "blocked",
            "changes_required_ids": ["PLAN-20261205-001"],
        }, first)
        self.write_report({**meta, "handoff_file": str(approved)}, approved)
        digest = hashlib.sha256(first.read_bytes()).hexdigest()
        check_handoff(first, digest, first, "revise_plan", self.ledger)
        with self.assertRaisesRegex(InvalidRecord, "已被取代"):
            check_handoff(first, digest, approved, "revise_plan", self.ledger)
        with self.assertRaisesRegex(InvalidRecord, "SHA-256"):
            check_handoff(approved, digest, approved, "implement_plan", self.ledger)
        digest = hashlib.sha256(approved.read_bytes()).hexdigest()
        check_handoff(approved, digest, approved, "implement_plan", self.ledger)

    def test_report_preflight_collects_independent_format_problems(self):
        metadata = {
            **self.meta, "review_rules_revision": REVISION, "next_action": "fake_action",
            "handoff_file": "wrong.md", "finalization_required": True,
            "reviewed_manifest_record": "manifest.json；正文说明",
        }
        del metadata["authorization_source"]
        path = self.write_report(metadata)
        body = path.read_text(encoding="utf-8").replace("下一步使用：fake_action", "下一步使用：stop")
        path.write_text(body, encoding="utf-8")
        with self.assertRaises(InvalidRecord) as errors:
            check_report_preflight(path)
        for field in (
            "authorization_source", "next_action", "handoff_file", "文件尾三行",
            "--ledger", "reviewed_manifest_record",
        ):
            self.assertIn(field, str(errors.exception))


class CurrentDeliveryTests(ReviewFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        subprocess.run(["git", "init", str(self.repo)], capture_output=True, check=True, timeout=15)
        self.ledger = self.repo / ".scratch/流程未闭环清单.md"
        self.ledger.parent.mkdir()
        self.prior, self.prior_meta = self.make_delivery(
            1, "v1.1.46", self.files("v1.1.46"), revision="2026-12-05",
        )
        self.register(self.prior, self.prior_meta)

    def files(self, version, *, source=b"BEHAVIOR = 1\n", docs=b"first\n"):
        numbers = version[1:]
        version_info = (
            "    filevers=(" + ", ".join(numbers.split(".")) + ", 0),\n"
            f"    StringStruct('FileVersion', '{numbers}.0'),\n"
        )
        return {
            "fukua_rpa/constants.py": f'APP_VERSION = "{version}"\n'.encode() + source,
            "assets/version_info.txt": (version_info
                                        + f"    StringStruct('OriginalFilename', 'fukuaRPA_{version}.exe'),\n").encode(),
            "assets/version_info_onefile.txt": (
                version_info + f"    StringStruct('OriginalFilename', 'fukuaRPA_{version}_single.exe'),\n"
            ).encode(),
            "docs/说明.md": docs,
        }

    def make_delivery(self, number, version, files, *, revision=REVISION, no_changes=False, **extra):
        destination = self.repo / f".scratch/archive/{number}"
        destination.mkdir(parents=True, exist_ok=True)
        snapshot = destination / "snapshot"
        for name, data in files.items():
            file = snapshot / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        backup = manifest_record(None, files)
        backup.update(backup_status="local_only", checkpoint_kind="none", snapshot_dir="snapshot")
        backup_path = destination / "backup.json"
        backup_path.write_text(json.dumps(backup), encoding="utf-8")

        report = destination / "review.md"
        digest = backup["raw_manifest_sha256"]
        review = {
            **self.meta, "review_rules_revision": revision, "report_id": f"REVIEW-20261206-{number:03}",
            "workflow_stage": "repair_verification", "handoff_file": str(report),
            "reviewed_raw_manifest_sha256": digest, "finalization_required": False,
            **{field: extra[field] for field in ("baseline_raw_manifest_sha256",) if field in extra},
        }
        if no_changes:
            review.update(workflow_status="review_no_changes_verified", workflow_stage="issue_verification",
                          finalization_required=False)
            del review["repair_verification_status"]
        card = (
            "## 发给 A：交付收尾\n\n```text\n"
            f"轮次：{review['report_id']}\n下一动作：delivery_closeout\n交接报告：{report}\n"
            "本次任务：保存已核对的合成对象。\n回传：登记原 A 的交验结果。\n```\n\n"
        )
        self.write_report(review, report, body=card)
        delivery = destination / "delivery.md"
        meta = {
            "workflow_schema": review["workflow_schema"], "review_rules_revision": revision,
            "report_id": review["report_id"], "executing_role": "A", "executing_task": review["implementation_task"],
            "workflow_stage": "delivery", "workflow_status": "delivery_local_only", "next_action": "stop",
            "delivery_status": "local_only", "entry_mode": "review_result_return", "required_gate_status": "passed",
            "authorization_source": "测试自有授权", "handoff_file": str(delivery), "review_report": report.name,
            "backup_record": backup_path.name, "reviewed_raw_manifest_sha256": digest, "application_version": version,
            "release_readiness": review["release_readiness"], "transferred_ids": review["transferred_ids"],
            "local_only_reason": "合成夹具只写入自有临时快照", **extra,
        }
        self.write_report(meta, delivery)
        return delivery, meta

    def register(self, path, meta):
        tick = chr(96)
        self.ledger.write_text(
            "## 当前审查入口\n\n### 当前产品审查起点\n\n"
            "| 开发线 | 版本 | 完整提交 | 最终原字节指纹 | 恢复入口 | 原 B 最终核对 | 交验记录 |\n"
            f"| fukuaRPA 常规开发线 | {meta['application_version']} | null | "
            f"{tick}{meta['reviewed_raw_manifest_sha256']}{tick} | 快照 | 核对 | "
            f"{tick}{path.as_posix()}{tick}（SHA-256 {tick}{hashlib.sha256(path.read_bytes()).hexdigest()}{tick}） |\n\n"
            "## 历史登记\n\n| RM-20261012-368 | 未执行 |\n",
            encoding="utf-8",
        )

    def candidate(self, version, files, number=2, **extra):
        prior = {
            "previous_delivery_sha256": hashlib.sha256(self.prior.read_bytes()).hexdigest(),
            "baseline_raw_manifest_sha256": self.prior_meta["reviewed_raw_manifest_sha256"],
        }
        return self.make_delivery(number, version, files, **{**prior, **extra})

    def check(self, path, *, ledger=None, mode=None):
        return check_delivery(path, self.repo, ledger or self.ledger, previous_delivery=self.prior, mode=mode)

    def start_command(self, previous, manifest, *, ledger=None):
        return self.workflow_command(
            "review-start", "--repo", str(self.repo), "--ledger", str(ledger or self.ledger),
            "--previous-delivery", str(previous), "--baseline-raw-manifest-sha256", manifest,
        )

    def workflow_command(self, *args):
        checker = Path(__file__).resolve().parents[1] / "scripts/check_review_workflow.py"
        return subprocess.run([sys.executable, "-B", "-X", "utf8", str(checker), *args],
                              capture_output=True, encoding="utf-8", timeout=15)

    def write_draft_for(self, prior, *, revision=REVISION):
        imported, _ = read_report(prior)
        report = self.root / "draft.md"
        meta = {
            **self.meta, "review_rules_revision": revision, "report_id": "REVIEW-20261206-099",
            "executing_role": "A", "executing_task": self.meta["implementation_task"],
            "workflow_stage": "draft_review", "workflow_status": "draft_created", "next_action": "prompt_2",
            "handoff_file": str(report), "previous_delivery_sha256": hashlib.sha256(prior.read_bytes()).hexdigest(),
            "baseline_raw_manifest_sha256": imported["reviewed_raw_manifest_sha256"],
        }
        del meta["repair_verification_status"]
        card = (
            "## 发给 B：核对初审\n\n```text\n"
            f"轮次：{meta['report_id']}\n下一动作：prompt_2\n交接报告：{report}\n"
            "本次任务：核对合成测试对象。\n回传：登记测试结果。\n```\n\n"
        )
        return self.write_report(meta, report, body=card)

    def test_review_start_tracks_two_deliveries_and_a_zero_change_readback(self):
        oldest, old_meta = self.prior, self.prior_meta
        for number, version, source, no_changes in (
            (2, "v1.1.47", b"BEHAVIOR = 2\n", False),
            (3, "v1.1.48", b"BEHAVIOR = 3\n", False),
            (4, "v1.1.48", b"BEHAVIOR = 3\n", True),
        ):
            with self.subTest(number=number):
                prior, metadata = self.prior, self.prior_meta
                fingerprint = metadata["reviewed_raw_manifest_sha256"]
                result = self.start_command(prior, fingerprint)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("当前审查起点核对通过", result.stdout)
                path, new_meta = self.candidate(version, self.files(version, source=source), number,
                                                no_changes=no_changes)
                self.assertEqual(self.check(path), 4)
                self.register(path, new_meta)
                self.assertEqual(self.check(path), 4)
                self.prior, self.prior_meta = path, new_meta
                rejected = self.start_command(prior, fingerprint)
                self.assertEqual(rejected.returncode, 1, rejected.stderr)
                self.assertIn("已不是本线的当前起点", rejected.stderr)
        rejected = self.start_command(oldest, old_meta["reviewed_raw_manifest_sha256"])
        self.assertEqual(rejected.returncode, 1, rejected.stderr)
        self.assertIn("已不是本线的当前起点", rejected.stderr)
        active = self.start_command(self.prior, self.prior_meta["reviewed_raw_manifest_sha256"])
        self.assertEqual(active.returncode, 0, active.stderr)

    def test_review_start_checks_report_bytes_fingerprint_and_recovered_files(self):
        baseline = self.prior_meta["reviewed_raw_manifest_sha256"]
        fake = self.root / "fake.md"
        fake.write_bytes(self.ledger.read_bytes())
        with self.assertRaisesRegex(InvalidRecord, "主工作区"):
            check_review_start(self.repo, fake, self.prior, baseline)
        with self.assertRaisesRegex(InvalidRecord, "源码原字节指纹"):
            check_review_start(self.repo, self.ledger, self.prior, "0" * 64)
        saved = self.prior.read_bytes()
        self.prior.write_bytes(saved + b"\n")
        with self.assertRaisesRegex(InvalidRecord, "报告原字节已变更"):
            check_review_start(self.repo, self.ledger, self.prior, baseline)
        self.prior.write_bytes(saved)
        for invalid in ({"authority_status": "superseded"},
                        {"evidence_correction_status": "pending_targeted_verification"}):
            with self.subTest(invalid=invalid):
                bad_meta = {**self.prior_meta, **invalid}
                self.write_report(bad_meta, self.prior)
                self.register(self.prior, bad_meta)
                with self.assertRaisesRegex(InvalidRecord, "有效的原 A 交验"):
                    check_review_start(self.repo, self.ledger, self.prior, baseline)
        mismatched = {**self.prior_meta, "reviewed_raw_manifest_sha256": "a" * 64}
        self.write_report(mismatched, self.prior)
        self.register(self.prior, mismatched)
        with self.assertRaisesRegex(InvalidRecord, "指纹与已核对的恢复对象"):
            check_review_start(self.repo, self.ledger, self.prior, "a" * 64)
        self.prior.write_bytes(saved)
        self.register(self.prior, self.prior_meta)
        (self.prior.parent / "snapshot/docs/说明.md").write_bytes(b"drift\n")
        with self.assertRaisesRegex(InvalidRecord, "原始字节"):
            check_review_start(self.repo, self.ledger, self.prior, baseline)

    def test_draft_preflight_rejects_a_stale_predecessor_only_under_new_revision(self):
        active, meta = self.candidate("v1.1.47", self.files("v1.1.47", source=b"BEHAVIOR = 2\n"),
                                      revision="2026-12-06.1")
        self.register(active, meta)
        check_report_preflight(self.write_draft_for(active), self.ledger, previous_delivery=active)
        for revision in ("2026-12-06.2", REVISION):
            with self.subTest(revision=revision):
                draft = self.write_draft_for(self.prior, revision=revision)
                with self.assertRaisesRegex(InvalidRecord, "已不是本线的当前起点"):
                    check_report_preflight(draft, self.ledger, previous_delivery=self.prior)
                check_report(draft, self.ledger, previous_delivery=self.prior)
        check_report_preflight(self.write_draft_for(self.prior, revision="2026-12-06.1"), self.ledger,
                               previous_delivery=self.prior)
        with self.assertRaisesRegex(InvalidRecord, "上轮交验原字节"):
            check_report_preflight(self.write_draft_for(active), self.ledger, previous_delivery=self.prior)

    def test_current_closeout_and_readback_accept_one_source_revision(self):
        path, meta = self.candidate("v1.1.47", self.files("v1.1.47", source=b"BEHAVIOR = 2\n"))
        self.assertEqual(self.check(path), 4)
        self.register(path, meta)
        self.assertEqual(self.check(path), 4)

    def test_current_rejects_historical_predecessor_and_copied_ledger(self):
        path, _ = self.candidate("v1.1.47", self.files("v1.1.47", source=b"BEHAVIOR = 2\n"),
                                 revision="2026-12-06.1")
        fake = self.root / "fake-ledger.md"
        fake.write_bytes(self.ledger.read_bytes())
        with self.assertRaisesRegex(InvalidRecord, "主工作区"):
            self.check(path, ledger=fake)
        newer, meta = self.candidate("v1.1.47", self.files("v1.1.47", source=b"BEHAVIOR = 3\n"), 3)
        self.register(newer, meta)
        with self.assertRaisesRegex(InvalidRecord, "已不是"):
            self.check(path)
        self.assertEqual(self.check(path, mode="history"), 4)
        row = next(line for line in self.ledger.read_text(encoding="utf-8").splitlines()
                   if line.startswith("| fukuaRPA "))
        self.ledger.write_text(self.ledger.read_text(encoding="utf-8").replace(row, f"{row}\n{row}"), encoding="utf-8")
        with self.assertRaisesRegex(InvalidRecord, "唯一的 fukuaRPA"):
            self.check(path)

    def test_current_readback_rejects_report_byte_change_and_false_raw_fingerprint(self):
        path, meta = self.candidate("v1.1.47", self.files("v1.1.47", source=b"BEHAVIOR = 2\n"))
        self.write_report({**meta, "reviewed_raw_manifest_sha256": "a" * 64}, path)
        with self.assertRaisesRegex(InvalidRecord, "与已核对的恢复对象不一致"):
            self.check(path)
        self.write_report(meta, path)
        self.register(path, meta)
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaisesRegex(InvalidRecord, "报告原字节已变更"):
            self.check(path)

    def test_current_requires_a_b_and_predecessor_to_agree_on_starting_bytes(self):
        path, meta = self.candidate("v1.1.47", self.files("v1.1.47", source=b"BEHAVIOR = 2\n"))
        self.write_report({**meta, "baseline_raw_manifest_sha256": "a" * 64}, path)
        with self.assertRaisesRegex(InvalidRecord, "最终 B 报告"):
            self.check(path)
        wrong, _ = self.candidate("v1.1.47", self.files("v1.1.47", source=b"BEHAVIOR = 2\n"),
                                  number=3, baseline_raw_manifest_sha256="a" * 64)
        with self.assertRaisesRegex(InvalidRecord, "开工的原字节指纹"):
            self.check(wrong)

    def test_source_changes_require_exactly_one_patch_increment(self):
        for number, version, files, error in (
            (2, "v1.1.46", {**self.files("v1.1.46"), "new.py": b"VALUE = 1\n"}, "定稿版本应为 v1.1.47"),
            (3, "v1.1.48", self.files("v1.1.48", source=b"BEHAVIOR = 2\n"), "定稿版本应为 v1.1.47"),
            (4, "v1.1.47", self.files("v1.1.46", source=b"BEHAVIOR = 2\n"), "APP_VERSION 不一致"),
        ):
            with self.subTest(version=version, number=number):
                path, _ = self.candidate(version, files, number)
                with self.assertRaisesRegex(InvalidRecord, error):
                    self.check(path)

    def test_zero_change_result_binds_the_actual_predecessor_and_final_bytes(self):
        same, _ = self.candidate("v1.1.46", self.files("v1.1.46"), no_changes=True)
        self.assertEqual(self.check(same), 4)
        changed, _ = self.candidate("v1.1.47", self.files("v1.1.47", source=b"BEHAVIOR = 2\n"),
                                    number=3, no_changes=True)
        with self.assertRaisesRegex(InvalidRecord, "零修改交验的恢复对象"):
            self.check(changed)
        self.assertEqual(self.check(changed, mode="history"), 4)

    def test_actual_annotated_version_ignores_docstring_examples_and_rejects_redefinition(self):
        files = self.files("v1.1.47", source=b"BEHAVIOR = 2\n")
        constants = "fukua_rpa/constants.py"
        docstring = b'"""\nAPP_VERSION = "v1.1.47"\n"""\n'
        files[constants] = docstring + b'APP_VERSION: str = "v1.1.46"\nBEHAVIOR = 2\n'
        forged, _ = self.candidate("v1.1.47", files)
        with self.assertRaisesRegex(InvalidRecord, "APP_VERSION 不一致"):
            self.check(forged)
        files[constants] = b'APP_VERSION: str = "v1.1.47"\nBEHAVIOR = 2\n'
        typed, _ = self.candidate("v1.1.47", files, number=3)
        self.assertEqual(self.check(typed), 4)
        files[constants] += b'if True:\n    APP_VERSION = "v1.1.46"\n'
        redefined, _ = self.candidate("v1.1.47", files, number=4)
        with self.assertRaisesRegex(InvalidRecord, "APP_VERSION 存在其他定义"):
            self.check(redefined)

    def test_version_spelling_and_additional_top_level_bindings_cannot_pass(self):
        files = self.files("v1.1.47")
        constants = "fukua_rpa/constants.py"
        for number, source, error in (
            (2, b'APP_VERSION = ("v1.1."  # v1.1.47\n "47")\n', "APP_VERSION 须使用完整字面值"),
            (3, b'APP_VERSION = "v1.1.47"\nmatch "v1.1.46":\n    case APP_VERSION:\n        pass\n',
             "APP_VERSION 存在其他定义"),
            (4, b'APP_VERSION = "v1.1.47"\ntry:\n    raise ValueError\nexcept ValueError as APP_VERSION:\n    pass\n',
             "APP_VERSION 存在其他定义"),
        ):
            with self.subTest(number=number):
                files[constants] = source
                path, _ = self.candidate("v1.1.47", files, number)
                with self.assertRaisesRegex(InvalidRecord, error):
                    self.check(path)

    def test_markdown_and_version_metadata_do_not_justify_a_new_patch(self):
        docs, _ = self.candidate("v1.1.46", self.files("v1.1.46", docs=b"expanded\n"))
        self.assertEqual(self.check(docs), 4)
        bumped, _ = self.candidate("v1.1.47", self.files("v1.1.47", docs=b"expanded\n"), number=3)
        with self.assertRaisesRegex(InvalidRecord, "定稿版本应为 v1.1.46"):
            self.check(bumped)


class OutgoingHandoffTests(ReviewFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.previous = self.root / "previous.md"
        self.opening_raw = "a" * 64
        metadata = self.record("delivery_complete", "stop", "A", "delivery",
                               review_rules_revision="2026-12-05",
                               report_id="REVIEW-20261205-003", delivery_status="complete",
                               reviewed_raw_manifest_sha256=self.opening_raw, application_version="v1.1.49",
                               handoff_file=str(self.previous))
        self.write_report(metadata, self.previous)
        self.previous_sha = hashlib.sha256(self.previous.read_bytes()).hexdigest()

    def record(self, status, action, role, stage, **extra):
        actor = {
            "A": self.meta["implementation_task"],
            "B": self.meta["executing_task"],
            "C": "independent-arbitration-task-003",
        }
        metadata = {
            **self.meta, "review_rules_revision": REVISION, "report_id": "REVIEW-20261206-999",
            "workflow_status": status, "next_action": action, "executing_role": role,
            "executing_task": actor[role], "workflow_stage": stage,
        }
        del metadata["repair_verification_status"]
        return {**metadata, **extra}

    def card(self, metadata, recipient, *, title="核对交接范围", task="核对此方案的修复范围和回滚入口。", details=""):
        label = f"发给{recipient}" if recipient.startswith("原 ") else f"发给 {recipient}"
        return (
            f"## {label}：{title}\n\n"
            "```text\n"
            f"轮次：{metadata['report_id']}\n"
            f"下一动作：{metadata['next_action']}\n"
            f"交接报告：{metadata['handoff_file']}\n"
            f"本次任务：{task}\n"
            f"{details}回传：完成后把本次结论和已填好的任务单交上游。\n"
            "```\n\n"
        )

    def preflight(self, path):
        return check_report_preflight(path, self.ledger, previous_delivery=self.previous)

    def test_cross_role_routes_require_an_outgoing_task_card(self):
        digest = "b" * 64
        cases = (
            ("draft_created", "prompt_2", "A", "draft_review", "B",
             {"previous_delivery_sha256": self.previous_sha, "review_rules_revision": "2026-12-06.1"}),
            ("independent_review_complete", "draft_plan", "B", "issue_verification", "A",
             {"accepted_change_ids": ["FR-001"]}),
            ("review_evidence_required", "supplement_evidence", "B", "issue_verification", "A",
             {"required_gate_status": "blocked", "pending_evidence_ids": ["RM-20261012-368"]}),
            ("review_no_changes_verified", "delivery_closeout", "B", "issue_verification", "A",
             {"reviewed_raw_manifest_sha256": digest}),
            ("implementation_plan_ready", "review_plan", "A", "implementation_plan", "B", {}),
            ("plan_review_passed", "implement_plan", "B", "plan_review", "A", {}),
            ("plan_changes_required", "revise_plan", "B", "plan_review", "A",
             {"required_gate_status": "blocked", "changes_required_ids": ["PLAN-001"]}),
            ("implementation_waiting_for_verification", "prompt_8", "A", "implementation", "B",
             {"review_rules_revision": "2026-12-06.2"}),
            ("repair_verification_passed", "delivery_closeout", "B", "repair_verification", "A",
             {"repair_verification_status": "passed", "finalization_required": False,
              "reviewed_raw_manifest_sha256": digest}),
            ("repair_changes_required", "prompt_9", "B", "repair_verification", "A",
             {"repair_verification_status": "changes_required", "blocking_rework_ids": ["FR-001"]}),
            ("rework_submitted", "prompt_10", "A", "rework_submission", "B",
             {"review_rules_revision": "2026-12-06.2"}),
            ("rework_verification_passed", "delivery_closeout", "B", "rework_verification", "A",
             {"rework_verification_status": "passed", "finalization_required": False,
              "reviewed_raw_manifest_sha256": digest}),
            ("rework_changes_required", "prompt_9", "B", "rework_verification", "A",
             {"rework_verification_status": "changes_required", "changes_required_ids": ["FR-001"]}),
            ("rework_factual_dispute", "prompt_10b", "B", "rework_verification", "C",
             {"rework_verification_status": "factual_dispute", "unresolved_dispute_ids": ["FR-001"]}),
            ("rework_dispute_resolved", "prompt_9", "C", "rework_arbitration", "A",
             {"arbitration_status": "action_required", "action_required_ids": ["FR-001"]}),
            ("final_increment_changes_required", "revise_final_increment", "B", "final_increment_review", "A",
             {"required_gate_status": "blocked", "changes_required_ids": ["FR-001"]}),
            ("final_increment_passed", "delivery_closeout", "B", "final_increment_review", "A",
             {"previous_verified_handoff": "body.md", "body_reviewed_raw_manifest_sha256": digest,
              "reviewed_raw_manifest_sha256": "e" * 64, "review_rules_revision": "2026-12-06.2"}),
        )
        for status, action, sender, stage, recipient, extra in cases:
            with self.subTest(status=status, action=action):
                metadata = self.record(status, action, sender, stage, **extra)
                path = self.write_report(metadata)
                with self.assertRaisesRegex(InvalidRecord, "交接任务单"):
                    self.preflight(path)
                path = self.write_report(metadata, body=self.card(metadata, recipient))
                self.assertEqual(self.preflight(path)["next_action"], action)

    def test_subject_preflight_keeps_the_opening_version_for_implementation_and_rework(self):
        for status, action, stage in (
            ("implementation_waiting_for_verification", "prompt_8", "implementation"),
            ("rework_submitted", "prompt_10", "rework_submission"),
        ):
            metadata = self.record(
                status, action, "A", stage, previous_delivery_sha256=self.previous_sha,
                baseline_raw_manifest_sha256=self.opening_raw, application_version="v1.1.49",
            )
            path = self.write_report(metadata, body=self.card(metadata, "B"))
            with self.subTest(action=action):
                self.assertEqual(self.preflight(path)["application_version"], "v1.1.49")
                with self.assertRaisesRegex(InvalidRecord, "--previous-delivery"):
                    check_report_preflight(path, self.ledger)
                for changed, error in (
                    ({"application_version": "v1.1.50"}, "必须沿用开工版本"),
                    ({"application_version": None}, "必须沿用开工版本"),
                    ({"baseline_raw_manifest_sha256": "c" * 64}, "开工指纹"),
                    ({"previous_delivery_sha256": "d" * 64}, "上轮交验原字节"),
                ):
                    with self.subTest(changed=changed):
                        candidate = {**metadata, **changed}
                        with self.assertRaisesRegex(InvalidRecord, error):
                            self.preflight(self.write_report(candidate, body=self.card(candidate, "B")))

    def test_task_card_is_one_bound_action_with_real_task_content(self):
        metadata = self.record("implementation_plan_ready", "review_plan", "A", "implementation_plan",
                               entry_mode="same_role_continuation")
        card = self.card(metadata, "B")
        for body, message in (
            ("", "交接任务单"),
            (card.replace("发给 B", "发给 A"), "应发给 B"),
            (card + card, "一份"),
            (card + "流程状态：占位\n补写的内容\n", "紧接"),
            (card.replace(metadata["report_id"], "REVIEW-20261206-998"), "元数据不符"),
            (card.replace("下一动作：review_plan", "下一动作：revise_plan"), "元数据不符"),
            (card.replace("下一动作：review_plan", "下一动作：implement_plan\n下一动作：review_plan"), "重复"),
            (card.replace("本次任务：", "下一动作：implement_plan\n本次任务："), "重复"),
            (card.replace(metadata["handoff_file"], str(self.previous)), "元数据不符"),
            (self.card(metadata, "B", task=""), "实际「本次任务」"),
            (self.card(metadata, "B", task="<待填写>"), "实际「本次任务」"),
            (self.card(metadata, "B", task="回传"), "实际「本次任务」"),
            (card.replace("回传：完成后把本次结论和已填好的任务单交上游。", ""), "实际「回传」"),
            (card.replace("回传：完成后把本次结论和已填好的任务单交上游。", "上轮已收到回传。"), "实际「回传」"),
            (card.replace("回传：完成后把本次结论和已填好的任务单交上游。", "回传：TODO"), "实际「回传」"),
        ):
            with self.subTest(message=message, body=body), self.assertRaisesRegex(InvalidRecord, message):
                self.preflight(self.write_report(metadata, body=body))
        self.preflight(self.write_report(metadata, body=card))

    def test_exit_routes_and_previous_revision_keep_existing_behavior(self):
        for status, action, role, stage, extra in (
            ("implementation_plan_ready", "review_plan", "A", "implementation_plan",
             {"review_rules_revision": "2026-12-05"}),
            ("implementation_waiting_for_verification", "delivery_closeout", "A", "implementation",
             {"entry_mode": "same_role_continuation", "required_gate_status": "blocked"}),
            ("implementation_plan_ready", "maintainer_decision", "A", "implementation_plan", {}),
            ("plan_review_blocked", "environment_required", "B", "plan_review",
             {"required_gate_status": "blocked", "blocked_ids": ["RM-20261012-368"]}),
            ("delivery_blocked", "stop", "A", "delivery",
             {"required_gate_status": "blocked", "blocked_ids": ["RM-20261012-368"],
              "delivery_status": "blocked", "stop_reason": "无实机", "resume_condition": "实机可用"}),
            ("delivery_complete", "stop", "A", "delivery",
             {"delivery_status": "complete", "previous_delivery_sha256": self.previous_sha}),
        ):
            with self.subTest(status=status, action=action):
                metadata = self.record(status, action, role, stage, **extra)
                self.assertEqual(self.preflight(self.write_report(metadata))["next_action"], action)
        forged = self.record("repair_changes_required", "prompt_9", "A", "repair_verification",
                             repair_verification_status="changes_required", blocking_rework_ids=["FR-001"])
        with self.assertRaisesRegex(InvalidRecord, "发起角色不符"):
            self.preflight(self.write_report(forged))

    def write_dispatch(self, receipt, path, record):
        receipt.write_text(json.dumps({
            "handoff_file": str(path),
            "handoff_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            **record,
        }), encoding="utf-8")

    def test_auto_dispatch_receipt_must_match_this_cross_role_delivery(self):
        receipt = self.root / "dispatch.json"
        metadata = self.record("plan_review_passed", "implement_plan", "B", "plan_review",
                               handoff_dispatch_record=str(receipt))
        record = {
            "report_id": metadata["report_id"], "next_action": "implement_plan",
            "executing_task": metadata["executing_task"], "recipient_role": "A",
            "recipient_task": metadata["implementation_task"], "provider": "test dispatcher",
            "dispatch_id": "event-31", "status": "sent",
        }
        path = self.write_report(metadata)
        with self.assertRaisesRegex(InvalidRecord, "独立存在"):
            self.preflight(path)
        for wrong, message in (
            ({"report_id": "REVIEW-20261206-998"}, "身份不符"),
            ({"next_action": "revise_plan"}, "身份不符"),
            ({"executing_task": "another-b"}, "身份不符"),
            ({"recipient_role": "B"}, "身份不符"),
            ({"handoff_sha256": "0" * 64}, "原字节 SHA-256"),
            ({"handoff_file": str(self.previous)}, "原字节 SHA-256"),
            ({"status": "pending"}, "成功派发"),
            ({"dispatch_id": "unknown"}, "成功派发"),
            ({"recipient_task": metadata["executing_task"]}, "另一实际任务"),
            ({"recipient_task": "another-a"}, "原 A"),
        ):
            with self.subTest(wrong=wrong):
                self.write_dispatch(receipt, path, {**record, **wrong})
                with self.assertRaisesRegex(InvalidRecord, message):
                    self.preflight(path)
        self.write_dispatch(receipt, path, record)
        self.assertEqual(self.preflight(path)["next_action"], "implement_plan")
        revised = path.with_name("rev1.md")
        self.write_report({**metadata, "handoff_file": str(revised)}, revised)
        with self.assertRaisesRegex(InvalidRecord, "原字节 SHA-256"):
            self.preflight(revised)
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace("测试自有记录", "同一路径修订后的记录", 1), encoding="utf-8")
        with self.assertRaisesRegex(InvalidRecord, "原字节 SHA-256"):
            self.preflight(path)
        with self.assertRaisesRegex(InvalidRecord, "独立存在"):
            self.preflight(self.write_report({**metadata, "handoff_dispatch_record": str(path)}))
        to_b = self.record("implementation_plan_ready", "review_plan", "A", "implementation_plan",
                           handoff_dispatch_record=str(receipt), verification_task=self.meta["executing_task"])
        path = self.write_report(to_b)
        wrong_b = {**record, "next_action": "review_plan", "executing_task": to_b["executing_task"],
                   "recipient_role": "B", "recipient_task": "another-b"}
        self.write_dispatch(receipt, path, wrong_b)
        with self.assertRaisesRegex(InvalidRecord, "原 B"):
            self.preflight(path)

        prior_b = self.root / "prior-b.md"
        prior = self.record("independent_review_complete", "draft_plan", "B", "issue_verification",
                            accepted_change_ids=["FR-001"], handoff_file=str(prior_b))
        self.write_report(prior, prior_b, body=self.card(prior, "A"))
        del to_b["verification_task"]
        path = self.write_report({**to_b, "source_handoff_file": str(prior_b)})
        self.write_dispatch(receipt, path, wrong_b)
        with self.assertRaisesRegex(InvalidRecord, "原 B"):
            self.preflight(path)
        self.write_dispatch(receipt, path, {**wrong_b, "recipient_task": prior["executing_task"]})
        self.assertEqual(self.preflight(path)["next_action"], "review_plan")

        for bad_source, reason in (
            ({"report_id": prior["report_id"], "review_rules_revision": REVISION,
              "executing_role": "B", "executing_task": prior["executing_task"],
              "implementation_task": prior["implementation_task"]}, "上游报告无效"),
            ({**prior, "implementation_task": "another-a"}, "未绑定当前原 A"),
        ):
            with self.subTest(reason=reason):
                if reason.endswith("无效"):
                    fence = chr(96) * 3
                    prior_b.write_text(fence + "yaml\n" + yaml.safe_dump(bad_source) + fence + "\n", encoding="utf-8")
                else:
                    self.write_report(bad_source, prior_b, body=self.card(bad_source, "A"))
                with self.assertRaisesRegex(InvalidRecord, reason):
                    self.preflight(path)

    def make_final_handoff(self):
        subject = self.root / "body.md"
        body_record = manifest_record(None, {"fukua_rpa/constants.py": b'APP_VERSION = "v1.1.49"'})
        final_record = manifest_record(None, {"fukua_rpa/constants.py": b'APP_VERSION = "v1.1.50"'})
        (self.root / "body.json").write_text(json.dumps(body_record), encoding="utf-8")
        (self.root / "final.json").write_text(json.dumps(final_record), encoding="utf-8")
        body = self.record(
            "repair_verification_passed", "delivery_closeout", "B", "repair_verification",
            repair_verification_status="passed", reviewed_raw_manifest_sha256=body_record["raw_manifest_sha256"],
            baseline_raw_manifest_sha256=self.opening_raw, finalization_required=True,
            reviewed_manifest_record="body.json", handoff_file=str(subject),
        )
        self.write_report(body, subject, body=self.card(body, "A"))
        metadata = self.record(
            "final_increment_ready", "verify_final_increment", "A", "final_increment_preparation",
            baseline_raw_manifest_sha256=self.opening_raw,
            body_reviewed_raw_manifest_sha256=body["reviewed_raw_manifest_sha256"],
            source_handoff_file=str(subject), final_raw_manifest_sha256=final_record["raw_manifest_sha256"],
            final_manifest_record="final.json",
        )
        increment = self.final_card(metadata, body["executing_task"])
        self.write_report(metadata, body=increment)
        return metadata, body, increment

    def final_card(self, metadata, reviewer):
        return self.card(
            metadata, "原 B", title="最终增量核对",
            details=f"原 A {metadata['executing_task']}，原 B {reviewer}。\n"
                    f"最终指纹 {metadata['final_raw_manifest_sha256']}。\n",
        )

    def test_final_increment_keeps_the_body_object_and_original_b_binding(self):
        metadata, body, increment = self.make_final_handoff()
        with self.assertRaisesRegex(InvalidRecord, "最终增量待核缺少"):
            self.preflight(self.write_report(metadata))
        self.preflight(self.write_report(metadata, body=increment))
        receipt = self.root / "final-dispatch.json"
        path = self.write_report({**metadata, "handoff_dispatch_record": str(receipt)}, body=increment)
        record = {
            "report_id": metadata["report_id"], "next_action": metadata["next_action"],
            "executing_task": metadata["executing_task"], "recipient_role": "B",
            "recipient_task": "another-reviewer", "provider": "test dispatcher",
            "dispatch_id": "event-final", "status": "delivered",
        }
        self.write_dispatch(receipt, path, record)
        with self.assertRaisesRegex(InvalidRecord, "原 B"):
            self.preflight(path)
        self.write_dispatch(receipt, path, {**record, "recipient_task": body["executing_task"]})
        self.preflight(path)

    def test_final_preparation_rejects_opening_fingerprint_and_unbound_manifests(self):
        metadata, body, _ = self.make_final_handoff()
        for changed, error in (
            ({"body_reviewed_raw_manifest_sha256": self.opening_raw}, "主体对象不一致"),
            ({"baseline_raw_manifest_sha256": "d" * 64}, "开工指纹不一致"),
            ({"final_raw_manifest_sha256": metadata["body_reviewed_raw_manifest_sha256"],
              "final_manifest_record": "body.json"}, "与主体对象相同"),
            ({"final_manifest_record": "body.json"}, "final_manifest_record 清单与报告对象指纹不一致"),
            ({"final_manifest_record": None}, "缺少 final_manifest_record"),
        ):
            with self.subTest(changed=changed):
                edited = {**metadata, **changed}
                path = self.write_report(edited, body=self.final_card(edited, body["executing_task"]))
                with self.assertRaisesRegex(InvalidRecord, error):
                    self.preflight(path)
        path = self.write_report(metadata, body=self.final_card(metadata, body["executing_task"]))
        self.preflight(path)
        body_record = self.root / "body.json"
        wrong = manifest_record(None, {"fukua_rpa/constants.py": b"other body"})
        body_record.write_text(json.dumps(wrong), encoding="utf-8")
        with self.assertRaisesRegex(InvalidRecord, "reviewed_manifest_record 清单与报告对象指纹不一致"):
            self.preflight(path)
        wrong["manifest"][0]["size"] += 1
        body_record.write_text(json.dumps(wrong), encoding="utf-8")
        with self.assertRaisesRegex(InvalidRecord, "原始清单总指纹不一致"):
            self.preflight(path)

    def test_final_result_preflight_binds_preparation_body_and_original_reviewer(self):
        prepared, body, increment = self.make_final_handoff()
        result = self.root / "final-review.md"
        metadata = self.record(
            "final_increment_passed", "delivery_closeout", "B", "final_increment_review",
            handoff_file=str(result), source_handoff_file=prepared["handoff_file"],
            previous_verified_handoff=Path(body["handoff_file"]).name,
            baseline_raw_manifest_sha256=self.opening_raw,
            body_reviewed_raw_manifest_sha256=prepared["body_reviewed_raw_manifest_sha256"],
            reviewed_raw_manifest_sha256=prepared["final_raw_manifest_sha256"],
        )
        path = self.write_report(metadata, result, body=self.card(metadata, "A"))
        self.preflight(path)
        for changed, error in (
            ({"source_handoff_file": str(result)}, "同轮同修订原 A"),
            ({"previous_verified_handoff": str(result)}, "主体报告与原 A 增量单不一致"),
            ({"executing_task": "another-reviewer"}, "必须由原 B"),
            ({"report_id": "REVIEW-20261207-888"}, "同轮同修订原 A"),
            ({"baseline_raw_manifest_sha256": "d" * 64}, "baseline_raw_manifest_sha256 不一致"),
            ({"body_reviewed_raw_manifest_sha256": self.opening_raw}, "body_reviewed_raw_manifest_sha256 不一致"),
            ({"reviewed_raw_manifest_sha256": "e" * 64}, "最终对象指纹不一致"),
        ):
            with self.subTest(changed=changed):
                edited = {**metadata, **changed}
                self.write_report(edited, result, body=self.card(edited, "A"))
                with self.assertRaisesRegex(InvalidRecord, error):
                    self.preflight(result)
        self.write_report(metadata, result, body=self.card(metadata, "A"))
        altered = {**prepared, "source_handoff_file": str(result)}
        self.write_report(altered, Path(prepared["handoff_file"]), body=increment)
        with self.assertRaisesRegex(InvalidRecord, "主体通过的原 B"):
            self.preflight(result)


class ReviewEvidenceTests(ReviewFixture, unittest.TestCase):
    def _capture(self, name, *arguments):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        output = self.root / name
        argv = [sys.executable, "-B", str(scripts / "run_review_evidence.py"), "--cwd", str(self.root),
                "--output", str(output), "--", *arguments]
        return subprocess.run(argv, capture_output=True, check=False, timeout=20), output

    def _check_test_receipt(self, receipt):
        checker = Path(__file__).resolve().parents[1] / "scripts" / "check_review_workflow.py"
        return subprocess.run(
            [sys.executable, "-B", str(checker), "test-log", str(receipt), "--runner", "unittest", "--receipt"],
            capture_output=True, check=False, timeout=20,
        )

    def test_capture_preserves_raw_streams_and_actual_workdir(self):
        script = (
            "import os\n"
            "os.write(1, b'\\xff\\x00\\r\\n')\n"
            "os.write(2, b'Ran 2 tests in 0.001s\\n\\nOK\\n')\n"
        )
        argv = (sys.executable, "-B", "-c", script)
        result, output = self._capture("attempt", *argv)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = output / "run.json"
        meta = read_json(receipt)
        self.assertEqual(Path(meta["cwd"]), self.root.resolve())
        self.assertEqual(meta["argv"][1:], list(argv[1:]))
        self.assertEqual(meta["exit_code"], 0)
        self.assertEqual((output / "stdout.log").read_bytes(), b"\xff\x00\r\n")
        self.assertEqual((output / "stderr.log").read_bytes(), b"Ran 2 tests in 0.001s\n\nOK\n")
        self.assertEqual(self._check_test_receipt(receipt).returncode, 0)
        duplicate, _ = self._capture("attempt", *argv)
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertEqual(read_json(receipt), meta)
        (output / "stdout.log").write_bytes(b"converted")
        self.assertNotEqual(self._check_test_receipt(receipt).returncode, 0)

    def test_preimplementation_gate_checks_pass_assertions_and_all_approved_cases(self):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        subprocess.run(["git", "init", "-q", str(self.root)], check=True, timeout=15)
        source = self.root / "fukuaRPA.py"
        source.write_bytes(b"# baseline")
        readme = self.root / "README.md"
        readme.write_bytes(b"# test fixture")
        subprocess.run(["git", "-C", str(self.root), "add", "--", source.name, readme.name],
                       check=True, timeout=15)
        subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.name=Gate Test", "-c",
             "user.email=gate@example.invalid", "commit", "-qm", "fixture"],
            check=True, timeout=15,
        )
        baseline = self.root / "baseline.json"
        source_record = manifest_record("", {f.name: f.read_bytes() for f in (source, readme)})
        baseline.write_text(json.dumps(source_record), encoding="utf-8")
        plan_meta = {
            **self.meta, "review_rules_revision": "2026-12-05", "workflow_stage": "implementation_plan",
            "report_id": "REVIEW-20261205-002", "workflow_status": "implementation_plan_ready",
            "next_action": "review_plan", "executing_role": "A", "executing_task": self.meta["implementation_task"],
            "delivery_status": "pending", "required_gate_status": "not_evaluated",
            "preimplementation_case_ids": ["CASE-1", "CASE-2"],
            "accepted_change_ids": ["DEFECT-20261205-001"],
        }
        del plan_meta["repair_verification_status"]
        plan = self.write_report(plan_meta)
        approval = self.root / "B-approved.md"
        approved_meta = {
            **plan_meta, "workflow_stage": "plan_review", "workflow_status": "plan_review_passed",
            "next_action": "implement_plan", "executing_role": "B", "executing_task": self.meta["executing_task"],
            "required_gate_status": "passed", "handoff_file": str(approval), "source_handoff_file": str(plan),
            "approved_plan_sha256": hashlib.sha256(plan.read_bytes()).hexdigest(),
            "approved_baseline_raw_manifest_sha256": source_record["raw_manifest_sha256"],
        }
        self.write_report(approved_meta, approval)
        half = self.root / "partial.json"
        half.write_text(json.dumps(manifest_record("", {readme.name: readme.read_bytes()})), encoding="utf-8")
        for label, unexpected_approval, unexpected_baseline, error in (
            ("unapproved", plan, baseline, "方案通过批准"),
            ("partial", approval, half, "Git 索引路径集与清单不一致"),
        ):
            denied = subprocess.run(
                [sys.executable, "-B", str(scripts / "run_review_evidence.py"),
                 "--cwd", str(self.root), "--output", str(self.root / label), "--gate-plan", str(plan),
                 "--gate-approval", str(unexpected_approval), "--gate-baseline", str(unexpected_baseline),
                 "--gate-ledger", str(self.ledger), "--", sys.executable, "-B", "-c", "print('unreachable')"],
                check=False, capture_output=True, encoding="utf-8", errors="replace",
                env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=20,
            )
            self.assertEqual(denied.returncode, 2)
            self.assertIn(error, denied.stderr)
            self.assertFalse((self.root / label).exists())
        for index, result, expected_error in (
            (0, {"ok": True, "cases": {"CASE-1": True, "CASE-2": True}}, None),
            (1, {"ok": False, "cases": {"CASE-1": True, "CASE-2": False}}, "断言未通过"),
            (2, {"ok": True, "cases": {"CASE-1": True}}, "缺用例：CASE-2"),
        ):
            with self.subTest(index=index):
                output = self.root / f"gate-{index}"
                run = subprocess.run(
                    [sys.executable, "-B", str(scripts / "run_review_evidence.py"),
                     "--cwd", str(self.root), "--output", str(output), "--gate-plan", str(plan),
                     "--gate-approval", str(approval), "--gate-baseline", str(baseline),
                     "--gate-ledger", str(self.ledger), "--", sys.executable, "-B", "-c",
                     "import sys; print(sys.argv[1])", json.dumps(result)],
                    check=False, capture_output=True, timeout=20,
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                if expected_error:
                    with self.assertRaisesRegex(InvalidRecord, expected_error):
                        check_preimplementation_gate(output / "run.json", plan, approval, baseline, self.ledger)
                else:
                    check_preimplementation_gate(output / "run.json", plan, approval, baseline, self.ledger)
                    (output / "stdout.log").write_bytes(b"{}")
                    with self.assertRaises(InvalidRecord):
                        check_preimplementation_gate(output / "run.json", plan, approval, baseline, self.ledger)

    def test_missing_child_and_real_nonzero_exit_cannot_pass(self):
        script = "import sys\nprint('Ran 3 tests in 0.001s\\n\\nOK', file=sys.stderr)\nsys.exit(7)"
        result, output = self._capture("failure", sys.executable, "-B", "-c", script)
        self.assertEqual(result.returncode, 7)
        receipt = output / "run.json"
        self.assertEqual(read_json(receipt)["exit_code"], 7)
        self.assertNotEqual(self._check_test_receipt(receipt).returncode, 0)

        result, output = self._capture("missing", str(self.root / "absent.exe"))
        self.assertEqual(result.returncode, 1)
        receipt = output / "run.json"
        self.assertIsNone(read_json(receipt)["exit_code"])
        self.assertNotEqual(self._check_test_receipt(receipt).returncode, 0)


if __name__ == "__main__":
    unittest.main()
