from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from app.core.llm_client import _extract_json_object
from app.core.log_store import GlobalLogStore, utc_now
from app.core.paths import RUNTIME_DIR
from app.core.runtime_policy import (
    C_COMPILE_TIMEOUT_SECONDS,
    COMPUTE_HEARTBEAT_INTERVAL_SECONDS,
    COMPUTE_LLM_REVIEW_INTERVAL_SECONDS,
    COMPUTE_SOFT_STOP_MIN_SECONDS,
    DEFAULT_MAX_RUNTIME_SECONDS,
    clamp_unconfirmed_runtime,
)


PYTHON_EXE = Path(os.environ.get("CRYPTO_PYTHON_EXE") or sys.executable or shutil.which("python") or "python")
STARTABLE_STATUSES = {"waiting_review", "waiting_confirmation", "review_approved", "paused"}


class ComputeAgent:
    def __init__(self, store: GlobalLogStore, runtime_dir: Path = RUNTIME_DIR / "compute") -> None:
        self.store = store
        self.runtime_dir = runtime_dir
        self._active_llm: Any | None = None

    def recover_interrupted_tasks(self) -> None:
        data = self.store.read()
        for item in data.get("agent_results", []):
            if item.get("source_module") == "计算 Agent" and item.get("status") == "running":
                runtime = item.get("runtime", {})
                runtime["finished_at"] = utc_now()
                self.store.replace_agent_result(
                    item["result_id"],
                    {
                        "status": "failed",
                        "labels": ["计算失败"],
                        "summary": "上一次进程结束前任务仍在运行，已标记为中断",
                        "runtime": runtime,
                        "accepted": False,
                        "written_to_log": True,
                    },
                )

    def start_confirmed_task(self, result_id: str) -> dict[str, Any]:
        return self.start_reviewed_task(result_id)

    def start_reviewed_task(
        self,
        result_id: str,
        *,
        llm: Any | None = None,
        goal: str = "",
        alignment_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = self.store.read()
        task_record = next((item for item in data["agent_results"] if item.get("result_id") == result_id), None)
        if not task_record:
            return {"ok": False, "error": "task not found"}
        if task_record.get("source_module") != "计算 Agent":
            return {"ok": False, "error": "task is not a compute task"}
        if task_record.get("status") not in STARTABLE_STATUSES:
            return {"ok": False, "error": f"task status is {task_record.get('status')}"}
        if task_record.get("review_state", {}).get("status") != "approved":
            return {"ok": False, "error": "计算任务尚未通过 LLM 执行前审查"}
        applied_opinion_ids = set(task_record.get("revision_state", {}).get("applied_opinion_ids", []))
        if any(item.get("request_id") not in applied_opinion_ids for item in task_record.get("user_opinions", [])):
            return {"ok": False, "error": "该任务有尚未应用的用户意见"}

        runtime = task_record.get("runtime", {})
        runtime.update(
            {
                "started_at": utc_now(),
                "last_heartbeat_at": utc_now(),
                "elapsed_seconds": 0,
                "heartbeat_count": 0,
                "heartbeat_decision": "started",
                "heartbeat_interval_seconds": COMPUTE_HEARTBEAT_INTERVAL_SECONDS,
                "llm_review_interval_seconds": COMPUTE_LLM_REVIEW_INTERVAL_SECONDS,
            }
        )
        self.store.replace_agent_result(
            result_id,
            {
                "status": "running",
                "labels": ["计算中"],
                "accepted": False,
                "written_to_log": False,
                "runtime": runtime,
            },
        )
        thread = threading.Thread(
            target=self._run_and_store,
            args=(result_id, task_record),
            kwargs={"llm": llm, "goal": goal, "alignment_context": alignment_context or {}},
            daemon=True,
        )
        thread.start()
        return {"ok": True, "task_id": result_id, "status": "running"}

    def review_task_before_execution(
        self,
        task_record: dict[str, Any],
        *,
        llm: Any,
        goal: str,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not llm.available():
            return {"ok": False, "error": "API_KEY 不可用，无法进行 LLM 执行前审查"}
        task = task_record.get("task", {})
        result = llm.chat(
            [
                {
                    "role": "system",
                    "content": (
                        "You are a strict pre-execution reviewer for CryptoAutoProver compute tasks. "
                        "Review the task before any local code is executed. Return exactly one JSON object, "
                        "with no markdown. Do not rewrite code in this step. Reject tasks that are unsafe, "
                        "incomplete, inconsistent with the goal, likely not runnable, likely to exceed the "
                        "declared runtime, use network/secrets/destructive filesystem operations, or only "
                        "claim to satisfy requirements in comments."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "current_goal": goal,
                            "compute_task": task,
                            "recent_context": context or {},
                            "allowed_languages": ["python", "c"],
                            "allowed_c_compile_flags": ["-fopenmp", "-pthread", "-lm"],
                            "output_schema": {
                                "approved": "boolean",
                                "summary": "short Chinese summary",
                                "risk_level": "low|medium|high",
                                "required_changes": ["concrete change requests if rejected"],
                                "rewrite_instruction": "single instruction for the compute-task writer if rejected",
                            },
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            temperature=0,
            timeout=60,
        )
        if not result.get("ok"):
            return {"ok": False, "error": f"LLM 审查调用失败：{result.get('error', 'unknown error')}"}
        try:
            raw = json.loads(_extract_json_object(result.get("content", "")))
            review = _normalise_review(raw)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return {"ok": False, "error": f"LLM 审查返回不可用：{exc}"}
        review["model"] = result.get("model")
        return {"ok": True, "review": review}

    def check_goal_alignment_after_execution(
        self,
        task_record: dict[str, Any],
        execution_result: dict[str, Any],
        *,
        llm: Any,
        goal: str,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not llm or not llm.available():
            return {"ok": False, "error": "API_KEY 不可用，无法进行执行后目标对齐检查"}
        task = task_record.get("task", {})
        compute_request = task_record.get("compute_request", {})
        result = llm.chat(
            [
                {
                    "role": "system",
                    "content": (
                        "You are a stateless post-execution goal alignment checker for CryptoAutoProver. "
                        "You receive only a structured snapshot, not conversation history. Decide whether "
                        "the executed compute task actually satisfies the compute step goal and whether it "
                        "fully completes the user's current goal. Judge from the code and execution output; "
                        "do not trust comments or unsupported printed claims. Return exactly one JSON object "
                        "with no markdown."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "current_goal": goal,
                            "compute_request": compute_request,
                            "compute_task": task,
                            "execution_result": {
                                "status": execution_result.get("status"),
                                "summary": execution_result.get("summary"),
                                "stdout": execution_result.get("stdout", ""),
                                "stderr": execution_result.get("stderr", ""),
                                "returncode": execution_result.get("returncode"),
                            },
                            "review_state": task_record.get("review_state", {}),
                            "snapshot_context": context or {},
                            "decision_rules": [
                                "step_aligned is true only if the output contains the key facts requested by compute_request.goal/expected_output.",
                                "If the code computes a different object, uses a different input, or only prints an asserted answer, step_aligned must be false.",
                                "goal_complete may be false even when step_aligned is true, because a compute step can be only an intermediate result.",
                                "Use recommended_action=accept when the step is aligned.",
                                "Use recommended_action=rewrite_compute when the code/output can plausibly be fixed by rewriting the compute task.",
                                "Use recommended_action=ask_user only when the target is ambiguous or missing external criteria.",
                                "Use recommended_action=dispatch_proof when computation is aligned but the remaining gap is formal proof.",
                            ],
                            "output_schema": {
                                "step_aligned": "boolean",
                                "goal_complete": "boolean",
                                "confidence": "high|medium|low",
                                "summary": "short Chinese explanation",
                                "answered_goal": "what the output actually answers",
                                "missing_or_mismatch": ["concrete gaps if any"],
                                "recommended_action": "accept|rewrite_compute|ask_user|dispatch_proof",
                            },
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            temperature=0,
            timeout=60,
        )
        if not result.get("ok"):
            return {"ok": False, "error": f"目标对齐检查调用失败：{result.get('error', 'unknown error')}"}
        try:
            raw = json.loads(_extract_json_object(result.get("content", "")))
            alignment = _normalise_alignment(raw)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return {"ok": False, "error": f"目标对齐检查返回不可用：{exc}"}
        alignment["model"] = result.get("model")
        return {"ok": True, "alignment": alignment}

    def generate_task_from_request(
        self,
        task_record: dict[str, Any],
        *,
        llm: Any,
        goal: str,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not llm.available():
            return {"ok": False, "error": "API_KEY 不可用，无法让计算 Agent 生成任务"}
        compute_request = task_record.get("compute_request", {})
        result = llm.chat(
            [
                {
                    "role": "system",
                    "content": (
                        "You are the Compute Agent task writer for CryptoAutoProver. The main LLM only "
                        "provides a compute_request; you must generate the full executable compute_task. "
                        "Return exactly one JSON object containing compute_task. The task must be standalone, "
                        "deterministic, time-bounded, and must not use network, secrets, or destructive "
                        "filesystem operations. Do not include markdown."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "current_goal": goal,
                            "compute_request": compute_request,
                            "recent_context": context or {},
                            "requirements": [
                                "Preserve compute_request.step_id.",
                                "Use language python or c; prefer language_preference when suitable.",
                                "Keep max_runtime_seconds as a positive integer hard limit no larger than the request value unless impossible.",
                                f"Default hard runtime cap is {DEFAULT_MAX_RUNTIME_SECONDS} seconds; longer tasks require explicit user confirmation and long_runtime_reason.",
                                "If language is c, include compile_flags only from: -fopenmp, -pthread, -lm.",
                                "Return full standalone code that prints clear factual results.",
                                "The code must compute or verify the requested facts, not merely print an asserted answer.",
                            ],
                            "output_contract": {
                                "compute_task": {
                                    "step_id": "string",
                                    "language": "python|c",
                                    "title": "string",
                                    "explanation": "string",
                                    "estimated_seconds": "integer",
                                    "max_runtime_seconds": "integer",
                                    "compile_flags": ["optional c flags"],
                                    "code": "full standalone code",
                                }
                            },
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            temperature=0.1,
            timeout=150,
        )
        if not result.get("ok"):
            fallback = _walsh_sanity_fallback_task(compute_request, result.get("error", "unknown error"))
            if fallback:
                return {"ok": True, "task": fallback, "model": "local_fallback"}
            return {"ok": False, "error": f"计算 Agent 生成任务失败：{result.get('error', 'unknown error')}"}
        try:
            raw = json.loads(_extract_json_object(result.get("content", "")))
            candidate = raw.get("compute_task", raw.get("task", raw))
            task = _normalise_compute_task(_request_defaults(compute_request), candidate)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return {"ok": False, "error": f"计算 Agent 生成的任务不可用：{exc}"}
        return {"ok": True, "task": task, "model": result.get("model")}

    def rewrite_task_after_review(self, task_record: dict[str, Any], review: dict[str, Any], *, llm: Any) -> dict[str, Any]:
        if not llm.available():
            return {"ok": False, "error": "API_KEY 不可用，无法让计算 LLM 重写任务"}
        original_task = task_record.get("task", {})
        result = llm.chat(
            [
                {
                    "role": "system",
                    "content": (
                        "You are the compute-task writer for CryptoAutoProver. A reviewer rejected the "
                        "previous task. Return exactly one JSON object containing a complete compute_task. "
                        "Apply the review feedback to executable code, not only comments. The task must be "
                        "standalone, deterministic, time-bounded, and must not use network, secrets, or "
                        "destructive filesystem operations. Do not include markdown."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "original_compute_task": original_task,
                            "review_feedback": review,
                            "requirements": [
                                "Preserve the original step_id unless the review explicitly requires a new one.",
                                "Keep language as python or c.",
                                f"Keep max_runtime_seconds as a positive integer hard limit. Default cap is {DEFAULT_MAX_RUNTIME_SECONDS} seconds unless explicit long-runtime confirmation is present.",
                                "If language is c, include compile_flags only from: -fopenmp, -pthread, -lm.",
                                "Return full standalone code.",
                            ],
                            "output_contract": {
                                "compute_task": {
                                    "step_id": "string",
                                    "language": "python|c",
                                    "title": "string",
                                    "explanation": "string",
                                    "estimated_seconds": "integer",
                                    "max_runtime_seconds": "integer",
                                    "compile_flags": ["optional c flags"],
                                    "code": "full code",
                                }
                            },
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            temperature=0.1,
            timeout=150,
        )
        if not result.get("ok"):
            return {"ok": False, "error": f"计算 LLM 重写失败：{result.get('error', 'unknown error')}"}
        try:
            raw = json.loads(_extract_json_object(result.get("content", "")))
            candidate = raw.get("compute_task", raw.get("task", raw))
            revised_task = _normalise_compute_task(original_task, candidate)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return {"ok": False, "error": f"计算 LLM 返回的重写任务不可用：{exc}"}
        return {"ok": True, "task": revised_task, "model": result.get("model")}

    def rewrite_task_from_user_opinions(
        self,
        task_record: dict[str, Any],
        *,
        llm: Any,
        opinions: list[dict[str, Any]],
        pending_opinions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if not llm.available():
            return {"ok": False, "error": "API_KEY 不可用，无法让计算 Agent 改写任务"}
        original_task = task_record.get("task", {})
        result = llm.chat(
            [
                {
                    "role": "system",
                    "content": (
                        "You are the Compute Agent task writer for CryptoAutoProver. Rewrite the existing "
                        "compute_task according to user opinions. Return exactly one JSON object containing "
                        "a complete compute_task. Apply the user opinions to executable code itself, not only "
                        "comments. The task must be standalone, deterministic, time-bounded, and must not use "
                        "network, secrets, or destructive filesystem operations. Do not include markdown."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "original_compute_task": original_task,
                            "all_user_opinions": opinions,
                            "pending_user_opinions": pending_opinions,
                            "requirements": [
                                "Preserve the original step_id unless the opinion explicitly requires a new one.",
                                "Keep language as python or c.",
                                f"Keep max_runtime_seconds as a positive integer hard limit. Default cap is {DEFAULT_MAX_RUNTIME_SECONDS} seconds unless explicit long-runtime confirmation is present.",
                                "The code must be complete and runnable without relying on hidden state.",
                                "Return full standalone code.",
                            ],
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            temperature=0.1,
            timeout=150,
        )
        if not result.get("ok"):
            return {"ok": False, "error": f"计算 Agent 改写失败：{result.get('error', 'unknown error')}"}
        try:
            raw = json.loads(_extract_json_object(result.get("content", "")))
            candidate = raw.get("compute_task", raw.get("task", raw))
            revised_task = _normalise_compute_task(original_task, candidate)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return {"ok": False, "error": f"计算 Agent 返回的改写任务不可用：{exc}"}
        return {"ok": True, "task": revised_task, "model": result.get("model")}
    def rewrite_task_from_execution_error(
        self,
        task_record: dict[str, Any],
        *,
        llm: Any,
    ) -> dict[str, Any]:
        if task_record.get("generation_state", {}).get("model") == "local_fallback":
            fallback = _walsh_sanity_fallback_task(
                task_record.get("compute_request", {}),
                str(task_record.get("summary") or task_record.get("stderr") or "previous local fallback timed out"),
            )
            if fallback:
                fallback["estimated_seconds"] = min(int(fallback.get("estimated_seconds") or 10), 10)
                fallback["max_runtime_seconds"] = min(int(fallback.get("max_runtime_seconds") or 120), 120)
                return {"ok": True, "task": fallback, "model": "local_fallback"}
        if not llm.available():
            return {"ok": False, "error": "API_KEY 不可用，无法让计算 Agent 重写运行错误的任务"}
        original_task = task_record.get("task", {})
        error_stdout = str(task_record.get("stdout", ""))[-2000:]
        error_stderr = str(task_record.get("stderr", ""))[-2000:]
        target_alignment = task_record.get("target_alignment", {})
        result = llm.chat(
            [
                {
                    "role": "system",
                    "content": (
                        "You are the Compute Agent task writer for CryptoAutoProver. The previous code "
                        "failed during execution or failed post-execution goal alignment. Rewrite the "
                        "compute_task to fix the runtime error or the target mismatch. "
                        "Return exactly one JSON object containing a complete compute_task. "
                        "The task must be standalone, deterministic, time-bounded, and must not use "
                        "network, secrets, or destructive filesystem operations. Do not include markdown."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "original_compute_task": original_task,
                            "compute_request": task_record.get("compute_request", {}),
                            "execution_stdout": error_stdout,
                            "execution_stderr": error_stderr,
                            "target_alignment": target_alignment,
                            "requirements": [
                                "Preserve the original step_id.",
                                "Fix the error shown in stderr/stdout or the mismatch described by target_alignment.",
                                "Keep language as python or c.",
                                "Return full standalone code.",
                                "Do not attempt to read files unless explicitly provided by user in previous context. Hardcode data if needed."
                            ],
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            temperature=0.2,
            timeout=150,
        )
        if not result.get("ok"):
            return {"ok": False, "error": f"计算 Agent 错误重写失败：{result.get('error', 'unknown error')}"}
        try:
            raw = json.loads(_extract_json_object(result.get("content", "")))
            candidate = raw.get("compute_task", raw.get("task", raw))
            revised_task = _normalise_compute_task(original_task, candidate)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return {"ok": False, "error": f"计算 Agent 返回的错误重写任务不可用：{exc}"}
        return {"ok": True, "task": revised_task, "model": result.get("model")}

    def _run_and_store(
        self,
        result_id: str,
        task_record: dict[str, Any],
        *,
        llm: Any | None = None,
        goal: str = "",
        alignment_context: dict[str, Any] | None = None,
    ) -> None:
        task = task_record.get("task", {})
        try:
            self._active_llm = llm
            result = self.run_task(result_id, task)
        except Exception as exc:
            result = {
                "status": "failed",
                "labels": ["计算失败"],
                "summary": f"计算任务执行器异常：{exc}",
                "stdout": "",
                "stderr": "",
                "returncode": None,
            }
        finally:
            self._active_llm = None
        runtime = task_record.get("runtime", {})
        runtime.update(result.pop("runtime", {}))
        runtime["finished_at"] = utc_now()
        status = result.get("status")
        target_alignment = None
        if status == "success":
            alignment_result = self.check_goal_alignment_after_execution(
                task_record,
                result,
                llm=llm,
                goal=goal,
                context=alignment_context or {},
            )
            if alignment_result.get("ok"):
                target_alignment = alignment_result["alignment"]
                if not target_alignment.get("step_aligned"):
                    result["status"] = "waiting_execution_rewrite" if target_alignment.get("recommended_action") == "rewrite_compute" else "target_mismatch"
                    result["labels"] = ["目标对齐失败"]
                    if result["status"] == "waiting_execution_rewrite":
                        retries = task_record.get("runtime", {}).get("execution_retries", 0)
                        result["labels"].append(f"等待自动重写 ({retries + 1}/3)")
                    result["summary"] = f"计算完成但目标对齐检查未通过：{target_alignment.get('summary', '结果未满足计算目标')}"
                    status = result["status"]
            else:
                target_alignment = {
                    "step_aligned": False,
                    "goal_complete": False,
                    "confidence": "low",
                    "summary": alignment_result.get("error", "目标对齐检查失败"),
                    "answered_goal": "",
                    "missing_or_mismatch": [alignment_result.get("error", "目标对齐检查失败")],
                    "recommended_action": "ask_user",
                }
                result["status"] = "target_mismatch"
                result["labels"] = ["目标对齐失败"]
                result["summary"] = f"计算完成但目标对齐检查不可用：{target_alignment['summary']}"
                status = result["status"]
        agent_updates = {
            **result,
            "runtime": runtime,
            "accepted": status == "success",
            "written_to_log": status == "success",
        }
        if target_alignment is not None:
            agent_updates["target_alignment"] = target_alignment
        if status == "success":
            mainline_updates = {
                "overall_status": "计算完成",
                "current_step": task.get("step_id"),
                "current_blocker": "计算任务已完成，请查看结果并继续执行下一步。",
            }
        elif status == "target_mismatch":
            agent_updates["accepted"] = False
            agent_updates["written_to_log"] = False
            mainline_updates = {
                "overall_status": "目标对齐失败",
                "current_step": task.get("step_id"),
                "current_blocker": "计算任务已运行，但执行后目标对齐检查未通过，需要调整计算任务或补充目标。",
            }
        elif status in {"timeout", "failed"}:
            retries = runtime.get("execution_retries", 0)
            if retries < 3:
                agent_updates["status"] = "waiting_execution_rewrite"
                agent_updates["labels"] = ["运行期错误", f"等待自动重写 ({retries + 1}/3)"]
                agent_updates["accepted"] = False
                agent_updates["written_to_log"] = False
                mainline_updates = {
                    "overall_status": "等待运行错误重写",
                    "current_step": task.get("step_id"),
                    "current_blocker": f"计算任务执行出错，正在进行第 {retries + 1} 次自动重写。",
                }
            elif status == "timeout":
                mainline_updates = {
                    "overall_status": "计算超时",
                    "current_step": task.get("step_id"),
                    "current_blocker": "计算达到最大运行时间并已耗尽重试次数，需要用户判断是否调整任务。",
                }
            else:
                mainline_updates = {
                    "overall_status": "计算失败",
                    "current_step": task.get("step_id"),
                    "current_blocker": "计算任务执行失败并已耗尽重试次数，需要查看错误或补充意见。",
                }
        elif status == "waiting_execution_rewrite":
            retries = runtime.get("execution_retries", 0)
            if retries < 3:
                agent_updates["accepted"] = False
                agent_updates["written_to_log"] = False
                mainline_updates = {
                    "overall_status": "等待目标对齐重写",
                    "current_step": task.get("step_id"),
                    "current_blocker": result.get("summary") or f"计算结果未通过目标对齐检查，正在进行第 {retries + 1} 次自动重写。",
                }
            else:
                agent_updates["status"] = "target_mismatch"
                agent_updates["labels"] = ["目标对齐失败"]
                agent_updates["accepted"] = False
                agent_updates["written_to_log"] = False
                mainline_updates = {
                    "overall_status": "目标对齐失败",
                    "current_step": task.get("step_id"),
                    "current_blocker": "计算结果连续未通过目标对齐检查并已耗尽重写次数，需要用户判断。",
                }
        else:
            agent_updates["accepted"] = False
            agent_updates["written_to_log"] = False
            mainline_updates = {
                "overall_status": "计算结果待处理",
                "current_step": task.get("step_id"),
                "current_blocker": result.get("summary", "计算任务返回了未识别状态，需要检查。"),
            }

        def _atomic_writeback(data):
            for item in data.get("agent_results", []):
                if item.get("result_id") == result_id:
                    item.update(agent_updates)
                    item["updated_at"] = utc_now()
                    break
            data["mainline"].update(mainline_updates)

        self.store.mutate(_atomic_writeback)

    def run_task(self, result_id: str, task: dict[str, Any]) -> dict[str, Any]:
        task = clamp_unconfirmed_runtime(dict(task))
        language = task.get("language", "python")
        max_runtime = int(task.get("max_runtime_seconds") or DEFAULT_MAX_RUNTIME_SECONDS)
        estimated_seconds = int(task.get("estimated_seconds") or 0)
        workdir = (self.runtime_dir / result_id).resolve()
        workdir.mkdir(parents=True, exist_ok=True)
        soft_stop_seconds = _soft_stop_seconds(estimated_seconds, max_runtime)
        if language == "python":
            return self._run_python(result_id, workdir, task.get("code", ""), max_runtime, soft_stop_seconds)
        if language == "c":
            return self._run_c(result_id, workdir, task, max_runtime, soft_stop_seconds)
        return {
            "status": "failed",
            "labels": ["计算失败"],
            "summary": f"不支持的计算语言：{language}",
            "stdout": "",
            "stderr": "",
            "returncode": None,
            "runtime": {"max_runtime_seconds": max_runtime},
        }

    def _run_python(
        self,
        result_id: str,
        workdir: Path,
        code: str,
        max_runtime: int,
        soft_stop_seconds: int | None,
    ) -> dict[str, Any]:
        script_path = workdir / "task.py"
        script_path.write_text(code, encoding="utf-8")
        python_exe = str(PYTHON_EXE if PYTHON_EXE.exists() else shutil.which("python") or "python")
        return self._run_monitored_process(
            result_id,
            [python_exe, str(script_path)],
            cwd=workdir,
            timeout_seconds=max_runtime,
            phase="python 执行",
            soft_stop_seconds=soft_stop_seconds,
        )

    def _run_c(
        self,
        result_id: str,
        workdir: Path,
        task: dict[str, Any],
        max_runtime: int,
        soft_stop_seconds: int | None,
    ) -> dict[str, Any]:
        code = str(task.get("code", ""))
        source_path = workdir / "task.c"
        exe_path = workdir / ("task.exe" if os.name == "nt" else "task")
        source_path.write_text(code, encoding="utf-8")
        compiler = shutil.which("gcc")
        if not compiler:
            return {
                "status": "failed",
                "labels": ["计算失败"],
                "summary": "未找到 gcc，无法执行 C 计算任务",
                "stdout": "",
                "stderr": "",
                "returncode": None,
                "runtime": {"max_runtime_seconds": max_runtime},
            }
        compile_timeout = max(10, min(max_runtime, C_COMPILE_TIMEOUT_SECONDS))
        compile_args = [compiler, str(source_path), "-O2", "-std=c11"]
        compile_args.extend(_safe_compile_flags(task.get("compile_flags", [])))
        compile_args.extend(["-o", str(exe_path)])
        compiled_result = self._run_monitored_process(
            result_id,
            compile_args,
            cwd=workdir,
            timeout_seconds=compile_timeout,
            phase="C 编译",
            soft_stop_seconds=None,
        )
        if compiled_result.get("status") == "timeout":
            compiled_result["summary"] = f"C 编译超时（上限 {compile_timeout} 秒）"
            compiled_result["runtime"]["max_runtime_seconds"] = max_runtime
            compiled_result["runtime"]["compile_timeout_seconds"] = compile_timeout
            return compiled_result
        if compiled_result.get("status") != "success":
            return {
                "status": "failed",
                "labels": ["计算失败"],
                "summary": "C 编译失败",
                "stdout": compiled_result.get("stdout", "")[-4000:],
                "stderr": compiled_result.get("stderr", "")[-4000:],
                "returncode": compiled_result.get("returncode"),
                "runtime": {
                    "max_runtime_seconds": max_runtime,
                    "compile_timeout_seconds": compile_timeout,
                    "elapsed_seconds": compiled_result.get("runtime", {}).get("elapsed_seconds", 0),
                },
            }
        completed_result = self._run_monitored_process(
            result_id,
            [str(exe_path)],
            cwd=workdir,
            timeout_seconds=max_runtime,
            phase="C 执行",
            soft_stop_seconds=soft_stop_seconds,
        )
        completed_result["stdout"] = (compiled_result.get("stdout", "") + completed_result.get("stdout", ""))[-4000:]
        completed_result["stderr"] = (compiled_result.get("stderr", "") + completed_result.get("stderr", ""))[-4000:]
        completed_result.setdefault("runtime", {})["compile_timeout_seconds"] = compile_timeout
        return completed_result

    def _run_monitored_process(
        self,
        result_id: str,
        args: list[str],
        *,
        cwd: Path,
        timeout_seconds: int,
        phase: str,
        soft_stop_seconds: int | None,
    ) -> dict[str, Any]:
        process = subprocess.Popen(
            args,
            cwd=cwd,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        started = time.monotonic()
        next_heartbeat = started
        next_llm_review = started + COMPUTE_LLM_REVIEW_INTERVAL_SECONDS
        while True:
            elapsed = int(time.monotonic() - started)
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                completed = subprocess.CompletedProcess(args, process.returncode, stdout or "", stderr or "")
                result = _completed_result(completed, timeout_seconds)
                result["runtime"]["elapsed_seconds"] = elapsed
                result["runtime"]["phase"] = phase
                return result
            if elapsed >= timeout_seconds:
                stdout, stderr = _terminate_process(process)
                return _timeout_process_result(stdout, stderr, timeout_seconds, elapsed, phase=phase)
            if self._cancel_requested(result_id):
                stdout, stderr = _terminate_process(process)
                return _cancel_stop_result(stdout, stderr, timeout_seconds, elapsed, phase=phase)
            if soft_stop_seconds is not None and elapsed >= soft_stop_seconds:
                stdout, stderr = _terminate_process(process)
                return _soft_stop_result(stdout, stderr, timeout_seconds, elapsed, phase=phase)
            if time.monotonic() >= next_heartbeat:
                decision = "continue"
                if soft_stop_seconds is not None and elapsed >= max(1, int(soft_stop_seconds * 0.75)):
                    decision = "continue_near_soft_limit"
                self._record_heartbeat(result_id, elapsed, timeout_seconds, phase, decision)
                next_heartbeat = time.monotonic() + COMPUTE_HEARTBEAT_INTERVAL_SECONDS
            if time.monotonic() >= next_llm_review:
                review = self._review_running_task_with_llm(
                    result_id,
                    elapsed,
                    timeout_seconds,
                    phase,
                    near_soft_limit=soft_stop_seconds is not None and elapsed >= max(1, int(soft_stop_seconds * 0.75)),
                )
                next_interval = int(review.get("next_check_seconds") or COMPUTE_LLM_REVIEW_INTERVAL_SECONDS)
                next_llm_review = time.monotonic() + max(60, next_interval)
                decision = review.get("decision")
                if decision in {"pause_rewrite", "stop_timeout_risk"}:
                    stdout, stderr = _terminate_process(process)
                    return _llm_pause_result(stdout, stderr, timeout_seconds, elapsed, phase=phase, review=review)
                if decision == "ask_user":
                    stdout, stderr = _terminate_process(process)
                    return _llm_ask_user_result(stdout, stderr, timeout_seconds, elapsed, phase=phase, review=review)
            time.sleep(0.5)

    def _record_heartbeat(
        self,
        result_id: str,
        elapsed_seconds: int,
        max_runtime_seconds: int,
        phase: str,
        decision: str,
    ) -> None:
        def _update(data: dict[str, Any]) -> None:
            for item in data.get("agent_results", []):
                if item.get("result_id") != result_id or item.get("status") != "running":
                    return
                runtime = item.setdefault("runtime", {})
                runtime["elapsed_seconds"] = elapsed_seconds
                runtime["max_runtime_seconds"] = max_runtime_seconds
                runtime["last_heartbeat_at"] = utc_now()
                runtime["heartbeat_count"] = int(runtime.get("heartbeat_count") or 0) + 1
                runtime["heartbeat_phase"] = phase
                runtime["heartbeat_decision"] = decision
                item["summary"] = f"计算 Agent 心跳：{phase} 已运行 {elapsed_seconds}/{max_runtime_seconds} 秒，决策：{decision}。"
                item["updated_at"] = utc_now()

        self.store.mutate(_update)

    def _cancel_requested(self, result_id: str) -> bool:
        data = self.store.read()
        return any(
            item.get("result_id") == result_id
            and item.get("status") == "running"
            and item.get("runtime", {}).get("cancel_requested")
            for item in data.get("agent_results", [])
        )

    def _review_running_task_with_llm(
        self,
        result_id: str,
        elapsed_seconds: int,
        max_runtime_seconds: int,
        phase: str,
        *,
        near_soft_limit: bool,
    ) -> dict[str, Any]:
        data = self.store.read()
        task_record = next((item for item in data.get("agent_results", []) if item.get("result_id") == result_id), None)
        if not task_record:
            return {"decision": "continue", "reason": "task record not found", "next_check_seconds": COMPUTE_LLM_REVIEW_INTERVAL_SECONDS}
        runtime = task_record.get("runtime", {})
        llm = getattr(self, "_active_llm", None)
        if not llm or not llm.available():
            self._record_llm_review(result_id, elapsed_seconds, phase, {"decision": "continue", "reason": "LLM unavailable"})
            return {"decision": "continue", "reason": "LLM unavailable", "next_check_seconds": COMPUTE_LLM_REVIEW_INTERVAL_SECONDS}
        result = llm.chat(
            [
                {
                    "role": "system",
                    "content": (
                        "You are a continuation reviewer for a running CryptoAutoProver compute task. "
                        "Decide whether the current running task is still worth continuing. "
                        "Return exactly one JSON object and no markdown. You cannot extend or override "
                        "max_runtime_seconds. Prefer continue unless there is concrete evidence of bad "
                        "algorithmic direction, timeout risk, missing information, or user-visible need to rewrite."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "compute_request": task_record.get("compute_request", {}),
                            "compute_task": task_record.get("task", {}),
                            "runtime": {
                                **runtime,
                                "elapsed_seconds": elapsed_seconds,
                                "max_runtime_seconds": max_runtime_seconds,
                                "phase": phase,
                                "near_soft_limit": near_soft_limit,
                            },
                            "decision_options": ["continue", "pause_rewrite", "ask_user", "stop_timeout_risk"],
                            "decision_rules": [
                                "Use continue when there is no clear evidence the task is impossible or badly scoped.",
                                "Use pause_rewrite when the code/task should be rewritten before consuming more budget.",
                                "Use ask_user when missing external criteria or permission blocks a responsible choice.",
                                "Use stop_timeout_risk when the task is unlikely to finish within max_runtime_seconds.",
                            ],
                            "output_schema": {
                                "decision": "continue|pause_rewrite|ask_user|stop_timeout_risk",
                                "reason": "short Chinese reason",
                                "rewrite_instruction": "required if pause_rewrite or stop_timeout_risk",
                                "question": "required if ask_user",
                                "next_check_seconds": "integer, normally 180 or larger",
                            },
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            temperature=0,
            timeout=90,
        )
        if not result.get("ok"):
            review = {"decision": "continue", "reason": f"LLM continuation review failed: {result.get('error', 'unknown error')}"}
            self._record_llm_review(result_id, elapsed_seconds, phase, review)
            return {**review, "next_check_seconds": COMPUTE_LLM_REVIEW_INTERVAL_SECONDS}
        try:
            raw = json.loads(_extract_json_object(result.get("content", "")))
            review = _normalise_continuation_review(raw)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            review = {"decision": "continue", "reason": f"LLM continuation review JSON invalid: {exc}"}
        review["model"] = result.get("model")
        self._record_llm_review(result_id, elapsed_seconds, phase, review)
        return review

    def _record_llm_review(self, result_id: str, elapsed_seconds: int, phase: str, review: dict[str, Any]) -> None:
        def _update(data: dict[str, Any]) -> None:
            for item in data.get("agent_results", []):
                if item.get("result_id") != result_id or item.get("status") != "running":
                    return
                runtime = item.setdefault("runtime", {})
                runtime["last_llm_review_at"] = utc_now()
                runtime["last_llm_review_elapsed_seconds"] = elapsed_seconds
                runtime["last_llm_review_phase"] = phase
                runtime["last_llm_review_decision"] = review.get("decision")
                runtime["last_llm_review_reason"] = str(review.get("reason") or "")[:1000]
                runtime["llm_review_count"] = int(runtime.get("llm_review_count") or 0) + 1
                item["summary"] = f"计算 Agent LLM 心跳审查：{review.get('decision')}，{review.get('reason', '')}"
                item["updated_at"] = utc_now()

        self.store.mutate(_update)


def _completed_result(completed: subprocess.CompletedProcess[str], max_runtime: int) -> dict[str, Any]:
    ok = completed.returncode == 0
    return {
        "status": "success" if ok else "failed",
        "labels": ["计算完成", "结果已接受"] if ok else ["计算失败"],
        "summary": "计算任务完成" if ok else "计算任务失败",
        "stdout": completed.stdout[-4000:],
        "stderr": completed.stderr[-4000:],
        "returncode": completed.returncode,
        "runtime": {"max_runtime_seconds": max_runtime},
    }


def _timeout_result(exc: subprocess.TimeoutExpired, max_runtime: int, *, summary: str = "计算任务超时") -> dict[str, Any]:
    stdout = exc.stdout if isinstance(exc.stdout, str) else ""
    stderr = exc.stderr if isinstance(exc.stderr, str) else ""
    return {
        "status": "timeout",
        "labels": ["计算超时"],
        "summary": summary,
        "stdout": stdout[-4000:],
        "stderr": stderr[-4000:],
        "returncode": None,
        "runtime": {"max_runtime_seconds": max_runtime},
    }


def _timeout_process_result(
    stdout: str,
    stderr: str,
    max_runtime: int,
    elapsed_seconds: int,
    *,
    phase: str,
) -> dict[str, Any]:
    return {
        "status": "timeout",
        "labels": ["计算超时"],
        "summary": f"{phase}达到最大运行时间",
        "stdout": stdout[-4000:],
        "stderr": stderr[-4000:],
        "returncode": None,
        "runtime": {
            "max_runtime_seconds": max_runtime,
            "elapsed_seconds": elapsed_seconds,
            "phase": phase,
            "heartbeat_decision": "timeout_stop",
        },
    }


def _soft_stop_result(
    stdout: str,
    stderr: str,
    max_runtime: int,
    elapsed_seconds: int,
    *,
    phase: str,
) -> dict[str, Any]:
    return {
        "status": "failed",
        "labels": ["计算暂停", "需要改写"],
        "summary": f"计算 Agent 心跳判断{phase}超过估计时间且接近预算，已暂停并交回调度器改写。",
        "stdout": stdout[-4000:],
        "stderr": stderr[-4000:],
        "returncode": None,
        "runtime": {
            "max_runtime_seconds": max_runtime,
            "elapsed_seconds": elapsed_seconds,
            "phase": phase,
            "heartbeat_decision": "soft_stop_for_rewrite",
        },
    }


def _cancel_stop_result(
    stdout: str,
    stderr: str,
    max_runtime: int,
    elapsed_seconds: int,
    *,
    phase: str,
) -> dict[str, Any]:
    return {
        "status": "failed",
        "labels": ["计算暂停", "需要改写"],
        "summary": f"用户请求暂停，计算 Agent 已在心跳检查时停止{phase}并交回调度器。",
        "stdout": stdout[-4000:],
        "stderr": stderr[-4000:],
        "returncode": None,
        "runtime": {
            "max_runtime_seconds": max_runtime,
            "elapsed_seconds": elapsed_seconds,
            "phase": phase,
            "heartbeat_decision": "user_cancel_stop",
            "cancel_requested": True,
        },
    }


def _llm_pause_result(
    stdout: str,
    stderr: str,
    max_runtime: int,
    elapsed_seconds: int,
    *,
    phase: str,
    review: dict[str, Any],
) -> dict[str, Any]:
    return {
        "status": "waiting_execution_rewrite",
        "labels": ["LLM 心跳暂停", "等待自动重写"],
        "summary": f"LLM 心跳审查建议暂停并改写：{review.get('reason', '')}",
        "stdout": stdout[-4000:],
        "stderr": stderr[-4000:],
        "returncode": None,
        "runtime": {
            "max_runtime_seconds": max_runtime,
            "elapsed_seconds": elapsed_seconds,
            "phase": phase,
            "heartbeat_decision": "llm_pause_rewrite",
            "llm_continuation_review": review,
        },
        "target_alignment": {
            "step_aligned": False,
            "goal_complete": False,
            "confidence": "medium",
            "summary": str(review.get("reason") or "")[:1000],
            "answered_goal": "",
            "missing_or_mismatch": [str(review.get("rewrite_instruction") or review.get("reason") or "")[:500]],
            "recommended_action": "rewrite_compute",
        },
    }


def _llm_ask_user_result(
    stdout: str,
    stderr: str,
    max_runtime: int,
    elapsed_seconds: int,
    *,
    phase: str,
    review: dict[str, Any],
) -> dict[str, Any]:
    question = str(review.get("question") or review.get("reason") or "运行中的计算任务需要用户确认后才能继续。")
    return {
        "status": "target_mismatch",
        "labels": ["LLM 心跳请求介入"],
        "summary": f"LLM 心跳审查建议请求用户介入：{question}",
        "stdout": stdout[-4000:],
        "stderr": stderr[-4000:],
        "returncode": None,
        "runtime": {
            "max_runtime_seconds": max_runtime,
            "elapsed_seconds": elapsed_seconds,
            "phase": phase,
            "heartbeat_decision": "llm_ask_user",
            "llm_continuation_review": review,
        },
        "target_alignment": {
            "step_aligned": False,
            "goal_complete": False,
            "confidence": "medium",
            "summary": question[:1000],
            "answered_goal": "",
            "missing_or_mismatch": [question[:500]],
            "recommended_action": "ask_user",
        },
    }


def _terminate_process(process: subprocess.Popen[str]) -> tuple[str, str]:
    process.terminate()
    try:
        stdout, stderr = process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
    return stdout or "", stderr or ""


def _soft_stop_seconds(estimated_seconds: int, max_runtime: int) -> int | None:
    if estimated_seconds <= 0:
        return None
    soft_stop = max(COMPUTE_SOFT_STOP_MIN_SECONDS, estimated_seconds * 4)
    soft_stop = max(soft_stop, int(max_runtime * 0.75))
    if soft_stop >= max_runtime:
        return None
    return soft_stop


def _safe_compile_flags(flags: Any) -> list[str]:
    if not isinstance(flags, list):
        return []
    allowed = {"-fopenmp", "-pthread", "-lm"}
    return [str(flag) for flag in flags if str(flag) in allowed]


def _normalise_review(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("review must be an object")
    approved = _as_bool(raw.get("approved"))
    if approved is None:
        approved = _as_bool(raw.get("pass"))
    if approved is None:
        verdict = str(raw.get("verdict", "")).strip().lower()
        approved = verdict in {"approved", "approve", "pass", "passed", "通过"}
    required_changes = raw.get("required_changes", [])
    if isinstance(required_changes, str):
        required_changes = [required_changes]
    if not isinstance(required_changes, list):
        required_changes = []
    summary = str(raw.get("summary") or raw.get("reason") or ("审查通过" if approved else "审查未通过"))
    rewrite_instruction = str(raw.get("rewrite_instruction") or "")
    if not rewrite_instruction and required_changes:
        rewrite_instruction = "；".join(str(item) for item in required_changes)
    return {
        "approved": bool(approved),
        "summary": summary[:1000],
        "risk_level": str(raw.get("risk_level") or "unknown")[:80],
        "required_changes": [str(item)[:500] for item in required_changes[:12]],
        "rewrite_instruction": rewrite_instruction[:2000],
    }


def _normalise_alignment(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("alignment result must be an object")
    step_aligned = _as_bool(raw.get("step_aligned"))
    if step_aligned is None:
        step_aligned = _as_bool(raw.get("aligned"))
    if step_aligned is None:
        verdict = str(raw.get("verdict", "")).strip().lower()
        step_aligned = verdict in {"aligned", "accept", "accepted", "pass", "passed", "通过", "一致"}
    goal_complete = _as_bool(raw.get("goal_complete"))
    if goal_complete is None:
        goal_complete = _as_bool(raw.get("task_complete"))
    if goal_complete is None:
        goal_complete = bool(step_aligned)
    confidence = str(raw.get("confidence") or "unknown").strip().lower()
    if confidence not in {"high", "medium", "low"}:
        confidence = "low"
    mismatches = raw.get("missing_or_mismatch", [])
    if isinstance(mismatches, str):
        mismatches = [mismatches]
    if not isinstance(mismatches, list):
        mismatches = []
    recommended_action = str(raw.get("recommended_action") or "").strip().lower()
    aliases = {
        "accept_result": "accept",
        "accepted": "accept",
        "rewrite": "rewrite_compute",
        "retry": "rewrite_compute",
        "ask": "ask_user",
        "user": "ask_user",
        "proof": "dispatch_proof",
    }
    recommended_action = aliases.get(recommended_action, recommended_action)
    if recommended_action not in {"accept", "rewrite_compute", "ask_user", "dispatch_proof"}:
        recommended_action = "accept" if step_aligned else "ask_user"
    if not step_aligned and recommended_action == "accept":
        recommended_action = "ask_user"
    return {
        "step_aligned": bool(step_aligned),
        "goal_complete": bool(goal_complete),
        "confidence": confidence,
        "summary": str(raw.get("summary") or raw.get("reason") or "")[:1000],
        "answered_goal": str(raw.get("answered_goal") or "")[:1000],
        "missing_or_mismatch": [str(item)[:500] for item in mismatches[:12]],
        "recommended_action": recommended_action,
    }


def _normalise_continuation_review(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("continuation review must be an object")
    decision = str(raw.get("decision") or "").strip().lower()
    aliases = {
        "rewrite": "pause_rewrite",
        "pause": "pause_rewrite",
        "stop": "stop_timeout_risk",
        "timeout": "stop_timeout_risk",
        "ask": "ask_user",
        "user": "ask_user",
    }
    decision = aliases.get(decision, decision)
    if decision not in {"continue", "pause_rewrite", "ask_user", "stop_timeout_risk"}:
        decision = "continue"
    try:
        next_check_seconds = int(raw.get("next_check_seconds") or COMPUTE_LLM_REVIEW_INTERVAL_SECONDS)
    except (TypeError, ValueError):
        next_check_seconds = COMPUTE_LLM_REVIEW_INTERVAL_SECONDS
    return {
        "decision": decision,
        "reason": str(raw.get("reason") or raw.get("summary") or "")[:1000],
        "rewrite_instruction": str(raw.get("rewrite_instruction") or "")[:2000],
        "question": str(raw.get("question") or "")[:1000],
        "next_check_seconds": max(60, next_check_seconds),
    }


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "yes", "y", "1", "approved", "pass", "passed", "通过"}:
            return True
        if lowered in {"false", "no", "n", "0", "rejected", "fail", "failed", "不通过"}:
            return False
    return None


def _request_defaults(compute_request: dict[str, Any]) -> dict[str, Any]:
    language = str(compute_request.get("language_preference") or "python").strip().lower()
    if language not in {"python", "c"}:
        language = "python"
    try:
        estimated_seconds = max(1, int(compute_request.get("estimated_seconds") or 1))
    except (TypeError, ValueError):
        estimated_seconds = 1
    try:
        max_runtime_seconds = int(compute_request.get("max_runtime_seconds") or 30)
    except (TypeError, ValueError):
        max_runtime_seconds = 30
    return {
        "step_id": compute_request.get("step_id") or "1",
        "language": language,
        "title": compute_request.get("title") or "计算任务",
        "explanation": compute_request.get("goal") or compute_request.get("expected_output") or "根据计算请求生成的任务",
        "estimated_seconds": estimated_seconds,
        "max_runtime_seconds": max_runtime_seconds,
        "allow_long_runtime": bool(compute_request.get("allow_long_runtime") or compute_request.get("long_runtime_confirmed")),
        "long_runtime_reason": compute_request.get("long_runtime_reason") or compute_request.get("confirmation_reason") or "",
        "code": "",
    }


def _normalise_compute_task(original_task: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(candidate, dict):
        raise ValueError("revised task must be an object")
    revised = copy.deepcopy(original_task)
    for key in (
        "step_id",
        "language",
        "title",
        "explanation",
        "estimated_seconds",
        "max_runtime_seconds",
        "allow_long_runtime",
        "long_runtime_confirmed",
        "long_runtime_reason",
        "confirmation_reason",
        "compile_flags",
        "code",
    ):
        value = candidate.get(key)
        if value is not None and value != "":
            revised[key] = value
    language = str(revised.get("language", "python")).lower()
    if language not in {"python", "c"}:
        raise ValueError(f"unsupported language: {language}")
    revised["language"] = language
    try:
        revised["estimated_seconds"] = max(1, int(revised.get("estimated_seconds") or 1))
        revised["max_runtime_seconds"] = int(revised.get("max_runtime_seconds") or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("runtime fields must be integers") from exc
    if revised["max_runtime_seconds"] <= 0:
        raise ValueError("max_runtime_seconds must be positive")
    if language == "c":
        revised["compile_flags"] = _safe_compile_flags(revised.get("compile_flags", []))
    else:
        revised.pop("compile_flags", None)
    code = str(revised.get("code", ""))
    if not code.strip():
        raise ValueError("code is empty")
    revised["code"] = code
    revised["code_preview"] = code[:1200]
    revised["step_id"] = revised.get("step_id") or original_task.get("step_id", "1")
    revised["title"] = revised.get("title") or original_task.get("title", "计算任务")
    revised["explanation"] = revised.get("explanation") or original_task.get("explanation", "按审查意见重写后的计算任务")
    return revised


def _walsh_sanity_fallback_task(compute_request: dict[str, Any], error: str) -> dict[str, Any] | None:
    text = "\n".join(str(compute_request.get(key) or "") for key in ("title", "goal", "context", "expected_output")).lower()
    if not any(marker in text for marker in ("walsh", "非线性", "nonlinearity", "parseval")):
        return None
    code = r'''
import itertools
import json
import math
import random


def parity(x):
    return x.bit_count() & 1


def dot(a, x):
    return parity(a & x)


def radical_value(n, m):
    return 3 * (2 ** n) - 2 - (2 * (2 ** n - 1) * (2 ** (n - 1) - 1)) / (2 ** m - 1)


def walsh_max_abs(table, n, m):
    max_abs = 0
    for b in range(1, 2 ** m):
        for a in range(2 ** n):
            total = 0
            for x, fx in enumerate(table):
                exponent = dot(a, x) ^ dot(b, fx)
                total += -1 if exponent else 1
            max_abs = max(max_abs, abs(total))
    return max_abs


def table_iterator(n, m, limit):
    domain = 2 ** n
    codomain = 2 ** m
    total = codomain ** domain
    if total <= limit:
        for table in itertools.product(range(codomain), repeat=domain):
            yield "exhaustive", table
        return
    rng = random.Random(20260513 + 31 * n + m)
    for _ in range(limit):
        yield "sample", tuple(rng.randrange(codomain) for _ in range(domain))


def check_pair(n, m):
    rad = radical_value(n, m)
    upper_bound = None if rad < 0 else (2 ** (n - 1)) - 0.5 * math.sqrt(rad)
    limit = 1024 if n <= 2 else 128
    checked = 0
    mode = "none"
    max_observed_nl = None
    min_observed_m = None
    witness = None
    violation = None
    for mode, table in table_iterator(n, m, limit):
        checked += 1
        max_walsh = walsh_max_abs(table, n, m)
        nl = (2 ** (n - 1)) - max_walsh / 2
        if max_observed_nl is None or nl > max_observed_nl:
            max_observed_nl = nl
            witness = list(table)
        if min_observed_m is None or max_walsh < min_observed_m:
            min_observed_m = max_walsh
        if upper_bound is not None and nl > upper_bound + 1e-9:
            violation = {
                "table": list(table),
                "nonlinearity": nl,
                "max_walsh_abs": max_walsh,
                "upper_bound": upper_bound,
                "gap": nl - upper_bound,
            }
            break
    return {
        "n": n,
        "m": m,
        "radical": rad,
        "radical_nonnegative": rad >= 0,
        "upper_bound": upper_bound,
        "mode": mode,
        "checked_functions": checked,
        "violation_found": violation is not None,
        "violation": violation,
        "max_observed_nonlinearity": max_observed_nl,
        "min_observed_max_walsh_abs": min_observed_m,
        "witness_for_max_observed_nonlinearity": witness,
    }


def main():
    pairs = []
    for n in range(1, 4):
        for m in sorted({max(1, n - 1), n, n + 1}):
            pairs.append((n, m))
    results = [check_pair(n, m) for n, m in pairs]
    violations = [item for item in results if item["violation_found"]]
    negative_radicals = [item for item in results if not item["radical_nonnegative"]]
    print(json.dumps({
        "task": "walsh_nonlinearity_bound_sanity_check",
        "normalization": "nl(F)=2^(n-1)-max_{a,b!=0}|W_F(a,b)|/2",
        "checked_parameter_pairs": pairs,
        "results": results,
        "violation_found": bool(violations),
        "violations": violations,
        "negative_radical_cases": negative_radicals,
        "conclusion": (
            "counterexample_or_domain_issue_found"
            if violations or negative_radicals
            else "no small counterexample found; this is only a sanity check, not a proof"
        ),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
'''.strip()
    return {
        "step_id": str(compute_request.get("step_id") or "1"),
        "language": "python",
        "title": str(compute_request.get("title") or "Walsh 非线性度上界健全性检查"),
        "explanation": (
            "LLM 生成计算任务失败，已使用本地通用 Walsh/非线性度健全性检查模板。"
            f" 原始错误：{error}"
        )[:1000],
        "estimated_seconds": max(1, int(compute_request.get("estimated_seconds") or 10)),
        "max_runtime_seconds": min(max(1, int(compute_request.get("max_runtime_seconds") or 120)), 120),
        "compile_flags": [],
        "code": code,
    }
