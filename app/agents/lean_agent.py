from __future__ import annotations

import os
import json
import re
import subprocess
from pathlib import Path
from typing import Any

from app.core.llm_client import _extract_json_object
from app.core.log_store import new_id, utc_now
from app.core.paths import LEAN_TASK_DIR, LEAN_WORKSPACE


UNKNOWN_IDENTIFIER_RE = re.compile(r"unknown (constant|identifier)|unexpected token|invalid syntax", re.IGNORECASE)
TYPE_MISMATCH_RE = re.compile(r"type mismatch|application type mismatch|failed to synthesize", re.IGNORECASE)
TACTIC_FAILED_RE = re.compile(r"tactic .*failed|unsolved goals|no goals to be solved", re.IGNORECASE)
IMPORT_REPLACEMENTS = {
    "Mathlib": [
        "Mathlib.Data.ZMod.Basic",
        "Mathlib.Data.Finset.Basic",
        "Mathlib.Algebra.BigOperators.Group.Finset.Basic",
        "Mathlib.Tactic",
    ],
    "Mathlib.Algebra.BigOperators.Basic": ["Mathlib.Algebra.BigOperators.Group.Finset.Basic"],
    "Mathlib.Algebra.BigOperators.Group.Finset": ["Mathlib.Algebra.BigOperators.Group.Finset.Basic"],
    "Mathlib.Data.Rat.Basic": ["Mathlib.Data.Rat.Lemmas"],
    "Mathlib.Data.Rat.Order": ["Mathlib.Data.Rat.Lemmas"],
    "Mathlib.Data.Rat.Cast": ["Mathlib.Data.Rat.Cast.Defs"],
}


class LeanAgent:
    def __init__(self, workspace: Path = LEAN_WORKSPACE) -> None:
        self.workspace = workspace
        self.task_dir = LEAN_TASK_DIR

    def ensure_workspace(self) -> None:
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.task_dir.mkdir(parents=True, exist_ok=True)

    def render_task(self, task: dict[str, Any]) -> tuple[Path, str]:
        self.ensure_workspace()
        theorem_name = _safe_theorem_name(task.get("theorem_name") or new_id("theorem"))
        imports = _normalise_imports(task.get("imports") or ["Mathlib.Data.Nat.Basic"])
        namespace = task.get("namespace", "CryptoAutoProver.Tasks")
        parameters = task.get("parameters", "").strip()
        statement = task.get("statement", "True").strip()
        by_block = task.get("by_block", "trivial").strip()
        if not by_block:
            by_block = "trivial"

        import_block = "\n".join(f"import {item}" for item in imports)
        indented_by = "\n".join(f"  {line}" if line.strip() else "" for line in by_block.splitlines())
        theorem_header = f"theorem {theorem_name}"
        if parameters:
            theorem_header += f" {parameters}"
        theorem_header += f" : {statement} := by"
        content = f"{import_block}\n\nnamespace {namespace}\n\n{theorem_header}\n{indented_by}\n\nend {namespace}\n"
        file_path = self.task_dir / f"{theorem_name}.lean"
        file_path.write_text(content, encoding="utf-8")
        return file_path, content

    def translate_natural_step(self, task: dict[str, Any], *, llm: Any, timeout: int = 150) -> dict[str, Any]:
        if not llm or not llm.available():
            return {"ok": False, "error": "API_KEY 不可用，无法让 Lean 转化 LLM 生成 Lean4 任务"}

        result = llm.chat(
            [
                {
                    "role": "system",
                    "content": (
                        "You are the Lean translation LLM inside CryptoAutoProver's LeanAgent. "
                        "You receive one natural-language proof step from the mathematical reasoning agent. "
                        "Translate only this single step into a Lean4 theorem task for the sandbox. "
                        "Return exactly one JSON object with lean_task. Do not include markdown. "
                        "Use Mathlib-compatible Lean4. Prefer small, checkable statements over broad research theorems. "
                        "Do not use the umbrella import Mathlib; choose narrow Mathlib imports needed by the theorem. "
                        "Avoid heavy tactics such as norm_num, omega, aesop, ring_nf, linarith, and native_decide unless essential. "
                        "Prefer tiny lemmas that compile with exact, intro, apply, rw, simp, constructor, cases, or trivial. "
                        "For Finset sums, prefer explicit forms like s.sum (fun x => ...) over binder notation ∑ x in s, ... . "
                        "Do not use obsolete theorem names such as Finset.filter_insert_of_pos or Finset.filter_insert_of_neg; "
                        "use simp [Finset.filter_insert, h] or direct Finset.filter_insert rewrites instead. "
                        "If the step mentions full definitions, maxima, square roots, Parseval, Walsh transforms, or nonlinearity, "
                        "do not formalize the full step at once; extract one narrow algebra/order/list identity that supports it. "
                        "If the natural-language step is too broad to formalize as one theorem, create the narrowest "
                        "faithful theorem for the stated step and explain the limitation in notes."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "natural_language_step": {
                                "step_id": task.get("step_id"),
                                "title": task.get("title"),
                                "goal": task.get("goal"),
                                "context": task.get("context"),
                                "content": task.get("content"),
                            },
                            "existing_formal_fields": {
                                "imports": task.get("imports"),
                                "namespace": task.get("namespace"),
                                "parameters": task.get("parameters"),
                                "statement": task.get("statement"),
                                "by_block": task.get("by_block"),
                            },
                            "requirements": [
                                "Preserve natural_language_step.step_id.",
                                "Return theorem_name, imports, namespace, parameters, statement, by_block.",
                                "statement must be a non-empty Lean proposition.",
                                "by_block must be Lean code after ':= by' and must not include the words 'theorem' or ':= by'.",
                                "Do not use sorry, admit, axiom, unsafe, or placeholder proofs.",
                                "Avoid imports that are not present in current Mathlib releases, such as Mathlib.Data.Rat.Basic.",
                                "Avoid notation that needs broad imports when a simple expression works.",
                                "Do not change the fixed template responsibilities: imports, namespace, theorem header, and by_block are separate fields.",
                                "If the whole user theorem is too large for one Lean theorem, formalize the current single proof step and put the mismatch risk in notes.",
                            ],
                            "output_contract": {
                                "lean_task": {
                                    "step_id": "string",
                                    "theorem_name": "Lean identifier",
                                    "imports": ["Mathlib import names"],
                                    "namespace": "Lean namespace",
                                    "parameters": "optional Lean binders, e.g. (n : Nat)",
                                    "statement": "Lean proposition",
                                    "by_block": "Lean tactic/proof body after := by",
                                    "notes": "optional short explanation",
                                }
                            },
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            temperature=0.1,
            timeout=timeout,
        )
        if not result.get("ok"):
            return {"ok": False, "error": f"Lean 转化 LLM 调用失败：{result.get('error', 'unknown error')}"}
        try:
            raw = json.loads(_extract_json_object(result.get("content", "")))
            candidate = raw.get("lean_task", raw.get("proof_task", raw))
            lean_task = _normalise_lean_task(task, candidate)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return {"ok": False, "error": f"Lean 转化 LLM 返回不可用：{exc}"}
        return {"ok": True, "task": lean_task, "model": result.get("model")}

    def verify(self, task: dict[str, Any], *, max_runtime_seconds: int = 60, llm: Any | None = None) -> dict[str, Any]:
        original_task = dict(task)
        translation: dict[str, Any] | None = None
        statement = str(task.get("statement") or "").strip()
        if not statement:
            translated = self.translate_natural_step(task, llm=llm) if llm else {"ok": False, "error": "Lean 转化 LLM 未提供"}
            if not translated.get("ok"):
                now = utc_now()
                return {
                    "source_module": "数学证明 Agent",
                    "status": "failed",
                    "labels": ["Lean4 未通过", "Lean 转化失败"],
                    "accepted": False,
                    "written_to_log": False,
                    "task": _public_task(task),
                    "natural_language_task": _public_task(original_task),
                    "lean_file": "",
                    "stdout": "",
                    "stderr": translated.get("error", "Lean 转化失败"),
                    "error_class": "lean_translation_failed",
                    "target_aligned": False,
                    "runtime": {
                        "started_at": now,
                        "finished_at": now,
                        "max_runtime_seconds": max_runtime_seconds,
                    },
                    "summary": "Lean 转化 LLM 未能把自然语言证明步转成可编译 Lean4 任务",
                }
            task = translated["task"]
            translation = {
                "status": "success",
                "model": translated.get("model"),
                "notes": task.get("notes", ""),
                "source_task": _public_task(original_task),
            }
            statement = str(task.get("statement") or "").strip()
        if not statement:
            return {
                "source_module": "数学证明 Agent",
                "status": "failed",
                "labels": ["Lean4 未通过", "任务不完整"],
                "accepted": False,
                "written_to_log": False,
                "task": _public_task(task),
                "lean_file": "",
                "stdout": "",
                "stderr": "proof_task.statement is empty; refusing to compile a placeholder theorem.",
                "error_class": "invalid_proof_task",
                "target_aligned": False,
                "translation": translation,
                "runtime": {
                    "started_at": utc_now(),
                    "finished_at": utc_now(),
                    "max_runtime_seconds": max_runtime_seconds,
                },
                "summary": "Lean 证明任务缺少可编译的 theorem statement，未执行占位证明",
            }
        file_path, content = self.render_task(task)
        started_at = utc_now()
        command = ["lake", "env", "lean", str(file_path.relative_to(self.workspace))]
        env = os.environ.copy()
        env.setdefault("ELAN_HOME", os.environ.get("ELAN_HOME", str(Path.home() / ".elan")))
        env.setdefault("USERPROFILE", str(Path.home()))
        env.setdefault("HOME", str(Path.home()))
        try:
            completed = subprocess.run(
                command,
                cwd=self.workspace,
                env=env,
                text=True,
                capture_output=True,
                timeout=max_runtime_seconds,
            )
            combined = (completed.stdout + "\n" + completed.stderr).strip()
            if completed.returncode == 0:
                aligned = _target_aligned(content, task)
                return {
                    "source_module": "数学证明 Agent",
                    "status": "success" if aligned else "target_mismatch",
                    "labels": ["Lean4 已验证", "证明完成"] if aligned else ["Lean4 未通过"],
                    "accepted": bool(aligned),
                    "written_to_log": bool(aligned),
                    "task": _public_task(task),
                    "natural_language_task": _public_task(original_task),
                    "lean_file": str(file_path),
                    "stdout": completed.stdout[-2000:],
                    "stderr": completed.stderr[-2000:],
                    "error_class": None,
                    "target_aligned": aligned,
                    "translation": translation,
                    "runtime": {
                        "started_at": started_at,
                        "finished_at": utc_now(),
                        "max_runtime_seconds": max_runtime_seconds,
                    },
                    "summary": "Lean 编译成功且目标一致" if aligned else "Lean 编译成功但目标一致性检查失败",
                }
            error_class = classify_error(combined)
            return {
                "source_module": "数学证明 Agent",
                "status": "failed",
                "labels": ["Lean4 未通过"],
                "accepted": False,
                "written_to_log": False,
                "task": _public_task(task),
                "natural_language_task": _public_task(original_task),
                "lean_file": str(file_path),
                "stdout": completed.stdout[-2000:],
                "stderr": completed.stderr[-4000:],
                "error_class": error_class,
                "target_aligned": False,
                "translation": translation,
                "runtime": {
                    "started_at": started_at,
                    "finished_at": utc_now(),
                    "max_runtime_seconds": max_runtime_seconds,
                },
                "summary": f"Lean 编译失败：{error_class}",
            }
        except subprocess.TimeoutExpired as exc:
            return {
                "source_module": "数学证明 Agent",
                "status": "timeout",
                "labels": ["Lean4 未通过", "计算超时"],
                "accepted": False,
                "written_to_log": False,
                "task": _public_task(task),
                "natural_language_task": _public_task(original_task),
                "lean_file": str(file_path),
                "stdout": (exc.stdout or "")[-2000:] if isinstance(exc.stdout, str) else "",
                "stderr": (exc.stderr or "")[-2000:] if isinstance(exc.stderr, str) else "",
                "error_class": "timeout",
                "target_aligned": False,
                "translation": translation,
                "runtime": {
                    "started_at": started_at,
                    "finished_at": utc_now(),
                    "max_runtime_seconds": max_runtime_seconds,
                },
                "summary": "Lean 编译超时",
            }


def classify_error(output: str) -> str:
    if UNKNOWN_IDENTIFIER_RE.search(output):
        return "Error 1: 语法/标识符错误"
    if TYPE_MISMATCH_RE.search(output):
        return "Error 3: 灰色类型错误"
    if TACTIC_FAILED_RE.search(output):
        return "Error 2: 逻辑/策略失败"
    return "Error 2: 逻辑或环境错误"


def _target_aligned(content: str, task: dict[str, Any]) -> bool:
    theorem_name = _safe_theorem_name(task.get("theorem_name") or "")
    statement = task.get("statement", "").strip()
    return bool(theorem_name and theorem_name in content and statement and statement in content)


def _safe_theorem_name(name: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_']", "_", name)
    if not clean or not re.match(r"[A-Za-z_]", clean):
        clean = f"theorem_{clean}"
    return clean


def _normalise_lean_task(original: dict[str, Any], candidate: Any) -> dict[str, Any]:
    if not isinstance(candidate, dict):
        raise ValueError("lean_task must be an object")
    statement = str(candidate.get("statement") or "").strip()
    by_block = str(candidate.get("by_block") or "").strip()
    theorem_name = _safe_theorem_name(str(candidate.get("theorem_name") or original.get("theorem_name") or original.get("title") or new_id("theorem")))
    imports = candidate.get("imports") or original.get("imports") or ["Mathlib.Data.Nat.Basic"]
    if isinstance(imports, str):
        imports = [imports]
    if not isinstance(imports, list) or any(not str(item).strip() for item in imports):
        raise ValueError("lean_task.imports must be a non-empty list or string")
    imports = _normalise_imports(imports)
    if not statement:
        raise ValueError("lean_task.statement must be non-empty")
    if not by_block:
        raise ValueError("lean_task.by_block must be non-empty")
    forbidden = ["sorry", "admit", "axiom ", "unsafe "]
    lowered = by_block.lower()
    if any(token in lowered for token in forbidden):
        raise ValueError("lean_task.by_block contains a forbidden placeholder or unsafe construct")
    return {
        **original,
        "step_id": candidate.get("step_id") or original.get("step_id"),
        "title": candidate.get("title") or original.get("title"),
        "goal": original.get("goal"),
        "context": original.get("context"),
        "theorem_name": theorem_name,
        "imports": imports,
        "namespace": str(candidate.get("namespace") or original.get("namespace") or "CryptoAutoProver.Tasks").strip(),
        "parameters": str(candidate.get("parameters") or original.get("parameters") or "").strip(),
        "statement": statement,
        "by_block": by_block,
        "notes": str(candidate.get("notes") or "")[:1000],
    }


def _public_task(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "step_id": task.get("step_id"),
        "title": task.get("title") or task.get("theorem") or task.get("theorem_name"),
        "goal": task.get("goal"),
        "context": task.get("context"),
        "content": task.get("content"),
        "theorem_name": task.get("theorem_name"),
        "imports": task.get("imports", ["Mathlib.Data.Nat.Basic"]),
        "namespace": task.get("namespace", "CryptoAutoProver.Tasks"),
        "parameters": task.get("parameters", ""),
        "statement": task.get("statement", ""),
        "by_block": task.get("by_block", ""),
        "notes": task.get("notes", ""),
        "max_runtime_seconds": task.get("max_runtime_seconds", 60),
    }


def _normalise_imports(imports: list[Any]) -> list[str]:
    normalised: list[str] = []
    seen: set[str] = set()
    for item in imports:
        name = str(item).strip()
        if not name:
            continue
        replacements = IMPORT_REPLACEMENTS.get(name, [name])
        if isinstance(replacements, str):
            replacements = [replacements]
        for replacement in replacements:
            import_name = str(replacement).strip()
            if not import_name or import_name in seen:
                continue
            seen.add(import_name)
            normalised.append(import_name)
    return normalised or ["Mathlib.Data.Nat.Basic"]
