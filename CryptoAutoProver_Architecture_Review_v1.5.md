# CryptoAutoProver 架构审查与增强设计手册

版本：`v1.5`

定位：在你给出的 `v1.4` 基础上，指出关键问题，并补上一套可直接工程化的“多 LLM 行为可观测性”功能。

---

## 0. 总流程图

下面这张图把主控、数学推导、Lean 验证、计算工具、日志与可观测性串起来了。

```mermaid
flowchart TD
    U["用户提出目标"] --> M["主 LLM / 主控调度器"]
    M --> P["制定主计划<br/>决定下一动作"]
    P --> D{动作类型}

    D -->|"派发数学证明任务"| MR["数学推导 LLM<br/>生成微步证明计划"]
    MR --> TR["转化语言 LLM<br/>仅填写 by {...} 策略块"]
    TR --> LS["Lean 4 沙盒编译"]
    LS --> ER["错误路由器"]
    ER --> GC["目标对齐检查器"]
    GC --> C1{验证通过?}
    C1 -->|"是"| M
    C1 -->|"否"| MR

    D -->|"派发代数计算任务"| ALG{计算引擎}
    ALG -->|"Python"| PY["Python 代数引擎"]
    ALG -->|"C"| CE["C 高并发引擎"]
    PY --> M
    CE --> M

    D -->|"记录正式结果"| LED["全局实验日志 Ledger<br/>仅主 LLM 可提交"]
    D -->|"回滚失败分支"| RB["分支回滚 / 标记失败路径"]
    RB --> LED

    M --> OBS["可观测性层 Observability"]
    MR --> OBS
    TR --> OBS
    LS --> OBS
    PY --> OBS
    CE --> OBS
    OBS --> EV["事件流 Event Stream<br/>记录谁调用了谁、输入输出、接受拒绝"]
    OBS --> TV["时间线 / 交互图谱 / Ledger 变更视图"]
    LED --> TV

    M --> F{任务完成?}
    F -->|"完成"| END["输出证明结果、结论、日志摘要"]
    F -->|"未完成"| P
```

### 0.1 阅读说明

- 主 LLM 只做规划、调度、接受结果、提交正式日志。
- 数学证明链路一定经过 Lean 4 和目标对齐检查，避免“证明了别的东西却误判成功”。
- 可观测性层负责记录“谁对谁做了什么”，Ledger 只记录已确认结论。
- 回滚发生在分支层，不直接抹掉原始事件流。

---

## 1. 先说结论：这版架构好的地方

你的整体方向是对的，尤其是这几件事很关键：

- 把“数学规划”和“形式化验证”拆开，避免一个 LLM 同时承担全部认知负担。
- 引入 Lean 4 作为最终裁判，而不是只信 LLM 文本推导。
- 将 C / Python 计算工具和证明系统解耦，适合密码学这种“计算 + 证明”混合任务。
- 设计了回溯树状日志，而不是线性对话历史，这对复杂证明任务非常重要。
- 你已经意识到“语法错误”和“逻辑错误”不能混在一起处理，这一点非常专业。

但是，当前版本还有一些会在真正落地时卡住系统的结构性问题。

---

## 2. 当前方案里的关键问题

### 2.1 主 LLM 的 JSON 动作协议还不够闭合

现在主 LLM 只有：

- `CALL_ALGEBRA`
- `CALL_MATH`
- `MANAGE_LEDGER`
- `FINISH`

问题在于：

- 没有显式的 `WAIT` / `RETRY` / `ABORT` / `REQUEST_CONTEXT` 状态，调度器会出现“动作不够表达真实控制流”的问题。
- `CALL_MATH` 实际上包含多个阶段：数学推导、翻译 Lean、Lean 编译、错误路由，这已经不是一个原子动作。
- `MANAGE_LEDGER` 同时承担“写计划”“回滚分支”“总结失败原因”，职责过重。

建议：

- 将主控动作改成更明确的状态机动作：
  - `PLAN`
  - `DISPATCH_AGENT`
  - `RECORD_EVENT`
  - `ROLLBACK_BRANCH`
  - `REQUEST_RETRY`
  - `FINISH`
  - `ABORT`

这样调度器不会被迫把复杂流程塞进一个动作里。

### 2.2 数学推导 Agent 的边界还不够清晰

你现在写的是：

- 数学推导 LLM 负责 micro-steps
- 转化语言 LLM 负责翻译 Lean 4
- Lean 4 沙盒编译并反馈

这里有两个隐患：

- “数学推导 LLM 输出 lemma 声明，但不写证明”这一点很好，但它输出的微步证明如果不绑定唯一目标 ID，很容易发生目标漂移。
- 转化语言 LLM 如果只拿到文本步骤，没有拿到“允许使用的引理集”和“禁止修改的目标声明”，还是可能悄悄证明别的东西。

建议补强：

- 每次证明任务必须携带：
  - `goal_id`
  - `goal_statement`
  - `allowed_hypotheses`
  - `allowed_lemmas`
  - `expected_next_goal`
  - `forbidden_changes`
- Lean 成功后必须做一次“目标对齐检查”：
  - 比较主任务目标
  - 比较数学推导 LLM 预期目标
  - 比较 Lean 返回的真实 goal / solved theorem

如果三者不一致，不能算成功。

### 2.3 Error 1 / 2 / 3 分类思想对，但分类标准还不够可执行

当前定义：

- Error 1：绝对语法错误
- Error 2：绝对逻辑错误
- Error 3：灰色地带（如 type mismatch）

问题是：

- Lean 中很多 `type mismatch` 实际是逻辑前提不对，不一定只是翻译问题。
- `timeout` 现在被你放进“建议检查数学推导”的分支，但超时也可能是 tactic 写法低效，并不一定逻辑错。
- 如果分类规则不落到具体正则或错误码，系统会不稳定。

建议做成明确路由表：

| 分类 | 典型特征 | 责任方 | 默认重试次数 |
|---|---|---|---|
| `SYNTAX_ERROR` | unknown identifier / unexpected token / parser error | 转化语言 LLM | 2 |
| `TACTIC_SHAPE_ERROR` | invalid tactic / rewrite 目标不匹配 / 参数个数错误 | 转化语言 LLM | 2 |
| `TYPE_ALIGNMENT_ERROR` | application type mismatch / elaboration failed | 先给转化语言 LLM 2 次，再升级给数学推导 LLM | 2 + 1 |
| `LOGIC_GAP_ERROR` | tactic failed / no goals solved / 缺失前提 | 数学推导 LLM | 1-2 |
| `TIMEOUT_ERROR` | 编译超时 / tactic 超时 | 优先换 tactic，再考虑回退规划 | 2 |
| `ENVIRONMENT_ERROR` | lake / import / package / path 问题 | 系统层，不计入推导次数 | 0 |

### 2.4 “全局实验日志只允许主 LLM 写”是优点，但现在会形成吞吐瓶颈

你要求：

- 仅主 LLM 写/改/读全局实验日志

这可以防止副代理污染主记录，但也会带来两个问题：

- 每个子代理结果都要先回主 LLM 再写日志，延迟会上升。
- 若主 LLM 崩溃或上下文过长，所有历史状态恢复困难。

更稳的做法：

- 保持“只有主 LLM 能修改正式 Ledger”
- 但允许子代理写入只追加的 `agent_event_stream`
- 主 LLM 再把经过确认的信息归档进 `global_experiment_ledger`

也就是说，分成两层：

- `event stream`：原始事件，不可改写，只追加
- `ledger`：主 LLM 审核后的正式实验记录，可树状回退

### 2.5 当前日志模型缺少统一 ID 体系

如果没有统一 ID，后面很难做：

- 证明树分支追踪
- 某次 Lean 编译结果追踪
- 用户界面里显示“谁调用了谁”
- 故障复盘

建议所有对象都带 ID：

- `session_id`
- `branch_id`
- `step_id`
- `action_id`
- `agent_call_id`
- `message_id`
- `artifact_id`
- `proof_attempt_id`

中文对照如下：

| 字段名 | 中文建议名 | 含义 |
|---|---|---|
| `session_id` | 会话编号 | 一次完整实验或证明任务的唯一编号 |
| `branch_id` | 分支编号 | 推导树中某条分支的编号 |
| `step_id` | 步骤编号 | 分支里的单个步骤节点 |
| `action_id` | 动作编号 | 主 LLM 本轮动作的唯一编号 |
| `agent_call_id` | 代理调用编号 | 一次子代理调用的编号 |
| `message_id` | 消息编号 | 代理之间一条消息的编号 |
| `artifact_id` | 产物编号 | 中间文件、Lean 片段、计算结果等产物编号 |
| `proof_attempt_id` | 证明尝试编号 | 某个目标的一次形式化证明尝试编号 |

### 2.6 目录结构还不够支持“物理隔离 + 审计”

你现有目录：

- `MainAgent/`
- `Tools/`
- `SecondBrain_Lean/`

还缺两类目录：

- 审计与日志
- 任务中间产物

建议补成：

```text
CryptoAutoProver/
├── MainAgent/
│   ├── planner.py
│   ├── prompts.md
│   ├── schema/
│   │   ├── planner_action.schema.json
│   │   ├── ledger.schema.json
│   │   └── agent_event.schema.json
│   └── ledger/
│       ├── current_ledger.json
│       └── snapshots/
│
├── Tools/
│   ├── C_Workspace/
│   └── Python_Analyzer/
│
├── SecondBrain_Lean/
│   ├── error_router.py
│   ├── translator.py
│   ├── theorem_agent.py
│   ├── sandbox_runner.py
│   └── PythagorasLean/
│       ├── CryptoTheorem.lean
│       └── lakefile.toml
│
├── Observability/
│   ├── event_bus.py
│   ├── trace_collector.py
│   ├── timeline_builder.py
│   └── ui_schema.json
│
├── Runtime/
│   ├── artifacts/
│   ├── traces/
│   ├── transcripts/
│   └── temp/
│
└── README.md
```

### 2.7 还缺“输入输出契约”

当前描述偏架构概念，但实际开发最容易失败的地方是：

- 子模块间字段名不一致
- 结果状态字段不稳定
- 同一类型错误返回格式不同

建议所有 agent 都统一返回：

```json
{
  "status": "SUCCESS | RETRYABLE_ERROR | FATAL_ERROR",
  "agent_name": "translator_llm",
  "agent_call_id": "call_0021",
  "parent_action_id": "action_0013",
  "goal_id": "goal_0007",
  "summary": "Tried to rewrite the goal using bent_nl_formula.",
  "artifacts": [
    {
      "artifact_id": "artifact_0042",
      "type": "lean_snippet",
      "path": "Runtime/artifacts/call_0021_strategy.lean"
    }
  ],
  "accepted_inputs": [
    "goal_statement",
    "allowed_lemmas",
    "hypotheses"
  ],
  "produced_outputs": [
    "translated_strategy_block",
    "compiler_request"
  ],
  "error": null
}
```

建议你把这份返回协议按下面的中文理解来读：

| 字段名 | 中文建议名 | 含义 |
|---|---|---|
| `status` | 状态 | 成功、可重试错误、致命错误 |
| `agent_name` | 代理名称 | 当前返回结果来自哪个代理 |
| `agent_call_id` | 代理调用编号 | 本次调用对应的唯一编号 |
| `parent_action_id` | 父动作编号 | 由哪个主控动作触发 |
| `goal_id` | 目标编号 | 当前正在处理的证明目标 |
| `summary` | 结果摘要 | 本轮尝试做了什么 |
| `artifacts` | 产物列表 | 输出文件、策略块、编译请求等 |
| `accepted_inputs` | 已接收输入 | 本代理实际采用了哪些输入 |
| `produced_outputs` | 已产出输出 | 生成了哪些结果类型 |
| `error` | 错误信息 | 若无错误则为 `null` |

### 2.8 目前没有预算控制，容易无限试错

多智能体系统如果没有预算上限，会有三个常见死法：

- 同一个 Lean 错误来回翻译
- 反复重新规划但没有信息增益
- C / Python 工具被重复调用

建议加入预算：

- `max_total_steps`
- `max_retries_per_goal`
- `max_translation_retries`
- `max_timeout_resets`
- `max_branch_depth`
- `max_artifact_size`

并让主 LLM 每次决策都看到当前预算消耗。

---

## 3. 建议的修正版核心架构

### 3.1 系统分层

建议拆成 5 层，而不是 3 个松散组件。

1. `Orchestration Layer`
   - 主 LLM
   - 任务状态机
   - 分支回溯控制

2. `Reasoning Layer`
   - 数学推导 LLM
   - 转化语言 LLM

3. `Verification Layer`
   - Lean Sandbox
   - Error Router
   - Goal Alignment Checker

4. `Computation Layer`
   - Python Analyzer
   - C Engine

5. `Observability Layer`
   - Event Bus
   - Trace Collector
   - Timeline Viewer
   - Ledger Snapshotter

### 3.2 主 LLM 新动作协议

推荐改成：

```json
{
  "thought_process": "当前目标是证明 nonlinearity f = 6；现有前提不足以直接使用 bent_nl_formula，先验证 f 是否为 Bent。",
  "action": {
    "type": "DISPATCH_AGENT",
    "parameters": {
      "target_agent": "math_reasoner",
      "goal_id": "goal_0012",
      "branch_id": "branch_0003",
      "task_kind": "prove_subgoal",
      "current_goal": "is_bent f",
      "allowed_hypotheses": [
        "h1: f = x1*x2 + x3*x4"
      ],
      "allowed_lemmas": [
        "bent_def",
        "walsh_spectrum_const"
      ],
      "expected_output": "micro_proof_plan"
    }
  }
}
```

字段中文说明如下：

| 字段名 | 中文建议名 | 含义 |
|---|---|---|
| `thought_process` | 当前思路 | 主 LLM 对当前局面的简短判断 |
| `action.type` | 动作类型 | 本轮准备执行的动作类别 |
| `target_agent` | 目标代理 | 要派发给哪个代理 |
| `goal_id` | 目标编号 | 当前需要处理的目标 |
| `branch_id` | 分支编号 | 当前所属证明分支 |
| `task_kind` | 任务类型 | 例如证明子目标、翻译证明、运行计算 |
| `current_goal` | 当前目标 | 本轮待证明或待计算的问题 |
| `allowed_hypotheses` | 允许使用的假设 | 本轮可引用的前提 |
| `allowed_lemmas` | 允许使用的引理 | 本轮可调用的定理/引理范围 |
| `expected_output` | 期望输出 | 希望子代理返回的结果类型 |

另一个例子：

```json
{
  "thought_process": "当前分支连续两次出现逻辑缺口，应回退并改走 Walsh 谱证明路线。",
  "action": {
    "type": "ROLLBACK_BRANCH",
    "parameters": {
      "branch_id": "branch_0003",
      "target_step_id": "step_0004",
      "failure_summary": "Bent 前提无法从当前假设直接推出。",
      "replacement_plan": [
        "计算 Walsh 谱",
        "证明谱绝对值恒定",
        "推出 is_bent f",
        "再应用 bent_nl_formula"
      ]
    }
  }
}
```

建议主 LLM 的动作枚举也在手册里直接按中文理解：

| 英文动作 | 中文含义 |
|---|---|
| `PLAN` | 制定计划 |
| `DISPATCH_AGENT` | 派发代理任务 |
| `RECORD_EVENT` | 记录事件 |
| `ROLLBACK_BRANCH` | 回滚分支 |
| `REQUEST_RETRY` | 请求重试 |
| `FINISH` | 结束任务 |
| `ABORT` | 中止任务 |

### 3.3 副系统的标准流水线

建议每次数学证明任务都严格走：

1. 主 LLM 产生子任务
2. 数学推导 LLM 生成 micro-proof plan
3. 转化语言 LLM 只填写 `by { ... }`
4. Lean Sandbox 编译
5. Error Router 分类
6. Goal Alignment Checker 校验目标一致性
7. 返回主 LLM
8. 主 LLM 决定记录、重试、回滚或结束

这里最重要的是第 6 步，必须是独立检查器，而不是交给任何一个 LLM 自己声称“我证明对了”。

---

## 4. 你要补的新增功能：多 LLM 交互可观测性

你要的功能可以概括成一句话：

> 让用户能看到哪个 LLM 对哪个 LLM / 工具做了什么，输入了什么，输出了什么，接受了什么，以及向全局实验日志写了什么。

这不是普通日志，而是“可追踪的交互图谱”。建议正式命名为：

`Agent Interaction Trace System`

### 4.1 功能目标

用户应能看到：

- 谁发起了调用
- 调用了谁
- 调用原因是什么
- 发过去的输入摘要是什么
- 对方返回了什么
- 哪些返回被主 LLM 接受，哪些被拒绝
- 哪条信息写入了全局实验日志
- 哪次写入导致了分支创建 / 回滚 / 失败标记

### 4.2 新增一层：Observability Layer

新增组件：

- `event_bus.py`
  - 收集所有 agent 事件
- `trace_collector.py`
  - 将事件整理成 trace
- `timeline_builder.py`
  - 按时间和父子关系构建可视化时间线
- `ledger_diff_recorder.py`
  - 记录每次 ledger 写入前后的变化

### 4.3 事件模型设计

建议所有交互都记录为统一事件：

```json
{
  "event_id": "evt_000031",
  "timestamp": "2026-04-18T14:35:12Z",
  "session_id": "sess_001",
  "branch_id": "branch_0003",
  "step_id": "step_0008",
  "action_id": "action_0016",
  "event_type": "AGENT_CALL",
  "source": "main_llm",
  "target": "math_reasoner_llm",
  "intent": "prove_subgoal",
  "reason": "Need a proof of is_bent f before applying bent_nl_formula.",
  "accepted_input_refs": [
    "goal_0012",
    "hyp_0004"
  ],
  "input_summary": {
    "current_goal": "is_bent f",
    "allowed_hypotheses": [
      "h1: f = x1*x2 + x3*x4"
    ],
    "allowed_lemmas": [
      "bent_def",
      "walsh_spectrum_const"
    ]
  },
  "output_ref": null,
  "status": "DISPATCHED"
}
```

这个统一事件模型建议这样理解：

| 字段名 | 中文建议名 | 含义 |
|---|---|---|
| `event_id` | 事件编号 | 一次交互事件的唯一编号 |
| `timestamp` | 时间戳 | 事件发生时间 |
| `session_id` | 会话编号 | 归属的实验会话 |
| `branch_id` | 分支编号 | 归属的证明分支 |
| `step_id` | 步骤编号 | 归属的步骤节点 |
| `action_id` | 动作编号 | 由哪个主控动作触发 |
| `event_type` | 事件类型 | 代理调用、工具结果、日志写入等 |
| `source` | 来源方 | 谁发起了动作 |
| `target` | 目标方 | 动作发给了谁 |
| `intent` | 意图 | 本次交互打算完成什么 |
| `reason` | 原因 | 为什么要做这次调用 |
| `accepted_input_refs` | 已接收输入引用 | 实际采用了哪些输入对象 |
| `input_summary` | 输入摘要 | 发给对方的核心输入概览 |
| `output_ref` | 输出引用 | 指向本次输出产物的编号 |
| `status` | 当前状态 | 已派发、成功、失败、拒绝等 |

返回时再记一条：

```json
{
  "event_id": "evt_000032",
  "timestamp": "2026-04-18T14:35:29Z",
  "session_id": "sess_001",
  "branch_id": "branch_0003",
  "step_id": "step_0008",
  "action_id": "action_0016",
  "event_type": "AGENT_RESULT",
  "source": "math_reasoner_llm",
  "target": "main_llm",
  "intent": "return_micro_proof_plan",
  "accepted_input_refs": [
    "goal_0012",
    "hyp_0004"
  ],
  "produced_output_refs": [
    "artifact_0045"
  ],
  "output_summary": {
    "plan_steps": [
      "Expand Bent definition",
      "Compute Walsh spectrum",
      "Show constant absolute value"
    ]
  },
  "status": "SUCCESS"
}
```

### 4.4 必须记录的 8 类事件

至少记录这些事件类型：

1. `AGENT_CALL`
2. `AGENT_RESULT`
3. `TOOL_CALL`
4. `TOOL_RESULT`
5. `LEAN_COMPILE`
6. `LEAN_FEEDBACK`
7. `LEDGER_APPEND`
8. `BRANCH_ROLLBACK`

可选再加：

9. `INPUT_REJECTED`
10. `GOAL_ALIGNMENT_FAILED`

建议在界面展示层做中文标签：

| 事件类型 | 中文含义 |
|---|---|
| `AGENT_CALL` | 代理调用 |
| `AGENT_RESULT` | 代理返回结果 |
| `TOOL_CALL` | 工具调用 |
| `TOOL_RESULT` | 工具返回结果 |
| `LEAN_COMPILE` | Lean 编译 |
| `LEAN_FEEDBACK` | Lean 反馈 |
| `LEDGER_APPEND` | 写入实验日志 |
| `BRANCH_ROLLBACK` | 分支回滚 |
| `INPUT_REJECTED` | 输入或输出被拒绝 |
| `GOAL_ALIGNMENT_FAILED` | 目标对齐失败 |

### 4.5 “接受了什么 / 拒绝了什么”必须显式记录

这是你新功能里最值钱的一部分。

因为不是所有子代理输出都应该被系统采纳，所以要记录主 LLM 的判断：

```json
{
  "event_id": "evt_000040",
  "event_type": "INPUT_REJECTED",
  "source": "main_llm",
  "target": "translator_llm",
  "reason": "Translated proof solved a different intermediate goal than expected.",
  "rejected_output_refs": [
    "artifact_0049"
  ],
  "status": "REJECTED"
}
```

如果接受：

```json
{
  "event_id": "evt_000041",
  "event_type": "LEDGER_APPEND",
  "source": "main_llm",
  "target": "global_ledger",
  "reason": "Accepted math_reasoner's plan and Lean-verified subgoal.",
  "accepted_output_refs": [
    "artifact_0045",
    "artifact_0051"
  ],
  "ledger_delta": {
    "append_node": "step_0009",
    "content_summary": "Subgoal is_bent f verified; proceed to apply bent_nl_formula."
  },
  "status": "COMMITTED"
}
```

### 4.6 用户界面该怎么看

建议提供 3 种视图：

#### 视图 A：时间线视图

按时间展示：

- `14:35:12` `main_llm -> math_reasoner_llm`
  - 意图：证明 `is_bent f`
  - 输入：目标、假设、允许引理
- `14:35:29` `math_reasoner_llm -> main_llm`
  - 输出：3 步 micro-proof plan
- `14:35:32` `main_llm -> translator_llm`
  - 输入：micro-proof plan + 锁定 theorem 声明
- `14:35:40` `translator_llm -> lean_sandbox`
  - 输出：strategy block
- `14:35:41` `lean_sandbox`
  - 结果：`TYPE_ALIGNMENT_ERROR`
- `14:35:43` `main_llm`
  - 决策：不写 Ledger，要求 translator 重试

#### 视图 B：交互图谱

可以显示成：

```text
main_llm
  -> math_reasoner_llm
  -> translator_llm
  -> python_analyzer
translator_llm
  -> lean_sandbox
lean_sandbox
  -> error_router
error_router
  -> main_llm
```

每条边都能点开查看：

- 输入摘要
- 输出摘要
- 是否被接受
- 关联的 ledger 写入

#### 视图 C：Ledger 变更视图

用户可以直接看到：

- 这次新增了哪条计划
- 哪个分支被标红为失败
- 回滚到哪个节点
- 失败原因总结是什么

### 4.7 全局实验日志要从“树”升级成“树 + 事件引用”

你原来已经有树状日志，这是对的。

现在要再补一层引用关系：

```json
{
  "node_id": "step_0009",
  "branch_id": "branch_0003",
  "parent_node_id": "step_0008",
  "status": "SUCCESS",
  "thought_summary": "Subgoal is_bent f established via Walsh spectrum characterization.",
  "math_derivation": "By showing the Walsh spectrum has constant absolute value, conclude f is bent.",
  "action_taken": "CALL_MATH",
  "action_reason": "Need the bent property before using bent_nl_formula.",
  "supporting_event_ids": [
    "evt_000031",
    "evt_000032",
    "evt_000036",
    "evt_000041"
  ],
  "artifacts": [
    "artifact_0045",
    "artifact_0051"
  ]
}
```

这样一来，用户从 Ledger 节点就能反查：

- 这一步是谁提议的
- 谁验证的
- 哪次 Lean 编译支持了它
- 为什么主 LLM 接受它

### 4.8 最小可实现版本（MVP）

如果你先做 MVP，我建议只实现：

1. 统一事件 JSON
2. 每次 agent call/result 自动落盘到 `Runtime/traces/`
3. Ledger 写入时保存 `supporting_event_ids`
4. 提供一个简单 HTML 或 CLI 时间线查看器

先别急着做复杂前端，CLI 版就已经非常有用了。

---

## 5. 新增后的推荐目录

```text
CryptoAutoProver/
├── MainAgent/
│   ├── planner.py
│   ├── prompts.md
│   ├── ledger_manager.py
│   └── schema/
│       ├── planner_action.schema.json
│       ├── ledger.schema.json
│       └── trace_event.schema.json
│
├── Tools/
│   ├── C_Workspace/
│   └── Python_Analyzer/
│
├── SecondBrain_Lean/
│   ├── theorem_agent.py
│   ├── translator.py
│   ├── error_router.py
│   ├── sandbox_runner.py
│   ├── goal_alignment_checker.py
│   └── PythagorasLean/
│       ├── CryptoTheorem.lean
│       └── lakefile.toml
│
├── Observability/
│   ├── event_bus.py
│   ├── trace_collector.py
│   ├── timeline_builder.py
│   ├── ledger_diff_recorder.py
│   └── README.md
│
├── Runtime/
│   ├── artifacts/
│   ├── traces/
│   ├── transcripts/
│   ├── ledger_snapshots/
│   └── temp/
│
└── README.md
```

---

## 6. 我建议你立刻补的工程规则

### 6.1 路径规则

- 工程根目录必须是纯英文路径，这条保留。
- 所有中间产物文件名也必须只用英文、数字、下划线。

### 6.2 Formal Proof 安全规则

- translator LLM 只能写 `by { ... }` 策略块。
- theorem 声明、import、命名空间、结尾检查必须由硬编码模板生成。
- Lean 成功后必须跑 `goal_alignment_checker`。

### 6.3 Ledger 写入规则

- 只有主 LLM 能写正式 ledger。
- 子代理只能写 trace event，不可改写 ledger。
- 每次 ledger 写入都要附带 `supporting_event_ids`。

### 6.4 重试规则

- 同类错误不能无限循环。
- 连续两次同类逻辑错误，必须回主 LLM。
- 连续三次翻译失败，必须标记当前 branch 风险升高。

---

## 7. 推荐你修改后的主 LLM 输出协议

建议最终使用下面这种更完整的格式：

```json
{
  "thought_process": "当前主目标是证明 nonlinearity f = 6。直接应用 bent_nl_formula 缺少 is_bent f 前提，因此先派发子任务证明 Bent 性。",
  "action": {
    "type": "DISPATCH_AGENT",
    "parameters": {
      "target_agent": "math_reasoner_llm",
      "task_kind": "prove_subgoal",
      "goal_id": "goal_0012",
      "branch_id": "branch_0003",
      "current_goal": "is_bent f",
      "allowed_hypotheses": [
        "h1: f = x1*x2 + x3*x4"
      ],
      "allowed_lemmas": [
        "bent_def",
        "walsh_spectrum_const"
      ],
      "expected_lemma_name": null,
      "budget": {
        "max_retries": 2,
        "max_translation_retries": 2
      }
    }
  },
  "trace_note": {
    "reason_for_action": "Need a verified subgoal before proceeding.",
    "will_write_to_ledger_if_success": true
  }
}
```

为了方便你直接阅读和以后做 Schema，这里给一份参数中文对照表：

| 字段名 | 中文建议名 | 含义 |
|---|---|---|
| `thought_process` | 思考摘要 | 主 LLM 当前为什么这样决策 |
| `action` | 动作对象 | 本轮要执行的动作容器 |
| `action.type` | 动作类型 | 本轮执行的动作类别 |
| `parameters` | 动作参数 | 本轮动作需要的具体参数 |
| `target_agent` | 目标代理 | 要调用的子代理 |
| `task_kind` | 任务种类 | 证明子目标、翻译证明、运行计算等 |
| `goal_id` | 目标编号 | 当前主目标或子目标编号 |
| `branch_id` | 分支编号 | 当前所在推导分支 |
| `current_goal` | 当前目标 | 当前要解决的问题 |
| `allowed_hypotheses` | 可用假设 | 明确允许使用的前提集合 |
| `allowed_lemmas` | 可用引理 | 明确允许调用的定理集合 |
| `expected_lemma_name` | 预期引理名 | 希望优先使用的引理名称 |
| `budget` | 预算控制 | 本轮可消耗的重试/资源额度 |
| `max_retries` | 最大重试次数 | 本轮总体最大重试次数 |
| `max_translation_retries` | 最大翻译重试次数 | 转化语言 LLM 的最大重试次数 |
| `trace_note` | 跟踪备注 | 写给可观测性系统的附加说明 |
| `reason_for_action` | 动作原因 | 为什么执行本轮动作 |
| `will_write_to_ledger_if_success` | 成功后是否写入日志 | 成功后是否提交到正式实验日志 |

如果你后面希望“代码里也尽量中文化”，我建议采用折中方案：

- 代码字段名保留英文，保证 JSON、Python 模块、Lean 接口稳定。
- 手册、界面标签、日志展示层全部显示中文。
- Schema 文档写成“英文键名 + 中文注释”的形式。

这样最稳，不容易因为直接把键名改成中文而影响联调。

---

## 8. 最后给你的直白建议

如果只说“有什么问题”，我认为最值得你优先修的不是数学能力，而是下面 4 件事：

1. 先把状态机补完整，不要让主 LLM 只靠 4 个动作硬扛全部流程。
2. 先把统一 ID 和事件模型定下来，不然后面可观测性做不起来。
3. 先把 Lean 错误路由做成“可执行规则”，不要停留在概念分层。
4. 先把“正式 Ledger”和“原始 Event Stream”分开，这是整个系统后期可维护性的关键。

---

## 9. 你要的新功能的最终定义

建议把新增功能正式写成这一条产品需求：

### 功能名

`Agent Interaction Trace Dashboard`

### 功能说明

系统必须向用户展示：

- 哪个 LLM / 工具调用了哪个 LLM / 工具
- 调用时传入了什么
- 对方返回了什么
- 主 LLM 接受了哪些结果，拒绝了哪些结果
- 哪些结果被写入了全局实验日志
- 哪次日志写入创建了新分支、标记了失败分支、或触发了回滚

### 最低实现要求

- 所有 agent / tool 交互生成统一 trace event
- 所有 ledger 节点带 `supporting_event_ids`
- 提供时间线视图和分支日志视图

---

## 10. 下一步开发顺序建议

如果你准备开始实现，我建议顺序是：

1. 先定义全部 JSON Schema
2. 实现 `event_bus.py`
3. 实现 `ledger_manager.py`
4. 实现 `error_router.py`
5. 实现 `goal_alignment_checker.py`
6. 再接主 LLM / 数学 LLM / translator LLM
7. 最后接 UI 或 CLI trace viewer

这样做最稳，因为你会先把“骨架”和“可审计性”立住，而不是先把 LLM 流程堆起来。
