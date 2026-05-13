from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _elapsed_seconds(started_at: str | None) -> int | None:
    start = _parse_time(started_at)
    if start is None:
        return None
    return max(0, int((datetime.now(timezone.utc) - start).total_seconds()))


def _current_plan(data: dict[str, Any]) -> dict[str, Any] | None:
    version = data.get("mainline", {}).get("current_plan_version")
    if version:
        for plan in reversed(data.get("plans", [])):
            if plan.get("计划版本") == version:
                return plan
    return data.get("plans", [None])[-1] if data.get("plans") else None


def _parse_key_value_output(output: str | None) -> dict[str, str]:
    values: dict[str, str] = {}
    if not output:
        return values
    current_section: str | None = None
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if ":" not in stripped:
            if any(ch.isalnum() for ch in stripped):
                current_section = stripped[:80]
            continue
        key, value = stripped.split(":", 1)
        key = key.strip()
        value = value.strip()
        if key and value:
            candidate = key
            if candidate in values and current_section:
                candidate = f"{current_section} / {key}"
            suffix = 2
            base_candidate = candidate
            while candidate in values:
                candidate = f"{base_candidate} ({suffix})"
                suffix += 1
            values[candidate] = value
    return values


def _build_report(
    data: dict[str, Any],
    plan: dict[str, Any] | None,
    current_agent_results: list[dict[str, Any]],
    latest_result: dict[str, Any] | None,
    final_conclusion: str | None,
    interventions: list[dict[str, Any]],
) -> dict[str, Any]:
    mainline = data.get("mainline", {})
    question = mainline.get("current_goal") or "尚未记录用户问题"
    stats = _parse_key_value_output((latest_result or {}).get("stdout"))
    current_plan_version = mainline.get("current_plan_version")
    relevant_actions = [
        item for item in data.get("actions", []) if item.get("plan_version") == current_plan_version
    ]
    problems = [
        item.get("result_summary") or item.get("reason")
        for item in relevant_actions
        if item.get("action_type") == "record_log"
        and any(
            marker in str(item.get("result_summary") or item.get("reason") or "").lower()
            for marker in ["failed", "timeout", "timed out", "non-json", "validation", "错误", "失败", "超时"]
        )
    ]

    if final_conclusion:
        answer = final_conclusion
        report_state = "最终报告"
    elif stats.get("truth_table_length"):
        parts = [f"已提取真值表属性：对应 {stats.get('variables', '?')} 元布尔函数，长度为 {stats.get('truth_table_length', '?')}"]
        if "weight" in stats:
            parts.append(f"汉明重量为 {stats['weight']}")
        if "is_balanced" in stats:
            parts.append(f"是否平衡为 {stats['is_balanced']}")
        if "is_bent" in stats:
            parts.append(f"bent 判定为 {stats['is_bent']}")
            if "walsh_max_abs" in stats:
                parts.append(f"Walsh 最大绝对值为 {stats['walsh_max_abs']}")
            if "nonlinearity" in stats:
                parts.append(f"非线性度为 {stats['nonlinearity']}")
        answer = "；".join(parts) + "。这一步已经完成基础分析，后续是否需要追加证明、扩展计算或直接形成结论，将由主 LLM 结合当前目标继续判断。"
        report_state = "阶段报告"
    elif latest_result:
        answer = latest_result.get("summary", "已有 Agent 结果，但尚未形成最终结论。")
        report_state = "阶段报告"
    else:
        answer = "尚未形成可回答用户问题的计算或证明结果。"
        report_state = "阶段报告"

    process = []
    if plan:
        process.append(f"生成计划 {plan.get('计划版本')}：{plan.get('主证明路线', '未记录主路线')}")
    for result in current_agent_results:
        title = result.get("task", {}).get("title") or result.get("task", {}).get("theorem_name") or result.get("source_module")
        status = result.get("status")
        summary = result.get("summary")
        if title or summary:
            process.append(f"{result.get('source_module', 'Agent')} 执行 `{title}`，状态 `{status}`：{summary}")
    if interventions:
        payload = interventions[-1].get("payload", {})
        process.append(f"进入用户介入：{payload.get('question') or interventions[-1].get('result_summary')}")
    process = [f"{index}. {item}" for index, item in enumerate(process[-8:], start=1)]

    resolutions = []
    if stats.get("truth_table_length"):
        resolutions.append("将用户给出的二进制真值表转为程序计算任务，并提取结构化事实。")
    elif stats:
        resolutions.append("已执行针对性计算任务并提取出中间结构化事实。")
    if problems:
        resolutions.append("LLM 返回格式或超时问题已被记录到全局日志；系统会等待后自动重试，不会用本地计划冒充主 LLM 决策。")
    if interventions:
        resolutions.append("系统把缺失的目标约束或上下文转化为明确的用户介入请求，而不是伪造结论。")

    next_steps = []
    active_intervention = interventions[-1] if interventions and mainline.get("waiting_user_intervention") else None
    if active_intervention:
        payload = active_intervention.get("payload", {})
        next_steps.append(payload.get("context") or payload.get("question") or "请补充当前卡点所需信息。")
    elif not final_conclusion:
        next_steps.append("继续执行当前计划，直到计算、必要的用户介入和最终报告步骤全部完成。")

    return {
        "state": report_state,
        "question": question,
        "answer": answer,
        "computed_facts": stats,
        "process": process,
        "problems": problems[-5:],
        "resolutions": resolutions,
        "next_steps": next_steps,
    }


def _has_unapplied_opinions(item: dict[str, Any]) -> bool:
    opinions = item.get("user_opinions", [])
    if not opinions:
        return False
    applied_ids = set(item.get("revision_state", {}).get("applied_opinion_ids", []))
    return any(opinion.get("request_id") not in applied_ids for opinion in opinions)


def _has_successful_agent(current_agent_results: list[dict[str, Any]], source_module: str) -> bool:
    return any(item.get("source_module") == source_module and item.get("status") == "success" for item in current_agent_results)


def _has_any_agent(current_agent_results: list[dict[str, Any]], source_module: str) -> bool:
    return any(item.get("source_module") == source_module for item in current_agent_results)


def _truth_table_bits(text: str | None) -> str | None:
    if not text:
        return None
    runs = re.findall(r"[01]{16,}", text)
    if not runs:
        return None
    return max(runs, key=len)


def _has_action_after(data: dict[str, Any], plan_version: str | None, timestamp: str | None, action_types: set[str]) -> bool:
    if not timestamp:
        return False
    for item in data.get("actions", []):
        if item.get("plan_version") != plan_version:
            continue
        if item.get("timestamp", "") <= timestamp:
            continue
        if item.get("action_type") in action_types:
            return True
    return False


def _latest_intervention_response(data: dict[str, Any], plan_version: str | None) -> dict[str, Any] | None:
    return next(
        (
            item
            for item in reversed(data.get("user_interactions", []))
            if item.get("source_plan_version") == plan_version
            and str(item.get("intent_location", "")).startswith("intervention:")
        ),
        None,
    )


def _build_auto_continue(
    data: dict[str, Any],
    plan: dict[str, Any] | None,
    current_agent_results: list[dict[str, Any]],
    pending_tasks: list[dict[str, Any]],
    running_tasks: list[dict[str, Any]],
    final_conclusion: str | None,
    interventions: list[dict[str, Any]],
) -> dict[str, Any]:
    mainline = data.get("mainline", {})
    plan_version = mainline.get("current_plan_version")
    latest_action = data.get("actions", [])[-1] if data.get("actions") else {}
    latest_result = current_agent_results[-1] if current_agent_results else {}
    latest_interaction = data.get("user_interactions", [])[-1] if data.get("user_interactions") else {}
    signature = "|".join(
        str(part or "")
        for part in [
            plan_version,
            mainline.get("overall_status"),
            mainline.get("current_step"),
            latest_action.get("action_id"),
            latest_result.get("result_id"),
            latest_result.get("status"),
            latest_interaction.get("request_id"),
        ]
    )

    def blocked(reason: str) -> dict[str, Any]:
        return {"should_run": False, "reason": "", "blocked_by": reason, "signature": signature}

    def runnable(reason: str) -> dict[str, Any]:
        return {"should_run": True, "reason": reason, "blocked_by": "", "signature": signature}

    goal = str(mainline.get("current_goal") or "").strip()
    has_user_input = any(str(item.get("raw_input") or "").strip() for item in data.get("user_interactions", []))
    if not goal and not plan:
        return blocked("等待输入项目目标")
    if goal == "通用 Lean 定理验收" and not has_user_input and not plan:
        return blocked("等待输入项目目标")
    if final_conclusion:
        return blocked("任务已完成")
    if mainline.get("waiting_user_intervention") or (interventions and mainline.get("waiting_user_intervention")):
        return blocked("等待用户介入")
    next_llm_retry_at = _parse_time(mainline.get("next_llm_retry_at"))
    if next_llm_retry_at is not None and datetime.now(timezone.utc) < next_llm_retry_at:
        return blocked(f"等待主 LLM 自动重试：{mainline.get('next_llm_retry_at')}")
    if next_llm_retry_at is not None:
        return runnable("主 LLM 自动重试")
    if running_tasks:
        return blocked("计算任务运行中")
    if pending_tasks:
        if any(_has_unapplied_opinions(item) for item in pending_tasks):
            return runnable("应用待执行计算任务上的用户意见")
        if any(item.get("status") == "waiting_generation" for item in pending_tasks):
            return runnable("计算 Agent 根据计算请求生成代码")
        if any(item.get("status") in {"waiting_review", "waiting_confirmation", "review_approved"} for item in pending_tasks):
            return runnable("LLM 审查计算任务并在通过后自动执行")
        if any(item.get("status") == "waiting_execution_rewrite" for item in pending_tasks):
            return runnable("根据运行期错误自动重写计算任务")
        return blocked("等待用户补充或恢复计算任务")
    if _latest_completed_compute_result(current_agent_results):
        return runnable("计算结果汇报主 LLM，生成阶段结论或最终报告")
    if mainline.get("needs_replan") or not plan:
        return runnable("生成或更新计划")

    if _truth_table_bits(mainline.get("current_goal")):
        has_compute = _has_any_agent(current_agent_results, "计算 Agent")
        has_successful_compute = _has_successful_agent(current_agent_results, "计算 Agent")
        if not has_compute:
            return runnable("派发真值表基础分析任务")
        if has_successful_compute:
            latest_response = _latest_intervention_response(data, plan_version)
            if latest_response:
                if not _has_action_after(data, plan_version, latest_response.get("timestamp"), {"dispatch_compute", "dispatch_proof", "complete", "request_user_intervention"}):
                    return runnable("根据用户介入回复继续调度")
                return blocked("等待新的计算、证明或用户输入")
            return blocked("等待计算结果处理或新的用户输入")
        return blocked("等待计算结果处理")

    plan_created_at = plan.get("创建时间") if plan else None
    if plan_created_at and not current_agent_results:
        has_followup_action = _has_action_after(
            data,
            plan_version,
            plan_created_at,
            {"dispatch_compute", "dispatch_proof", "request_user_intervention", "complete", "record_log"},
        )
        if not has_followup_action:
            return runnable("主 LLM 根据当前计划生成具体任务")
        return blocked("等待主 LLM 根据当前计划继续调度")

    latest_proof_success = next(
        (
            item
            for item in reversed(current_agent_results)
            if item.get("source_module") == "数学证明 Agent" and item.get("status") == "success"
        ),
        None,
    )
    if latest_proof_success and not _has_action_after(
        data,
        plan_version,
        latest_proof_success.get("timestamp"),
        {"dispatch_compute", "request_user_intervention", "complete", "record_log"},
    ):
        return runnable("根据证明结果继续调度")
    return blocked("等待主 LLM 根据当前计划决定下一步")


def _build_ui_hints(
    data: dict[str, Any],
    plan: dict[str, Any] | None,
    auto_continue: dict[str, Any],
    pending_tasks: list[dict[str, Any]],
    running_tasks: list[dict[str, Any]],
    final_conclusion: str | None,
) -> dict[str, Any]:
    mainline = data.get("mainline", {})
    goal = str(mainline.get("current_goal") or "").strip()
    planning_active = bool(
        goal
        and not final_conclusion
        and not mainline.get("waiting_user_intervention")
        and not pending_tasks
        and not running_tasks
        and auto_continue.get("should_run")
        and auto_continue.get("reason") == "生成或更新计划"
        and (mainline.get("needs_replan") or not plan)
    )
    return {
        "planning": {
            "active": planning_active,
            "label": "主 LLM 正在制定计划" if planning_active else "",
            "reason": auto_continue.get("reason") if planning_active else "",
        }
    }


def _latest_completed_compute_result(current_agent_results: list[dict[str, Any]]) -> dict[str, Any] | None:
    for item in reversed(current_agent_results):
        if item.get("source_module") != "计算 Agent" or item.get("status") != "success":
            continue
        return item
    return None


def _mainline_for_display(mainline: dict[str, Any], latest_result: dict[str, Any] | None) -> dict[str, Any]:
    display = dict(mainline)
    if not latest_result or latest_result.get("source_module") != "数学证明 Agent":
        return display
    status = latest_result.get("status")
    if status == "target_mismatch":
        display["overall_status"] = "Lean 目标对齐失败"
        display["current_step"] = latest_result.get("task", {}).get("step_id") or display.get("current_step")
        display["current_blocker"] = "Lean 编译通过，但目标一致性检查失败：当前证明任务没有证明计划中的目标，需要重新生成 Lean 陈述或改走数学推导。"
    elif latest_result.get("error_class") == "invalid_proof_task":
        display["overall_status"] = "Lean 任务不完整"
        display["current_step"] = latest_result.get("task", {}).get("step_id") or display.get("current_step")
        display["current_blocker"] = "Lean 证明任务缺少可编译的 theorem statement，系统已拒绝执行占位证明，需要主 LLM 重新生成形式化目标。"
    return display


def extract_blackboard(data: dict[str, Any]) -> dict[str, Any]:
    mainline = data.get("mainline", {})
    plan = _current_plan(data)
    current_plan_version = mainline.get("current_plan_version")
    agent_results = data.get("agent_results", [])
    current_agent_results = [
        item for item in agent_results if item.get("plan_version") == current_plan_version
    ]
    current_branch_nodes = [
        item for item in data.get("branch_nodes", []) if item.get("plan_version") == current_plan_version
    ]
    current_actions = [
        item for item in data.get("actions", []) if item.get("plan_version") == current_plan_version
    ]
    pending_tasks = [
        item
        for item in current_agent_results
        if item.get("source_module") == "计算 Agent"
        and item.get("status") in {"waiting_generation", "waiting_review", "waiting_confirmation", "review_approved", "paused", "waiting_execution_rewrite"}
    ]
    running_tasks = [
        item
        for item in current_agent_results
        if item.get("source_module") == "计算 Agent" and item.get("status") == "running"
    ]
    for task in running_tasks:
        task.setdefault("runtime", {})
        task["runtime"]["elapsed_seconds"] = _elapsed_seconds(task.get("runtime", {}).get("started_at"))

    interventions = [
        item
        for item in data.get("actions", [])
        if item.get("action_type") == "request_user_intervention"
        and item.get("plan_version") == current_plan_version
    ][-5:]
    complete_actions = [
        item
        for item in data.get("actions", [])
        if item.get("action_type") == "complete" and item.get("plan_version") == current_plan_version
    ]
    latest_intervention_time = _parse_time(interventions[-1].get("timestamp")) if interventions else None
    latest_complete_time = _parse_time(complete_actions[-1].get("timestamp")) if complete_actions else None
    final_conclusion = None
    final_action = None
    final_report_markdown = None
    if complete_actions and (latest_intervention_time is None or (latest_complete_time and latest_complete_time > latest_intervention_time)):
        final_action = complete_actions[-1]
        report_action = next(
            (
                item
                for item in reversed(complete_actions)
                if str(item.get("payload", {}).get("report_markdown") or "").strip()
            ),
            final_action,
        )
        final_conclusion = final_action.get("payload", {}).get("summary") or final_action.get("result_summary")
        final_report_markdown = (
            report_action.get("payload", {}).get("report_markdown")
            or final_action.get("payload", {}).get("summary")
            or final_action.get("result_summary")
        )
    latest_result = next(
        (
            item
            for item in reversed(current_agent_results)
            if item.get("status") in {"success", "failed", "timeout", "target_mismatch"}
        ),
        None,
    )
    display_mainline = _mainline_for_display(mainline, latest_result)

    report = _build_report(data, plan, current_agent_results, latest_result, final_conclusion, interventions)
    auto_continue = _build_auto_continue(
        data,
        plan,
        current_agent_results,
        pending_tasks,
        running_tasks,
        final_conclusion,
        interventions,
    )
    ui_hints = _build_ui_hints(
        data,
        plan,
        auto_continue,
        pending_tasks,
        running_tasks,
        final_conclusion,
    )

    resolved_actions = _attach_resolved_step_ids(current_actions[-12:], data)
    resolved_agent_results = _attach_resolved_step_ids(current_agent_results[-12:], data)

    return {
        "schema_version": data.get("schema_version"),
        "updated_at": data.get("updated_at"),
        "mainline": display_mainline,
        "current_plan": plan,
        "branch_tree": current_branch_nodes,
        "recent_actions": resolved_actions,
        "current_agent_results": resolved_agent_results,
        "latest_result": latest_result,
        "final_conclusion": final_conclusion,
        "final_report_markdown": final_report_markdown,
        "final_report_download_url": "/api/report/final.md" if (final_action and final_report_markdown) else None,
        "report": report,
        "auto_continue": auto_continue,
        "ui_hints": ui_hints,
        "pending_tasks": pending_tasks,
        "running_tasks": running_tasks,
        "user_interactions": data.get("user_interactions", [])[-8:],
        "interventions": interventions,
        "active_intervention": interventions[-1] if interventions and mainline.get("waiting_user_intervention") else None,
        "status": {
            "label": display_mainline.get("overall_status", "未知"),
            "waiting_user_intervention": bool(display_mainline.get("waiting_user_intervention")),
            "current_step": display_mainline.get("current_step"),
            "current_blocker": display_mainline.get("current_blocker"),
        },
    }


def _resolve_step_id(item, data):
    """从 action/result 中提取最准确的 step_id。"""
    explicit = (
        item.get("step_id")
        or item.get("payload", {}).get("compute_request", {}).get("step_id")
        or item.get("payload", {}).get("compute_task", {}).get("step_id")
        or item.get("payload", {}).get("proof_task", {}).get("step_id")
        or item.get("task", {}).get("step_id")
        or item.get("compute_request", {}).get("step_id")
    )
    if explicit:
        return str(explicit)
    return str(data.get("mainline", {}).get("current_step") or "")


def _attach_resolved_step_ids(items, data):
    """给每个条目附加 resolved_step_id 字段。"""
    result = []
    for item in items:
        enriched = dict(item)
        enriched["resolved_step_id"] = _resolve_step_id(item, data)
        result.append(enriched)
    return result
