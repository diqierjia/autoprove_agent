from __future__ import annotations

import copy
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from app.agents.compute_agent import ComputeAgent
from app.agents.lean_agent import LeanAgent

from .actions import record_log_action, validate_action, validate_compute_task
from .blackboard import extract_blackboard
from .llm_client import LLMClient, _extract_json_object
from .log_store import GlobalLogStore
from .runtime_policy import DEFAULT_MAX_RUNTIME_SECONDS


AUTO_REVIEW_COMPUTE_STATUSES = {"waiting_review", "waiting_confirmation", "review_approved"}
MAX_COMPUTE_REVIEW_REWRITES = 3
LLM_RETRY_INTERVAL_SECONDS = 120


class MainScheduler:
    def __init__(self, store: GlobalLogStore) -> None:
        self.store = store
        self.llm = LLMClient()
        self.lean_agent = LeanAgent()
        self.compute_agent = ComputeAgent(store)
        self._step_lock = threading.RLock()
        self._auto_loop_started = False
        self._auto_stop_event = threading.Event()
        self._auto_seen_signatures: set[str] = set()
        self.compute_agent.recover_interrupted_tasks()
        self._migrate_compute_tasks_to_review_gate()

    def handle_user_input(self, raw_input: str) -> dict[str, Any]:
        raw_input = raw_input.strip()
        if not raw_input:
            return {"ok": False, "error": "input is empty"}
        data = self.store.read()
        empty_project = (
            not data.get("plans")
            and not data.get("agent_results")
            and data.get("mainline", {}).get("overall_status") == "未开始"
        )
        interaction = self.store.append_user_interaction(raw_input)
        classification = "目标修改" if empty_project else classify_user_input(raw_input)
        effective = classification in {"目标修改", "前提补充", "候选知识", "路线偏好", "执行约束"}
        self.store.mark_user_interaction_processed(
            interaction["request_id"],
            classification=classification,
            summary=f"已归类为{classification}，等待主 LLM 下一步调度。",
            effective=effective,
        )
        if classification == "目标修改":
            if empty_project:
                self.store.update_mainline(
                    current_goal=raw_input,
                    overall_status="收到目标",
                    current_blocker="主 LLM 正在制定计划",
                    waiting_user_intervention=False,
                    needs_replan=True,
                    next_llm_retry_at=None,
                    last_llm_error=None,
                )
            else:
                # 非空项目：不自动覆盖目标，由 LLM 判断是否需要 replan
                self.store.update_mainline(
                    overall_status="收到用户输入",
                    current_blocker="主 LLM 正在分析用户输入是否需要调整目标",
                    waiting_user_intervention=False,
                    next_llm_retry_at=None,
                    last_llm_error=None,
                )
        self.store.append_action(
            "record_log",
            record_log_action("收到用户输入", {"classification": classification})["payload"],
            reason="用户通过黑板提交修改请求",
            input_summary=raw_input[:160],
            result_summary=f"分类：{classification}",
        )
        return {"ok": True, "interaction": interaction, "classification": classification}

    def _migrate_compute_tasks_to_review_gate(self) -> None:
        data = self.store.read()
        current_plan_version = data.get("mainline", {}).get("current_plan_version")
        migrated_step = None
        for item in data.get("agent_results", []):
            if item.get("source_module") != "计算 Agent":
                continue
            if current_plan_version and item.get("plan_version") != current_plan_version:
                continue
            if item.get("status") != "waiting_confirmation" or item.get("review_state"):
                continue
            task = item.get("task", {})
            migrated_step = task.get("step_id") or migrated_step
            self.store.replace_agent_result(
                item["result_id"],
                {
                    "status": "waiting_review",
                    "labels": ["等待 LLM 审查"],
                    "summary": item.get("summary") or "计算任务等待 LLM 审查；审查通过后将自动执行。",
                    "review_state": {
                        "status": "pending",
                        "rewrite_attempts": 0,
                        "summary": "由旧的人工确认状态迁移为执行前 LLM 审查。",
                    },
                    "accepted": False,
                    "written_to_log": True,
                },
            )
        if migrated_step:
            self.store.update_mainline(
                overall_status="等待计算审查",
                current_step=migrated_step,
                current_blocker="旧的待执行计算任务已迁移为 LLM 执行前审查，通过后自动执行。",
            )

    def start_auto_loop(self, *, interval_seconds: float = 2.0) -> None:
        if self._auto_loop_started:
            return
        self._auto_loop_started = True
        self._auto_stop_event.clear()
        thread = threading.Thread(target=self._auto_loop, args=(interval_seconds,), daemon=True)
        thread.start()

    def stop_auto_loop(self) -> None:
        self._auto_stop_event.set()

    def _auto_loop(self, interval_seconds: float) -> None:
        while not self._auto_stop_event.wait(interval_seconds):
            try:
                summary = extract_blackboard(self.store.read())
                auto = summary.get("auto_continue", {})
                signature = str(auto.get("signature") or "")
                if not auto.get("should_run") or not signature:
                    continue
                if signature in self._auto_seen_signatures:
                    continue
                if len(self._auto_seen_signatures) > 500:
                    self._auto_seen_signatures.clear()
                self._auto_seen_signatures.add(signature)
                self.step(use_llm=True)
            except Exception as exc:
                self.store.append_action(
                    "record_log",
                    record_log_action("后端自动调度循环异常", {"error": str(exc)[:500]})["payload"],
                    reason="后端自动调度循环",
                    result_summary=str(exc)[:500],
                )

    def step(self, *, use_llm: bool = True) -> dict[str, Any]:
        with self._step_lock:
            return self._step_unlocked(use_llm=use_llm)

    def _step_unlocked(self, *, use_llm: bool = True) -> dict[str, Any]:
        data = self.store.read()
        if _is_waiting_for_initial_goal(data):
            action = record_log_action("新项目尚未输入目标，调度器不会自动执行测试任务。")
            result = self.apply_action(action, reason="空项目等待用户输入目标")
            result["fallback_used"] = True
            return result
        if _is_completed_without_new_user_input(data):
            return {
                "ok": True,
                "action_type": "noop",
                "status": "completed",
                "message": "任务已完成；等待新的用户输入后再继续调度。",
            }
        pending_revision = _latest_compute_task_needing_revision(data)
        if pending_revision and use_llm:
            return self._revise_compute_task_from_opinions(pending_revision, reason="继续执行时应用用户计算意见")
        pending_generation = _latest_compute_task_needing_generation(data)
        if pending_generation and use_llm:
            return self._generate_compute_task(pending_generation, reason="计算 Agent 生成计算任务")
        pending_review = _latest_compute_task_needing_review(data)
        if pending_review and use_llm:
            return self._review_compute_task_before_execution(pending_review, reason="计算任务执行前 LLM 审查")
        pending_exec_rewrite = _latest_compute_task_needing_execution_rewrite(data)
        if pending_exec_rewrite and use_llm:
            return self._rewrite_compute_task_after_execution_error(pending_exec_rewrite, reason="计算任务运行期错误自动重写")
        final_compute = _latest_compute_result_needing_final_report(data)
        if final_compute:
            return self._finalize_after_compute(final_compute, reason="计算完成后生成最终报告")
        next_proof = _next_plan_proof_dispatch(data)
        if next_proof:
            return self.apply_action(
                {"action_type": "dispatch_proof", "payload": {"proof_task": next_proof}},
                reason="按当前计划优先派发数学证明 Agent / LeanAgent",
            )
        direct_action = self._direct_action_from_user_response(data)
        if direct_action:
            return self.apply_action(direct_action, reason="根据用户介入回复执行确定性调度")
        summary = extract_blackboard(data)
        latest_user_input = _latest_user_input(data)
        llm_result = None
        if use_llm and self.llm.available():
            llm_result = self.llm.propose_action(_compact_summary(summary), latest_user_input)
            if llm_result.get("ok"):
                applied = self.apply_action(llm_result["action"], reason="主 LLM 生成下一步动作", llm=llm_result)
                if applied.get("ok"):
                    self.store.update_mainline(next_llm_retry_at=None, last_llm_error=None)
                    return applied
                self.store.append_action(
                    "record_log",
                    record_log_action(
                        "主 LLM 动作执行失败，等待自动重试",
                        {
                            "error": applied.get("error"),
                            "action_type": llm_result.get("action", {}).get("action_type"),
                            "repair_attempted": bool(llm_result.get("repair_attempted")),
                        },
                    )["payload"],
                    reason="主 LLM 动作未通过执行前校验",
                    result_summary=applied.get("error", ""),
                )
                return self._wait_for_main_llm_retry(
                    applied.get("error", "主 LLM 动作执行失败"),
                    llm=llm_result,
                )
            else:
                error_text = str(llm_result.get("error") or "")
                log_message = "主 LLM 动作校验失败，等待自动重试" if any(
                    marker in error_text.lower() for marker in ["validation", "non-json", "payload missing", "compute_task", "compute_request"]
                ) else "LLM 调用失败，等待自动重试"
                self.store.append_action(
                    "record_log",
                    record_log_action(
                        log_message,
                        {
                            "error": llm_result.get("error"),
                            "repair_attempted": bool(llm_result.get("repair_attempted")),
                        },
                    )["payload"],
                    reason="LLM 不可用或返回无效动作",
                    result_summary=llm_result.get("error", ""),
                )
                return self._wait_for_main_llm_retry(
                    llm_result.get("error", "LLM 调用失败"),
                    llm=llm_result,
                )

        if use_llm and not self.llm.available():
            return self._wait_for_main_llm_retry("API_KEY 不可用，无法调用主 LLM", llm=llm_result)

        return {
            "ok": True,
            "action_type": "noop",
            "status": "waiting_main_llm",
            "message": "主 LLM 未返回有效动作；等待自动重试。",
            "llm": _public_llm(llm_result),
        }

    def _wait_for_main_llm_retry(self, error: str, *, llm: dict[str, Any] | None = None) -> dict[str, Any]:
        next_retry_at = (datetime.now(timezone.utc) + timedelta(seconds=LLM_RETRY_INTERVAL_SECONDS)).isoformat()
        self.store.update_mainline(
            overall_status="等待主 LLM 自动重试",
            current_blocker=f"主 LLM 请求失败或返回无效动作；系统将在约 {LLM_RETRY_INTERVAL_SECONDS // 60} 分钟后自动重试。",
            waiting_user_intervention=False,
            next_llm_retry_at=next_retry_at,
            last_llm_error=str(error)[:1000],
        )
        return {
            "ok": False,
            "action_type": "wait_main_llm_retry",
            "error": str(error),
            "next_retry_at": next_retry_at,
            "llm": _public_llm(llm),
        }

    def apply_action(self, action: dict[str, Any], *, reason: str, llm: dict[str, Any] | None = None) -> dict[str, Any]:
        valid, message = validate_action(action)
        if not valid:
            return {"ok": False, "error": message, "llm": llm}
        action_type = action["action_type"]
        payload = action["payload"]
        if action_type == "plan":
            plan = self.store.append_plan(payload["plan"], change_reason=reason)
            self.store.append_action(action_type, payload, reason=reason, result_summary=f"生成 {plan['计划版本']}")
            self.store.append_branch_node(
                branch_id="branch_main",
                parent_node_id=None,
                rollback_from_node_id=None,
                plan_version=plan["计划版本"],
                step_id=plan.get("执行步骤", [{}])[0].get("步骤编号"),
                status="未开始",
                summary="计划已生成",
                goal=plan.get("当前总目标", ""),
                action_summary="主 LLM 生成执行计划",
                labels=["已写入全局日志"],
            )
            return {"ok": True, "action_type": action_type, "plan": plan, "llm": _public_llm(llm)}

        if action_type == "dispatch_proof":
            task = payload["proof_task"]
            self.store.update_mainline(
                overall_status="Lean 转化与证明中",
                current_step=task.get("step_id", "1"),
                current_blocker="LeanAgent 正在把单步自然语言证明转成 Lean4，并在沙盒中编译验证，系统不会阻塞。",
                waiting_user_intervention=False,
            )
            self.store.append_action(action_type, payload, reason=reason, result_summary="已派发自然语言证明步给 LeanAgent（异步）")
            thread = threading.Thread(
                target=self._run_lean_and_store,
                args=(task,),
                daemon=True,
            )
            thread.start()
            return {"ok": True, "action_type": action_type, "status": "running", "llm": _public_llm(llm)}

        if action_type == "dispatch_compute":
            data = self.store.read()
            request = payload["compute_request"]
            blocked = _proof_plan_blocks_compute_dispatch(data, request)
            if blocked:
                intervention = {
                    "action_type": "request_user_intervention",
                    "payload": {
                        "step_id": request.get("step_id") or data.get("mainline", {}).get("current_step"),
                        "question": blocked["question"],
                        "affected_chain": ["branch_main"],
                        "context": blocked["context"],
                    },
                }
                return self.apply_action(intervention, reason="证明调度护栏阻止计算替代证明", llm=llm)
            self.store.update_mainline(current_step=request.get("step_id", "1"))
            try:
                max_runtime_seconds = int(request.get("max_runtime_seconds") or 0)
            except (TypeError, ValueError):
                max_runtime_seconds = 0
            if max_runtime_seconds <= 0:
                action_record = self.store.append_action(
                    "record_log",
                    record_log_action(
                        "主 LLM/调度器生成的计算任务不合法：缺少合法的最大运行时间",
                        {"compute_request": request},
                    )["payload"],
                    reason="计算任务执行前合同校验兜底",
                    result_summary="主 LLM 动作校验失败：compute_request.max_runtime_seconds 非法",
                )
                self.store.update_mainline(
                    overall_status="等待重新调度",
                    current_step=request.get("step_id", "1"),
                    current_blocker="主 LLM 生成的计算请求参数不合法，系统将回退到保守调度。",
                )
                return {"ok": False, "error": "invalid max_runtime_seconds", "action": action_record, "llm": _public_llm(llm)}
            result = {
                "source_module": "计算 Agent",
                "status": "waiting_generation",
                "plan_version": self.store.read()["mainline"].get("current_plan_version"),
                "labels": ["等待生成计算任务"],
                "accepted": False,
                "written_to_log": True,
                "compute_request": copy.deepcopy(request),
                "summary": request.get("goal", "计算请求等待计算 Agent 生成代码。"),
                "runtime": {
                    "estimated_seconds": request.get("estimated_seconds", 1),
                    "max_runtime_seconds": max_runtime_seconds,
                },
                "generation_state": {
                    "status": "pending",
                    "summary": "等待计算 Agent 根据计算请求生成完整 compute_task。",
                },
                "review_state": {
                    "status": "not_started",
                    "rewrite_attempts": 0,
                    "summary": "计算任务尚未生成，暂不进入执行前审查。",
                },
            }
            stored = self.store.append_agent_result(result)
            self.store.append_action(action_type, payload, reason=reason, result_summary="计算请求已交给计算 Agent 生成任务")
            self.store.update_mainline(
                overall_status="等待计算任务生成",
                current_step=request.get("step_id", "1"),
                current_blocker="计算 Agent 将根据计算请求生成 Python/C 任务，然后进入执行前 LLM 审查。",
            )
            return {"ok": True, "action_type": action_type, "pending_task": stored, "llm": _public_llm(llm)}

        if action_type == "record_log":
            action_record = self.store.append_action(action_type, payload, reason=reason, result_summary=payload["message"])
            return {"ok": True, "action_type": action_type, "action": action_record, "llm": _public_llm(llm)}

        if action_type == "request_user_intervention":
            self.store.update_mainline(
                overall_status="等待用户介入",
                waiting_user_intervention=True,
                current_step=payload.get("step_id") or self.store.read()["mainline"].get("current_step"),
                current_blocker=payload["question"],
            )
            action_record = self.store.append_action(action_type, payload, reason=reason, result_summary=payload["question"])
            return {"ok": True, "action_type": action_type, "action": action_record, "llm": _public_llm(llm)}

        if action_type == "complete":
            self.store.update_mainline(
                overall_status="任务完成",
                waiting_user_intervention=False,
                current_blocker=payload["summary"],
                final_report_generated=True,
            )
            action_record = self.store.append_action(action_type, payload, reason=reason, result_summary=payload["summary"])
            return {"ok": True, "action_type": action_type, "action": action_record, "llm": _public_llm(llm)}

        action_record = self.store.append_action(action_type, payload, reason=reason, result_summary="动作已记录，原型暂未展开执行")
        return {"ok": True, "action_type": action_type, "action": action_record, "llm": _public_llm(llm)}

    def confirm_compute_task(self, task_id: str) -> dict[str, Any]:
        data = self.store.read()
        task_record = next((item for item in data["agent_results"] if item.get("result_id") == task_id), None)
        if task_record and _has_unapplied_opinions(task_record):
            self.store.update_mainline(
                overall_status="等待计算任务改写",
                current_step=task_record.get("task", {}).get("step_id") or data["mainline"].get("current_step"),
                current_blocker="该计算任务有尚未应用的用户意见，系统会先改写任务再进入 LLM 审查。",
            )
            return {"ok": False, "error": "该任务有尚未应用的用户意见，需先改写任务。"}
        if not task_record:
            return {"ok": False, "error": "task not found"}
        return self._review_compute_task_before_execution(task_record, reason="用户手动触发计算前 LLM 审查")

    def pause_compute_task(self, task_id: str) -> dict[str, Any]:
        data = self.store.read()
        task_record = next((item for item in data["agent_results"] if item.get("result_id") == task_id), None)
        if not task_record:
            return {"ok": False, "error": "task not found"}
        if task_record.get("source_module") != "计算 Agent":
            return {"ok": False, "error": "task is not a compute task"}
        if task_record.get("status") == "running":
            runtime = copy.deepcopy(task_record.get("runtime", {}))
            runtime["cancel_requested"] = True
            runtime["heartbeat_decision"] = "user_cancel_requested"
            updated = self.store.replace_agent_result(
                task_id,
                {
                    "labels": ["计算中", "请求暂停"],
                    "summary": "用户已请求暂停运行中的计算任务；计算 Agent 将在下一次心跳检查时终止进程并交回调度器。",
                    "runtime": runtime,
                    "accepted": False,
                    "written_to_log": False,
                },
            )
            self.store.append_action(
                "record_log",
                record_log_action("用户请求暂停运行中的计算任务", {"task_id": task_id})["payload"],
                reason="用户在黑板暂停 Python/C 任务",
                result_summary="运行中任务将在下一次心跳检查时停止",
            )
            self.store.update_mainline(overall_status="计算暂停中", current_blocker="等待计算 Agent 心跳终止运行中任务")
            return {"ok": True, "task": updated}
        if task_record.get("status") not in {"waiting_review", "waiting_confirmation", "review_approved", "paused"}:
            return {"ok": False, "error": f"task status is {task_record.get('status')}"}
        updated = self.store.replace_agent_result(
            task_id,
            {
                "status": "paused",
                "labels": ["暂停执行"],
                "summary": "用户已暂停该计算任务，等待补充意见或重新执行。",
                "accepted": False,
                "written_to_log": True,
            },
        )
        self.store.append_action(
            "record_log",
            record_log_action("用户暂停计算任务", {"task_id": task_id})["payload"],
            reason="用户在黑板暂停 Python/C 任务",
            result_summary="计算任务已暂停",
        )
        self.store.update_mainline(overall_status="计算任务已暂停", current_blocker="等待用户补充意见或手动触发审查")
        return {"ok": True, "task": updated}

    def add_task_opinion(self, task_id: str, opinion: str) -> dict[str, Any]:
        opinion = opinion.strip()
        if not opinion:
            return {"ok": False, "error": "opinion is empty"}
        data = self.store.read()
        task_record = next((item for item in data["agent_results"] if item.get("result_id") == task_id), None)
        if not task_record:
            return {"ok": False, "error": "task not found"}
        if task_record.get("source_module") != "计算 Agent":
            return {"ok": False, "error": "task is not a compute task"}
        opinions = list(task_record.get("user_opinions", []))
        interaction = self.store.append_user_interaction(
            opinion,
            source_plan_version=task_record.get("plan_version"),
            intent_location=f"task:{task_id}",
            classification="执行约束",
            processed=True,
            effective=True,
        )
        opinions.append(
            {
                "request_id": interaction["request_id"],
                "content": opinion,
                "timestamp": interaction["timestamp"],
            }
        )
        pending_record = copy.deepcopy(task_record)
        pending_record["user_opinions"] = opinions
        revision = self._build_compute_task_revision(pending_record)
        updates = {
            "user_opinions": opinions,
            **revision["updates"],
        }
        updated = self.store.replace_agent_result(task_id, updates)
        self.store.append_action(
            "record_log",
            record_log_action("用户补充计算任务意见", {"task_id": task_id, "request_id": interaction["request_id"]})["payload"],
            reason="用户在待审查计算任务上添加意见",
            input_summary=opinion[:160],
            result_summary=revision["result_summary"],
        )
        self.store.update_mainline(**revision["mainline_updates"])
        return {"ok": True, "task": updated, "interaction": interaction}

    def respond_to_intervention(self, response: str) -> dict[str, Any]:
        response = response.strip()
        if not response:
            return {"ok": False, "error": "response is empty"}
        data = self.store.read()
        current_plan_version = data["mainline"].get("current_plan_version")
        active = next(
            (
                item
                for item in reversed(data.get("actions", []))
                if item.get("action_type") == "request_user_intervention"
                and item.get("plan_version") == current_plan_version
            ),
            None,
        )
        interaction = self.store.append_user_interaction(
            response,
            source_plan_version=current_plan_version,
            intent_location=f"intervention:{active.get('action_id') if active else 'current'}",
            classification="用户介入回复",
            processed=True,
            effective=True,
        )
        self.store.append_action(
            "record_log",
            record_log_action(
                "用户回复介入请求",
                {
                    "request_id": interaction["request_id"],
                    "intervention_action_id": active.get("action_id") if active else None,
                },
            )["payload"],
            reason="用户在介入说明框中补充信息",
            input_summary=response[:160],
            result_summary="用户介入回复已写入全局日志",
        )
        self.store.update_mainline(
            overall_status="收到用户介入回复",
            waiting_user_intervention=False,
            current_blocker="等待主 LLM 根据用户回复继续执行",
        )
        return {"ok": True, "interaction": interaction}

    def final_report_markdown(self) -> tuple[str, str] | None:
        data = self.store.read()
        action = _latest_complete_action_with_report(data) or _latest_complete_action(data)
        if not action:
            return None
        payload = action.get("payload", {})
        markdown = str(payload.get("report_markdown") or payload.get("summary") or "").strip()
        if not markdown:
            return None
        filename = str(payload.get("download_filename") or "CryptoAutoProver_final_report.md")
        return markdown, filename

    def _rewrite_compute_task_after_execution_error(self, task_record: dict[str, Any], *, reason: str) -> dict[str, Any]:
        result = self.compute_agent.rewrite_task_from_execution_error(task_record, llm=self.llm)
        if not result.get("ok"):
            return self.apply_action(
                record_log_action("计算任务运行错误自动重写失败", {"error": result.get("error")}),
                reason=reason,
            )
        
        runtime = task_record.get("runtime", {})
        runtime["execution_retries"] = runtime.get("execution_retries", 0) + 1
        
        self.store.replace_agent_result(
            task_record.get("result_id", ""),
            {
                "task": result["task"],
                "status": "waiting_review",
                "labels": ["等待 LLM 审查", f"错误已重写 ({runtime['execution_retries']}/3)"],
                "summary": "计算任务已根据运行错误自动重写，等待 LLM 审查",
                "runtime": runtime,
                "review_state": {
                    "status": "pending",
                    "rewrite_attempts": 0,
                    "summary": "代码由于运行错误被重写，需要重新审查。",
                },
            },
        )
        return self.apply_action(
            record_log_action(f"计算任务因为运行错误自动重写 (第 {runtime['execution_retries']} 次)", {"model": result.get("model")}),
            reason=reason,
        )

    def _finalize_after_compute(self, compute_result: dict[str, Any], *, reason: str) -> dict[str, Any]:
        # 防重入：如果已经尝试过 finalize 且生成了 intervention，不再重复
        if compute_result.get("finalize_attempted"):
            return self.apply_action(
                record_log_action("最终报告流程已执行过，等待用户介入或新输入后再继续。"),
                reason="finalize 防重入",
            )
        data = self.store.read()
        compute_report = self._build_compute_completion_report(compute_result, data)
        contradiction = _compute_result_formula_contradiction(compute_result, compute_report, data)
        if contradiction:
            self.store.replace_agent_result(compute_result.get("result_id"), {"finalize_attempted": True})
            action = {
                "action_type": "request_user_intervention",
                "payload": {
                    "step_id": compute_result.get("task", {}).get("step_id") or data.get("mainline", {}).get("current_step"),
                    "question": contradiction["question"],
                    "affected_chain": ["branch_main"],
                    "context": contradiction["context"],
                },
            }
            return self.apply_action(action, reason="计算发现目标定理疑似为假，暂停证明")
        proof_gap = _compute_cannot_complete_required_proof(data, compute_result)
        if proof_gap:
            self.store.replace_agent_result(compute_result.get("result_id"), {"finalize_attempted": True})
            action = {
                "action_type": "request_user_intervention",
                "payload": {
                    "step_id": compute_result.get("task", {}).get("step_id") or data.get("mainline", {}).get("current_step"),
                    "question": proof_gap["question"],
                    "affected_chain": ["branch_main"],
                    "context": proof_gap["context"],
                },
            }
            return self.apply_action(action, reason="计算结果不能替代用户要求的数学证明与 Lean 验证")
        final_decision = self._build_main_final_decision(compute_result, compute_report, data)
        if not final_decision.get("task_complete", final_decision.get("complete", True)):
            question = final_decision.get("question") or "计算结果已完成，但主 LLM 判断仍缺少最终报告所需信息。请补充后继续。"
            # 标记已尝试过 finalize，防止重复触发
            self.store.replace_agent_result(
                compute_result.get("result_id"),
                {"finalize_attempted": True},
            )
            action = {
                "action_type": "request_user_intervention",
                "payload": {
                    "step_id": compute_result.get("task", {}).get("step_id") or data.get("mainline", {}).get("current_step"),
                    "question": question,
                    "affected_chain": ["branch_main"],
                    "context": final_decision.get("report_markdown") or final_decision.get("summary") or question,
                },
            }
            return self.apply_action(action, reason="主 LLM 判断计算结果尚不足以完成任务")

        report_markdown = final_decision.get("report_markdown") or _fallback_final_report_markdown(
            data,
            compute_result,
            compute_report,
            final_decision,
        )
        summary = final_decision.get("summary") or _fallback_final_summary(compute_result)
        skipped_steps = _remaining_unexecuted_plan_steps_after_compute(data, compute_result)
        if skipped_steps:
            skip_reason = "计算结果已足以回答当前用户目标，系统直接生成最终报告；后续计划步骤没有实际派发执行。"
            for step in skipped_steps:
                message = f"计划步骤 {step['步骤编号']} 已跳过：{skip_reason}"
                payload = record_log_action(
                    message,
                    {
                        "step_id": step["步骤编号"],
                        "task_type": step.get("任务类型"),
                        "agent": step.get("被调用agent"),
                        "skip_reason": skip_reason,
                        "final_summary": summary,
                    },
                )["payload"]
                payload.update(
                    {
                        "step_id": step["步骤编号"],
                        "plan_step_status": "skipped",
                        "skip_reason": skip_reason,
                    }
                )
                self.store.append_action(
                    "record_log",
                    payload,
                    reason="最终完成前标记未执行计划步骤",
                    step_id=step["步骤编号"],
                    result_summary=message,
                )
            report_markdown = _append_skipped_steps_note(report_markdown, skipped_steps, skip_reason)
        payload = {
            "summary": summary,
            "report_markdown": report_markdown,
            "download_filename": _final_report_filename(data),
            "compute_report": compute_report,
            "final_decision": final_decision,
            "skipped_plan_steps": skipped_steps,
            "allow_after_compute_result": True,
        }
        return self.apply_action({"action_type": "complete", "payload": payload}, reason=reason)

    def _build_compute_completion_report(self, compute_result: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        fallback = _fallback_compute_report(compute_result)
        if not self.llm.available():
            return fallback
        result = self.llm.chat(
            [
                {
                    "role": "system",
                    "content": (
                        "You are the Compute Agent reporting a completed computation to the main controller. "
                        "Return exactly one JSON object with conclusion, key_results, reliability_notes, "
                        "and completion_claim. Keep it factual and based only on the supplied stdout/task/review."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "current_goal": data.get("mainline", {}).get("current_goal"),
                            "task": compute_result.get("task", {}),
                            "status": compute_result.get("status"),
                            "stdout": compute_result.get("stdout", ""),
                            "stderr": compute_result.get("stderr", ""),
                            "returncode": compute_result.get("returncode"),
                            "review_state": compute_result.get("review_state", {}),
                            "target_alignment": compute_result.get("target_alignment", {}),
                            "fallback_parse": fallback,
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            temperature=0,
            timeout=60,
        )
        if not result.get("ok"):
            fallback["llm_error"] = result.get("error", "unknown error")
            return fallback
        try:
            raw = json.loads(_extract_json_object(result.get("content", "")))
            if isinstance(raw, dict):
                raw.setdefault("fallback_parse", fallback)
                raw.setdefault("model", result.get("model"))
                return raw
        except (json.JSONDecodeError, TypeError):
            pass
        fallback["llm_error"] = "计算 Agent 汇报 JSON 解析失败"
        return fallback

    def _build_main_final_decision(
        self,
        compute_result: dict[str, Any],
        compute_report: dict[str, Any],
        data: dict[str, Any],
    ) -> dict[str, Any]:
        alignment = compute_result.get("target_alignment", {})
        aligned_goal_complete = alignment.get("goal_complete")
        fallback = {
            "task_complete": False if aligned_goal_complete is False else True,
            "summary": _fallback_final_summary(compute_result),
            "report_markdown": _fallback_final_report_markdown(data, compute_result, compute_report),
            "question": alignment.get("summary") if aligned_goal_complete is False else None,
            "model": None,
        }
        if not self.llm.available():
            return fallback
        result = self.llm.chat(
            [
                {
                    "role": "system",
                    "content": (
                        "You are the main LLM controller for CryptoAutoProver. Decide whether the user's "
                        "current task is complete after the Compute Agent report. If task_complete is true, write a detailed "
                        "final report in Chinese Markdown. The report must include: final conclusion, numbered "
                        "process using 1. 2. 3. style, key results, verification/review notes, limitations, "
                        "and how the user can continue with new opinions. If the task is not complete, explain "
                        "the missing information in question. Return exactly one JSON object with task_complete, "
                        "summary, report_markdown, and optional question."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "current_goal": data.get("mainline", {}).get("current_goal"),
                            "current_plan": data.get("plans", [])[-1] if data.get("plans") else None,
                            "compute_agent_report": compute_report,
                            "latest_compute_result": {
                                "task": compute_result.get("task", {}),
                                "status": compute_result.get("status"),
                                "stdout": compute_result.get("stdout", ""),
                                "stderr": compute_result.get("stderr", ""),
                                "returncode": compute_result.get("returncode"),
                                "review_state": compute_result.get("review_state", {}),
                                "target_alignment": compute_result.get("target_alignment", {}),
                            },
                            "recent_actions": data.get("actions", [])[-8:],
                            "recent_user_interactions": data.get("user_interactions", [])[-8:],
                            "recent_interventions": [
                                item
                                for item in data.get("actions", [])
                                if item.get("action_type") == "request_user_intervention"
                            ][-5:],
                            "requirements": [
                                "If the current computation already answers the user's goal, task_complete should be true.",
                                "If latest_compute_result.target_alignment.goal_complete is false, do not mark task_complete true unless the report explains why the remaining gap is outside the current user goal.",
                                "If task_complete is false, question must say exactly what is still missing.",
                                "If task_complete is true, report_markdown must be directly downloadable and self-contained.",
                                "Use 1. 2. 3. numbering in the process section.",
                            ],
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            temperature=0.1,
            timeout=90,
        )
        if not result.get("ok"):
            fallback["llm_error"] = result.get("error", "unknown error")
            return fallback
        try:
            raw = json.loads(_extract_json_object(result.get("content", "")))
            if isinstance(raw, dict):
                raw["task_complete"] = _as_bool(raw.get("task_complete", raw.get("complete")), default=True)
                raw.pop("complete", None)
                raw.setdefault("summary", fallback["summary"])
                raw.setdefault("report_markdown", fallback["report_markdown"])
                raw["model"] = result.get("model")
                return raw
        except (json.JSONDecodeError, TypeError):
            pass
        fallback["llm_error"] = "主 LLM 最终报告 JSON 解析失败"
        return fallback

    def _generate_compute_task(self, task_record: dict[str, Any], *, reason: str) -> dict[str, Any]:
        task_id = task_record.get("result_id")
        if not task_id:
            return {"ok": False, "error": "task id missing"}
        data = self.store.read()
        current = next((item for item in data["agent_results"] if item.get("result_id") == task_id), None)
        if not current:
            return {"ok": False, "error": "task not found"}
        if current.get("source_module") != "计算 Agent":
            return {"ok": False, "error": "task is not a compute task"}
        if current.get("status") != "waiting_generation":
            return {"ok": False, "error": f"task status is {current.get('status')}"}
        if not self.llm.available():
            updated = self.store.replace_agent_result(
                task_id,
                {
                    "status": "paused",
                    "labels": ["等待任务生成"],
                    "summary": "API_KEY 不可用，计算 Agent 无法生成计算任务。",
                    "generation_state": {"status": "failed", "summary": "API_KEY 不可用。"},
                },
            )
            self.store.update_mainline(
                overall_status="等待计算任务生成",
                current_step=current.get("compute_request", {}).get("step_id"),
                current_blocker="API_KEY 不可用，计算 Agent 无法生成计算任务。",
            )
            return {"ok": False, "error": "API_KEY unavailable", "task": updated}

        generation = self.compute_agent.generate_task_from_request(
            current,
            llm=self.llm,
            goal=data.get("mainline", {}).get("current_goal", ""),
            context=_compact_summary(extract_blackboard(data)),
        )
        if not generation.get("ok"):
            updated = self.store.replace_agent_result(
                task_id,
                {
                    "status": "paused",
                    "labels": ["计算任务生成失败"],
                    "summary": generation.get("error", "计算 Agent 生成任务失败"),
                    "generation_state": {"status": "failed", "summary": generation.get("error", "计算 Agent 生成任务失败")},
                },
            )
            self.store.append_action(
                "record_log",
                record_log_action("计算 Agent 生成任务失败", {"task_id": task_id, "error": generation.get("error")})["payload"],
                reason=reason,
                result_summary=generation.get("error", ""),
            )
            self.store.update_mainline(
                overall_status="计算任务生成失败",
                current_step=current.get("compute_request", {}).get("step_id"),
                current_blocker=generation.get("error", "计算 Agent 生成任务失败"),
            )
            return {"ok": False, "error": generation.get("error", "compute task generation failed"), "task": updated}

        task = generation["task"]
        valid, message = validate_compute_task(task)
        if not valid:
            return {"ok": False, "error": f"generated compute task failed validation: {message}"}
        runtime = copy.deepcopy(current.get("runtime", {}))
        runtime["estimated_seconds"] = task.get("estimated_seconds", runtime.get("estimated_seconds", 1))
        runtime["max_runtime_seconds"] = task["max_runtime_seconds"]
        updated = self.store.replace_agent_result(
            task_id,
            {
                "status": "waiting_review",
                "labels": ["等待 LLM 审查", "计算任务已生成"],
                "task": _public_compute_task(task),
                "runtime": runtime,
                "summary": task.get("explanation", "计算 Agent 已生成计算任务，等待执行前 LLM 审查。"),
                "generation_state": {
                    "status": "generated",
                    "model": generation.get("model"),
                    "summary": "计算 Agent 已根据计算请求生成完整 compute_task。",
                },
                "review_state": {
                    "status": "pending",
                    "rewrite_attempts": 0,
                    "summary": "等待执行前 LLM 审查。",
                },
            },
        )
        self.store.append_action(
            "record_log",
            record_log_action("计算 Agent 已生成计算任务", {"task_id": task_id, "model": generation.get("model")})["payload"],
            reason=reason,
            result_summary="计算任务已生成，等待执行前审查",
        )
        self.store.update_mainline(
            overall_status="等待计算审查",
            current_step=task.get("step_id"),
            current_blocker="计算 Agent 已生成 Python/C 任务，将先由 LLM 审查，通过后自动执行。",
        )
        return {"ok": True, "action_type": "generate_compute_task", "task": updated}

    def _review_compute_task_before_execution(self, task_record: dict[str, Any], *, reason: str) -> dict[str, Any]:
        task_id = task_record.get("result_id")
        if not task_id:
            return {"ok": False, "error": "task id missing"}
        data = self.store.read()
        current = next((item for item in data["agent_results"] if item.get("result_id") == task_id), None)
        if not current:
            return {"ok": False, "error": "task not found"}
        if current.get("source_module") != "计算 Agent":
            return {"ok": False, "error": "task is not a compute task"}
        if _has_unapplied_opinions(current):
            self.store.update_mainline(
                overall_status="等待计算任务改写",
                current_step=current.get("task", {}).get("step_id") or data["mainline"].get("current_step"),
                current_blocker="该计算任务有尚未应用的用户意见，不能进入执行前审查。",
            )
            return {"ok": False, "error": "该任务有尚未应用的用户意见"}

        review_state = current.get("review_state", {})
        if review_state.get("status") == "approved":
            return self._start_reviewed_compute_task(task_id, reason="LLM 审查已通过，自动执行计算任务")

        if current.get("generation_state", {}).get("model") == "local_fallback":
            review = {
                "approved": True,
                "summary": "本地 fallback 生成的固定 Walsh/非线性度健全性检查模板，代码不访问网络、不读写用户文件、不执行破坏性操作。",
                "risk_level": "low",
                "required_changes": [],
                "model": "local_fallback",
            }
            updated_review_state = _updated_review_state(current, "approved", review)
            updated = self.store.replace_agent_result(
                task_id,
                {
                    "status": "review_approved",
                    "labels": ["本地审查通过", "即将自动执行"],
                    "summary": f"本地执行前审查通过：{review['summary']}",
                    "review_state": updated_review_state,
                    "accepted": False,
                    "written_to_log": True,
                },
            )
            self.store.append_action(
                "record_log",
                record_log_action("本地执行前审查通过", {"task_id": task_id, "review": _public_review(review)})["payload"],
                reason=reason,
                result_summary="审查通过，准备自动执行计算任务",
            )
            return self._start_reviewed_compute_task(task_id, reason="本地审查通过后自动执行计算任务", task_record=updated)

        if current.get("status") not in AUTO_REVIEW_COMPUTE_STATUSES | {"paused"}:
            return {"ok": False, "error": f"task status is {current.get('status')}"}

        if not self.llm.available():
            return self._pause_compute_review(
                current,
                "API_KEY 不可用，无法进行 LLM 执行前审查。",
                review_state={"status": "failed", "summary": "API_KEY 不可用，执行前审查未运行。"},
            )

        review_result = self.compute_agent.review_task_before_execution(
            current,
            llm=self.llm,
            goal=data.get("mainline", {}).get("current_goal", ""),
            context=_compact_summary(extract_blackboard(data)),
        )
        if not review_result.get("ok"):
            return self._pause_compute_review(
                current,
                review_result.get("error", "LLM 审查失败"),
                review_state={"status": "failed", "summary": review_result.get("error", "LLM 审查失败")},
            )

        review = review_result["review"]
        if review.get("approved"):
            updated_review_state = _updated_review_state(current, "approved", review)
            updated = self.store.replace_agent_result(
                task_id,
                {
                    "status": "review_approved",
                    "labels": ["LLM 审查通过", "即将自动执行"],
                    "summary": f"LLM 执行前审查通过：{review.get('summary', '可执行')}",
                    "review_state": updated_review_state,
                    "accepted": False,
                    "written_to_log": True,
                },
            )
            self.store.append_action(
                "record_log",
                record_log_action("LLM 执行前审查通过", {"task_id": task_id, "review": _public_review(review)})["payload"],
                reason=reason,
                result_summary="审查通过，准备自动执行计算任务",
            )
            return self._start_reviewed_compute_task(task_id, reason="LLM 审查通过后自动执行计算任务", task_record=updated)

        attempts = int(review_state.get("rewrite_attempts") or 0)
        if attempts >= MAX_COMPUTE_REVIEW_REWRITES:
            return self._pause_compute_review(
                current,
                f"LLM 审查未通过，且已达到 {MAX_COMPUTE_REVIEW_REWRITES} 次自动重写上限。",
                review_state=_updated_review_state(current, "rejected", review),
            )

        rewrite = self.compute_agent.rewrite_task_after_review(current, review, llm=self.llm)
        if not rewrite.get("ok"):
            return self._pause_compute_review(
                current,
                rewrite.get("error", "计算 LLM 重写失败"),
                review_state=_updated_review_state(current, "rewrite_failed", review),
            )

        revised_task = rewrite["task"]
        runtime = copy.deepcopy(current.get("runtime", {}))
        runtime["estimated_seconds"] = revised_task.get("estimated_seconds", runtime.get("estimated_seconds", 1))
        runtime["max_runtime_seconds"] = revised_task["max_runtime_seconds"]
        rewrite_attempts = attempts + 1
        new_review_state = _updated_review_state(current, "rewritten", review)
        new_review_state.update(
            {
                "rewrite_attempts": rewrite_attempts,
                "rewrite_model": rewrite.get("model"),
                "summary": "LLM 审查未通过，计算 LLM 已自动重写任务，等待下一轮审查。",
            }
        )
        updated = self.store.replace_agent_result(
            task_id,
            {
                "task": revised_task,
                "runtime": runtime,
                "status": "waiting_review",
                "labels": ["等待 LLM 审查", "审查退回后已重写"],
                "summary": f"LLM 审查未通过，已自动重写：{review.get('summary', '')}",
                "review_state": new_review_state,
                "accepted": False,
                "written_to_log": True,
            },
        )
        self.store.append_action(
            "record_log",
            record_log_action(
                "LLM 审查退回计算任务，计算 LLM 已重写",
                {"task_id": task_id, "review": _public_review(review), "rewrite_attempts": rewrite_attempts},
            )["payload"],
            reason=reason,
            result_summary="计算任务已按审查意见自动重写，等待再次审查",
        )
        self.store.update_mainline(
            overall_status="等待计算审查",
            current_step=revised_task.get("step_id"),
            current_blocker="计算任务已按审查意见重写，等待下一轮 LLM 审查。",
        )
        return {
            "ok": True,
            "action_type": "review_compute_task",
            "task": updated,
            "review": _public_review(review),
            "rewrite_model": rewrite.get("model"),
        }

    def _start_reviewed_compute_task(
        self,
        task_id: str,
        *,
        reason: str,
        task_record: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = self.store.read()
        current = task_record or next((item for item in data["agent_results"] if item.get("result_id") == task_id), None)
        result = self.compute_agent.start_reviewed_task(
            task_id,
            llm=self.llm,
            goal=data.get("mainline", {}).get("current_goal", ""),
            alignment_context=_compute_alignment_context(data, current or {}),
        )
        if result.get("ok"):
            step_id = (current or {}).get("task", {}).get("step_id")
            self.store.update_mainline(
                overall_status="计算中",
                current_step=step_id or data["mainline"].get("current_step"),
                current_blocker="计算任务已通过 LLM 审查并自动运行。",
            )
            self.store.append_action(
                "record_log",
                record_log_action("LLM 审查通过后自动执行计算任务", {"task_id": task_id})["payload"],
                reason=reason,
                result_summary="计算任务已自动进入运行状态",
            )
            return {"ok": True, "action_type": "auto_start_compute", "task_id": task_id, "status": "running"}
        self.store.update_mainline(
            overall_status="计算启动失败",
            current_step=(current or {}).get("task", {}).get("step_id") or data["mainline"].get("current_step"),
            current_blocker=result.get("error", "计算任务启动失败"),
        )
        return result

    def _run_lean_and_store(self, task: dict[str, Any]) -> None:
        """在后台线程中执行自然语言证明步到 Lean4 的转化、编译并写回结果。"""
        try:
            result = self.lean_agent.verify(task, max_runtime_seconds=int(task.get("max_runtime_seconds") or 60), llm=self.llm)
        except Exception as exc:
            result = {
                "source_module": "数学证明 Agent",
                "status": "failed",
                "labels": ["Lean4 未通过"],
                "accepted": False,
                "written_to_log": False,
                "task": task,
                "stdout": "",
                "stderr": str(exc)[:2000],
                "error_class": "exception",
                "summary": f"Lean 证明执行器异常：{exc}",
            }
        result["plan_version"] = self.store.read()["mainline"].get("current_plan_version")
        stored = self.store.append_agent_result(result)
        labels = stored.get("labels", [])
        self.store.append_branch_node(
            branch_id="branch_main",
            parent_node_id=None,
            rollback_from_node_id=None,
            plan_version=self.store.read()["mainline"].get("current_plan_version"),
            step_id=task.get("step_id", "1"),
            status="成功" if stored.get("status") == "success" else "失败",
            summary=stored.get("summary", "Lean 任务返回"),
            goal=stored.get("task", {}).get("statement") or task.get("goal", ""),
            action_summary="LeanAgent 返回转化与编译结果",
            labels=labels,
        )
        if stored.get("status") == "success":
            self.store.update_mainline(
                overall_status="证明完成",
                current_blocker="等待计算任务确认或下一步调度",
                waiting_user_intervention=False,
            )
        else:
            status = stored.get("status")
            summary = stored.get("summary", "Lean 任务返回失败")
            needs_replan = False
            if status == "target_mismatch":
                blocker = "Lean 编译通过，但目标一致性检查失败：当前证明任务没有证明计划中的目标，需要重新生成 Lean 陈述或改走数学推导。"
                overall_status = "Lean 目标对齐失败"
                needs_replan = True
            elif stored.get("error_class") == "lean_translation_failed":
                blocker = "Lean 转化 LLM 未能把当前自然语言证明步转成可编译的 Lean4 theorem，需要数学推导 Agent 缩小单步目标或补充 hypotheses。"
                overall_status = "Lean 转化失败"
                needs_replan = True
            elif stored.get("error_class") == "invalid_proof_task":
                blocker = "LeanAgent 转化后仍缺少可编译的 theorem statement，系统已拒绝执行占位证明，需要回流到 Lean 转化 LLM 或数学推导 Agent。"
                overall_status = "Lean 任务不完整"
                needs_replan = True
            else:
                blocker = summary
                overall_status = "Lean 证明失败"
                needs_replan = True
            self.store.update_mainline(
                overall_status=overall_status,
                current_step=task.get("step_id", "1"),
                current_blocker=blocker,
                needs_replan=needs_replan,
            )
            self.store.append_action(
                "record_log",
                record_log_action(
                    blocker,
                    {
                        "result_id": stored.get("result_id"),
                        "status": status,
                        "error_class": stored.get("error_class"),
                        "lean_file": stored.get("lean_file"),
                    },
                )["payload"],
                reason="数学证明 Agent 返回失败结果",
                result_summary=summary,
            )
            self._handle_failure_limit("lean_logic_failures", "Lean 证明连续失败，需要用户介入判断路线。")

    def _pause_compute_review(
        self,
        task_record: dict[str, Any],
        message: str,
        *,
        review_state: dict[str, Any],
    ) -> dict[str, Any]:
        task_id = task_record.get("result_id")
        current_review_state = copy.deepcopy(task_record.get("review_state", {}))
        current_review_state.update(review_state)
        updated = self.store.replace_agent_result(
            task_id,
            {
                "status": "paused",
                "labels": ["LLM 审查未通过", "等待任务改写"],
                "summary": message,
                "review_state": current_review_state,
                "accepted": False,
                "written_to_log": True,
            },
        )
        self.store.append_action(
            "record_log",
            record_log_action("LLM 执行前审查未通过", {"task_id": task_id, "message": message})["payload"],
            reason="计算任务执行前审查",
            result_summary=message,
        )
        self.store.update_mainline(
            overall_status="计算审查未通过",
            current_step=task_record.get("task", {}).get("step_id"),
            current_blocker=message,
        )
        return {"ok": False, "error": message, "task": updated}

    def _fallback_action(self, data: dict[str, Any]) -> dict[str, Any]:
        pending_revision = _latest_compute_task_needing_revision(data)
        if pending_revision:
            return record_log_action(
                "当前计算任务包含尚未应用的用户意见；系统不会直接执行旧代码，请先由计算 Agent 改写计算任务。",
                {"task_id": pending_revision.get("result_id")},
            )
        pending_generation = _latest_compute_task_needing_generation(data)
        if pending_generation:
            return record_log_action(
                "当前计算请求等待计算 Agent 生成代码；没有生成完整 compute_task 前不会进入审查或执行。",
                {"task_id": pending_generation.get("result_id")},
            )
        pending_review = _latest_compute_task_needing_review(data)
        if pending_review:
            return record_log_action(
                "当前计算任务等待 LLM 执行前审查；没有 LLM 审查通过时不会执行本地代码。",
                {"task_id": pending_review.get("result_id")},
            )
        direct_action = self._direct_action_from_user_response(data)
        if direct_action:
            return direct_action
        if _is_waiting_for_initial_goal(data):
            return record_log_action("新项目尚未输入目标，等待用户先提交目标。")
        if data.get("mainline", {}).get("needs_replan") or not data.get("plans"):
            return self._main_llm_required_intervention_action(data, "生成或更新计划")
        planned_action = _local_action_from_next_plan_step(data)
        if planned_action:
            return planned_action
        latest_proof_success = _latest_successful_proof_result(data)
        if latest_proof_success and _goal_requires_proof_verification(data):
            return _local_proof_fallback_complete_action(data, latest_proof_success)
        return self._main_llm_required_intervention_action(data, "决定下一步执行动作")

    def _main_llm_required_intervention_action(self, data: dict[str, Any], missing_action: str) -> dict[str, Any]:
        goal = str(data.get("mainline", {}).get("current_goal") or "").strip()
        step_id = data.get("mainline", {}).get("current_step")
        question = (
            f"主 LLM 未能返回用于“{missing_action}”的有效动作。本地保守调度不能代替主 LLM 生成 plan、"
            "证明步骤、计算任务或最终结论。请恢复/重试主 LLM，或补充新的明确指令后继续。"
        )
        context = {
            "fallback_scope": "本地保守调度只负责安全停住、记录失败原因并请求介入；不负责生成计划或决定下一步。",
            "current_goal": goal,
            "missing_action": missing_action,
        }
        payload = {
            "question": question,
            "affected_chain": ["branch_main"],
            "context": context,
        }
        if step_id:
            payload["step_id"] = step_id
        return {"action_type": "request_user_intervention", "payload": payload}

    def _handle_failure_limit(self, counter_name: str, question: str) -> None:
        data = self.store.read()
        count = int(data["mainline"].get(counter_name, 0)) + 1
        updates = {counter_name: count}
        if count >= 5:
            updates.update({"overall_status": "等待用户介入", "waiting_user_intervention": True, "current_blocker": question})
            self.store.append_action(
                "request_user_intervention",
                {"question": question, "affected_chain": ["branch_main"], "context": "连续 5 次失败"},
                reason="保守重试上限触发",
                result_summary=question,
            )
        self.store.update_mainline(**updates)

    def _direct_action_from_user_response(self, data: dict[str, Any]) -> dict[str, Any] | None:
        mainline = data.get("mainline", {})
        # 仅当用户已回复介入请求、且系统处于"收到用户介入回复"状态时才触发
        if mainline.get("waiting_user_intervention"):
            return None  # 用户还没回复
        if mainline.get("overall_status") != "收到用户介入回复":
            return None
        # 标记需要 replan；只有主 LLM 可以生成新计划，fallback 只会安全停住并请求介入。
        self.store.update_mainline(needs_replan=True, overall_status="正在根据用户回复调整计划")
        return record_log_action("已收到用户介入回复，触发重新规划。")

    def _revise_compute_task_from_opinions(self, task_record: dict[str, Any], *, reason: str) -> dict[str, Any]:
        revision = self._build_compute_task_revision(task_record)
        updated = self.store.replace_agent_result(task_record["result_id"], revision["updates"])
        self.store.append_action(
            "record_log",
            record_log_action(
                "应用计算任务意见",
                {
                    "task_id": task_record.get("result_id"),
                    "revision_status": revision["updates"].get("revision_state", {}).get("status"),
                },
            )["payload"],
            reason=reason,
            result_summary=revision["result_summary"],
        )
        self.store.update_mainline(**revision["mainline_updates"])
        return {
            "ok": revision["updates"].get("revision_state", {}).get("status") == "applied",
            "action_type": "revise_compute_task",
            "task": updated,
            "error": revision.get("error"),
        }

    def _build_compute_task_revision(self, task_record: dict[str, Any]) -> dict[str, Any]:
        opinions = task_record.get("user_opinions", [])
        applied_ids = set(task_record.get("revision_state", {}).get("applied_opinion_ids", []))
        pending_opinions = [item for item in opinions if item.get("request_id") not in applied_ids]
        pending_ids = [item.get("request_id") for item in pending_opinions if item.get("request_id")]
        current_step = task_record.get("task", {}).get("step_id")
        if not pending_opinions:
            return {
                "updates": {
                    "summary": "用户意见已应用到计算任务，等待 LLM 审查后自动执行。",
                    "status": "waiting_review",
                    "labels": ["等待 LLM 审查", "已按意见改写"],
                    "review_state": {
                        "status": "pending",
                        "rewrite_attempts": 0,
                        "summary": "任务等待执行前 LLM 审查。",
                    },
                },
                "mainline_updates": {
                    "overall_status": "等待计算审查",
                    "current_step": current_step,
                    "current_blocker": "计算任务已按意见改写，将进入 LLM 执行前审查。",
                },
                "result_summary": "意见已应用到计算任务",
            }

        if not self.llm.available():
            return _pending_revision_result(
                task_record,
                pending_ids,
                "计算 Agent 所需 LLM 不可用，意见已记录但尚未改写计算代码。",
            )

        result = self.compute_agent.rewrite_task_from_user_opinions(
            task_record,
            llm=self.llm,
            opinions=opinions,
            pending_opinions=pending_opinions,
        )
        if not result.get("ok"):
            return _pending_revision_result(task_record, pending_ids, result.get("error", "计算 Agent 改写失败"))
        revised_task = result["task"]

        runtime = copy.deepcopy(task_record.get("runtime", {}))
        runtime["estimated_seconds"] = revised_task.get("estimated_seconds", runtime.get("estimated_seconds", 1))
        runtime["max_runtime_seconds"] = revised_task["max_runtime_seconds"]
        revision_state = {
            "status": "applied",
            "method": "compute_agent",
            "applied_opinion_ids": [item.get("request_id") for item in opinions if item.get("request_id")],
            "pending_opinion_ids": [],
            "model": result.get("model"),
            "summary": "计算 Agent 已根据用户意见改写计算任务。",
        }
        return {
            "updates": {
                "task": revised_task,
                "runtime": runtime,
                "summary": "用户意见已应用到计算任务，等待 LLM 审查后自动执行。",
                "status": "waiting_review",
                "labels": ["等待 LLM 审查", "已按意见改写"],
                "accepted": False,
                "written_to_log": True,
                "revision_state": revision_state,
                "review_state": {
                    "status": "pending",
                    "rewrite_attempts": 0,
                    "summary": "任务已按用户意见改写，等待执行前 LLM 审查。",
                },
            },
            "mainline_updates": {
                "overall_status": "等待计算审查",
                "current_step": revised_task.get("step_id"),
                "current_blocker": "计算任务已按意见改写，将进入 LLM 执行前审查。",
            },
            "result_summary": "意见已应用到计算任务",
        }


def _pending_revision_result(task_record: dict[str, Any], pending_ids: list[str], message: str) -> dict[str, Any]:
    current_step = task_record.get("task", {}).get("step_id")
    applied_ids = task_record.get("revision_state", {}).get("applied_opinion_ids", [])
    revision_state = {
        "status": "pending",
        "method": "compute_agent",
        "applied_opinion_ids": applied_ids,
        "pending_opinion_ids": pending_ids,
        "summary": message,
    }
    return {
        "updates": {
            "summary": "用户意见已记录，但计算任务尚未改写；系统会先让计算 Agent 改写，再进入执行前审查。",
            "status": "paused",
            "labels": ["等待任务改写"],
            "accepted": False,
            "written_to_log": True,
            "revision_state": revision_state,
        },
        "mainline_updates": {
            "overall_status": "等待计算任务改写",
            "current_step": current_step,
            "current_blocker": "意见已记录，但旧计算代码不会直接执行；系统会生成改写后的任务再审查。",
        },
        "result_summary": "意见已记录，等待任务改写",
        "error": message,
    }


def _updated_review_state(task_record: dict[str, Any], status: str, review: dict[str, Any]) -> dict[str, Any]:
    state = copy.deepcopy(task_record.get("review_state", {}))
    history = list(state.get("history", []))
    history.append(_public_review(review))
    state.update(
        {
            "status": status,
            "latest_review": _public_review(review),
            "history": history[-8:],
            "model": review.get("model"),
            "summary": review.get("summary", ""),
        }
    )
    state.setdefault("rewrite_attempts", 0)
    return state


def _public_review(review: dict[str, Any]) -> dict[str, Any]:
    return {
        "approved": bool(review.get("approved")),
        "summary": str(review.get("summary", ""))[:1000],
        "risk_level": str(review.get("risk_level", ""))[:80],
        "required_changes": [str(item)[:500] for item in review.get("required_changes", [])[:12]],
        "rewrite_instruction": str(review.get("rewrite_instruction", ""))[:2000],
        "model": review.get("model"),
    }


def _has_unapplied_opinions(task_record: dict[str, Any]) -> bool:
    opinions = task_record.get("user_opinions", [])
    if not opinions:
        return False
    applied_ids = set(task_record.get("revision_state", {}).get("applied_opinion_ids", []))
    return any(item.get("request_id") not in applied_ids for item in opinions)


def _latest_compute_task_needing_revision(data: dict[str, Any]) -> dict[str, Any] | None:
    current_plan_version = data.get("mainline", {}).get("current_plan_version")
    for item in reversed(data.get("agent_results", [])):
        if item.get("source_module") != "计算 Agent":
            continue
        if current_plan_version and item.get("plan_version") != current_plan_version:
            continue
        if item.get("status") not in {"waiting_review", "waiting_confirmation", "paused"}:
            continue
        if _has_unapplied_opinions(item):
            return item
    return None


def _latest_compute_task_needing_generation(data: dict[str, Any]) -> dict[str, Any] | None:
    current_plan_version = data.get("mainline", {}).get("current_plan_version")
    for item in reversed(data.get("agent_results", [])):
        if item.get("source_module") != "计算 Agent":
            continue
        if current_plan_version and item.get("plan_version") != current_plan_version:
            continue
        if item.get("status") == "waiting_generation":
            return item
    return None


def _latest_compute_task_needing_review(data: dict[str, Any]) -> dict[str, Any] | None:
    current_plan_version = data.get("mainline", {}).get("current_plan_version")
    for item in reversed(data.get("agent_results", [])):
        if item.get("source_module") != "计算 Agent":
            continue
        if current_plan_version and item.get("plan_version") != current_plan_version:
            continue
        if item.get("status") not in AUTO_REVIEW_COMPUTE_STATUSES:
            continue
        if _has_unapplied_opinions(item):
            continue
        return item
    return None


def _latest_compute_task_needing_execution_rewrite(data: dict[str, Any]) -> dict[str, Any] | None:
    current_plan_version = data.get("mainline", {}).get("current_plan_version")
    for item in reversed(data.get("agent_results", [])):
        if item.get("source_module") != "计算 Agent":
            continue
        if current_plan_version and item.get("plan_version") != current_plan_version:
            continue
        if item.get("status") == "waiting_execution_rewrite":
            return item
    return None


def _latest_compute_result_needing_final_report(data: dict[str, Any]) -> dict[str, Any] | None:
    latest = _latest_final_compute_result(data)
    if not latest:
        return None
    if latest.get("finalize_attempted"):
        return None
    latest_complete = _latest_complete_action(data)
    if latest_complete and str(latest_complete.get("timestamp", "")) > str(latest.get("updated_at") or latest.get("timestamp") or ""):
        return None
    return latest


def _next_plan_proof_dispatch(data: dict[str, Any]) -> dict[str, Any] | None:
    plan = _current_plan(data)
    if not plan:
        return None
    if not _goal_requires_proof_verification(data):
        return None
    if _has_pending_or_successful_lean(data):
        return None
    executed_step_ids = _executed_plan_step_ids(data)
    for index, step in enumerate(plan.get("执行步骤", [])):
        step_id = _plan_step_id(step, index)
        if step_id in executed_step_ids:
            continue
        task_type = str(step.get("任务类型") or "")
        agent = str(step.get("被调用agent") or "")
        content = str(step.get("内容") or "")
        if "证明" not in task_type and "LeanAgent" not in agent and "数学证明 Agent" not in agent:
            return None
        if "主 LLM" in agent:
            return None
        return {
            "step_id": step_id,
            "title": str(step.get("内容") or step.get("任务类型") or "单步证明目标")[:80],
            "goal": content or str(step.get("预期产出") or ""),
            "context": (
                "当前步骤必须通过数学证明 Agent / LeanAgent 链路执行："
                "数学推导 LLM 产出单步自然语言证明目标，Lean 转化 LLM 转成 theorem statement/by_block，"
                "然后进入 Lean4 沙盒编译和目标对齐检查。主控制器不生成自然语言证明正文。"
            ),
            **(copy.deepcopy(step.get("formal_task")) if isinstance(step.get("formal_task"), dict) else {}),
        }
    return None


def _remaining_unexecuted_plan_steps_after_compute(
    data: dict[str, Any],
    compute_result: dict[str, Any],
) -> list[dict[str, str]]:
    plan = _current_plan(data)
    steps = plan.get("执行步骤", []) if plan else []
    if not steps:
        return []

    compute_step_id = str(compute_result.get("task", {}).get("step_id") or data.get("mainline", {}).get("current_step") or "")
    if not compute_step_id:
        return []

    step_ids = [_plan_step_id(step, index) for index, step in enumerate(steps)]
    try:
        compute_index = step_ids.index(compute_step_id)
    except ValueError:
        return []

    executed_step_ids = _executed_plan_step_ids(data)
    executed_step_ids.add(compute_step_id)
    remaining: list[dict[str, str]] = []
    for index, step in enumerate(steps[compute_index + 1 :], start=compute_index + 1):
        step_id = _plan_step_id(step, index)
        if step_id in executed_step_ids:
            continue
        remaining.append(
            {
                "步骤编号": step_id,
                "任务类型": str(step.get("任务类型") or "步骤"),
                "被调用agent": str(step.get("被调用agent") or ""),
                "内容": str(step.get("内容") or ""),
                "预期产出": str(step.get("预期产出") or ""),
            }
        )
    return remaining


def _append_skipped_steps_note(markdown: str, skipped_steps: list[dict[str, str]], skip_reason: str) -> str:
    if not skipped_steps:
        return markdown
    lines = [
        "",
        "---",
        "",
        "## 计划步骤处理说明",
        "",
        skip_reason,
        "",
    ]
    for step in skipped_steps:
        lines.append(f"- 步骤 {step['步骤编号']}（{step.get('任务类型', '步骤')}）未派发执行，已标记为已跳过。")
    return markdown.rstrip() + "\n" + "\n".join(lines)


def _current_plan(data: dict[str, Any]) -> dict[str, Any] | None:
    version = data.get("mainline", {}).get("current_plan_version")
    if version:
        for plan in reversed(data.get("plans", [])):
            if plan.get("计划版本") == version:
                return plan
    return data.get("plans", [None])[-1] if data.get("plans") else None


def _goal_requires_proof_verification(data: dict[str, Any]) -> bool:
    texts = [
        str(data.get("mainline", {}).get("current_goal") or ""),
        *[str(item.get("raw_input") or "") for item in data.get("user_interactions", [])[-8:]],
    ]
    combined = "\n".join(texts).lower()
    markers = [
        "证明",
        "prove",
        "proof",
        "theorem",
        "lemma",
        "lean",
        "形式化",
        "walsh",
        "parseval",
        "恒等式",
        "不等式",
    ]
    return any(marker in combined for marker in markers)


def _local_proof_fallback_plan(data: dict[str, Any]) -> dict[str, Any]:
    goal = str(data.get("mainline", {}).get("current_goal") or "").strip()
    blocker = str(data.get("mainline", {}).get("current_blocker") or "").strip()
    return {
        "当前总目标": goal,
        "关键前提": [
            {"内容": "当前目标是证明型任务，不能由数值计算单独替代。", "状态": "已确认"},
            {"内容": "主 LLM 最近不可用或返回无效动作，系统使用本地保守证明计划维持可恢复执行。", "状态": "已确认"},
            {"内容": blocker or "尚未得到可执行的小步证明任务。", "状态": "待处理"},
        ],
        "主证明路线": (
            "先执行一个极小 Lean 检查点，确认 LeanAgent、toolchain、import 映射和日志链路可用；"
            "随后继续等待主 LLM 把原证明拆成具体数学 lemma。该计划不把检查点冒充完整证明。"
        ),
        "执行步骤": [
            {
                "步骤编号": "1",
                "任务类型": "证明",
                "被调用agent": "数学证明 Agent / LeanAgent",
                "内容": "Lean 链路最小检查点：验证任意命题 p 在假设 p 下可推出 p。",
                "预期产出": "一个可编译的 Lean theorem，证明 LeanAgent 链路可用；不作为原数学目标的完整证明。",
                "formal_task": {
                    "theorem_name": "local_proof_checkpoint",
                    "imports": ["Mathlib.Data.Nat.Basic"],
                    "namespace": "CryptoAutoProver.Tasks",
                    "parameters": "(p : Prop)",
                    "statement": "p -> p",
                    "by_block": "intro hp\nexact hp",
                    "notes": "Local fallback checkpoint used when the controller LLM is unavailable; this does not prove the original mathematical theorem.",
                },
            },
            {
                "步骤编号": "2",
                "任务类型": "用户介入",
                "被调用agent": "用户",
                "内容": "如果主 LLM 仍不可用，请恢复 LLM 后继续，或补充一个更小的具体 lemma 目标。",
                "预期产出": "恢复主 LLM 调度或得到用户指定的小步证明目标。",
            },
        ],
        "当前卡点": "主 LLM 不稳定，系统先保持 Lean 链路可验证并等待继续拆分数学证明。",
        "用户介入条件": ["主 LLM 持续 SSL/超时失败，无法生成真正的数学小步证明任务。"],
        "执行约束": ["本地 fallback 不得把链路检查点冒充完整数学证明。"],
    }


def _local_action_from_next_plan_step(data: dict[str, Any]) -> dict[str, Any] | None:
    plan = _current_plan(data)
    if not plan:
        return None
    executed_step_ids = _executed_plan_step_ids(data)
    for index, step in enumerate(plan.get("执行步骤", [])):
        step_id = _plan_step_id(step, index)
        if step_id in executed_step_ids:
            continue
        task_type = str(step.get("任务类型") or "")
        agent = str(step.get("被调用agent") or "")
        content = str(step.get("内容") or "")
        expected = str(step.get("预期产出") or "")
        if "计算" in task_type or "计算 Agent" in agent:
            return {
                "action_type": "dispatch_compute",
                "payload": {
                    "compute_request": {
                        "step_id": step_id,
                        "title": _short_text(content or task_type or "计划计算步骤", 80),
                        "goal": content or expected or "执行当前计划中的计算步骤。",
                        "context": (
                            "本地 fallback 根据已有计划派发该计算步骤；"
                            f"当前总目标：{_short_text(str(data.get('mainline', {}).get('current_goal') or ''), 800)}"
                        ),
                        "expected_output": expected or "输出与当前计划步骤相关的结构化计算结果。",
                        "language_preference": "python",
                        "estimated_seconds": 30,
                        "max_runtime_seconds": 120,
                    }
                },
            }
        if "证明" in task_type or "数学证明 Agent" in agent or "LeanAgent" in agent:
            proof_task = {
                "step_id": step_id,
                "title": _short_text(content or task_type or "计划证明步骤", 80),
                "goal": content or expected or "执行当前计划中的单步证明。",
                "context": (
                    "本地 fallback 根据已有计划派发该证明步骤。证明目标必须被 LeanAgent 进一步缩小为"
                    "可编译的局部 theorem；不得把完整主定理一次性形式化。"
                ),
            }
            formal_task = step.get("formal_task")
            if isinstance(formal_task, dict):
                proof_task.update(copy.deepcopy(formal_task))
            return {"action_type": "dispatch_proof", "payload": {"proof_task": proof_task}}
        return None
    return None


def _latest_successful_proof_result(data: dict[str, Any]) -> dict[str, Any] | None:
    current_plan_version = data.get("mainline", {}).get("current_plan_version")
    for item in reversed(data.get("agent_results", [])):
        if current_plan_version and item.get("plan_version") != current_plan_version:
            continue
        if item.get("source_module") == "数学证明 Agent" and item.get("status") == "success":
            return item
    return None


def _local_proof_fallback_complete_action(data: dict[str, Any], proof_result: dict[str, Any]) -> dict[str, Any]:
    task = proof_result.get("task", {})
    if task.get("theorem_name") == "local_proof_checkpoint":
        return _main_llm_unavailable_after_checkpoint_action(data)
    goal = str(data.get("mainline", {}).get("current_goal") or "").strip()
    theorem_name = str(task.get("theorem_name") or "已验证局部 lemma")
    summary = "已完成一个 Lean 局部证明检查点，但主 LLM 当前不可用，无法可靠生成完整最终报告。"
    report = (
        "# 阶段报告\n\n"
        f"目标：{goal}\n\n"
        f"Lean 已验证局部 theorem：`{theorem_name}`。\n\n"
        "当前报告由本地保守调度生成：它只确认已有局部 Lean 结果，不把局部结果冒充完整证明。"
    )
    return {
        "action_type": "complete",
        "payload": {
            "summary": summary,
            "report_markdown": report,
            "download_filename": "CryptoAutoProver_partial_report.md",
        },
    }


def _main_llm_unavailable_after_checkpoint_action(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "action_type": "request_user_intervention",
        "payload": {
            "question": "Lean 链路检查点已通过，但主 LLM 仍不可用，无法继续生成真实数学小步证明。请恢复/重试主 LLM，或提供下一个具体 lemma 目标。",
            "affected_chain": ["branch_main"],
            "context": {
                "fallback_scope": "本地 fallback 只验证 Lean 链路，不会把检查点冒充原目标证明。",
                "current_goal": str(data.get("mainline", {}).get("current_goal") or ""),
            },
        },
    }


def _has_pending_or_successful_lean(data: dict[str, Any]) -> bool:
    version = data.get("mainline", {}).get("current_plan_version")
    for action in data.get("actions", []):
        if version and action.get("plan_version") != version:
            continue
        if action.get("action_type") == "dispatch_proof":
            return True
    for item in data.get("agent_results", []):
        if version and item.get("plan_version") != version:
            continue
        if item.get("source_module") == "数学证明 Agent" and item.get("status") in {"success", "failed", "timeout", "target_mismatch"}:
            return True
    return False


def _is_formula_sanity_compute_request(request: dict[str, Any]) -> bool:
    text = "\n".join(str(request.get(key) or "") for key in ("title", "goal", "context", "expected_output")).lower()
    markers = ["公式", "反例", "不成立", "上界为负", "健全", "数值验证", "sanity", "counterexample", "negative bound"]
    return any(marker in text for marker in markers)


def _proof_plan_blocks_compute_dispatch(data: dict[str, Any], request: dict[str, Any]) -> dict[str, str] | None:
    if not _goal_requires_proof_verification(data):
        return None
    if _is_formula_sanity_compute_request(request):
        return None
    plan = _current_plan(data)
    if not plan:
        return {
            "question": "当前目标要求数学证明和 Lean 验证，但下一步被调度为计算。请确认是否先改为派发 dispatch_proof。",
            "context": "主控制器不能用数值计算替代 Walsh/Parseval 证明与 LeanAgent 验证；计算只能作为辅助检查或反例搜索。",
        }
    executed_step_ids = _executed_plan_step_ids(data)
    for index, step in enumerate(plan.get("执行步骤", [])):
        step_id = _plan_step_id(step, index)
        if step_id in executed_step_ids:
            continue
        task_type = str(step.get("任务类型") or "")
        agent = str(step.get("被调用agent") or "")
        if "证明" in task_type or "数学证明 Agent" in agent or "LeanAgent" in agent:
            return {
                "question": "当前计划的下一步是数学证明 Agent / LeanAgent 证明推进，但收到的是计算分发。请确认是否改为先派发 dispatch_proof。",
                "context": (
                    f"被阻止的计算任务：{request.get('title') or request.get('goal') or '未命名计算'}。\n"
                    f"当前未执行证明步骤：{step_id}，被调用agent={agent}，内容={step.get('内容')}"
                ),
            }
        return None
    return None


def _compute_result_formula_contradiction(
    compute_result: dict[str, Any],
    compute_report: dict[str, Any],
    data: dict[str, Any],
) -> dict[str, str] | None:
    text = "\n".join(
        [
            str(data.get("mainline", {}).get("current_goal") or ""),
            str(compute_result.get("task", {})),
            str(compute_result.get("stdout") or ""),
            str(compute_result.get("stderr") or ""),
            json.dumps(compute_report, ensure_ascii=False, default=str),
            str(compute_result.get("target_alignment", {})),
        ]
    )
    lowered = text.lower()
    contradiction_markers = [
        "反例",
        "不成立",
        "疑似为假",
        "公式疑似",
        "上界为负",
        "负上界",
        "negative bound",
        "counterexample",
        "violated",
    ]
    marker_hit = any(marker in lowered for marker in contradiction_markers)
    numeric_negative_bound = bool(
        re.search(r"(上界|bound|upper_bound)[^\n\r:=]*[:=为 ]+\s*-", lowered)
        or re.search(r"2\.633", lowered)
        or ("176" in lowered and "-2.633" in lowered)
    )
    nonnegative_conflict = ("非线性度非负" in text or "nonlinearity is nonnegative" in lowered) and numeric_negative_bound
    if not (marker_hit or numeric_negative_bound or nonnegative_conflict):
        return None
    return {
        "question": "数值检查显示目标公式疑似不成立：出现负上界、反例或与非线性度非负性矛盾。请确认公式是否抄错，或提供修正后的目标不等式。",
        "context": (
            "计算结果只能作为辅助反例/健全性检查，不能替代证明。当前必须暂停数学证明和 Lean 验证流程，等待用户确认公式。\n"
            f"关键输出摘录：{_short_text(str(compute_result.get('stdout') or compute_report), 1200)}"
        ),
    }


def _compute_cannot_complete_required_proof(data: dict[str, Any], compute_result: dict[str, Any]) -> dict[str, str] | None:
    if not _goal_requires_proof_verification(data):
        return None
    if _has_successful_lean(data):
        return None
    remaining_proof_steps = [
        step
        for step in _remaining_unexecuted_plan_steps_after_compute(data, compute_result)
        if "证明" in step.get("任务类型", "") or step.get("被调用agent") in {"数学证明 Agent", "LeanAgent"}
    ]
    if not remaining_proof_steps:
        return None
    return {
        "question": "计算结果不能替代用户要求的数学证明和 Lean 验证。是否按当前计划继续派发数学证明 Agent / LeanAgent？",
        "context": (
            "当前目标明确要求 Walsh 变换方法、Parseval 恒等式说明和形式化验证；数值验证只能辅助发现反例或方向错误。"
            f" 尚未执行的证明步骤：{remaining_proof_steps}"
        ),
    }


def _plan_step_id(step: dict[str, Any], index: int) -> str:
    return str(step.get("步骤编号") or index + 1)


def _executed_plan_step_ids(data: dict[str, Any]) -> set[str]:
    version = data.get("mainline", {}).get("current_plan_version")
    executed: set[str] = set()
    for action in data.get("actions", []):
        if version and action.get("plan_version") != version:
            continue
        payload = action.get("payload", {})
        if payload.get("plan_step_status") == "skipped":
            continue
        step_id = (
            action.get("step_id")
            or payload.get("step_id")
            or payload.get("compute_request", {}).get("step_id")
            or payload.get("compute_task", {}).get("step_id")
            or payload.get("proof_task", {}).get("step_id")
        )
        if step_id and action.get("action_type") != "plan":
            executed.add(str(step_id))
    for result in data.get("agent_results", []):
        if version and result.get("plan_version") != version:
            continue
        step_id = result.get("step_id") or result.get("task", {}).get("step_id") or result.get("compute_request", {}).get("step_id")
        if step_id:
            executed.add(str(step_id))
    return executed


def _latest_final_compute_result(data: dict[str, Any]) -> dict[str, Any] | None:
    current_plan_version = data.get("mainline", {}).get("current_plan_version")
    for item in reversed(data.get("agent_results", [])):
        if item.get("source_module") != "计算 Agent":
            continue
        if current_plan_version and item.get("plan_version") != current_plan_version:
            continue
        if item.get("status") != "success":
            continue
        return item
    return None


def _latest_complete_action(data: dict[str, Any]) -> dict[str, Any] | None:
    current_plan_version = data.get("mainline", {}).get("current_plan_version")
    return next(
        (
            item
            for item in reversed(data.get("actions", []))
            if item.get("action_type") == "complete" and item.get("plan_version") == current_plan_version
        ),
        None,
    )


def _latest_complete_action_with_report(data: dict[str, Any]) -> dict[str, Any] | None:
    current_plan_version = data.get("mainline", {}).get("current_plan_version")
    return next(
        (
            item
            for item in reversed(data.get("actions", []))
            if item.get("action_type") == "complete"
            and item.get("plan_version") == current_plan_version
            and str(item.get("payload", {}).get("report_markdown") or "").strip()
        ),
        None,
    )


def _is_completed_without_new_user_input(data: dict[str, Any]) -> bool:
    latest_complete = _latest_complete_action(data)
    if not latest_complete:
        return False
    complete_time = str(latest_complete.get("timestamp") or "")
    if not complete_time:
        return True
    return not any(
        item.get("effective") and str(item.get("timestamp") or "") > complete_time
        for item in data.get("user_interactions", [])
    )

def _fallback_compute_report(compute_result: dict[str, Any]) -> dict[str, Any]:
    rows = _structured_key_result_rows(str(compute_result.get("stdout") or ""))
    task = compute_result.get("task", {})
    return {
        "conclusion": _fallback_final_summary(compute_result),
        "key_results": rows,
        "completion_claim": f"计算任务《{task.get('title') or '未命名任务'}》已成功结束。",
        "reliability_notes": _review_notes(compute_result),
        "returncode": compute_result.get("returncode"),
    }


def _fallback_final_summary(compute_result: dict[str, Any]) -> str:
    summary = str(compute_result.get("summary") or "").strip()
    if summary:
        return summary
    task = compute_result.get("task", {})
    rows = _structured_key_result_rows(str(compute_result.get("stdout") or ""))
    if rows:
        preview = "；".join(f"{row['name']}={row['value']}" for row in rows[:3])
        return f"计算任务《{task.get('title') or '未命名任务'}》已完成。关键结果：{preview}。"
    return f"计算任务《{task.get('title') or '未命名任务'}》已完成。"


def _fallback_final_report_markdown(
    data: dict[str, Any],
    compute_result: dict[str, Any],
    compute_report: dict[str, Any],
    final_decision: dict[str, Any] | None = None,
) -> str:
    rows = _structured_key_result_rows(str(compute_result.get("stdout") or ""))
    goal = data.get("mainline", {}).get("current_goal") or "未记录"
    review = compute_result.get("review_state", {})
    task = compute_result.get("task", {})
    runtime = compute_result.get("runtime", {})
    stdout = str(compute_result.get("stdout") or "").strip()
    stderr = str(compute_result.get("stderr") or "").strip()
    result_lines = []
    if rows:
        result_lines = [
            "| 指标 | 值 |",
            "|---|---|",
            *[f"| {row.get('name', '-')} | {row.get('value', '-')} |" for row in rows],
        ]
    else:
        result_lines = ["计算成功，但 stdout 中没有可直接解析的 key:value 结果。"]
    review_lines = []
    for index, item in enumerate(review.get("history", []), start=1):
        verdict = "通过" if item.get("approved") else "退回"
        review_lines.append(f"{index}. 审查{verdict}：{item.get('summary', '')}")
    if not review_lines and review.get("summary"):
        review_lines.append(f"1. 审查记录：{review.get('summary')}")
    if not review_lines:
        review_lines.append("1. 未记录额外 LLM 审查信息。")
    process = [
        f"1. 主 LLM / 调度器生成计算任务《{task.get('title') or '未命名任务'}》，并记录当前目标与执行约束。",
        f"2. 计算任务在执行前经过 LLM 审查，语言为 `{task.get('language') or 'unknown'}`，最大运行时间为 `{task.get('max_runtime_seconds') or runtime.get('max_runtime_seconds') or '未记录'}` 秒。",
        "3. 审查通过后自动执行代码，并将 stdout / stderr、返回码和关键结果写回黑板，由主 LLM 判断是否形成最终结论。",
    ]
    return "\n".join(
        [
            "# CryptoAutoProver 最终报告",
            "",
            "## 最终结论",
            "",
            _fallback_final_summary(compute_result),
            "",
            "## 用户目标",
            "",
            goal,
            "",
            "## 任务信息",
            "",
            "| 项目 | 值 |",
            "|---|---|",
            f"| 任务标题 | {task.get('title') or '未记录'} |",
            f"| 任务说明 | {task.get('explanation') or '未记录'} |",
            f"| 执行语言 | {task.get('language') or '未记录'} |",
            f"| 当前步骤 | {task.get('step_id') or data.get('mainline', {}).get('current_step') or '未记录'} |",
            f"| 估计耗时 | {task.get('estimated_seconds') or runtime.get('estimated_seconds') or '未记录'} 秒 |",
            f"| 最大运行时间 | {task.get('max_runtime_seconds') or runtime.get('max_runtime_seconds') or '未记录'} 秒 |",
            "",
            "## 过程",
            "",
            *process,
            "",
            "## 关键结果",
            "",
            *result_lines,
            "",
            "## 审查与可靠性",
            "",
            *review_lines,
            "",
            f"- 计算任务状态：`{compute_result.get('status')}`",
            f"- 返回码：`{compute_result.get('returncode')}`",
            f"- 计算 Agent 汇报：{compute_report.get('completion_claim') or compute_report.get('conclusion') or '已完成'}",
            *([f"- 主 LLM 判断：{final_decision.get('summary')}" ] if final_decision and final_decision.get("summary") else []),
            "",
            "## 执行代码",
            "",
            f"```{task.get('language') or 'text'}",
            str(task.get("code") or "").strip(),
            "```",
            "",
            "## 原始输出",
            "",
            "```text",
            stdout or "(stdout 为空)",
            "```",
            "",
            "## 原始错误输出",
            "",
            "```text",
            stderr or "(stderr 为空)",
            "```",
            "",
            "## 后续说明",
            "",
            "任务已返回调度器并停止自动派发新计算。用户仍可继续提交意见、修改定义或要求复核；系统会把新输入作为新的有效上下文继续处理。",
            "",
        ]
    )


def _structured_key_result_rows(stdout: str) -> list[dict[str, str]]:
    return [{"name": key, "value": value} for key, value in _parse_key_value_lines(stdout).items()]


def _parse_key_value_lines(stdout: str) -> dict[str, str]:
    values: dict[str, str] = {}
    current_section: str | None = None
    for line in stdout.splitlines():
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
        if not key or not value:
            continue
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


def _latest_walsh_facts(data: dict[str, Any]) -> dict[str, str]:
    current_plan_version = data.get("mainline", {}).get("current_plan_version")
    for item in reversed(data.get("agent_results", [])):
        if item.get("source_module") != "计算 Agent" or item.get("status") != "success":
            continue
        if current_plan_version and item.get("plan_version") != current_plan_version:
            continue
        facts = _parse_key_value_lines(str(item.get("stdout") or ""))
        if "Walsh谱最大绝对值" in facts or "walsh_max_abs" in facts:
            return {
                "walsh_max_abs": facts.get("Walsh谱最大绝对值") or facts.get("walsh_max_abs") or "",
                "is_bent": facts.get("是否为bent") or facts.get("is_bent") or "",
                "variables": facts.get("变量数") or facts.get("variables") or "",
                "truth_table_length": facts.get("真值表长度") or facts.get("truth_table_length") or "",
            }
    return {}


def _review_notes(compute_result: dict[str, Any]) -> list[str]:
    review = compute_result.get("review_state", {})
    notes = []
    for item in review.get("history", []):
        notes.append(str(item.get("summary", "")))
    if not notes and review.get("summary"):
        notes.append(str(review.get("summary")))
    alignment = compute_result.get("target_alignment", {})
    if alignment.get("summary"):
        notes.append(f"执行后目标对齐检查：{alignment.get('summary')}")
    return notes


def _final_report_filename(data: dict[str, Any]) -> str:
    plan = data.get("mainline", {}).get("current_plan_version") or "current"
    return f"CryptoAutoProver_{plan}_final_report.md"


def _as_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "yes", "1", "complete", "completed", "通过", "完成"}:
            return True
        if lowered in {"false", "no", "0", "incomplete", "failed", "未完成", "不通过"}:
            return False
    return default


def classify_user_input(raw_input: str) -> str:
    text = raw_input.lower()
    if any(
        word in text
        for word in [
            "证明",
            "prove",
            "新目标",
            "new goal",
            "请帮我",
            "我想",
            "真值表",
            "布尔函数",
            "bent函数",
        ]
    ):
        return "目标修改"
    if any(word in text for word in ["假设", "前提", "assume", "given"]):
        return "前提补充"
    if any(word in text for word in ["路线", "优先", "prefer", "strategy"]):
        return "路线偏好"
    if any(word in text for word in ["引理", "lemma", "论文", "formula", "公式"]):
        return "候选知识"
    if any(word in text for word in ["限制", "timeout", "少打断", "约束"]):
        return "执行约束"
    return "普通备注"


def _build_dynamic_plan(data: dict[str, Any]) -> dict[str, Any]:
    raise RuntimeError("本地保守调度禁止生成 plan；计划只能由主 LLM 返回。")


def _recent_effective_interactions(data: dict[str, Any], *, limit: int = 6) -> list[dict[str, Any]]:
    items = [item for item in data.get("user_interactions", []) if item.get("effective")]
    return items[-limit:]


def _plan_signals(goal: str, recent_effective: list[dict[str, Any]]) -> dict[str, Any]:
    snippets = [goal, *[str(item.get("raw_input") or "") for item in recent_effective]]
    combined = "\n".join(snippets)
    lowered = combined.lower()
    return {
        "has_truth_table": bool(_truth_table_bits(combined)),
        "mentions_proof": any(
            word in lowered for word in ["证明", "prove", "proof", "theorem", "lemma", "lean", "形式化", "存在性", "existence"]
        ),
        "mentions_compute": any(
            word in lowered
            for word in ["计算", "compute", "枚举", "搜索", "仿真", "实验", "walsh", "谱", "非线性", "代数次数", "统计"]
        ),
        "mentions_analysis": any(word in lowered for word in ["分析", "验证", "判断", "判定", "check", "verify"]),
        "mentions_ambiguity": any(word in lowered for word in ["定义", "是否需要", "标准", "约束", "prefer", "路线"]),
    }


def _choose_plan_route(signals: dict[str, Any]) -> str:
    if signals.get("has_truth_table"):
        return "truth_table_compute_first"
    if signals.get("mentions_proof") and signals.get("mentions_compute"):
        return "compute_then_proof"
    if signals.get("mentions_proof"):
        return "proof_first"
    if signals.get("mentions_compute") or signals.get("mentions_analysis"):
        return "compute_first"
    return "clarify_then_execute"


def _build_plan_premises(
    goal: str,
    recent_effective: list[dict[str, Any]],
    signals: dict[str, Any],
    route: str,
) -> list[dict[str, str]]:
    premises: list[dict[str, str]] = [{"内容": f"当前用户目标：{_short_text(goal, 140)}", "状态": "已确认"}]
    bits = _truth_table_bits(goal)
    if bits:
        dimension = _truth_table_dimension(bits)
        detail = f"已检测到长度为 {len(bits)} 的二进制真值表"
        if dimension is not None:
            detail += f"，对应 {dimension} 元布尔函数"
        else:
            detail += "，但长度不是 2 的幂，需要进一步确认输入是否完整"
        premises.append({"内容": detail, "状态": "已确认" if dimension is not None else "待澄清"})

    for item in recent_effective[-3:]:
        text = _short_text(str(item.get("raw_input") or ""), 120)
        classification = item.get("classification")
        if classification == "前提补充":
            premises.append({"内容": f"用户补充前提：{text}", "状态": "已确认"})
        elif classification == "候选知识":
            premises.append({"内容": f"用户提供候选知识：{text}", "状态": "待验证"})
        elif classification == "路线偏好":
            premises.append({"内容": f"用户路线偏好：{text}", "状态": "已确认"})

    if route == "proof_first":
        premises.append({"内容": "当前路线优先把问题整理为可执行的 Lean 目标，而不是先运行固定 demo。", "状态": "待执行"})
    elif route in {"compute_first", "compute_then_proof", "truth_table_compute_first"}:
        premises.append({"内容": "当前路线需要先生成与用户问题直接绑定的计算事实，再决定是否进入证明。", "状态": "待执行"})
    else:
        premises.append({"内容": "当前目标仍需主 LLM 先整理对象、定义和验收标准，再选择证明或计算路线。", "状态": "待执行"})

    if signals.get("mentions_ambiguity"):
        premises.append({"内容": "用户输入中包含路线、定义或验收标准相关歧义，后续可能需要用户介入。", "状态": "待确认"})
    return premises


def _build_plan_route_summary(route: str) -> str:
    if route == "truth_table_compute_first":
        return "先对用户输入的真值表做针对性计算，提取基础属性（如长度、平衡性等）；若后续需要证明，则进入数学证明 Agent / LeanAgent 流程。"
    if route == "compute_then_proof":
        return "先通过计算收集中间事实和候选规律；若计算发现疑似反例则请求用户确认，否则由数学证明 Agent 把稳定结论推进为单步证明目标，并交给 LeanAgent 编译验证。"
    if route == "proof_first":
        return "先把用户目标拆成单步自然语言证明目标交给数学证明 Agent；每一步由 LeanAgent 转成 Lean4 theorem 并编译验证，缺少中间事实时再回退补充计算。"
    if route == "compute_first":
        return "先生成与当前问题直接对应的计算/验证任务，补齐关键事实；拿到结果后再决定是否需要证明或直接形成结论。"
    return "先澄清问题对象、定义和验收标准，再由主 LLM 选择证明或计算路线，避免基于模糊目标制定模板化计划。"


def _build_plan_steps(route: str) -> list[dict[str, str]]:
    if route == "truth_table_compute_first":
        return [
            {
                "步骤编号": "1",
                "任务类型": "计算",
                "被调用agent": "计算 Agent",
                "内容": "生成与当前真值表直接对应的计算任务，提取基础属性（如变量数、汉明重量和平衡性等）。",
                "预期产出": "得到足以支撑下一步判断的基础分析结果，并写回黑板。",
            },
            {
                "步骤编号": "2",
                "任务类型": "分析",
                "被调用agent": "主 LLM",
                "内容": "结合计算结果和用户目标，判断当前事实是否已经足以回答问题，或是否需要继续追加证明/计算。",
                "预期产出": "明确下一步应直接报告、扩展计算还是进入证明。",
            },
            {
                "步骤编号": "3",
                "任务类型": "证明",
                "被调用agent": "数学证明 Agent",
                "内容": "如果用户要求形式化证明，则把已经稳定的真值表相关结论转成可执行的 Lean 任务。",
                "预期产出": "得到与当前目标一致的 Lean 证明任务，或明确记录无法形式化的原因。",
            },
        ]
    if route == "compute_then_proof":
        return [
            {
                "步骤编号": "1",
                "任务类型": "计算",
                "被调用agent": "计算 Agent",
                "内容": "先生成与当前目标绑定的计算任务，收集证明前所需的关键中间事实、候选规律或反例信息。",
                "预期产出": "得到可复用的结构化事实，减少后续证明过程中的盲目性。",
            },
            {
                "步骤编号": "2",
                "任务类型": "证明",
                "被调用agent": "数学证明 Agent",
                "内容": "把计算结果中已经稳定且未发现反例的事实整理为单步自然语言证明目标，写清 hypotheses、局部结论和推导依据。",
                "预期产出": "形成可下发给 LeanAgent 的单步自然语言证明目标。",
            },
            {
                "步骤编号": "3",
                "任务类型": "证明",
                "被调用agent": "LeanAgent",
                "内容": "把数学证明 Agent 的单步自然语言证明目标转化为 Lean4 theorem statement/by_block，并在沙盒中编译验证。",
                "预期产出": "得到 Lean 通过结果，或明确的失败原因与回退策略。",
            },
        ]
    if route == "proof_first":
        return [
            {
                "步骤编号": "1",
                "任务类型": "证明",
                "被调用agent": "数学证明 Agent",
                "内容": "先生成当前证明路线的第一个单步自然语言推导目标，写清本步要证明的局部结论、已知 hypotheses 和推导依据。",
                "预期产出": "得到可交给 LeanAgent 转化的单步证明描述。",
            },
            {
                "步骤编号": "2",
                "任务类型": "证明",
                "被调用agent": "LeanAgent",
                "内容": "将单步自然语言证明描述转化为 Lean4 theorem statement/by_block，并在 Lean4 沙盒中编译验证。",
                "预期产出": "获得 Lean 编译结果、错误分类和目标对齐结果。",
            },
            {
                "步骤编号": "3",
                "任务类型": "调度",
                "被调用agent": "主 LLM",
                "内容": "只根据 LeanAgent 的转化、编译、错误分类和目标对齐结果选择继续、回流或请求用户介入，不生成证明正文。",
                "预期产出": "给出下一步调度动作，而不是主 LLM 自行证明。",
            },
        ]
    if route == "compute_first":
        return [
            {
                "步骤编号": "1",
                "任务类型": "计算",
                "被调用agent": "计算 Agent",
                "内容": "生成和当前用户问题直接对应的首个计算或验证任务，而不是运行固定样例。",
                "预期产出": "得到与问题相关的第一批可检验事实。",
            },
            {
                "步骤编号": "2",
                "任务类型": "分析",
                "被调用agent": "主 LLM",
                "内容": "读取计算结果，判断事实是否已经足够支持答案，或需要继续扩展任务。",
                "预期产出": "明确是进入报告、追加计算还是转入证明。",
            },
            {
                "步骤编号": "3",
                "任务类型": "报告",
                "被调用agent": "主 LLM",
                "内容": "在事实足够时形成阶段结论或最终结论；不足时再请求用户补充关键信息。",
                "预期产出": "得到可交付结论，或得到下一轮高质量输入。",
            },
        ]
    return [
        {
            "步骤编号": "1",
            "任务类型": "分析",
            "被调用agent": "主 LLM",
            "内容": "先整理当前目标中的对象、定义、验收标准和可执行输入，识别缺失信息。",
            "预期产出": "明确哪些信息已足够、哪些信息必须由用户补充。",
        },
        {
            "步骤编号": "2",
            "任务类型": "用户介入",
            "被调用agent": "用户",
            "内容": "如果定义或验收标准仍不充分，则向用户提出具体澄清问题；否则选择证明或计算路线。",
            "预期产出": "得到可以驱动下一条执行动作的补充信息或明确路线偏好。",
        },
        {
            "步骤编号": "3",
            "任务类型": "执行",
            "被调用agent": "主 LLM",
            "内容": "根据澄清后的目标生成对应的证明任务、计算任务或最终报告。",
            "预期产出": "把模糊目标转化为真实可执行动作，而不是停留在模板计划。",
        },
    ]


def _build_plan_blocker(route: str) -> str:
    if route == "truth_table_compute_first":
        return "当前缺少这份真值表对应函数的基础计算事实，无法决定是否直接回答或进入形式化证明。"
    if route == "compute_then_proof":
        return "证明所需的关键中间事实尚未生成，必须先通过计算把候选结论收敛到可证明的范围。"
    if route == "proof_first":
        return "用户目标包含证明诉求，但还没有被整理成可直接下发给 Lean Agent 的形式化命题。"
    if route == "compute_first":
        return "还没有与当前问题直接绑定的第一条计算任务，现阶段缺少支撑结论的事实。"
    return "当前目标仍存在对象、定义或验收标准层面的不清晰之处，主 LLM 需要先整理问题。"


def _build_user_intervention_conditions(route: str, signals: dict[str, Any]) -> list[str]:
    conditions = ["连续 5 次逻辑错误后，由主 LLM 请求用户介入判断路线。"]
    if route == "truth_table_compute_first":
        conditions.append("如果真值表长度不是 2 的幂、输入不完整，或用户未说明只要数值判定还是还要形式化证明，则请求用户介入。")
    elif route == "proof_first":
        conditions.append("如果变量域、命题精确定义、可接受的导入范围或验收标准不明确，则请求用户介入。")
    elif route in {"compute_first", "compute_then_proof"}:
        conditions.append("如果计算输入、目标指标或结果验收标准缺失，导致无法生成可信任务，则请求用户介入。")
    else:
        conditions.append("如果主 LLM 无法从当前描述中确定研究对象、定义或想要的输出形式，则请求用户介入。")
    if signals.get("mentions_ambiguity"):
        conditions.append("当用户明确表达了路线偏好或附加约束，但系统仍无法唯一决定下一步时，请求用户确认优先级。")
    return _dedupe_strings(conditions)


def _build_plan_constraints(recent_effective: list[dict[str, Any]]) -> list[str]:
    constraints = []
    for item in recent_effective:
        if item.get("classification") == "执行约束":
            constraints.append(f"用户约束：{_short_text(str(item.get('raw_input') or ''), 120)}")
    constraints.extend(
        [
            "Python/C 计算任务必须显式携带 max_runtime_seconds，并在 LLM 执行前审查通过后自动执行。",
            f"普通计算任务 max_runtime_seconds 默认硬上限为 {DEFAULT_MAX_RUNTIME_SECONDS} 秒；超过该上限必须先得到用户明确确认并写入 long_runtime_reason。",
            "计划步骤必须直接对应当前用户目标，不能退化为固定 demo 证明或 demo 计算。",
            "证明推进必须由数学证明 Agent / LeanAgent 完成；主 LLM 只负责调度、路线选择、失败后是否继续和是否请求用户介入。",
            "数值验证只能辅助发现方向错误或反例，不能替代数学证明和 Lean 验证；如果发现公式疑似不成立，必须暂停并请求用户确认。",
            "当关键信息不足时，应优先 request_user_intervention，而不是伪造前提、任务或完成结论。",
        ]
    )
    return _dedupe_strings(constraints)


def _dedupe_strings(items: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _short_text(text: str, limit: int) -> str:
    compact = " ".join(str(text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: max(0, limit - 3)] + "..."


def _truth_table_analysis_task(goal: str) -> dict[str, Any]:
    bits = _truth_table_bits(goal) or ""
    code = f"""
bits = "{bits}"
length = len(bits)
if length == 0 or length & (length - 1):
    raise SystemExit(f"truth table length {{length}} is not a power of two")
n = length.bit_length() - 1
weight = bits.count('1')
balanced = weight == length // 2

print(f"variables: {{n}}")
print(f"truth_table_length: {{length}}")
print(f"weight: {{weight}}")
print(f"is_balanced: {{balanced}}")
""".lstrip()
    return {
        "step_id": "1",
        "language": "python",
        "title": "真值表基础属性分析",
        "explanation": "解析提交的二进制真值表，计算变量数、汉明重量和平衡性。",
        "estimated_seconds": 1,
        "max_runtime_seconds": 20,
        "code": code,
    }


def _latest_user_input(data: dict[str, Any]) -> str | None:
    interactions = data.get("user_interactions", [])
    if not interactions:
        return None
    return interactions[-1].get("raw_input")


def _is_waiting_for_initial_goal(data: dict[str, Any]) -> bool:
    mainline = data.get("mainline", {})
    goal = str(mainline.get("current_goal") or "").strip()
    has_user_input = any(str(item.get("raw_input") or "").strip() for item in data.get("user_interactions", []))
    return not data.get("plans") and not has_user_input and goal in {"", "通用 Lean 定理验收"}


def _current_plan_version(data: dict[str, Any]) -> str | None:
    return data.get("mainline", {}).get("current_plan_version")


def _matches_current_plan(data: dict[str, Any], item: dict[str, Any]) -> bool:
    version = _current_plan_version(data)
    return bool(version and item.get("plan_version") == version)


def _has_successful_lean(data: dict[str, Any]) -> bool:
    return any(
        _matches_current_plan(data, item)
        and item.get("source_module") == "数学证明 Agent"
        and item.get("status") == "success"
        for item in data.get("agent_results", [])
    )


def _has_any_compute_task(data: dict[str, Any]) -> bool:
    return any(_matches_current_plan(data, item) and item.get("source_module") == "计算 Agent" for item in data.get("agent_results", []))


def _has_successful_compute(data: dict[str, Any]) -> bool:
    return any(
        _matches_current_plan(data, item)
        and item.get("source_module") == "计算 Agent"
        and item.get("status") == "success"
        for item in data.get("agent_results", [])
    )


def _has_compute_for_current_plan(data: dict[str, Any]) -> bool:
    return _has_any_compute_task(data)


def _has_intervention_response_after_latest_request(data: dict[str, Any]) -> bool:
    return _latest_intervention_response_after_latest_request(data) is not None


def _latest_intervention_response_after_latest_request(data: dict[str, Any]) -> dict[str, Any] | None:
    version = _current_plan_version(data)
    latest_request = _latest_intervention_request(data)
    if not latest_request:
        return None
    request_time = latest_request.get("timestamp", "")
    return next(
        (
            item
            for item in reversed(data.get("user_interactions", []))
            if item.get("source_plan_version") == version
            and str(item.get("intent_location", "")).startswith("intervention:")
            and item.get("timestamp", "") > request_time
        ),
        None,
    )


def _latest_intervention_request(data: dict[str, Any]) -> dict[str, Any] | None:
    version = _current_plan_version(data)
    return next(
        (
            item
            for item in reversed(data.get("actions", []))
            if item.get("action_type") == "request_user_intervention" and item.get("plan_version") == version
        ),
        None,
    )


def _truth_table_bits(text: str) -> str | None:
    runs = re.findall(r"[01]{16,}", text)
    if not runs:
        return None
    return max(runs, key=len)


def _truth_table_dimension(bits: str) -> int | None:
    length = len(bits)
    if length == 0 or length & (length - 1):
        return None
    return length.bit_length() - 1


def _public_compute_task(task: dict[str, Any]) -> dict[str, Any]:
    public = copy.deepcopy(task)
    code = public.get("code", "")
    public["code_preview"] = code[:1200]
    return public


def _compute_alignment_context(data: dict[str, Any], task_record: dict[str, Any]) -> dict[str, Any]:
    step_id = str(
        task_record.get("task", {}).get("step_id")
        or task_record.get("compute_request", {}).get("step_id")
        or data.get("mainline", {}).get("current_step")
        or ""
    )
    return {
        "current_plan_version": data.get("mainline", {}).get("current_plan_version"),
        "current_step": step_id,
        "current_plan_step": _current_plan_step(data, step_id),
        "accepted_prior_results": _accepted_prior_results(data, exclude_result_id=task_record.get("result_id")),
    }


def _current_plan_step(data: dict[str, Any], step_id: str) -> dict[str, Any] | None:
    if not step_id:
        return None
    plan = _current_plan(data)
    if not plan:
        return None
    for index, step in enumerate(plan.get("执行步骤", [])):
        if _plan_step_id(step, index) == step_id:
            return {
                "步骤编号": _plan_step_id(step, index),
                "任务类型": step.get("任务类型"),
                "被调用agent": step.get("被调用agent"),
                "内容": step.get("内容"),
                "预期产出": step.get("预期产出"),
            }
    return None


def _accepted_prior_results(data: dict[str, Any], *, exclude_result_id: str | None = None) -> list[dict[str, Any]]:
    results = []
    for item in data.get("agent_results", []):
        if exclude_result_id and item.get("result_id") == exclude_result_id:
            continue
        if not item.get("accepted"):
            continue
        results.append(
            {
                "source_module": item.get("source_module"),
                "status": item.get("status"),
                "summary": item.get("summary"),
                "task_title": item.get("task", {}).get("title") or item.get("task", {}).get("theorem_name"),
                "stdout_preview": str(item.get("stdout") or "")[-800:],
                "target_alignment": item.get("target_alignment"),
            }
        )
    return results[-5:]


def _compact_summary(summary: dict[str, Any]) -> dict[str, Any]:
    return {
        "mainline": summary.get("mainline"),
        "current_plan": summary.get("current_plan"),
        "recent_actions": summary.get("recent_actions", [])[-3:],
        "agent_results": summary.get("agent_results", [])[-3:],
    }


def _public_llm(llm: dict[str, Any] | None) -> dict[str, Any] | None:
    if not llm:
        return None
    return {key: value for key, value in llm.items() if key not in {"raw", "content"}}
