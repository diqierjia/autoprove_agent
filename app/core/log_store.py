from __future__ import annotations

import copy
import json
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .paths import DATA_DIR, LOG_PATH


SENSITIVE_KEYS = ("api_key", "authorization", "secret", "token", "password")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return f"{prefix}_{stamp}_{uuid.uuid4().hex[:8]}"


def default_log() -> dict[str, Any]:
    session_id = new_id("session")
    now = utc_now()
    return {
        "schema_version": "0.1.0",
        "created_at": now,
        "updated_at": now,
        "mainline": {
            "session_id": session_id,
            "current_goal": "",
            "current_plan_version": None,
            "current_branch": "branch_main",
            "current_step": None,
            "current_blocker": "等待输入项目目标",
            "overall_status": "未开始",
            "waiting_user_intervention": False,
            "needs_replan": False,
            "active_task_ids": [],
        },
        "plans": [],
        "branch_nodes": [],
        "actions": [],
        "agent_results": [],
        "user_interactions": [],
    }


class GlobalLogStore:
    """Single JSON-file source of truth with atomic writes."""

    def __init__(self, path: Path = LOG_PATH) -> None:
        self.path = path
        self._lock = threading.RLock()
        self.ensure_exists()

    def ensure_exists(self) -> None:
        with self._lock:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            if not self.path.exists():
                self._write_unlocked(default_log())

    def read(self) -> dict[str, Any]:
        with self._lock:
            self.ensure_exists()
            with self.path.open("r", encoding="utf-8") as handle:
                return json.load(handle)

    def write(self, data: dict[str, Any]) -> None:
        with self._lock:
            data["updated_at"] = utc_now()
            self._truncate_if_needed(data)
            self._write_unlocked(data)

    @staticmethod
    def _truncate_if_needed(data: dict[str, Any], max_actions: int = 200) -> None:
        """截断过长的 actions 列表，防止 JSON 文件无限膨胀。"""
        actions = data.get("actions", [])
        if len(actions) > max_actions:
            overflow = len(actions) - max_actions
            data["archived_action_count"] = data.get("archived_action_count", 0) + overflow
            data["actions"] = actions[-max_actions:]

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_path, self.path)

    def mutate(self, fn):
        with self._lock:
            data = self.read()
            result = fn(data)
            self.write(data)
            return result

    def update_mainline(self, **updates: Any) -> dict[str, Any]:
        def op(data: dict[str, Any]) -> dict[str, Any]:
            data["mainline"].update(updates)
            return copy.deepcopy(data["mainline"])

        return self.mutate(op)

    def append_action(
        self,
        action_type: str,
        payload: dict[str, Any],
        *,
        reason: str,
        plan_version: str | None = None,
        branch_id: str | None = None,
        step_id: str | None = None,
        input_summary: str = "",
        result_summary: str = "",
    ) -> dict[str, Any]:
        def op(data: dict[str, Any]) -> dict[str, Any]:
            action = {
                "action_id": new_id("action"),
                "action_type": action_type,
                "plan_version": plan_version or data["mainline"].get("current_plan_version"),
                "branch_id": branch_id or data["mainline"].get("current_branch"),
                "step_id": step_id or data["mainline"].get("current_step"),
                "reason": reason,
                "input_summary": input_summary,
                "result_summary": result_summary,
                "payload": payload,
                "timestamp": utc_now(),
            }
            data["actions"].append(action)
            return copy.deepcopy(action)

        return self.mutate(op)

    def append_plan(self, plan: dict[str, Any], *, change_reason: str) -> dict[str, Any]:
        def op(data: dict[str, Any]) -> dict[str, Any]:
            next_plan = copy.deepcopy(plan)
            version = next_plan.get("计划版本") or f"plan_v{len(data['plans']) + 1}"
            next_plan["计划版本"] = version
            next_plan["创建时间"] = utc_now()
            next_plan["计划变更原因"] = change_reason
            data["plans"].append(next_plan)
            data["mainline"].update(
                {
                    "current_goal": next_plan.get("当前总目标", data["mainline"].get("current_goal")),
                    "current_plan_version": version,
                    "current_step": next_plan.get("执行步骤", [{}])[0].get("步骤编号"),
                    "current_blocker": next_plan.get("当前卡点"),
                    "overall_status": "规划完成",
                    "waiting_user_intervention": False,
                    "needs_replan": False,
                }
            )
            return copy.deepcopy(next_plan)

        return self.mutate(op)

    def append_branch_node(
        self,
        *,
        branch_id: str,
        parent_node_id: str | None,
        rollback_from_node_id: str | None,
        plan_version: str | None,
        step_id: str | None,
        status: str,
        summary: str,
        goal: str,
        action_summary: str,
        labels: list[str] | None = None,
    ) -> dict[str, Any]:
        def op(data: dict[str, Any]) -> dict[str, Any]:
            node = {
                "node_id": new_id("node"),
                "branch_id": branch_id,
                "parent_node_id": parent_node_id,
                "rollback_from_node_id": rollback_from_node_id,
                "plan_version": plan_version or data["mainline"].get("current_plan_version"),
                "step_id": step_id,
                "status": status,
                "summary": summary,
                "goal": goal,
                "action_summary": action_summary,
                "labels": labels or [],
                "timestamp": utc_now(),
            }
            data["branch_nodes"].append(node)
            return copy.deepcopy(node)

        return self.mutate(op)

    def append_agent_result(self, result: dict[str, Any]) -> dict[str, Any]:
        def op(data: dict[str, Any]) -> dict[str, Any]:
            item = copy.deepcopy(result)
            item.setdefault("result_id", new_id("result"))
            item.setdefault("timestamp", utc_now())
            item.setdefault("accepted", False)
            item.setdefault("written_to_log", False)
            data["agent_results"].append(item)
            return copy.deepcopy(item)

        return self.mutate(op)

    def replace_agent_result(self, result_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        def op(data: dict[str, Any]) -> dict[str, Any] | None:
            for item in data["agent_results"]:
                if item.get("result_id") == result_id:
                    item.update(copy.deepcopy(updates))
                    item["updated_at"] = utc_now()
                    return copy.deepcopy(item)
            return None

        return self.mutate(op)

    def append_user_interaction(
        self,
        raw_input: str,
        *,
        source_plan_version: str | None = None,
        intent_location: str = "blackboard",
        classification: str | None = None,
        processed: bool = False,
        effective: bool = False,
    ) -> dict[str, Any]:
        def op(data: dict[str, Any]) -> dict[str, Any]:
            item = {
                "request_id": new_id("user_req"),
                "raw_input": raw_input,
                "source_plan_version": source_plan_version or data["mainline"].get("current_plan_version"),
                "intent_location": intent_location,
                "classification": classification,
                "processed": processed,
                "main_llm整理结果": None,
                "effective": effective,
                "timestamp": utc_now(),
            }
            data["user_interactions"].append(item)
            return copy.deepcopy(item)

        return self.mutate(op)

    def mark_user_interaction_processed(
        self, request_id: str, *, classification: str, summary: str, effective: bool
    ) -> dict[str, Any] | None:
        def op(data: dict[str, Any]) -> dict[str, Any] | None:
            for item in data["user_interactions"]:
                if item.get("request_id") == request_id:
                    item.update(
                        {
                            "classification": classification,
                            "processed": True,
                            "main_llm整理结果": summary,
                            "effective": effective,
                            "updated_at": utc_now(),
                        }
                    )
                    return copy.deepcopy(item)
            return None

        return self.mutate(op)


def redact(data: Any) -> Any:
    if isinstance(data, dict):
        clean: dict[str, Any] = {}
        for key, value in data.items():
            if any(marker in key.lower() for marker in SENSITIVE_KEYS):
                clean[key] = "[REDACTED]"
            else:
                clean[key] = redact(value)
        return clean
    if isinstance(data, list):
        return [redact(item) for item in data]
    if isinstance(data, str) and len(data) > 64 and ("sk-" in data or "Bearer " in data):
        return "[REDACTED]"
    return data
