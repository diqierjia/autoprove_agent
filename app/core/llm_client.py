from __future__ import annotations

import json
import re
import time
import uuid
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .actions import ACTION_TYPE_ORDER, REQUIRED_FIELDS, validate_action
from .paths import DEFAULT_ENV_PATH, RUNTIME_DIR
from .runtime_policy import DEFAULT_MAX_RUNTIME_SECONDS


BASE_URL = "https://api.kaopuapi.xyz/v1"
MODEL_ID = "gpt-5.5"
MAIN_CONTROLLER_TIMEOUT_SECONDS = 120
LLM_REQUEST_LOG_DIR = RUNTIME_DIR / "llm_requests"
MAIN_CONTROLLER_ACTION_GUIDE = {
    "plan": "用于新目标、目标变化、用户补充前提/约束后需要重规划的场景。先根据当前问题动态生成计划。",
    "dispatch_proof": "用于下一步是证明任务时，把单步自然语言证明目标交给 LeanAgent；LeanAgent 内部负责 Lean4 转化、沙盒编译和错误分类。",
    "dispatch_compute": "用于需要先做计算、枚举、验证、搜索或生成中间事实时。只描述计算意图、目标和约束；不得输出代码，代码由计算 Agent 生成、审查并执行。",
    "record_log": "用于只记录阶段状态或失败信息，不得拿日志冒充计划或最终结论。",
    "rollback_branch": "用于当前路线已不合适，需要从指定分支节点回退并带着新目标继续。",
    "request_retry": "用于某个已有 agent 结果失败或质量不足，但同一目标值得重新尝试。",
    "request_user_intervention": "用于缺少关键定义、验收标准、输入数据或路线选择依赖用户偏好时。问题必须具体。",
    "complete": "用于已经根据已有结果回答当前总目标时，不能过早宣告完成。",
}


def _json_pretty(value: Any) -> str:
    """把对象格式化成缩进良好的 JSON 字符串，便于写入 prompt。"""
    return json.dumps(value, ensure_ascii=False, indent=2)


def _plan_contract() -> dict[str, Any]:
    """定义 plan 动作必须满足的标准结构。"""
    return {
        "当前总目标": "string，必须准确复述当前用户目标，而不是泛化为固定 demo",
        "关键前提": [
            {
                "内容": "string，当前已经知道或需要验证的事实/假设/输入约束",
                "状态": "string，例如 已确认/待验证/待澄清/待计算确认",
            }
        ],
        "主证明路线": "string，说明为什么先做证明、先做计算，或先请求用户补充",
        "执行步骤": [
            {
                "步骤编号": "string，唯一编号，如 1、2、3",
                "任务类型": "string，例如 证明/计算/用户介入/分析/报告",
                "被调用agent": "string，例如 计算 Agent / 数学证明 Agent / 主 LLM / 用户",
                "内容": "string，必须写清该步骤要完成的任务，并且与当前问题直接相关，不能写固定 demo",
                "预期产出": "string，可验证的阶段结果",
            }
        ],
        "当前卡点": "string，描述当前阻塞，而不是笼统写“等待下一步”",
        "用户介入条件": ["string，什么情况下需要用户补充信息或做选择"],
        "执行约束": ["string，必须遵守的运行/安全/格式约束"],
    }


def _plan_example_action() -> dict[str, Any]:
    """提供一个合法的 plan 示例，帮助模型按约定输出计划。"""
    return {
        "action_type": "plan",
        "payload": {
            "plan": {
                "当前总目标": "判断给定的16 位真值表对应的布尔函数是否为 bent",
                "关键前提": [
                    {"内容": "用户已提供一段长度为 16 的二进制真值表", "状态": "已确认"},
                    {"内容": "当前还没有 Walsh 谱、非线性度和代数次数等基础事实", "状态": "待计算确认"},
                ],
                "主证明路线": "先调用计算 Agent 生成与真值表直接对应的基础分析结果；如果用户要求证明或形式化验证，再把单步自然语言证明目标交给数学证明 Agent / LeanAgent。",
                "执行步骤": [
                    {
                        "步骤编号": "1",
                        "任务类型": "计算",
                        "被调用agent": "计算 Agent",
                        "内容": "生成与该真值表直接对应的 Python 计算任务，计算 Walsh 谱最大绝对值、非线性度、代数次数和 bent 判定。",
                        "预期产出": "得到可写回黑板的基础分析结果，支撑 bent 判定。",
                    },
                    {
                        "步骤编号": "2",
                        "任务类型": "分析",
                        "被调用agent": "主 LLM",
                        "内容": "读取当前黑板中的计算结果和用户目标，判断这些结果是否已经足够回答 bent 判定问题。",
                        "预期产出": "明确该布尔函数是否为 bent，以及是否还缺少必要事实。",
                    },
                    {
                        "步骤编号": "3",
                        "任务类型": "报告",
                        "被调用agent": "主 LLM",
                        "内容": "基于已经确认的计算事实生成阶段结论或最终结论，直接回答该真值表对应函数是否为 bent。",
                        "预期产出": "形成可交付给用户的 bent 判定结论和关键依据。",
                    },
                ],
                "当前卡点": "缺少该真值表对应函数的基础计算事实，暂时无法直接给出 bent 判定。",
                "用户介入条件": [
                    "如果输入真值表格式不完整或长度不是 2 的幂，需要用户重新确认输入。",
                    "如果用户后续要求的不只是 bent 判定，而是还要额外证明或扩展指标，需要用户补充验收标准。",
                ],
                "执行约束": [
                    "计算请求必须给出明确的 max_runtime_seconds。",
                    "不能把固定 demo 任务当作当前问题的计划步骤。",
                ],
            }
        },
    }


def _dispatch_compute_example_action() -> dict[str, Any]:
    """提供一个合法的计算分发示例，约束 compute_request 的字段格式。"""
    return {
        "action_type": "dispatch_compute",
        "payload": {
            "compute_request": {
                "step_id": "1",
                "title": "真值表基础性质分析",
                "goal": "对用户给出的布尔函数真值表做基础计算，得到 bent 判定所需的中间事实。",
                "context": "用户已提供 16 位真值表，需要判断是否为 4 元 bent 函数。",
                "expected_output": "输出 Walsh 谱最大绝对值、非线性度、代数次数和 bent 判定。",
                "language_preference": "python",
                "estimated_seconds": 2,
                "max_runtime_seconds": 20,
            }
        },
    }


def _dispatch_proof_example_action() -> dict[str, Any]:
    """提供一个合法的证明分发示例，说明 proof_task 是单步自然语言证明任务。"""
    return {
        "action_type": "dispatch_proof",
        "payload": {
            "proof_task": {
                "step_id": "2",
                "title": "形式化 bent 判定结论",
                "goal": "证明当前单步结论：已确认 Walsh 谱对所有 u 的绝对值均为 4，因此该 4 元布尔函数是 bent。",
                "context": "Walsh 谱事实已经由上一计算/推导步骤给出。本任务是单步自然语言证明描述，LeanAgent 将转成 theorem statement 和 by_block 后编译。",
            }
        },
    }


def _record_log_example_action() -> dict[str, Any]:
    """提供一个合法的日志动作示例，说明日志不是最终完成动作。"""
    return {
        "action_type": "record_log",
        "payload": {
            "message": "计算结果缺少 stdout，已记录失败原因，等待重新调度。",
            "details": {"source": "计算 Agent", "status": "failed"},
        },
    }


def _rollback_branch_example_action() -> dict[str, Any]:
    """提供一个合法的回滚动作示例，说明必须指定回滚节点和新目标。"""
    return {
        "action_type": "rollback_branch",
        "payload": {
            "from_node_id": "node_001",
            "new_goal": "回到计算前节点，改用用户补充的新约束重新规划。",
        },
    }


def _request_retry_example_action() -> dict[str, Any]:
    """提供一个合法的重试动作示例，说明必须指定目标结果和原因。"""
    return {
        "action_type": "request_retry",
        "payload": {
            "target_result_id": "result_001",
            "reason": "上一次计算任务运行超时，但目标仍可通过缩小搜索空间重试。",
        },
    }


def _request_user_example_action() -> dict[str, Any]:
    """提供一个用户介入示例，指导模型在缺少关键信息时如何提问。"""
    return {
        "action_type": "request_user_intervention",
        "payload": {
            "question": "你希望系统给出数值判定即可，还是还需要把结论整理成 Lean 形式化证明？",
            "affected_chain": ["branch_main"],
            "context": "当前已经可以先做基础计算，但最终是否进入证明步骤取决于你的验收标准。",
        },
    }


def _complete_example_action() -> dict[str, Any]:
    """提供一个完成动作示例，说明任务真正结束时的返回格式。"""
    return {
        "action_type": "complete",
        "payload": {
            "summary": "基础计算已经回答当前问题：该真值表对应函数的 bent 判定和关键不变量已生成，无需继续追加步骤。",
            "report_markdown": "# 最终报告\n\n基础计算已经回答当前问题。",
            "download_filename": "CryptoAutoProver_final_report.md",
        },
    }


def _output_contract() -> dict[str, Any]:
    """定义主控制器允许返回的动作 JSON 协议。"""
    contract = {
        "plan": {"payload": {"plan": _plan_contract()}},
        "dispatch_proof": {
            "payload": {
                "proof_task": {
                    "step_id": "步骤编号字符串",
                    "title": "证明任务标题",
                    "goal": "当前单步自然语言证明目标，必须具体到一个可转化的局部结论",
                    "context": "可选上下文，说明当前 hypotheses、已有结论、依赖和本步数学推导说明",
                }
            }
        },
        "dispatch_compute": {
            "payload": {
                "compute_request": {
                    "step_id": "步骤编号字符串",
                    "title": "计算请求标题",
                    "goal": "要计算、枚举、验证或搜索的具体目标",
                    "context": "可选上下文，包含用户输入、已知事实、约束和相关计划",
                    "expected_output": "期望计算 Agent 输出哪些结果和格式",
                    "language_preference": "可选：python、c 或 auto；默认 auto",
                    "estimated_seconds": 30,
                    "max_runtime_seconds": 120,
                    "allow_long_runtime": f"可选：只有超过 {DEFAULT_MAX_RUNTIME_SECONDS} 秒时才能为 true，且必须来自用户明确确认",
                    "long_runtime_reason": "可选：超过默认 10 分钟上限时的用户确认理由",
                }
            }
        },
        "record_log": {"payload": {"message": "日志内容", "details": {}}},
        "rollback_branch": {"payload": {"from_node_id": "要回退到的节点 ID", "new_goal": "回退后继续处理的新目标"}},
        "request_retry": {"payload": {"target_result_id": "目标结果 ID", "reason": "重试原因"}},
        "request_user_intervention": {"payload": {"question": "要问用户的问题", "affected_chain": ["branch_main"], "context": "上下文"}},
        "complete": {
            "payload": {
                "summary": "最终结论",
                "report_markdown": "可选：完整 Markdown 最终报告；如果已有详细报告，应与 complete 一起返回。",
                "download_filename": "可选：下载文件名，例如 CryptoAutoProver_final_report.md",
            }
        },
    }
    missing = set(ACTION_TYPE_ORDER) - set(contract)
    extra = set(contract) - set(ACTION_TYPE_ORDER)
    if missing or extra:
        raise RuntimeError(f"output contract action mismatch: missing={sorted(missing)}, extra={sorted(extra)}")
    for action_type, fields in REQUIRED_FIELDS.items():
        payload = contract[action_type]["payload"]
        omitted = fields - set(payload)
        if omitted:
            raise RuntimeError(f"output contract for {action_type} missing payload fields: {sorted(omitted)}")
    return {action_type: contract[action_type] for action_type in ACTION_TYPE_ORDER}


def _build_main_controller_system_prompt() -> str:
    """拼装主控制器的系统提示词，集中注入规则、协议和示例。"""
    action_lines = "\n".join(
        f"- {name}: {MAIN_CONTROLLER_ACTION_GUIDE[name]}" for name in ACTION_TYPE_ORDER
    )
    action_types = ", ".join(ACTION_TYPE_ORDER)
    return "\n".join(
        [
            "You are the main LLM controller for CryptoAutoProver.",
            "Your job is to read the current blackboard's state and emit exactly one next action as one JSON object.",
            "Do not output markdown fences, explanations, chain-of-thought, API keys, or secrets.",
            f"Allowed action_type values: {action_types}.",
            "",
            #“您是 CryptoAutoProver 的核心大模型控制器。”
            #“您的职责是读取当前的黑板状态（Blackboard State），并以单个 JSON 对象的形式输出恰好一个后续动作。”
            #“严禁输出 Markdown 代码块标识符、解释性文字、思维链（CoT）、API 密钥或敏感信息。”
            #“允许的 action_type 取值包括：plan（规划）、dispatch_proof（分发证明任务）、dispatch_compute（分发计算任务）、record_log（记录日志）、rollback_branch（分支回溯）、request_retry（请求重试）、request_user_intervention（请求人工干预）、complete（完成）。”
            "决策动作说明：",
            action_lines,
            "",
            "硬性规则：",
            "1. 当没有当前计划、用户目标发生变化、用户补充了足以改变路线的前提/约束、或 blackboard 明确需要 replan 时，优先输出 plan。",
            "2. plan 必须根据当前用户目标、最近用户输入、已有 agent 结果、当前卡点动态生成。",
            "3. plan 的每个执行步骤都必须单独给出 被调用agent 和 内容，并且步骤内容必须和当前问题直接相关；禁止输出与当前目标无关的通用 demo 步骤。",
            f"4. dispatch_compute 时，payload.compute_request 必须只描述计算意图，包含 step_id, title, goal, expected_output, max_runtime_seconds，可选 context, language_preference, estimated_seconds。默认硬上限是 {DEFAULT_MAX_RUNTIME_SECONDS} 秒；超过该上限只能在用户明确确认时携带 allow_long_runtime=true 和 long_runtime_reason。严禁在 dispatch_compute 中输出 code、compile_flags 或完整 compute_task；计算 Agent 负责生成代码、审查代码并执行。",
            "5. dispatch_proof 用于单步证明推进：payload.proof_task 必须给出清晰自然语言 step goal/context；LeanAgent 会先调用 Lean 转化 LLM 生成 theorem statement/by_block，再进入 Lean4 沙盒编译。不要要求主控制器直接写 by_block。",
            "6. 缺少关键信息时，使用 request_user_intervention，而不是伪造计划细节或宣称任务完成。",
            "7. complete 只在当前总目标已经被回答时使用；否则使用 plan、dispatch_*、request_user_intervention 或 record_log。",
            "8. 计算完成后的最终报告判断字段 task_complete 是布尔状态，不是主控制器 action_type；主控制器完成动作必须写成 action_type=complete。",
            "9. 当 complete 需要交付最终报告时，应在同一个 complete.payload 中同时给出 summary 和 report_markdown，不要把完成判断与报告内容拆成两个完成动作。",
            "10. 对于用户明确要求证明、Walsh 变换证明、Parseval 用法说明或形式化验证的目标，主控制器不得自己推进自然语言证明，也不得把证明步骤写成 被调用agent=主 LLM；证明推进步骤必须写成 数学证明 Agent，Lean 转化/编译步骤必须写成 LeanAgent。",
            "11. 证明型目标不能仅靠 dispatch_compute 或数值验证完成。计算只能用于发现方向错误、反例或辅助生成中间事实；若数值结果显示上界为负、公式不成立、存在反例或与非负性矛盾，必须 request_user_intervention 请求用户确认公式，不能继续证明或 complete。",
            "12. dispatch_proof 的 proof_task.goal/context 是单步自然语言证明目标，来源应是数学证明 Agent 的下一步推导；主控制器只负责调度，不直接输出 theorem statement/by_block，也不写自然语言证明正文。",
            "13. dispatch_proof 必须足够小，能被 Lean 转化 LLM 变成一个 theorem 并在 60 秒内编译。禁止把完整主定理、完整定义体系、max/sqrt/Parseval 全链条、或“定义并证明公式”等复合任务作为一个 dispatch_proof。",
            "14. 若目标涉及 Walsh/Parseval/非线性度/max/sqrt 等复杂证明，plan 必须拆成多个小步骤：先做公式健全性计算或局部代数 lemma，再做单个不等式/单个恒等式/单个平均值事实。每个证明步骤只证明一个局部事实。",
            "15. 如果 blackboard 最近显示 Lean 转化失败、Lean 编译超时、import 不存在或逻辑失败，下一步必须 replan 或 dispatch 一个更小、更基础的 lemma；不得 request_retry 原样重试同一个大 proof_task。",
            "16. complete 可以给出完整自然语言证明报告，但必须基于已经通过的局部计算/证明事实；如果 Lean 只验证了局部 lemma，应在报告中明确哪些部分是 Lean 局部验证，哪些部分是数学文字推导。",
            "",
            "所有 action payload 协议如下，输出必须满足对应 action_type 的结构：",
            _json_pretty(_output_contract()),
            "",
            "plan 示例：",
            _json_pretty(_plan_example_action()),
            "",
            "dispatch_proof 示例：",
            _json_pretty(_dispatch_proof_example_action()),
            "",
            "dispatch_compute 示例：",
            _json_pretty(_dispatch_compute_example_action()),
            "",
            "record_log 示例：",
            _json_pretty(_record_log_example_action()),
            "",
            "rollback_branch 示例：",
            _json_pretty(_rollback_branch_example_action()),
            "",
            "request_retry 示例：",
            _json_pretty(_request_retry_example_action()),
            "",
            "request_user_intervention 示例：",
            _json_pretty(_request_user_example_action()),
            "",
            "complete 示例：",
            _json_pretty(_complete_example_action()),
        ]
    )


MAIN_CONTROLLER_SYSTEM_PROMPT = _build_main_controller_system_prompt()


def read_env(path: Path = DEFAULT_ENV_PATH) -> dict[str, str]:
    """读取 .env 风格文件，返回可用的配置键值对。"""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _safe_error(exc: BaseException) -> str:
    """对异常信息做脱敏和截断，避免把密钥等敏感内容暴露出去。"""
    message = str(exc)
    if "Bearer " in message or "sk-" in message:
        return "LLM request failed; sensitive credentials were redacted."
    return message[:500]


def _utc_timestamp_for_filename() -> str:
    """Return a filesystem-safe UTC timestamp with microsecond precision."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _write_raw_llm_request_body(request_body_text: str) -> str | None:
    """Persist the exact chat completion request body without headers or secrets."""
    try:
        LLM_REQUEST_LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = LLM_REQUEST_LOG_DIR / f"{_utc_timestamp_for_filename()}_{uuid.uuid4().hex[:8]}.json"
        path.write_text(request_body_text, encoding="utf-8")
        return str(path)
    except OSError:
        return None


class LLMClient:
    """封装 LLM 调用、动作生成、解析和修复逻辑。"""

    def __init__(self, env_path: Path = DEFAULT_ENV_PATH, base_url: str = BASE_URL, model_id: str = MODEL_ID) -> None:
        """初始化环境文件路径、接口地址和默认模型。"""
        env = read_env(env_path)
        self.env_path = env_path
        self.base_url = (env.get("BASE_URL") or base_url).rstrip("/")
        self.model_id = env.get("MODEL_ID") or model_id

    def available(self) -> bool:
        """检查当前环境里是否已经配置了可用的 API_KEY。"""
        return bool(read_env(self.env_path).get("API_KEY"))

    def chat(self, messages: list[dict[str, str]], *, temperature: float = 0.2, timeout: int = 30) -> dict[str, Any]:
        """向聊天接口发送消息，并返回统一格式的成功或失败结果。"""
        env = read_env(self.env_path)
        api_key = env.get("API_KEY")
        if not api_key:
            return {"ok": False, "error": f"API_KEY not found in {self.env_path}"}
        self.base_url = (env.get("BASE_URL") or self.base_url).rstrip("/")
        self.model_id = env.get("MODEL_ID") or self.model_id

        body = {
            "model": self.model_id,
            "messages": messages,
            "temperature": temperature,
            "stream": False,
        }
        request_body_text = json.dumps(body, ensure_ascii=False)
        request_log_path = _write_raw_llm_request_body(request_body_text)
        last_error: BaseException | None = None
        for attempt in range(3):
            request = urllib.request.Request(
                f"{self.base_url}/chat/completions",
                data=request_body_text.encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                    "User-Agent": "CryptoAutoProver/0.1",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                content = payload.get("choices", [{}])[0].get("message", {}).get("content", "")
                return {"ok": True, "content": content, "model": self.model_id, "request_log_path": request_log_path}
            except urllib.error.HTTPError as exc:
                last_error = exc
                break
            except (urllib.error.URLError, TimeoutError) as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    continue
            except json.JSONDecodeError as exc:
                last_error = exc
                break
        return {"ok": False, "error": _safe_error(last_error or RuntimeError("LLM request failed")), "request_log_path": request_log_path}

    def propose_action(self, summary: dict[str, Any], latest_user_input: str | None) -> dict[str, Any]:
        """基于黑板摘要和最新用户输入，请模型产出下一步控制动作。"""
        user = {
            "blackboard_summary": summary,
            "latest_user_input": latest_user_input,
            "output_contract": _output_contract(),
        }
        result = self.chat(
            [
                {"role": "system", "content": MAIN_CONTROLLER_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
            ],
            timeout=MAIN_CONTROLLER_TIMEOUT_SECONDS,
        )
        if not result.get("ok"):
            return result
        parsed = self._parse_action_response(result.get("content", ""))
        if parsed.get("ok"):
            return {"ok": True, "action": parsed["action"], "model": self.model_id}

        repaired = self._repair_invalid_action(
            summary,
            latest_user_input,
            previous_output=result.get("content", ""),
            validation_error=parsed.get("error", "unknown validation error"),
            invalid_action=parsed.get("raw"),
        )
        if repaired.get("ok"):
            repaired["repair_attempted"] = True
            return repaired
        return {
            "ok": False,
            "error": f"{parsed.get('error', 'LLM action failed validation')}; repair failed: {repaired.get('error', 'unknown repair error')}",
            "raw": repaired.get("raw") or parsed.get("raw"),
            "repair_attempted": True,
        }

    def _parse_action_response(self, content: str) -> dict[str, Any]:
        """解析模型返回文本，并校验其中的动作 JSON 是否合法。"""
        try:
            action = json.loads(_extract_json_object(content))
        except json.JSONDecodeError as exc:
            return {"ok": False, "error": f"LLM returned non-JSON action: {_safe_error(exc)}", "raw": content[:1000]}
        valid, message = validate_action(action)
        if not valid:
            return {"ok": False, "error": f"LLM action failed validation: {message}", "raw": action}
        return {"ok": True, "action": action}

    def _repair_invalid_action(
        self,
        summary: dict[str, Any],
        latest_user_input: str | None,
        *,
        previous_output: str,
        validation_error: str,
        invalid_action: Any,
    ) -> dict[str, Any]:
        """在动作输出不合法时，要求模型按同一协议返回修正后的动作。"""
        repair_user = {
            "blackboard_summary": summary,
            "latest_user_input": latest_user_input,
            "validation_error": validation_error,
            "previous_output_excerpt": previous_output[:2000],
            "invalid_action_object": invalid_action if isinstance(invalid_action, dict) else None,
            "instruction": "Return only one corrected JSON action object that fully satisfies the output_contract.",
            "output_contract": _output_contract(),
        }
        result = self.chat(
            [
                {
                    "role": "system",
                    "content": (
                        f"{MAIN_CONTROLLER_SYSTEM_PROMPT} "
                        "The previous output failed validation. Fix it and return only corrected JSON."
                    ),
                },
                {"role": "user", "content": json.dumps(repair_user, ensure_ascii=False)},
            ],
            temperature=0.1,
            timeout=MAIN_CONTROLLER_TIMEOUT_SECONDS,
        )
        if not result.get("ok"):
            return result
        parsed = self._parse_action_response(result.get("content", ""))
        if not parsed.get("ok"):
            return parsed
        return {"ok": True, "action": parsed["action"], "model": self.model_id}


def _extract_json_object(content: str) -> str:
    """从普通文本或 Markdown 代码块中尽量提取出 JSON 对象字符串。"""
    stripped = content.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        return fenced.group(1).strip()
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end != -1 and end > start:
        return stripped[start : end + 1]
    return stripped
