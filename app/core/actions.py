from __future__ import annotations

from typing import Any

from .runtime_policy import validate_runtime_contract


ACTION_TYPE_ORDER = (
    "plan",
    "dispatch_proof",
    "dispatch_compute",
    "record_log",
    "rollback_branch",
    "request_retry",
    "request_user_intervention",
    "complete",
)

ACTION_TYPES = set(ACTION_TYPE_ORDER)

REQUIRED_FIELDS: dict[str, set[str]] = {
    "plan": {"plan"},
    "dispatch_proof": {"proof_task"},
    "dispatch_compute": {"compute_request"},
    "record_log": {"message"},
    "rollback_branch": {"from_node_id", "new_goal"},
    "request_retry": {"target_result_id", "reason"},
    "request_user_intervention": {"question", "affected_chain"},
    "complete": {"summary"},
}

PLAN_REQUIRED_FIELDS = {
    "当前总目标",
    "关键前提",
    "主证明路线",
    "执行步骤",
    "当前卡点",
    "用户介入条件",
    "执行约束",
}
PLAN_PREMISE_REQUIRED_FIELDS = {"内容", "状态"}
PLAN_STEP_REQUIRED_FIELDS = {"步骤编号", "任务类型", "被调用agent", "内容", "预期产出"}
COMPUTE_REQUEST_REQUIRED_FIELDS = {
    "step_id",
    "title",
    "goal",
    "expected_output",
    "max_runtime_seconds",
}
PROOF_TASK_REQUIRED_FIELDS = {
    "step_id",
    "title",
    "goal",
}
COMPUTE_REQUEST_LANGUAGES = {"python", "c", "auto"}
COMPUTE_TASK_REQUIRED_FIELDS = {
    "step_id",
    "language",
    "title",
    "explanation",
    "estimated_seconds",
    "max_runtime_seconds",
    "code",
}
COMPUTE_TASK_LANGUAGES = {"python", "c"}


def validate_action(action: dict[str, Any]) -> tuple[bool, str]:
    action_type = action.get("action_type")
    if action_type not in ACTION_TYPES:
        return False, f"unknown action_type: {action_type!r}"
    payload = action.get("payload")
    if not isinstance(payload, dict):
        return False, "payload must be an object"
    missing = sorted(REQUIRED_FIELDS[action_type] - set(payload))
    if missing:
        return False, f"payload missing fields for {action_type}: {', '.join(missing)}"
    if action_type == "plan":
        return _validate_plan_payload(payload)
    if action_type == "dispatch_proof":
        return _validate_proof_payload(payload)
    if action_type == "dispatch_compute":
        return _validate_compute_payload(payload)
    return True, ""


def _validate_proof_payload(payload: dict[str, Any]) -> tuple[bool, str]:
    task = payload.get("proof_task")
    if not isinstance(task, dict):
        return False, "dispatch_proof.proof_task must be an object"
    missing = sorted(PROOF_TASK_REQUIRED_FIELDS - set(task))
    if missing:
        return False, f"proof_task missing fields: {', '.join(missing)}"
    for field in ("step_id", "title", "goal"):
        if not str(task.get(field) or "").strip():
            return False, f"proof_task.{field} must be a non-empty string"
    return True, ""


def _validate_plan_payload(payload: dict[str, Any]) -> tuple[bool, str]:
    plan = payload.get("plan")
    if not isinstance(plan, dict):
        return False, "plan payload must contain a plan object"

    missing = sorted(PLAN_REQUIRED_FIELDS - set(plan))
    if missing:
        return False, f"plan missing fields: {', '.join(missing)}"

    for field in ("当前总目标", "主证明路线", "当前卡点"):
        if not str(plan.get(field) or "").strip():
            return False, f"plan.{field} must be a non-empty string"

    if "计划版本" in plan and not str(plan.get("计划版本") or "").strip():
        return False, "plan.计划版本 must be a non-empty string when provided"

    premises = plan.get("关键前提")
    if not isinstance(premises, list) or not premises:
        return False, "plan.关键前提 must be a non-empty list"
    for index, premise in enumerate(premises, start=1):
        if not isinstance(premise, dict):
            return False, f"plan.关键前提[{index}] must be an object"
        missing = sorted(PLAN_PREMISE_REQUIRED_FIELDS - set(premise))
        if missing:
            return False, f"plan.关键前提[{index}] missing fields: {', '.join(missing)}"
        for field in ("内容", "状态"):
            if not str(premise.get(field) or "").strip():
                return False, f"plan.关键前提[{index}].{field} must be a non-empty string"

    steps = plan.get("执行步骤")
    if not isinstance(steps, list) or not steps:
        return False, "plan.执行步骤 must be a non-empty list"
    seen_step_ids: set[str] = set()
    for index, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            return False, f"plan.执行步骤[{index}] must be an object"
        missing = sorted(PLAN_STEP_REQUIRED_FIELDS - set(step))
        if missing:
            return False, f"plan.执行步骤[{index}] missing fields: {', '.join(missing)}"
        for field in ("步骤编号", "任务类型", "被调用agent", "内容", "预期产出"):
            value = str(step.get(field) or "").strip()
            if not value:
                return False, f"plan.执行步骤[{index}].{field} must be a non-empty string"
        step_id = str(step.get("步骤编号")).strip()
        if step_id in seen_step_ids:
            return False, f"plan.执行步骤[{index}].步骤编号 must be unique"
        seen_step_ids.add(step_id)

    for field in ("用户介入条件", "执行约束"):
        values = plan.get(field)
        if not isinstance(values, list) or not values:
            return False, f"plan.{field} must be a non-empty list"
        if any(not str(item or "").strip() for item in values):
            return False, f"plan.{field} entries must be non-empty strings"

    valid_semantics, semantic_message = _validate_plan_proof_semantics(plan)
    if not valid_semantics:
        return False, semantic_message

    return True, ""


def _validate_plan_proof_semantics(plan: dict[str, Any]) -> tuple[bool, str]:
    """Reject plans that assign proof derivation/review to the main controller."""
    combined = "\n".join(
        [
            str(plan.get("主证明路线") or ""),
            *[str(item.get("内容") or "") for item in plan.get("执行步骤", []) if isinstance(item, dict)],
            *[str(item.get("被调用agent") or "") for item in plan.get("执行步骤", []) if isinstance(item, dict)],
        ]
    )
    banned_phrases = [
        "主 LLM自身负责自然语言证明推导",
        "主 LLM 自身负责自然语言证明推导",
        "无需 LeanAgent",
        "不需要 Lean",
        "不需要Lean",
        "自然语言证明，不需要 Lean",
        "主 LLM 直接写 Lean",
        "主 LLM 直接写自然语言证明",
        "主 LLM 自身进行自然语言数学推导",
        "以主 LLM 自身进行自然语言数学推导",
        "主 LLM 自身进行证明推导",
    ]
    for phrase in banned_phrases:
        if phrase in combined:
            return False, f"plan contains forbidden proof orchestration phrase: {phrase}"

    for index, step in enumerate(plan.get("执行步骤", []), start=1):
        if not isinstance(step, dict):
            continue
        task_type = str(step.get("任务类型") or "")
        agent = str(step.get("被调用agent") or "")
        content = str(step.get("内容") or "")
        report_like = any(word in task_type for word in ["报告", "总结", "汇总", "整理"])
        proof_like = not report_like and ("证明" in task_type or any(
            word in content
            for word in ["自然语言证明推导", "证明推导", "生成证明", "写证明", "形式化证明", "Lean 证明任务"]
        ))
        if proof_like and "主 LLM" in agent:
            return False, f"plan.执行步骤[{index}] proof/formalization step must use 数学证明 Agent or LeanAgent, not 主 LLM"
    return True, ""


def _validate_compute_payload(payload: dict[str, Any]) -> tuple[bool, str]:
    request = payload.get("compute_request")
    if not isinstance(request, dict):
        return False, "dispatch_compute.compute_request must be an object"

    missing = sorted(COMPUTE_REQUEST_REQUIRED_FIELDS - set(request))
    if missing:
        return False, f"compute_request missing fields: {', '.join(missing)}"

    for field in ("step_id", "title", "goal", "expected_output"):
        if not str(request.get(field) or "").strip():
            return False, f"compute_request.{field} must be a non-empty string"

    valid_runtime, runtime_message = validate_runtime_contract(request, field_prefix="compute_request")
    if not valid_runtime:
        return False, runtime_message

    estimated_seconds = request.get("estimated_seconds")
    if estimated_seconds is not None:
        try:
            estimated_seconds = int(estimated_seconds)
        except (TypeError, ValueError):
            return False, "compute_request.estimated_seconds must be an integer when provided"
        if estimated_seconds <= 0:
            return False, "compute_request.estimated_seconds must be positive when provided"

    language = str(request.get("language_preference") or "auto").strip().lower()
    if language not in COMPUTE_REQUEST_LANGUAGES:
        return False, "compute_request.language_preference must be python, c, or auto"

    if "code" in request or "compute_task" in payload:
        return False, "dispatch_compute must not include executable code; Compute Agent generates code"
    return True, ""


def validate_compute_task(task: dict[str, Any]) -> tuple[bool, str]:
    if not isinstance(task, dict):
        return False, "compute_task must be an object"

    missing = sorted(COMPUTE_TASK_REQUIRED_FIELDS - set(task))
    if missing:
        return False, f"compute_task missing fields: {', '.join(missing)}"

    for field in ("step_id", "title", "explanation", "code"):
        if not str(task.get(field) or "").strip():
            return False, f"compute_task.{field} must be a non-empty string"

    language = str(task.get("language") or "").strip().lower()
    if language not in COMPUTE_TASK_LANGUAGES:
        return False, "compute_task.language must be python or c"

    try:
        estimated_seconds = int(task.get("estimated_seconds"))
    except (TypeError, ValueError):
        return False, "compute_task runtime fields must be integers"

    if estimated_seconds <= 0:
        return False, "compute_task.estimated_seconds must be positive"
    valid_runtime, runtime_message = validate_runtime_contract(task, field_prefix="compute_task")
    if not valid_runtime:
        return False, runtime_message

    compile_flags = task.get("compile_flags")
    if compile_flags is not None and not isinstance(compile_flags, list):
        return False, "compute_task.compile_flags must be a list when provided"
    if language != "c" and compile_flags:
        return False, "compute_task.compile_flags is only allowed for c tasks"
    if isinstance(compile_flags, list) and any(not str(flag).strip() for flag in compile_flags):
        return False, "compute_task.compile_flags entries must be non-empty strings"
    return True, ""


def plan_action(plan: dict[str, Any]) -> dict[str, Any]:
    return {"action_type": "plan", "payload": {"plan": plan}}


def dispatch_proof_action(proof_task: dict[str, Any]) -> dict[str, Any]:
    return {"action_type": "dispatch_proof", "payload": {"proof_task": proof_task}}


def dispatch_compute_action(compute_request: dict[str, Any]) -> dict[str, Any]:
    return {"action_type": "dispatch_compute", "payload": {"compute_request": compute_request}}


def record_log_action(message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"action_type": "record_log", "payload": {"message": message, "details": details or {}}}


def user_intervention_action(question: str, affected_chain: list[str], context: str) -> dict[str, Any]:
    return {
        "action_type": "request_user_intervention",
        "payload": {"question": question, "affected_chain": affected_chain, "context": context},
    }
