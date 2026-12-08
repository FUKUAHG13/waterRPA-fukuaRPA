"""只读核对审查记录、测试摘要、原始备份和交付；不替代独立复核。"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path, PurePosixPath

import yaml

REVISION = "2026-12-07"
CLOSEOUT_BINDING_REVISIONS = {REVISION}
REVIEW_START_REVISIONS = {"2026-12-06.2"} | CLOSEOUT_BINDING_REVISIONS
CURRENT_DELIVERY_REVISIONS = {"2026-12-06.1"} | REVIEW_START_REVISIONS
OUTGOING_HANDOFF_REVISIONS = {"2026-12-06"} | CURRENT_DELIVERY_REVISIONS
INHERITANCE_REVISIONS = {"2026-12-03", "2026-12-05"} | OUTGOING_HANDOFF_REVISIONS
VERSION_SOURCE = "fukua_rpa/constants.py"
VERSION_FILES = {VERSION_SOURCE, "assets/version_info.txt", "assets/version_info_onefile.txt"}
APP_VERSION_NUMBER = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)\Z")
APP_VERSION_TOKEN = re.compile(rb"(?P<quote>['\"]{1,3})(?P<version>v[0-9]+\.[0-9]+\.[0-9]+)(?P=quote)")
PREVIOUS_REVISION = "2026-10-15"
FINAL_HANDOFF_REVISIONS = {"2026-12-02"} | INHERITANCE_REVISIONS
MANUAL_REVISIONS = {"2026-11-30", "2026-12-01"} | FINAL_HANDOFF_REVISIONS
STRICT_REVISIONS = {PREVIOUS_REVISION} | MANUAL_REVISIONS
VERIFICATION = {"draft", "partially_verified", "verified", "blocked"}
AUTHORITY = {"working", "canonical", "superseded"}
ENUMS = {
    "delivery_status": {"pending", "complete", "blocked", "local_only"},
    "required_gate_status": {"not_evaluated", "passed", "blocked"},
    "release_readiness": {"not_evaluated", "blocked", "ready"},
    "independent_review_execution_status": {
        "not_started", "pending_init", "running", "completed", "blocked",
        "errored", "interrupted", "shutdown", "not_found",
    },
    "repair_verification_status": {"passed", "changes_required", "blocked"},
    "rework_verification_status": {"passed", "changes_required", "factual_dispute", "blocked", "maintainer_decision_required"},
}
RESULT_ROUTES = {
    "repair_verification_status": {
        "passed": {"repair_verification_passed"}, "changes_required": {"repair_changes_required"},
        "blocked": {"repair_verification_blocked", "maintainer_decision_required"},
    },
    "rework_verification_status": {
        "passed": {"rework_verification_passed"}, "changes_required": {"rework_changes_required"},
        "factual_dispute": {"rework_factual_dispute"}, "blocked": {"rework_verification_blocked"},
        "maintainer_decision_required": {"maintainer_decision_required"},
    },
}
ROUTES = {
    "draft_created": {"prompt_2"}, "independent_review_complete": {"prompt_3", "draft_plan"},
    "independent_review_blocked": {"environment_required", "maintainer_decision"},
    "review_evidence_required": {"supplement_evidence"},
    "review_no_changes_verified": {"delivery_closeout"},
    "review_corrections_accepted": {"prompt_5"}, "review_disputes_remaining": {"prompt_4"},
    "review_disputes_resolved": {"prompt_5"}, "review_disputes_unresolved": {"prompt_4b", "environment_required"},
    "third_party_review_resolved": {"prompt_5"}, "maintainer_decision_required": {"maintainer_decision"},
    "canonical_report_ready": {"prompt_6"},
    "implementation_plan_ready": {"prompt_7", "review_plan", "maintainer_decision"},
    "plan_review_passed": {"implement_plan"}, "plan_changes_required": {"revise_plan"},
    "plan_review_blocked": {"environment_required", "maintainer_decision"},
    "implementation_waiting_for_verification": {"prompt_8", "delivery_closeout"},
    "repair_verification_passed": {"delivery_closeout"}, "repair_changes_required": {"prompt_9"},
    "repair_verification_blocked": {"environment_required", "maintainer_decision"},
    "rework_submitted": {"prompt_10", "environment_required", "maintainer_decision"},
    "rework_verification_passed": {"delivery_closeout"}, "rework_changes_required": {"prompt_9"},
    "rework_verification_blocked": {"environment_required", "maintainer_decision"},
    "rework_factual_dispute": {"prompt_10b", "environment_required"}, "rework_dispute_resolved": {"prompt_9"},
    "final_increment_ready": {"verify_final_increment"},
    "final_increment_passed": {"delivery_closeout"},
    "final_increment_changes_required": {"revise_final_increment"},
    "final_increment_blocked": {"environment_required", "maintainer_decision"},
    "delivery_complete": {"stop"}, "delivery_blocked": {"environment_required", "stop"}, "delivery_local_only": {"stop"},
}
ACTIONS = set().union(*ROUTES.values())
HANDOFF_ROLES = {
    "prompt_2": ("A", "B"),
    "draft_plan": ("B", "A"),
    "supplement_evidence": ("B", "A"),
    "review_plan": ("A", "B"),
    "implement_plan": ("B", "A"),
    "revise_plan": ("B", "A"),
    "prompt_8": ("A", "B"),
    "prompt_9": ("B", "A"),
    "prompt_10": ("A", "B"),
    "prompt_10b": ("B", "C"),
    "verify_final_increment": ("A", "B"),
    "revise_final_increment": ("B", "A"),
    "delivery_closeout": ("B", "A"),
}
HANDOFF_CARD = re.compile(
    r"^## 发给[ \t]*(?:原[ \t]*)?([ABC])[：:][ \t]*\S[^\n]*\n"
    r"(?:[ \t]*\n)*```text[ \t]*\n(.*?)^```[ \t]*$",
    re.M | re.S,
)
MANUAL_REVIEW_ROUTES = {
    "issue_verification": {"review_evidence_required", "review_no_changes_verified",
                           "independent_review_complete", "independent_review_blocked"},
    "plan_review": {"plan_review_passed", "plan_changes_required", "plan_review_blocked"},
    "final_increment_review": {"final_increment_passed", "final_increment_changes_required", "final_increment_blocked"},
}
MANUAL_ONLY_STATUSES = {
    "review_evidence_required", "review_no_changes_verified", "final_increment_ready",
} | MANUAL_REVIEW_ROUTES["plan_review"] | MANUAL_REVIEW_ROUTES["final_increment_review"]
MANUAL_ONLY_ACTIONS = {"draft_plan", "review_plan"} | set().union(*(ROUTES[state] for state in MANUAL_ONLY_STATUSES))
MANUAL_ONLY_ACTIONS -= {"delivery_closeout", "environment_required", "maintainer_decision"}
PREVIOUS_PLAN_ACTIONS = {"prompt_3", "prompt_4", "prompt_4b", "prompt_5", "prompt_6", "prompt_7"}
PASSED_REPAIRS = {"repair_verification_passed", "rework_verification_passed"}
PENDING_FIELDS = (
    "transferred_ids", "pending_risk_ids", "pending_decision_ids",
    "pending_suggestion_ids", "pending_evidence_ids", "pending_release_gate_ids",
)
EMPTY_WHEN_PASSED = (
    "unmet_required_gate_ids", "blocking_rework_ids", "changes_required_ids",
    "new_regression_ids", "blocked_ids", "unresolved_dispute_ids",
)
COMMIT = re.compile(r"[0-9a-f]{40}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
ID = re.compile(r"\b(?:REVIEW-[0-9]{8}-[0-9]+/)?[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+\b")
LEDGER_ENTRY = re.compile(r"^\s*(?:`([^`]+)`|([^\s(（:：,，]+))(?=$|[\s(（:：,，])")


class InvalidRecord(ValueError):
    """记录不能支持其声明。"""


class UniqueLoader(yaml.SafeLoader):
    pass


def _unique_mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str) or key in result:
            raise InvalidRecord("元数据键必须是唯一字符串")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


def require(condition, message):
    if not condition:
        raise InvalidRecord(message)


def _parse_json(text):
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "JSON 记录有重复键")
            result[key] = value
        return result

    result = json.loads(text, object_pairs_hook=unique_pairs)
    require(isinstance(result, dict), "JSON 记录必须为对象")
    return result


def read_json(path):
    return _parse_json(Path(path).read_text(encoding="utf-8-sig"))


def read_report(path):
    return _parse_report(Path(path).read_text(encoding="utf-8-sig"))


def _parse_report(text):
    match = re.search(r"^```(?:yaml|json)\s*\n(.*?)^```\s*$", text, re.M | re.S)
    require(match is not None, "缺少文件头 YAML/JSON 元数据")
    metadata = yaml.load(match[1], Loader=UniqueLoader)
    require(isinstance(metadata, dict), "元数据必须为对象")
    return metadata, text


def ledger_ids(path, *, exact=False):
    # SAFETY: 只有台账行的首列是登记；正文提到某 ID 不等于该项已承接。
    result = set()
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        if not line.startswith("|"):
            continue
        first_cell = line.split("|", 2)[1]
        if not exact:
            result.update(ID.findall(first_cell))
            continue
        match = LEDGER_ENTRY.match(first_cell)
        if match and not first_cell[match.end():].lstrip().startswith(("～", "~", "–", "/", "…", "、")):
            entry = match[1] or match[2]
            if ID.fullmatch(entry):
                result.add(entry)
    return result


def _ids(metadata, field):
    values = metadata.get(field, [])
    require(isinstance(values, list) and all(isinstance(x, str) and ID.fullmatch(x) for x in values),
            f"{field} 必须是展开后的 ID 数组")
    require(len(set(values)) == len(values), f"{field} 有重复 ID")
    return set(values)


def _sends_subject_for_review(metadata):
    return (str(metadata.get("review_rules_revision", "")) in CLOSEOUT_BINDING_REVISIONS
            and metadata.get("next_action") in {"prompt_8", "prompt_10"})


def _needs_previous_delivery(metadata):
    return _sends_subject_for_review(metadata) or (
        str(metadata.get("review_rules_revision", "")) in INHERITANCE_REVISIONS
        and metadata.get("workflow_status") in ("draft_created", "delivery_local_only", "delivery_complete")
    )


def _expected_footer(status, action, target):
    display = ("提示词 " + action.removeprefix("prompt_").upper()
               if action.startswith("prompt_") else action)
    return [f"流程状态：{status}", f"下一步使用：{display}", f"下一步交接文件：@file:{target}"]


def check_report(path, ledger=None, *, previous_delivery=None):
    metadata = _check_report(path, ledger)
    if _needs_previous_delivery(metadata):
        require(previous_delivery is not None, "跨轮待办对账须提供 --previous-delivery")
        require(SHA256.fullmatch(str(metadata.get("previous_delivery_sha256", ""))),
                "缺少上轮交验原字节 SHA-256")
    if previous_delivery is not None:
        _check_pending_inheritance(previous_delivery, path, metadata, ledger)
    return metadata


def check_report_preflight(path, ledger=None, *, previous_delivery=None):
    """Report common handoff mistakes together before the full schema check."""
    metadata, text = read_report(path)
    errors = []
    for field in ("workflow_status", "executing_role", "executing_task", "authorization_source"):
        if not _known_task(metadata.get(field)):
            errors.append(f"缺少 {field}")
    status, action = metadata.get("workflow_status"), metadata.get("next_action")
    if not isinstance(action, str) or action not in ACTIONS:
        errors.append("next_action 无效")
    elif not isinstance(status, str) or action not in ROUTES.get(status, ()):
        errors.append("workflow_status 与 next_action 路由不符")
    target = metadata.get("handoff_file")
    if not isinstance(target, str) or not Path(target).is_absolute() or Path(target).resolve() != path.resolve():
        errors.append("handoff_file 未指向本文件")
    if isinstance(action, str) and isinstance(status, str):
        tail = [line.strip() for line in text.splitlines() if line.strip()][-3:]
        if tail != _expected_footer(status, action, target):
            errors.append("文件尾三行与元数据不一致")
    if previous_delivery is None and _needs_previous_delivery(metadata):
        errors.append("跨轮待办对账须提供 --previous-delivery")
    if ledger is None and any(metadata.get(field) for field in PENDING_FIELDS):
        errors.append("存在待办时必须提供 --ledger")
    if status in PASSED_REPAIRS and metadata.get("finalization_required") is True:
        value = metadata.get("reviewed_manifest_record")
        if not _known_task(value) or not (path.resolve().parent / value).is_file():
            errors.append("reviewed_manifest_record 须为存在的清单纯路径；说明另写正文")
    require(not errors, "\n".join(errors))
    metadata = check_report(path, ledger, previous_delivery=previous_delivery)
    if str(metadata["review_rules_revision"]) in REVIEW_START_REVISIONS and status == "draft_created":
        require(ledger is not None, "当前初审预检须提供主工作区的 --ledger")
        check_review_start(ledger.resolve().parent.parent, ledger, previous_delivery,
                           metadata.get("baseline_raw_manifest_sha256"))
    return metadata


def check_handoff(upstream, digest, current, action, ledger=None, *, previous_delivery=None):
    """Accept only the current validated predecessor of a manual handoff."""
    current_metadata = check_report(current, ledger, previous_delivery=previous_delivery)
    offered = upstream.read_bytes()
    require(SHA256.fullmatch(digest) and hashlib.sha256(offered).hexdigest() == digest,
            "上游报告原字节 SHA-256 不符")
    offered_metadata, _text = _parse_report(offered.decode("utf-8-sig"))
    report_id = current_metadata.get("report_id")
    require(report_id and offered_metadata.get("report_id") == report_id, "任务单与当前报告轮次不一致")
    next_action = current_metadata["next_action"]
    require(current_metadata.get("authority_status") != "superseded"
            and hashlib.sha256(current.read_bytes()).hexdigest() == digest and next_action == action
            and next_action not in {"stop", "environment_required", "maintainer_decision"},
            f"任务单已被取代或当前不能执行：{current_metadata['workflow_status']} / {next_action}")


def _is_effective_delivery(metadata):
    return ((metadata.get("workflow_status"), metadata.get("delivery_status"))
            in {("delivery_local_only", "local_only"), ("delivery_complete", "complete")}
            and metadata.get("executing_role") == "A"
            and metadata.get("authority_status") != "superseded"
            and metadata.get("evidence_correction_status") != "pending_targeted_verification")


def _check_pending_inheritance(previous_delivery, path, metadata, ledger):
    source = Path(previous_delivery).resolve()
    target = Path(path).resolve()
    require(source != target, "跨轮待办须引用上轮交验")
    raw = source.read_bytes()
    if "previous_delivery_sha256" in metadata:
        require(hashlib.sha256(raw).hexdigest() == metadata["previous_delivery_sha256"],
                "上轮交验原字节 SHA-256 不一致")
    previous = _check_report(
        source, ledger, loaded=_parse_report(raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")),
    )
    require(_is_effective_delivery(previous) and previous.get("report_id") != metadata.get("report_id"),
            "跨轮待办须引用另一轮有效的原 A 交验")
    if _sends_subject_for_review(metadata):
        require(_reviewed_manifest(metadata, "baseline_raw_manifest_sha256") == _reviewed_manifest(previous),
                "主体交验的开工指纹与前序交验对象不一致")
        version = metadata.get("application_version")
        require(isinstance(version, str) and APP_VERSION_NUMBER.fullmatch(version)
                and version == previous.get("application_version"),
                "主体交验必须沿用开工版本，原 B 复验通过后才能定稿")
    missing = {
        (field, item) for field in PENDING_FIELDS
        for item in _ids(previous, field) - _ids(metadata, field)
    }
    dispositions = metadata.get("inherited_pending_dispositions", [])
    require(isinstance(dispositions, list), "跨轮待办处置须为数组")
    for entry in dispositions:
        require(isinstance(entry, dict) and set(entry) == {"field", "id", "evidence"}
                and all(isinstance(value, str) for value in entry.values()), "跨轮待办处置条目无效")
        key = entry["field"], entry["id"]
        require(key in missing, f"跨轮待办处置重复或不对应缺项：{key[0]} {key[1]}")
        evidence = Path(entry["evidence"])
        require(evidence.is_absolute() and evidence.resolve() not in {source, target}
                and evidence.is_file() and bool(evidence.read_bytes().strip()),
                f"跨轮待办缺少独立处置依据：{key[0]} {key[1]}")
        missing.remove(key)
    require(not missing, "跨轮待办漏接：" + ", ".join(f"{field}={item}" for field, item in sorted(missing)))


def _check_bound_manifest(path, metadata, field, digest):
    value = metadata.get(field)
    require(_known_task(value), f"缺少 {field} 清单路径")
    record = read_json(Path(path).resolve().parent / value)
    _manifest_entries(record, canonical=True)
    require(record["raw_manifest_sha256"] == digest, f"{field} 清单与报告对象指纹不一致")


def _check_final_handoff(path, metadata, text, ledger):
    blocks = re.findall(
        r"^## 发给原 B：最终增量核对[ \t]*\n(?:[ \t]*\n)*```text[ \t]*\n(.*?)^```[ \t]*$",
        text, re.M | re.S,
    )
    require(len(blocks) == 1, "最终增量待核缺少唯一的「发给原 B：最终增量核对」任务单")
    source = metadata.get("source_handoff_file")
    require(_known_task(source) and Path(source).is_absolute(), "最终增量待核缺少原 B 的主体报告绝对路径")
    body, body_text = read_report(source)
    reviewer = body.get("executing_task")
    actor = metadata["executing_task"]
    round_id = metadata.get("report_id")
    require(_known_task(round_id) and body.get("report_id") == round_id
            and str(body.get("review_rules_revision")) == str(metadata["review_rules_revision"])
            and body.get("executing_role") == "B" and body.get("workflow_status") in PASSED_REPAIRS
            and body.get("finalization_required") is True
            and _known_task(reviewer) and reviewer != actor and body.get("implementation_task") == actor,
            "最终增量待核须引用同轮同修订主体通过的原 B")
    _check_report(source, ledger, loaded=(body, body_text))
    if str(metadata["review_rules_revision"]) in CLOSEOUT_BINDING_REVISIONS:
        require(body.get("authority_status") != "superseded"
                and body.get("evidence_correction_status") != "pending_targeted_verification",
                "最终增量待核要求有效的主体通过报告")
        require(_reviewed_manifest(metadata, "baseline_raw_manifest_sha256")
                == _reviewed_manifest(body, "baseline_raw_manifest_sha256"),
                "最终增量与主体报告的开工指纹不一致")
        body_raw = _reviewed_manifest(body)
        final_raw = metadata["final_raw_manifest_sha256"]
        require(_reviewed_manifest(metadata, "body_reviewed_raw_manifest_sha256") == body_raw,
                "最终增量记录的主体对象不一致")
        require(final_raw != body_raw, "最终增量与主体对象相同")
        _check_bound_manifest(source, body, "reviewed_manifest_record", body_raw)
        _check_bound_manifest(path, metadata, "final_manifest_record", final_raw)
    for value in (round_id, actor, reviewer, metadata["final_raw_manifest_sha256"], "回传"):
        require(value in blocks[0], "最终增量任务单缺少同轮身份、最终指纹或回传要求")
    return reviewer


def _check_final_result_source(path, metadata, ledger):
    source = metadata.get("source_handoff_file")
    require(_known_task(source) and Path(source).is_absolute(), "最终增量通过缺少原 A 的增量单绝对路径")
    prepared, prepared_text = read_report(source)
    require(_known_task(metadata.get("report_id")) and prepared.get("report_id") == metadata["report_id"]
            and str(prepared.get("review_rules_revision")) == str(metadata["review_rules_revision"])
            and prepared.get("executing_role") == "A"
            and prepared.get("executing_task") == metadata["implementation_task"]
            and prepared.get("workflow_status") == "final_increment_ready"
            and prepared.get("authority_status") != "superseded"
            and prepared.get("evidence_correction_status") != "pending_targeted_verification",
            "最终增量通过须引用同轮同修订原 A 的有效增量单")
    _check_report(source, ledger, loaded=(prepared, prepared_text))
    body_path = (Path(path).resolve().parent / metadata["previous_verified_handoff"]).resolve()
    require(body_path == Path(prepared["source_handoff_file"]).resolve(),
            "最终增量通过的主体报告与原 A 增量单不一致")
    body, _ = read_report(body_path)
    require(body["executing_task"] == metadata["executing_task"], "最终增量必须由原 B 核对")
    for field in ("baseline_raw_manifest_sha256", "body_reviewed_raw_manifest_sha256"):
        require(_reviewed_manifest(metadata, field) == prepared[field], f"最终增量通过与原 A 的 {field} 不一致")
    require(metadata["reviewed_raw_manifest_sha256"] == prepared["final_raw_manifest_sha256"],
            "最终增量通过与原 A 的最终对象指纹不一致")


def _registered_b_tasks(path, metadata, original_b, ledger):
    candidates = [original_b, metadata.get("verification_task")]
    previous = metadata.get("source_handoff_file")
    if _known_task(previous):
        upstream = (path.resolve().parent / previous).resolve()
        if upstream != path.resolve() and upstream.is_file():
            author, text = read_report(upstream)
            if (author.get("report_id") == metadata["report_id"]
                    and str(author.get("review_rules_revision")) == str(metadata["review_rules_revision"])
                    and author.get("executing_role") == "B" and author.get("authority_status") != "superseded"):
                require(author.get("implementation_task") == metadata["executing_task"],
                        "用于核对原 B 的上游报告未绑定当前原 A")
                try:
                    _check_report(upstream, ledger, loaded=(author, text))
                except InvalidRecord as exc:
                    raise InvalidRecord(f"用于核对原 B 的上游报告无效：{exc}") from exc
                candidates.append(author.get("executing_task"))
    return {candidate for candidate in candidates if _known_task(candidate)}


def _check_handoff_dispatch(path, metadata, recipient, original_b, source, ledger):
    require(_known_task(source) and Path(source).is_absolute(), "自动派发须引用原始回执的绝对路径")
    receipt = Path(source).resolve()
    require(receipt != path.resolve() and receipt.is_file(), "自动派发回执须是独立存在的文件")
    record = read_json(receipt)
    expected = {
        "report_id": metadata["report_id"],
        "next_action": metadata["next_action"],
        "executing_task": metadata["executing_task"],
        "recipient_role": recipient,
    }
    require(all(record.get(key) == value for key, value in expected.items()),
            "自动派发回执的轮次、动作或角色身份不符")
    require(record.get("handoff_file") == metadata["handoff_file"]
            and record.get("handoff_sha256") == hashlib.sha256(path.read_bytes()).hexdigest(),
            "自动派发回执未绑定本报告路径和原字节 SHA-256")
    require(record.get("status") in ("sent", "delivered")
            and all(_known_task(record.get(key)) for key in ("provider", "dispatch_id", "recipient_task")),
            "缺少可核对的成功派发回执")
    target = record["recipient_task"]
    require(target != metadata["executing_task"], "自动派发须发给另一实际任务")
    if recipient == "A":
        require(target == metadata.get("implementation_task"), "自动派发未绑定原 A")
    if recipient == "B":
        registered = _registered_b_tasks(path, metadata, original_b, ledger)
        if registered or metadata["next_action"] != "prompt_2":
            require(registered == {target}, "自动派发未绑定原 B")


def _card_directive(lines, label):
    values = [line.removeprefix(label).strip() for line in lines if line.startswith(label)]
    if len(values) != 1:
        return False
    value = values[0]
    return _known_task(value) and not re.fullmatch(r"<[^<>]+>|待填(?:写)?|回传|TODO|TBD", value, re.I)


def _check_outgoing_handoff(path, metadata, text, original_b, ledger):
    action, status = metadata["next_action"], metadata["workflow_status"]
    if action not in HANDOFF_ROLES:
        return
    if action == "delivery_closeout" and status == "implementation_waiting_for_verification":
        return  # 已由路由核对的原 A pending 收尾，仍由同一任务继续

    sender, recipient = HANDOFF_ROLES[action]
    if status == "rework_dispute_resolved":
        sender = "C"
    require(metadata["executing_role"] == sender, "交接路由的发起角色不符")
    require(_known_task(metadata.get("report_id")), "交接任务单缺少有效轮次")
    dispatch = metadata.get("handoff_dispatch_record")
    if dispatch is not None:
        _check_handoff_dispatch(path, metadata, recipient, original_b, dispatch, ledger)
        if status != "final_increment_ready":
            return

    cards = list(HANDOFF_CARD.finditer(text))
    require(len(cards) == 1, f"请在报告尾三行前放置一份「发给 {recipient}」的 text 交接任务单")
    card = cards[0]
    require(card[1] == recipient, f"交接任务单应发给 {recipient}")
    tail = [line.strip() for line in text[card.end():].splitlines() if line.strip()]
    require(tail == _expected_footer(status, action, metadata["handoff_file"]),
            "交接任务单须紧接文件尾三行之前")
    lines = [line.strip() for line in card[2].splitlines() if line.strip()]
    bindings = {
        "轮次：": metadata["report_id"],
        "下一动作：": action,
        "交接报告：": metadata["handoff_file"],
    }
    require(lines[:len(bindings)] == [prefix + value for prefix, value in bindings.items()]
            and not any(line.startswith(tuple(bindings)) for line in lines[len(bindings):]),
            "交接任务单的轮次、下一动作或交接报告重复或与元数据不符")
    require(_card_directive(lines, "本次任务："), "交接任务单须填写实际「本次任务」")
    require(_card_directive(lines, "回传："), "交接任务单须填写实际「回传」要求")


def _passed_gates(metadata):
    require(metadata.get("required_gate_status") == "passed", "必需门禁未通过")
    require(not any(_ids(metadata, field) for field in EMPTY_WHEN_PASSED), "通过记录仍含阻塞/未通过项")


def _reviewed_manifest(metadata, field="reviewed_raw_manifest_sha256"):
    value = metadata.get(field)
    require(isinstance(value, str) and SHA256.fullmatch(value), f"缺少有效的 {field}")
    return value


def _known_task(value):
    return isinstance(value, str) and value.strip().lower() not in {"", "unknown", "未知"}


def _manual_route(metadata, status, action):
    stage, role = metadata.get("workflow_stage"), metadata.get("executing_role")
    accepted = _ids(metadata, "accepted_change_ids")
    require(action not in PREVIOUS_PLAN_ACTIONS, "当前审查须使用实际阶段的接续动作")
    release_ids = _ids(metadata, "pending_release_gate_ids")
    require(metadata.get("release_readiness") != "ready" or not release_ids, "发布 ready 仍有未完成门禁")
    if action == "draft_plan" or status in {"review_evidence_required", "review_no_changes_verified"}:
        require(stage == "issue_verification", "问题核实阶段与路由不符")
    for review_stage in ("plan_review", "final_increment_review"):
        if status in MANUAL_REVIEW_ROUTES[review_stage]:
            require(stage == review_stage, "审查阶段与路由不符")
    if stage in MANUAL_REVIEW_ROUTES:
        require(status in MANUAL_REVIEW_ROUTES[stage], "本阶段必须使用对应的审查路由")
        require(role == "B" and _known_task(metadata.get("implementation_task"))
                and _known_task(metadata.get("executing_task"))
                and metadata["implementation_task"] != metadata["executing_task"],
                "本阶段必须由独立 B 回传原 A")
        require(metadata.get("independent_review_execution_status") == "completed", "缺少独立复核完成声明")
        require(metadata.get("delivery_status") in {None, "pending"}, "B 阶段不能声明终态交付")
        current = set().union(*(_ids(metadata, field) for field in EMPTY_WHEN_PASSED))
        require(not release_ids.intersection(accepted | current), "本阶段事项不得同时移交发布")
        require(not accepted.intersection(current | _ids(metadata, "pending_evidence_ids")), "成立项不得同时待修改或补证")
    if status == "independent_review_complete" and stage == "issue_verification":
        require(action == "draft_plan", "问题核实通过须使用制定方案路由")
        _passed_gates(metadata)
        require(accepted, "制定方案路由缺少成立修改 ID")
    if status == "implementation_plan_ready":
        require(stage == "implementation_plan" and role == "A" and action in {"review_plan", "maintainer_decision"},
                "实施方案须交原 B 审核")
    if status == "final_increment_ready":
        require(role == "A" and stage == "final_increment_preparation", "仅原 A 提交最终增量")
        require(metadata.get("delivery_status") == "pending", "最终增量待核时交付必须 pending")
        _reviewed_manifest(metadata, "final_raw_manifest_sha256")
    if status in {"plan_review_passed", "review_no_changes_verified", "final_increment_passed"}:
        _passed_gates(metadata)
    if status in {"plan_changes_required", "final_increment_changes_required"}:
        require(metadata.get("required_gate_status") == "blocked"
                and _ids(metadata, "changes_required_ids"), "退回修订须记录受阻门禁和修订 ID")
    if status in {"plan_review_blocked", "final_increment_blocked"}:
        require(metadata.get("required_gate_status") == "blocked"
                and (_ids(metadata, "blocked_ids") or _ids(metadata, "unmet_required_gate_ids")),
                "审查受阻须记录阻塞 ID")
    if status == "review_evidence_required":
        require(metadata.get("required_gate_status") == "blocked"
                and _ids(metadata, "pending_evidence_ids"), "补证路由缺少待核实证据 ID")
    if status in {"review_no_changes_verified", "final_increment_passed"}:
        require(metadata.get("delivery_status") == "pending", "B 的通过仅回交原 A 收尾")
        require(metadata.get("release_readiness") in ENUMS["release_readiness"], "缺少发布准备状态")
        _reviewed_manifest(metadata)
    if status == "review_no_changes_verified":
        require(not accepted and (metadata.get("finalization_required") is None
                                  or metadata["finalization_required"] is False),
                "零修改结论不得包含成立修改项或待定稿声明")
    if status == "final_increment_passed":
        before = _reviewed_manifest(metadata, "body_reviewed_raw_manifest_sha256")
        require(before != metadata["reviewed_raw_manifest_sha256"], "最终增量与主体对象相同")
        require(_known_task(metadata.get("previous_verified_handoff")), "缺少主体复验报告")


def _check_report(path, ledger=None, *, legacy=False, mapping=None, loaded=None):
    metadata, text = read_report(path) if loaded is None else loaded
    revision = str(metadata.get("review_rules_revision", ""))
    manual_revision = revision in MANUAL_REVISIONS
    if legacy:
        require(date.fromisoformat(revision) < date.fromisoformat(PREVIOUS_REVISION), "旧证据版本无效")
        if mapping is not None:
            metadata.update(mapping)
    else:
        require(revision in STRICT_REVISIONS, "不支持的审查记录修订；历史报告不据此追溯作废")
    for field in ("verification_status", "authority_status"):
        if not legacy and metadata.get("report_schema") == "fukuarpa-review-v3":
            require(field in metadata, f"缺少 {field}")
        if field in metadata:
            require(metadata[field] in (VERIFICATION if field == "verification_status" else AUTHORITY),
                    f"{field} 枚举无效")
    action = metadata.get("next_action")
    require(action in ACTIONS, "next_action 无效")
    require(metadata.get("workflow_schema") == "fukuarpa-review-flow-v2", "workflow_schema 无效")
    status = metadata.get("workflow_status")
    if legacy:
        require(status in {"repair_verification_passed", "rework_verification_passed"} and action == "stop",
                "旧交付依据必须为原有 passed/stop，不能借承接改判")
    else:
        require(status in ROUTES and action in ROUTES[status], "workflow_status 与 next_action 路由不符")
        for field, choices in ENUMS.items():
            if field in metadata:
                require(isinstance(metadata[field], str) and metadata[field] in choices, f"{field} 枚举无效")
        if manual_revision:
            _manual_route(metadata, status, action)
        else:
            require(status not in MANUAL_ONLY_STATUSES and action not in MANUAL_ONLY_ACTIONS,
                    "旧修订不能使用新审查路由")
        # INVARIANT: 收尾动作不授予通过；pending 和受阻停止均不能冒充 complete。
        if status == "implementation_waiting_for_verification" and action == "delivery_closeout":
            require(metadata.get("executing_role") == "A", "pending 收尾仅供实施 A")
            require(metadata.get("delivery_status") == "pending", "delivery_closeout 仅允许 delivery_status: pending")
        if status == "delivery_blocked" and action == "stop":
            require(metadata.get("executing_role") == "A", "受阻停止仅供实施 A")
            require(metadata.get("delivery_status") == "blocked" and metadata.get("required_gate_status") == "blocked",
                    "受阻停止必须保留交付及本阶段门禁 blocked")
            require(_ids(metadata, "unmet_required_gate_ids") or _ids(metadata, "blocked_ids"), "受阻停止缺少阻塞 ID")
            require(metadata.get("release_readiness") in {"not_evaluated", "blocked"}, "受阻停止不能声明发布 ready")
            for field in ("stop_reason", "resume_condition"):
                require(isinstance(metadata.get(field), str) and metadata[field].strip(), f"受阻停止缺少 {field}")
        if status == "delivery_complete":
            require(metadata.get("delivery_status") == "complete", "交付完成路由必须声明 complete")
            _passed_gates(metadata)
        if manual_revision and status == "delivery_local_only":
            require(metadata.get("executing_role") == "A" and metadata.get("delivery_status") == "local_only",
                    "本机交付只能由原 A 声明 local_only")
            require(_known_task(metadata.get("local_only_reason")), "本机交付缺少维护者限权来源")
            _passed_gates(metadata)
        c_arbitration = metadata.get("executing_role") == "C" and metadata.get("workflow_stage") == "rework_arbitration"
        if metadata.get("workflow_stage") == "rework_arbitration" or (
            metadata.get("executing_role") == "C" and status in {"rework_factual_dispute", "rework_dispute_resolved"}
        ):
            require(c_arbitration, "C 裁决角色与阶段不符")
        if c_arbitration:
            # DESIGN: 10B 受阻沿用争议 workflow_status，但 C 必须用自己的裁决结果，不能冒填 B 复验字段。
            outcomes = {
                "action_required": ("rework_dispute_resolved", "prompt_9", "action_required_ids"),
                "no_action_required": ("rework_dispute_resolved", "prompt_9", "no_action_required_ids"),
                "blocked": ("rework_factual_dispute", "environment_required", "blocked_ids"),
                "maintainer_decision_required": ("maintainer_decision_required", "maintainer_decision", "maintainer_decision_ids"),
            }
            outcome = metadata.get("arbitration_status")
            require(isinstance(outcome, str) and outcome in outcomes, "C 裁决结果枚举无效")
            require(not any(field in metadata for field in RESULT_ROUTES), "C 裁决不得冒填 B 复验字段")
            expected_status, expected_action, ids_field = outcomes[outcome]
            require((status, action) == (expected_status, expected_action), "C 裁决结果与路由不符")
            for field in ("action_required_ids", "no_action_required_ids", "blocked_ids", "maintainer_decision_ids"):
                _ids(metadata, field)
            require(_ids(metadata, ids_field), "C 裁决缺少相应结果 ID")
        else:
            for field, routes in RESULT_ROUTES.items():
                if field in metadata:
                    require(status in routes[metadata[field]], f"{field} 与结果路由不符")
                for value, workflows in routes.items():
                    if status in workflows and status != "maintainer_decision_required":
                        require(metadata.get(field) == value, f"{field} 与结果路由不符")
        if status == "repair_changes_required":
            require(_ids(metadata, "blocking_rework_ids") or _ids(metadata, "new_regression_ids"), "返修路由缺少必须返修 ID")
        if status == "rework_changes_required":
            require(_ids(metadata, "changes_required_ids"), "返修路由缺少必须返修 ID")
        if status in {"repair_verification_blocked", "rework_verification_blocked"}:
            require(_ids(metadata, "blocked_ids") or _ids(metadata, "unmet_required_gate_ids"), "阻塞路由缺少阻塞 ID")
        if status == "rework_factual_dispute" and not c_arbitration:
            require(_ids(metadata, "unresolved_dispute_ids"), "争议路由缺少争议 ID")
        if metadata.get("required_gate_status") == "passed":
            require(not _ids(metadata, "unmet_required_gate_ids"), "门禁通过却仍含未满足的阻塞门禁")
    for field in ("workflow_status", "executing_role", "executing_task", "authorization_source"):
        require(isinstance(metadata.get(field), str) and metadata[field].strip(), f"缺少 {field}")
    if (revision in FINAL_HANDOFF_REVISIONS | {"2026-12-01"} and metadata["executing_role"] == "A"
            and metadata.get("implementation_task") is not None):
        require(metadata["implementation_task"] == metadata["executing_task"],
                "A 报告的 implementation_task 须与本报告 executing_task 一致")
    require(metadata.get("entry_mode") in {"user_handoff", "same_role_continuation", "review_result_return"},
            "entry_mode 无效")
    if metadata["entry_mode"] == "review_result_return":
        require(metadata["executing_role"] == "A" and (status.startswith("delivery_") or status == "final_increment_ready"),
                "复验回传模式仅供原 A 交付收尾")
    target = metadata.get("handoff_file")
    require(isinstance(target, str) and Path(target).is_absolute()
            and Path(target).resolve() == Path(path).resolve(), "handoff_file 未指向本文件")
    tail = [line.strip() for line in text.splitlines() if line.strip()][-3:]
    require(tail == _expected_footer(status, action, target), "文件尾三行与元数据不一致")
    original_b = None
    if revision in FINAL_HANDOFF_REVISIONS and status == "final_increment_ready":
        original_b = _check_final_handoff(path, metadata, text, ledger)
    if revision in OUTGOING_HANDOFF_REVISIONS and not legacy:
        _check_outgoing_handoff(path, metadata, text, original_b, ledger)
    if revision in CLOSEOUT_BINDING_REVISIONS and status == "final_increment_passed":
        _check_final_result_source(path, metadata, ledger)
    pending = set().union(*(_ids(metadata, field) for field in PENDING_FIELDS))
    if not legacy and status == "delivery_blocked" and action == "stop":
        pending |= _ids(metadata, "unmet_required_gate_ids") | _ids(metadata, "blocked_ids")
    for field in EMPTY_WHEN_PASSED:
        _ids(metadata, field)
    passed = metadata.get("repair_verification_status") == "passed" or metadata.get("rework_verification_status") == "passed"
    for workflow, result_field in (("repair_verification_passed", "repair_verification_status"),
                                   ("rework_verification_passed", "rework_verification_status")):
        if status == workflow:
            require(metadata.get(result_field) == "passed", "通过路由缺少对应复验结果")
    if passed:
        require(status in PASSED_REPAIRS, "复验通过状态与路由不符")
        if not legacy:
            require(action == "delivery_closeout" and metadata.get("delivery_status") == "pending",
                    "复验通过须回交原 A 收尾，不能直接声明交付完成/stop")
        _passed_gates(metadata)
        require(metadata.get("release_readiness") in {"not_evaluated", "blocked", "ready"}, "缺少发布准备状态")
        require(metadata["release_readiness"] != "ready" or not _ids(metadata, "pending_release_gate_ids"),
                "发布 ready 仍有未完成门禁")
        require(metadata.get("executing_role") == "B"
                and bool(metadata.get("implementation_task"))
                and metadata["implementation_task"] != metadata["executing_task"],
                "通过记录须由独立 B 回交原实施 A")
        if not legacy:
            require(metadata.get("independent_review_execution_status") == "completed",
                    "通过记录缺少独立复核完成声明")
        else:
            require(bool(metadata.get("independent_review_identity_source")), "旧复验缺少身份依据")
        if manual_revision:
            require(type(metadata.get("finalization_required")) is bool, "主体复验须明确是否需要最终增量")
            _reviewed_manifest(metadata)
            if metadata["finalization_required"]:
                require(_known_task(metadata.get("reviewed_manifest_record")), "缺少主体原字节清单记录")
    if pending:
        require(ledger is not None, "存在待办时必须提供统一清单")
        missing = pending - ledger_ids(ledger, exact=manual_revision)
        require(not missing, "统一清单漏登：" + ", ".join(sorted(missing)))
    if not legacy and metadata.get("independent_review_execution_status") == "completed":
        require(bool(metadata.get("independent_review_identity_source")), "缺少可核对的独立任务身份来源")
        for parameter, expected, configured in (
            ("reasoning", "max", "reasoning_effort"),
            ("service_tier", "priority", "service_tier"),
        ):
            support = metadata.get(parameter + "_parameter_support")
            require(support in {"available", "unavailable", "unknown"}, f"缺少 {parameter} 参数可用性记录")
            if support == "available":
                require(metadata.get("independent_review_configured_" + configured) == expected,
                        f"可设置的 {parameter} 未按要求指定")
    return metadata


def _git(repo, *args, data=None):
    return subprocess.run(["git", "-C", str(repo), *args], input=data, capture_output=True,
                          check=True, timeout=30).stdout


def _manifest_entries(record, *, canonical=False):
    manifest = record.get("manifest")
    require(isinstance(manifest, list) and manifest, "原始清单为空或缺失")
    digest = hashlib.sha256(json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":")).encode("utf-8")).hexdigest()
    require(record.get("raw_manifest_sha256") == digest, "原始清单总指纹不一致")
    expected = {}
    folded = set()
    for row in manifest:
        require(isinstance(row, dict), "清单条目无效")
        if canonical:
            require(row.keys() == {"path", "size", "sha256"}, "规范清单条目只允许 path/size/sha256")
        path = row.get("path")
        require(isinstance(path, str) and path and "\\" not in path and ":" not in path
                and not PurePosixPath(path).is_absolute() and ".." not in PurePosixPath(path).parts,
                "清单路径必须为安全仓库相对路径")
        if canonical:
            require(path != "." and PurePosixPath(path).as_posix() == path, "清单路径未规范化")
        require(path.casefold() not in folded, "清单路径重复或大小写冲突")
        folded.add(path.casefold())
        require(type(row.get("size")) is int and row["size"] >= 0, "清单大小无效")
        require(isinstance(row.get("sha256"), str) and SHA256.fullmatch(row["sha256"]), "清单 SHA-256 无效")
        expected[path] = row
    if canonical:
        require(list(expected) == sorted(expected), "规范清单必须按路径升序排列")
    return expected


def _match_blob(path, data, row):
    require(len(data) == row["size"] and hashlib.sha256(data).hexdigest() == row["sha256"],
            f"原始字节不一致：{path}")


def verify_backup(record, repo, *, canonical=False):
    commit = record.get("backup_commit")
    require(isinstance(commit, str) and COMMIT.fullmatch(commit), "备份提交必须为完整 40 位哈希")
    expected = _manifest_entries(record, canonical=canonical)
    entries = []
    for raw in _git(repo, "ls-tree", "-r", "-z", commit).split(b"\0"):
        if raw:
            meta, path = raw.split(b"\t", 1)
            mode, kind, oid = meta.decode().split()
            require(kind == "blob" and mode == "100644", "备份含非普通文件对象")
            entries.append((path.decode("utf-8"), oid))
    require({p for p, _ in entries} == set(expected), "Git 树与原始清单文件集不一致")
    stream = io.BytesIO(_git(repo, "cat-file", "--batch", data="".join(oid + "\n" for _, oid in entries).encode()))
    for path, oid in entries:
        header = stream.readline().decode().split()
        require(len(header) == 3 and header[:2] == [oid, "blob"], "Git blob 响应无效")
        data = stream.read(int(header[2]))
        require(stream.read(1) == b"\n", "Git blob 响应截断")
        _match_blob(path, data, expected[path])
    require(not stream.read(), "Git blob 响应有多余内容")
    return len(entries)


def verify_local_backup(record, repo, record_path):
    require(record.get("backup_status") == "local_only" and record.get("checkpoint_kind") == "none",
            "本机恢复记录必须声明 local_only")
    relative = record.get("snapshot_dir")
    require(isinstance(relative, str) and relative and "\\" not in relative and ":" not in relative
            and not PurePosixPath(relative).is_absolute() and ".." not in PurePosixPath(relative).parts,
            "本机副本须使用归档内相对目录")
    git_dir = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").decode("utf-8").strip()).resolve()
    archive = git_dir.parent / ".scratch" / "archive"
    record_file = Path(os.path.abspath(record_path))
    require(git_dir.name == ".git" and archive.resolve() == archive
            and record_file.resolve() == record_file and record_file.is_relative_to(archive),
            "本机恢复记录须位于项目 .scratch/archive 内")
    snapshot = record_file.parent / relative
    root = snapshot.resolve()
    require(root.is_dir() and root == snapshot and root != record_file.parent and root.is_relative_to(archive)
            and not snapshot.is_symlink() and not snapshot.is_junction(), "本机副本目录无效")
    expected = _manifest_entries(record, canonical=True)
    retained = set()
    for folder, dirs, names in root.walk():
        for name in dirs:
            child = folder / name
            require(not child.is_symlink() and not child.is_junction(), "本机副本不得包含目录链接")
        for name in names:
            file = folder / name
            path = file.relative_to(root).as_posix()
            require(path in expected and file.is_file() and not file.is_symlink(),
                    f"本机副本文件集不一致：{path}")
            _match_blob(path, file.read_bytes(), expected[path])
            retained.add(path)
    require(retained == set(expected), "本机副本文件集不一致")
    return len(retained)


def _unittest_run_suffix(suffix):
    """识别计数后完整或截断的 unittest 汇总起始行。"""
    for prefix in (" test in ", " tests in "):
        if prefix.startswith(suffix):
            return True
        if suffix.startswith(prefix):
            elapsed = suffix[len(prefix):]
            return re.fullmatch(r"\d+(?:\.\d*)?s?[ \t]*", elapsed) is not None
    return False


def check_test_log(text, runner, exit_code, expected_exit=0):
    require(exit_code == expected_exit, "实际退出码与预期不一致")
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    require(text.strip(), "缺少实际测试输出")
    if runner == "unittest":
        # 先定位最后一个摘要信号，末尾被截断时不能回退到子进程的结果。
        markers = re.finditer(r"^(?:Ran(?: \d+)?([^\r\n]*)|-{70}\r?$|-{1,69}\Z)", text, re.M)
        start = None
        for marker in markers:
            if marker[1] is None or _unittest_run_suffix(marker[1]):
                start = marker.start()
        require(start is not None, "缺少 unittest 执行摘要")
        summary = re.match(
            r"Ran (\d+) tests? in \d+(?:\.\d+)?s[ \t]*\r?\n(?:[ \t]*\r?\n)*"
            r"(OK|FAILED)(?: \(([^\r\n]+)\))?[ \t]*\r?$",
            text[start:], re.M,
        )
        require(summary is not None, "缺少完整 unittest 执行摘要")
        count = int(summary[1])
        require(count > 0, "unittest 零收集")
        status, suffix = summary[2], summary[3]
        counts = {}
        if suffix:
            for item in suffix.split(", "):
                match = re.fullmatch(r"(skipped|expected failures|failures|errors|unexpected successes)=(\d+)", item)
                require(match is not None and match[1] not in counts, "unittest 摘要后缀无效")
                counts[match[1]] = int(match[2])
        failure_kinds = ("failures", "errors", "unexpected successes")
        if expected_exit == 0:
            require(status == "OK" and not any(name in counts for name in failure_kinds), "unittest 未通过")
            require(sum(counts.values()) <= count, "unittest 摘要计数矛盾")
            require(count > counts.get("skipped", 0), "unittest 全部跳过")
        else:
            require(status == "FAILED" and any(counts.get(name, 0) > 0 for name in failure_kinds),
                    "缺少预期失败证据")
    else:
        require(expected_exit != 0 or not re.search(r"SUBFAILED|\d+ subtests? failed", text),
                "存在子测试失败")
        summaries = [line for line in text.splitlines() if re.search(r"\bin \d+(?:\.\d+)?s\b", line)
                     and re.search(r"\d+ (?:passed|failed|errors?|skipped)", line)]
        require(summaries, "缺少 pytest 执行摘要")
        counts = {key: int(value) for value, key in re.findall(
            r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed|deselected)\b", summaries[-1])}
        count = sum(counts.get(key, 0) for key in ("passed", "failed", "error", "errors"))
        require(count > 0, "pytest 零有效执行或全部跳过")
        failures = sum(counts.get(key, 0) for key in ("failed", "error", "errors"))
        require((expected_exit == 0 and failures == 0 and counts.get("passed", 0) > 0)
                or (expected_exit != 0 and failures > 0), "pytest 摘要与预期结果不一致")
    return count


def _delivery_mode(metadata, mode):
    return mode or ("current" if str(metadata["review_rules_revision"]) in CURRENT_DELIVERY_REVISIONS else "history")


def check_delivery(path, repo, ledger, *, previous_delivery=None, mode=None):
    metadata = check_report(path, ledger, previous_delivery=previous_delivery)
    revision = str(metadata["review_rules_revision"])
    current = _delivery_mode(metadata, mode) == "current"
    if current:
        require(revision in INHERITANCE_REVISIONS, "当前交验须有跨轮对账和原字节对象")
        baseline = metadata.get("baseline_raw_manifest_sha256")
        require(isinstance(baseline, str) and SHA256.fullmatch(baseline), "当前交验缺少本轮开工原字节指纹")
    else:
        baseline = None
    if revision in MANUAL_REVISIONS:
        count = _check_current_delivery(path, repo, ledger, metadata, baseline=baseline)
        if current:
            _check_live_delivery(path, repo, ledger, metadata, previous_delivery)
        return count
    require(metadata.get("delivery_status") == "complete" and metadata.get("next_action") == "stop",
            "仅校验 complete 交付；blocked/local_only 不得冒充 complete")
    require(metadata.get("workflow_status") == "delivery_complete", "交付路由无效")
    base = Path(path).resolve().parent
    review_path = base / metadata["review_report"]
    previous, _ = read_report(review_path)
    revision = str(previous.get("review_rules_revision", ""))
    require(revision not in MANUAL_REVISIONS, "当前复验须使用当前交付规则")
    if revision == PREVIOUS_REVISION:
        require("legacy_review_mapping" not in metadata, "新报告不能使用旧证据映射覆盖身份或对象")
        review = check_report(review_path, ledger)
    else:
        mapping = None
        if "legacy_review_mapping" in metadata:
            mapping_path = base / metadata["legacy_review_mapping"]
            evidence = read_json(mapping_path)
            require(evidence.get("review_report_sha256") == hashlib.sha256(review_path.read_bytes()).hexdigest(),
                    "旧报告原始指纹不符")
            for field in ("identity_evidence", "object_evidence"):
                proof = evidence.get(field)
                require(isinstance(proof, str) and proof.strip(), "旧证据映射缺少身份/对象依据")
                require((mapping_path.parent / proof).is_file()
                        and bool((mapping_path.parent / proof).read_bytes().strip()), "旧证据映射依据缺失或为空")
            mapping = {field: evidence.get(field) for field in ("executing_task", "implementation_task", "reviewed_commit")}
            mapping["independent_review_identity_source"] = str(mapping_path)
        review = _check_report(review_path, ledger, legacy=True, mapping=mapping)
    require(review.get("repair_verification_status") == "passed" or review.get("rework_verification_status") == "passed",
            "原独立复验尚未通过")
    _check_delivery_roles(metadata, review)
    backup = read_json(base / metadata["backup_record"])
    _require_remote_backup(backup)
    reviewed = review.get("reviewed_commit")
    require(isinstance(reviewed, str) and COMMIT.fullmatch(reviewed), "缺少复验对象精确提交")
    checkpoint = backup["backup_commit"]
    require(_git(repo, "rev-parse", reviewed + "^{tree}") == _git(repo, "rev-parse", checkpoint + "^{tree}"),
            "完成检查点源码树与复验对象不同")
    return verify_backup(backup, repo)


def _check_delivery_roles(metadata, review):
    require(review.get("authority_status") != "superseded"
            and review.get("evidence_correction_status") != "pending_targeted_verification",
            "复验依据已被取代或仍待实质补核")
    require(metadata["executing_task"] != review["executing_task"], "B 不得代替 A 完成交付")
    for actor in (metadata["executing_task"], review["executing_task"], review.get("implementation_task")):
        require(_known_task(actor), "原 A/B 身份未知，不能完成交付")
    require(metadata["executing_role"] == "A" and metadata.get("executing_task") == review.get("implementation_task"),
            "交付任务不是原实施 A")


def _require_remote_backup(backup):
    require(backup.get("checkpoint_kind") == "development" and backup.get("backup_status") == "verified",
            "缺少已核验开发检查点")
    require(backup.get("remote_retrieved_commit") == backup.get("backup_commit") and bool(backup.get("verified_at")),
            "缺少本次远端取回核验记录")


def _inherit_release_gates(source, target):
    pending = _ids(target, "pending_release_gate_ids")
    require(target.get("release_readiness") == source["release_readiness"]
            and _ids(source, "pending_release_gate_ids") <= pending,
            "交付链不得更改发布状态或丢失发布待办")
    require(target["release_readiness"] != "ready" or not pending, "发布 ready 仍有未完成门禁")


def _live_ledger_row(repo, ledger):
    location = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").decode("utf-8").strip())
    primary = location.resolve().parent
    require(location.name == ".git" and Path(repo).resolve() == primary
            and ledger.resolve() == primary / ".scratch" / "流程未闭环清单.md",
            "当前起点核对须使用主工作区及其统一清单")
    text = ledger.read_text(encoding="utf-8-sig")
    sections = re.split(r"^#{1,2}[ \t]+", text, flags=re.M)
    entries = [section for section in sections if section.splitlines()[:1] == ["当前审查入口"]]
    require(len(entries) == 1, "统一清单须有唯一的当前审查入口")
    sections = re.split(r"^###[ \t]+", entries[0], flags=re.M)
    beginnings = [section for section in sections if section.splitlines()[:1] == ["当前产品审查起点"]]
    require(len(beginnings) == 1, "当前审查入口须有唯一的当前产品审查起点")
    rows = []
    for line in beginnings[0].splitlines():
        if line.startswith("|") and line.rstrip().endswith("|"):
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if cells[0] == "fukuaRPA 常规开发线":
                rows.append(cells)
    require(len(rows) == 1 and len(rows[0]) == 7, "当前起点须有唯一的 fukuaRPA 常规开发线记录")
    _, version, _, manifest, _, _, delivery = rows[0]
    version, manifest = (field.strip("`") for field in (version, manifest))
    require(APP_VERSION_NUMBER.fullmatch(version) and SHA256.fullmatch(manifest), "本线当前起点的版本或指纹无效")
    tokens = re.findall(r"`([^`]+)`", delivery)
    digests = [token for token in tokens[1:] if SHA256.fullmatch(token)]
    require(tokens and Path(tokens[0]).is_absolute() and len(digests) == 1, "当前起点缺少交验路径或报告 SHA-256")
    return Path(tokens[0]).resolve(), version, manifest, digests[0]


def _check_live_row(path, meta, row):
    report, version, manifest, fingerprint = row
    require(path.resolve() == report and hashlib.sha256(path.read_bytes()).hexdigest() == fingerprint,
            "当前起点的交验路径或报告原字节已变更")
    require(meta.get("application_version") == version and meta.get("reviewed_raw_manifest_sha256") == manifest,
            "当前起点登记的版本或指纹与其交验记录不符")


def check_review_start(repo, ledger, previous_delivery, baseline_raw_manifest_sha256):
    """Check the actual current starting object before freezing or running review tests."""
    previous = Path(previous_delivery).resolve()
    row = _live_ledger_row(repo, Path(ledger))
    require(previous == row[0], "开工使用的前序交验已不是本线的当前起点")
    metadata = _check_report(previous, ledger)
    require(_is_effective_delivery(metadata), "开工须引用有效的原 A 交验")
    _check_live_row(previous, metadata, row)
    require(baseline_raw_manifest_sha256 == row[2], "开工源码原字节指纹与当前起点不一致")
    return _check_current_delivery(previous, repo, ledger, metadata, expected_final_raw=row[2])


def _backed_file(record, record_path, repo, name):
    if record["backup_status"] == "local_only":
        return (record_path.parent / record["snapshot_dir"] / name).read_bytes()
    return _git(repo, "show", f"{record['backup_commit']}:{name}")


def _app_version_literal(data):
    try:
        module = ast.parse(data)
    except SyntaxError as exc:
        raise InvalidRecord("无法解析恢复对象中的版本声明") from exc
    definitions = []
    for statement in module.body:
        if isinstance(statement, ast.AnnAssign):
            target = statement.target
        elif isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target = statement.targets[0]
        else:
            continue
        if isinstance(target, ast.Name) and target.id == "APP_VERSION":
            definitions.append((target, statement.value))

    require(len(definitions) == 1, "恢复对象须有唯一的顶层 APP_VERSION 赋值")
    target, value = definitions[0]
    pending = list(module.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            require(node.name != "APP_VERSION", "恢复对象中的 APP_VERSION 存在其他定义")
            continue
        if isinstance(node, ast.Name) and node.id == "APP_VERSION" and isinstance(node.ctx, (ast.Store, ast.Del)):
            require(node is target, "恢复对象中的 APP_VERSION 存在其他定义")
        if isinstance(node, ast.alias):
            require((node.asname or node.name.split(".", 1)[0]) != "APP_VERSION",
                    "恢复对象中的 APP_VERSION 存在其他定义")
        if isinstance(node, (ast.MatchAs, ast.MatchStar, ast.ExceptHandler)):
            require(node.name != "APP_VERSION", "恢复对象中的 APP_VERSION 存在其他定义")
        if isinstance(node, ast.MatchMapping):
            require(node.rest != "APP_VERSION", "恢复对象中的 APP_VERSION 存在其他定义")
        pending.extend(ast.iter_child_nodes(node))
    require(isinstance(value, ast.Constant) and isinstance(value.value, str)
            and APP_VERSION_NUMBER.fullmatch(value.value), "恢复对象中的 APP_VERSION 须为版本字面值")

    # AST 的列偏移按 UTF-8 字节计。只替换该赋值的版本值，保留引号、注解和其它源码。
    source = data.removeprefix(b"\xef\xbb\xbf")
    lines = source.splitlines(keepends=True)
    offsets = [len(data) - len(source)]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    start = offsets[value.lineno - 1] + value.col_offset
    end = offsets[value.end_lineno - 1] + value.end_col_offset
    token = APP_VERSION_TOKEN.fullmatch(data, start, end)
    require(token is not None, "恢复对象中的 APP_VERSION 须使用完整字面值")
    return value.value, token.start("version"), token.end("version")


def _versionless_file(path, data, version):
    if path == VERSION_SOURCE:
        _, start, end = _app_version_literal(data)
        return data[:start] + b"<version>" + data[end:]
    numbers = version[1:].encode("ascii")
    tuple_value = b"(" + b", ".join(numbers.split(b".")) + b", 0)"
    keys = rb"(?m)^([ \t]*(?:filevers|prodvers)=)" + re.escape(tuple_value) + rb"(?=,)"
    data = re.sub(keys, rb"\1<version>", data)
    keys = rb"(?m)^([ \t]*StringStruct\('(?:FileVersion|ProductVersion)', ')" + re.escape(numbers + b".0")
    data = re.sub(keys + rb"(?='\))", rb"\1<version>", data)
    filename = rb"(?m)^([ \t]*StringStruct\('OriginalFilename', 'fukuaRPA_)" + re.escape(version.encode("ascii"))
    return re.sub(filename + rb"(?=(?:_single)?\.exe'\))", rb"\1<version>", data)


def _delivery_has_source_changes(old, new, old_path, new_path, repo, old_version, new_version):
    before = _manifest_entries(old, canonical=True)
    after = _manifest_entries(new, canonical=True)
    for filename in before.keys() | after.keys():
        if before.get(filename) == after.get(filename) or filename.lower().endswith(".md"):
            continue
        if filename in VERSION_FILES and filename in before and filename in after:
            old_data = _backed_file(old, old_path, repo, filename)
            new_data = _backed_file(new, new_path, repo, filename)
            if _versionless_file(filename, old_data, old_version) == _versionless_file(filename, new_data, new_version):
                continue
        return True
    return False


def _check_live_delivery(path, repo, ledger, meta, previous_delivery):
    path = Path(path).resolve()
    row = _live_ledger_row(repo, Path(ledger))
    require(previous_delivery is not None, "当前交验须提供 --previous-delivery")
    previous = Path(previous_delivery).resolve()
    prior, _ = read_report(previous)
    if path == row[0]:
        _check_live_row(path, meta, row)
    else:
        require(previous == row[0], "前序交验已不是本线的当前起点")
        _check_live_row(previous, prior, row)

    require(meta["baseline_raw_manifest_sha256"] == prior.get("reviewed_raw_manifest_sha256"),
            "本轮开工的原字节指纹与确认的前序交验不同")
    require(meta.get("previous_delivery_sha256") == hashlib.sha256(previous.read_bytes()).hexdigest(),
            "当前交验缺少一致的前序报告原字节 SHA-256")
    _check_current_delivery(previous, repo, ledger, prior)

    old_path = previous.parent / prior["backup_record"]
    new_path = path.parent / meta["backup_record"]
    old, new = read_json(old_path), read_json(new_path)
    require(prior.get("reviewed_raw_manifest_sha256") == old["raw_manifest_sha256"]
            and meta.get("reviewed_raw_manifest_sha256") == new["raw_manifest_sha256"],
            "交验声明的原字节指纹与已核对的恢复对象不一致")
    old_version, new_version = prior.get("application_version"), meta.get("application_version")
    for version, backup, record_path in ((old_version, old, old_path), (new_version, new, new_path)):
        require(isinstance(version, str) and APP_VERSION_NUMBER.fullmatch(version), "交验报告的版本必须采用 v主.次.补丁 格式")
        actual, _, _ = _app_version_literal(_backed_file(backup, record_path, repo, VERSION_SOURCE))
        require(actual == version,
                "交验版本与恢复对象中的 APP_VERSION 不一致")
    major, minor, patch = APP_VERSION_NUMBER.fullmatch(old_version).groups()
    changed = _delivery_has_source_changes(old, new, old_path, new_path, repo, old_version, new_version)
    expected = f"v{major}.{minor}.{int(patch) + 1}" if changed else old_version
    require(new_version == expected, f"定稿版本应为 {expected}，实际为 {new_version}")


def _check_current_delivery(path, repo, ledger, metadata, *, baseline=None, expected_final_raw=None):
    revision = str(metadata["review_rules_revision"])
    local_only = metadata.get("delivery_status") == "local_only"
    require(metadata["workflow_status"] == ("delivery_local_only" if local_only else "delivery_complete")
            and metadata.get("workflow_stage") == "delivery", "仅校验原 A 的 complete 或 local_only 交付")
    require("legacy_review_mapping" not in metadata, "当前交付不得使用旧映射")
    _passed_gates(metadata)
    base = Path(path).resolve().parent
    review_path = base / metadata["review_report"]
    review = check_report(review_path, ledger)
    report_id = metadata.get("report_id")
    require(_known_task(report_id) and str(review["review_rules_revision"]) == revision
            and review.get("report_id") == report_id, "交付须引用同轮同修订的 B 报告")
    _check_delivery_roles(metadata, review)
    if baseline is not None:
        require(review.get("baseline_raw_manifest_sha256") == baseline, "最终 B 报告与本轮开工指纹不一致")
    status = review["workflow_status"]
    if status == "final_increment_passed":
        body_path = review_path.resolve().parent / review["previous_verified_handoff"]
        body_review = check_report(body_path, ledger)
        require(body_review["workflow_status"] in PASSED_REPAIRS and str(body_review["review_rules_revision"]) == revision
                and body_review.get("finalization_required") is True and body_review.get("report_id") == report_id,
                "最终增量缺少同轮主体通过记录")
        _check_delivery_roles(metadata, body_review)
        require(body_review["executing_task"] == review["executing_task"], "最终增量必须由原 B 核对")
        if baseline is not None:
            require(body_review.get("baseline_raw_manifest_sha256") == baseline, "主体 B 报告与本轮开工指纹不一致")
        require(body_review["reviewed_raw_manifest_sha256"] == review["body_reviewed_raw_manifest_sha256"],
                "最终增量记录的主体对象不一致")
        body_manifest = read_json(body_path.resolve().parent / body_review["reviewed_manifest_record"])
        _manifest_entries(body_manifest, canonical=True)
        require(body_manifest["raw_manifest_sha256"] == body_review["reviewed_raw_manifest_sha256"],
                "主体清单与原 B 复验对象不一致")
        _inherit_release_gates(body_review, review)
    elif status in PASSED_REPAIRS:
        require(review["finalization_required"] is False, "主体通过后须引用原 B 最终增量通过记录")
    else:
        require(status == "review_no_changes_verified", "缺少 B 的最终或零修改通过记录")
    _inherit_release_gates(review, metadata)
    backup_path = base / metadata["backup_record"]
    backup = read_json(backup_path)
    require(backup.get("raw_manifest_sha256") == review["reviewed_raw_manifest_sha256"],
            "备份对象与 B 核对的最终清单不一致")
    if baseline is not None and status == "review_no_changes_verified":
        require(backup["raw_manifest_sha256"] == baseline, "零修改交验的恢复对象必须与本轮开工对象一致")
    if local_only:
        count = verify_local_backup(backup, repo, backup_path)
    else:
        _require_remote_backup(backup)
        count = verify_backup(backup, repo, canonical=True)
    if expected_final_raw is not None:
        require(backup["raw_manifest_sha256"] == expected_final_raw,
                "当前起点指纹与已核对的恢复对象不一致")
        actual, _, _ = _app_version_literal(_backed_file(backup, backup_path, repo, VERSION_SOURCE))
        require(metadata["application_version"] == actual, "当前起点版本与恢复对象中的 APP_VERSION 不一致")
    return count


def _read_evidence_streams(path):
    receipt = read_json(path)
    require(receipt.get("schema") == "review-command-v1", "不是直接留证回执")
    require(type(receipt.get("exit_code")) is int, "回执缺少实际子进程退出码")
    require(Path(receipt.get("cwd", "")).is_absolute(), "回执缺少绝对工作目录")
    arguments = receipt.get("argv")
    require(isinstance(arguments, list) and arguments and all(isinstance(arg, str) for arg in arguments)
            and Path(arguments[0]).is_absolute(), "回执缺少实际命令参数或解释器路径")
    streams = {}
    for name in ("stdout", "stderr"):
        entry = receipt[name]
        stream = path.resolve().parent / f"{name}.log"
        require(Path(entry["path"]).is_absolute() and Path(entry["path"]).resolve() == stream,
                f"回执 {name} 路径未绑定同次运行")
        data = stream.read_bytes()
        _match_blob(name, data, entry)
        streams[name] = data
    return receipt, streams


def _read_evidence_test_log(path, runner):
    receipt, streams = _read_evidence_streams(path)
    output = streams["stderr" if runner == "unittest" else "stdout"]
    return output.decode("utf-8-sig", errors="replace"), receipt["exit_code"]


def verify_worktree_manifest(repo, manifest, label):
    """Check the full Git path sets and the actual original bytes of a validation tree."""
    repo = repo.resolve()
    root = Path(_git(repo, "rev-parse", "--show-toplevel").decode("utf-8").strip()).resolve()
    require(root == repo, f"{label} Git 根目录与验证目录不一致：{root}")
    head = _git(repo, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    record = read_json(manifest)
    entries = _manifest_entries(record, canonical=True)
    index = _git(repo, "ls-files", "--stage", "-z")
    indexed = []
    for entry in index.split(b"\0")[:-1]:
        metadata, raw_name = entry.split(b"\t", 1)
        name = raw_name.decode("utf-8")
        require(metadata.rsplit(b" ", 1)[-1] == b"0", f"{label} Git 索引存在未合并路径：{name}")
        indexed.append(name)
    tree = _git(repo, "ls-tree", "-r", "--name-only", "-z", head).decode("utf-8").split("\0")[:-1]
    for source, actual in (("索引", indexed), ("HEAD", tree)):
        require(sorted(actual) == list(entries),
                f"{label} Git {source}路径集与清单不一致：实际 {len(actual)}，清单 {len(entries)}")
    extras = _git(repo, "ls-files", "--others", "-z", "--", "tests", "fukua_rpa", "scripts")
    for name in extras.decode("utf-8").split("\0"):
        require(not name.endswith(".py"), f"验证目录含未绑定的 Python 文件：{name}")
    for name, row in entries.items():
        path = (repo / name).resolve()
        require(path.is_relative_to(repo), f"{label}文件越出验证目录：{name}")
        _match_blob(name, path.read_bytes(), row)
    return {
        "git_head": head, "git_paths": len(entries),
        "git_index_sha256": hashlib.sha256(index).hexdigest(),
        "raw_manifest_sha256": record["raw_manifest_sha256"],
    }


def _approved_gate_binding(plan, approval, raw, ledger):
    plan_meta = check_report(plan, ledger)
    decision = check_report(approval, ledger)
    require(plan_meta["workflow_status"] == "implementation_plan_ready"
            and plan_meta["next_action"] == "review_plan" and plan_meta["executing_role"] == "A",
            "前置门禁须引用实施 A 的正式方案")
    require(decision["workflow_status"] == "plan_review_passed" and decision["next_action"] == "implement_plan"
            and decision.get("authority_status") != "superseded"
            and decision["executing_role"] == "B" and decision["executing_task"] != plan_meta["executing_task"]
            and decision.get("implementation_task") == plan_meta["executing_task"]
            and _known_task(plan_meta.get("report_id")) and decision.get("report_id") == plan_meta["report_id"],
            "前置门禁缺少同轮原 B 的方案通过批准")
    plan_sha = hashlib.sha256(plan.read_bytes()).hexdigest()
    target = decision.get("source_handoff_file")
    require(_known_task(target) and (approval.resolve().parent / target).resolve() == plan.resolve()
            and decision.get("approved_plan_sha256") == plan_sha, "原 B 批准的方案路径或指纹不一致")
    require(decision.get("approved_baseline_raw_manifest_sha256") == raw, "原 B 批准的实施前基线指纹不一致")
    return plan_meta, {
        "report_id": plan_meta["report_id"],
        "plan_sha256": plan_sha,
        "approval_sha256": hashlib.sha256(approval.read_bytes()).hexdigest(),
        "baseline_raw_manifest_sha256": raw,
    }


def preimplementation_binding(cwd, plan, approval, baseline, ledger):
    """Bind the actual validation tree and same-round B approval before running."""
    tree = verify_worktree_manifest(cwd, baseline, "前置门禁")
    _meta, binding = _approved_gate_binding(plan, approval, tree["raw_manifest_sha256"], ledger)
    return binding | tree


def check_preimplementation_gate(path, plan, approval, baseline, ledger):
    receipt, streams = _read_evidence_streams(path)
    require(receipt["exit_code"] == 0, "前置门禁命令退出码非零")
    record = read_json(baseline)
    entries = _manifest_entries(record, canonical=True)
    meta, approved = _approved_gate_binding(plan, approval, record["raw_manifest_sha256"], ledger)
    before = receipt.get("preimplementation_before")
    require(isinstance(before, dict) and before == receipt.get("preimplementation_after")
            and all(before.get(key) == value for key, value in approved.items())
            and before.get("raw_manifest_sha256") == approved["baseline_raw_manifest_sha256"]
            and before.get("git_paths") == len(entries)
            and COMMIT.fullmatch(str(before.get("git_head", "")))
            and SHA256.fullmatch(str(before.get("git_index_sha256", ""))),
            "前置门禁未绑定同一个已批准方案和实施前对象")
    ids = meta.get("preimplementation_case_ids")
    require(isinstance(ids, list) and ids and all(_known_task(case) for case in ids)
            and len(set(ids)) == len(ids), "已批准方案缺少唯一的前置用例 ID")
    result = _parse_json(streams["stdout"].decode("utf-8-sig"))
    require(isinstance(result, dict) and result.get("ok") is True, "前置门禁断言未通过")
    cases = result.get("cases")
    require(isinstance(cases, dict) and all(ok is True for ok in cases.values()), "前置门禁存在失败用例")
    missing = set(ids) - cases.keys()
    require(not missing, "前置门禁缺用例：" + "、".join(sorted(missing)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="kind", required=True)
    report = sub.add_parser("report")
    report.add_argument("path", type=Path)
    report.add_argument("--ledger", type=Path)
    report.add_argument("--previous-delivery", type=Path)
    report.add_argument("--preflight", action="store_true")
    start = sub.add_parser("review-start", help="核对本线当前审查起点")
    start.add_argument("--repo", type=Path, required=True)
    start.add_argument("--ledger", type=Path, required=True)
    start.add_argument("--previous-delivery", type=Path, required=True)
    start.add_argument("--baseline-raw-manifest-sha256", required=True)
    handoff = sub.add_parser("handoff")
    handoff.add_argument("upstream", type=Path)
    handoff.add_argument("--sha256", required=True)
    handoff.add_argument("--current", type=Path, required=True)
    handoff.add_argument("--action", choices=sorted(ACTIONS), required=True)
    handoff.add_argument("--ledger", type=Path)
    handoff.add_argument("--previous-delivery", type=Path)
    gate = sub.add_parser("preimplementation-gate")
    gate.add_argument("path", type=Path)
    gate.add_argument("--plan", type=Path, required=True)
    gate.add_argument("--baseline", type=Path, required=True)
    gate.add_argument("--approval", type=Path, required=True)
    gate.add_argument("--ledger", type=Path)
    backup = sub.add_parser("backup")
    backup.add_argument("path", type=Path)
    backup.add_argument("--repo", type=Path, required=True)
    log = sub.add_parser("test-log")
    log.add_argument("path", type=Path)
    log.add_argument("--runner", choices=("pytest", "unittest"), required=True)
    exit_source = log.add_mutually_exclusive_group(required=True)
    exit_source.add_argument("--exit-code", type=int)
    exit_source.add_argument("--receipt", action="store_true", help="从直接留证回执核对原始流和退出码")
    log.add_argument("--expected-exit", type=int, default=0)
    delivery = sub.add_parser("delivery")
    delivery.add_argument("path", type=Path)
    delivery.add_argument("--repo", type=Path, required=True)
    delivery.add_argument("--ledger", type=Path, required=True)
    delivery.add_argument("--previous-delivery", type=Path)
    delivery.add_argument("--mode", choices=("current", "history"), help="当前交验或历史回读")
    args = parser.parse_args(argv)
    delivery_mode = None
    try:
        if args.kind == "report":
            check = check_report_preflight if args.preflight else check_report
            check(args.path, args.ledger, previous_delivery=args.previous_delivery)
        elif args.kind == "review-start":
            check_review_start(args.repo, args.ledger, args.previous_delivery, args.baseline_raw_manifest_sha256)
        elif args.kind == "handoff":
            check_handoff(args.upstream, args.sha256, args.current, args.action,
                          args.ledger, previous_delivery=args.previous_delivery)
        elif args.kind == "preimplementation-gate":
            check_preimplementation_gate(args.path, args.plan, args.approval, args.baseline, args.ledger)
        elif args.kind == "backup":
            record = read_json(args.path)
            if record.get("backup_status") == "local_only":
                verify_local_backup(record, args.repo, args.path)
            else:
                verify_backup(record, args.repo)
        elif args.kind == "test-log":
            if args.receipt:
                output, exit_code = _read_evidence_test_log(args.path, args.runner)
            else:
                output = args.path.read_text(encoding="utf-8", errors="replace")
                exit_code = args.exit_code
            check_test_log(output, args.runner, exit_code, args.expected_exit)
        else:
            metadata, _ = read_report(args.path)
            delivery_mode = _delivery_mode(metadata, args.mode)
            check_delivery(args.path, args.repo, args.ledger, previous_delivery=args.previous_delivery,
                           mode=delivery_mode)
    except (InvalidRecord, OSError, ValueError, KeyError, TypeError, yaml.YAMLError,
            subprocess.SubprocessError) as exc:
        print(f"校验未通过：{exc}", file=sys.stderr)
        return 1
    print("机械校验通过；身份、授权与证据真实性仍须独立核实。")
    if args.kind == "review-start":
        print("当前审查起点核对通过。")
    elif delivery_mode == "current":
        print("当前交验检查通过。")
    elif delivery_mode == "history":
        print("历史回读通过。本结果仅用于核验原交验记录。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
