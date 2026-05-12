# 主 LLM 动作清单说明

本文专门梳理 `app/core/actions.py` 与 `app/core/llm_client.py` 中和主 LLM 动作有关的概念，帮助区分三层东西：

- `ACTION_TYPES`：系统真正接受的主 LLM 动作全集
- `MAIN_CONTROLLER_ACTION_GUIDE`：系统提示词里对主 LLM 动作的中文解释
- `plan.执行步骤[].任务类型`：计划文本里的人类可读步骤标签

这三者现在有重叠，但不是同一层概念，所以第一次读代码时会觉得“乱”。这份文档就是把它们拆开。

## 结论先看

当前项目里，真正生效的主 LLM 动作集合以 `app/core/actions.py` 里的 `ACTION_TYPE_ORDER` / `ACTION_TYPES` 为准。  
`app/core/llm_client.py` 里的 `MAIN_CONTROLLER_ACTION_GUIDE` 是提示词说明，`_output_contract()` 是注入给主 LLM 的完整输出协议。  
`plan.执行步骤[].任务类型` 只是计划里的说明标签，目前没有硬编码枚举。

所以：

- `ACTION_TYPES` 回答的是：系统允许主 LLM 输出哪些动作
- `_output_contract()` 回答的是：这些动作各自必须携带什么 payload
- `MAIN_CONTROLLER_ACTION_GUIDE` 回答的是：提示词如何解释这些动作的使用场景
- `任务类型` 回答的是：计划中的某一步在做什么

## 一、主 LLM 动作总表

下表以 `ACTION_TYPES` 为准，表示“系统协议层真正支持哪些 `action_type`”。

| action_type | 中文名称 | 作用说明 | 什么时候用 | 关键 payload 字段 | 当前是否写进 `MAIN_CONTROLLER_ACTION_GUIDE` |
| --- | --- | --- | --- | --- | --- |
| `plan` | 制定计划 | 让主 LLM 输出结构化执行计划 | 新目标进入、目标变化、已有计划失效、需要重新规划时 | `plan` | 是 |
| `dispatch_proof` | 派发证明任务 | 把下一步工作交给 Lean / 数学证明链路 | 当前问题下一步必须进入形式化证明时 | `proof_task` | 是 |
| `dispatch_compute` | 派发计算请求 | 把下一步计算意图交给计算 Agent，不附带代码 | 需要先计算、枚举、验证、搜索、中间事实生成时 | `compute_request` | 是 |
| `record_log` | 记录日志 | 只记录阶段状态或失败说明，不直接结束任务 | 想保留状态信息，但当前不适合继续推进主任务时 | `message` | 是 |
| `rollback_branch` | 回滚分支 | 回滚到某个旧节点，并带着新目标继续 | 当前路线不合适，需要退回重走时 | `from_node_id`, `new_goal` | 是 |
| `request_retry` | 请求重试 | 要求对某个已有结果重新尝试 | 某一步失败，但值得再试一次时 | `target_result_id`, `reason` | 是 |
| `request_user_intervention` | 请求用户介入 | 主 LLM 主动向用户提问 | 缺少关键信息、路线依赖用户偏好、输入不完整时 | `question`, `affected_chain` | 是 |
| `complete` | 宣告完成 | 给出当前总目标已经完成的结论 | 当前问题已经被回答，不需要继续调度时 | `summary` | 是 |

## 二、`MAIN_CONTROLLER_ACTION_GUIDE` 到底是什么

`MAIN_CONTROLLER_ACTION_GUIDE` 位于 `app/core/llm_client.py`，它不是校验协议，而是“提示词里的动作说明卡片”。  
它当前覆盖了主控制器全部 8 个动作：

- `plan`
- `dispatch_proof`
- `dispatch_compute`
- `record_log`
- `rollback_branch`
- `request_retry`
- `request_user_intervention`
- `complete`

所以它和 `ACTION_TYPES` 的关系是：

| 项目 | 它回答什么问题 | 谁真正依赖它 |
| --- | --- | --- |
| `ACTION_TYPES` | 系统允许哪些动作 | `validate_action()` 和调度器执行层 |
| `_output_contract()` | 每个动作要求的 payload 结构 | 主 LLM 请求和修复请求 |
| `MAIN_CONTROLLER_ACTION_GUIDE` | 提示词如何解释动作使用场景 | 主 LLM 的系统提示词 |

这三者现在保持同一动作全集，但职责仍然不同：`ACTION_TYPES` 管硬校验，`_output_contract()` 管输出格式提示，`MAIN_CONTROLLER_ACTION_GUIDE` 管语义解释。

## 三、`complete` action 和 `task_complete` 字段

主控制器里的 `complete` 是一个动作：

```json
{
  "action_type": "complete",
  "payload": {
    "summary": "..."
  }
}
```

计算完成后的最终报告判断里，过去也用过 `complete` 这个布尔字段，容易和主控制器动作混淆。现在这层判断使用 `task_complete`：

```json
{
  "task_complete": true,
  "summary": "...",
  "report_markdown": "..."
}
```

兼容逻辑仍会读取旧的 `complete` 字段，但新提示词只要求输出 `task_complete`。

## 四、计划里的“任务类型”又是什么

`plan.执行步骤[].任务类型` 不是 `action_type`，而是计划步骤里的说明标签。  
当前代码只要求它是非空字符串，没有固定枚举。

常见写法可能包括：

- `计算`
- `证明`
- `分析`
- `报告`
- `用户介入`

它和真正动作的关系通常是“弱对应”：

| 计划里的任务类型 | 中文解释 | 后续最可能落成的 action_type | 是否一一对应 |
| --- | --- | --- | --- |
| `计算` | 先做程序计算、枚举、验证、中间事实生成 | `dispatch_compute` | 大体对应 |
| `证明` | 进入 Lean / 数学证明链路 | `dispatch_proof` | 大体对应 |
| `用户介入` | 向用户确认条件、路线或补输入 | `request_user_intervention` | 大体对应 |
| `报告` | 输出阶段结论或最终结论 | `complete` 或 `record_log` | 不固定 |
| `分析` | 主 LLM 基于已有结果继续判断 | 可能不单独落成动作 | 不一一对应 |

所以现在这套结构其实是：

- `任务类型`：计划层标签
- `action_type`：执行层动作

这两层分开本身是合理的，但命名和文档不够清楚，所以读起来会乱。

## 五、关于“当前卡点”的命名建议

当前计划协议里使用的是 `当前卡点`。  
这个词的问题在于，它容易让人理解成：

- 已经执行过了
- 已经撞到了失败
- 已经实测卡住了

但实际这里要表达的是：

- 当前为什么不能直接完成任务
- 当前最主要的阻塞是什么
- 还缺哪块条件、事实或输入

因此更合适的名字，我建议优先考虑：

| 候选名称 | 中文感觉 | 适合度 | 说明 |
| --- | --- | --- | --- |
| `当前阻塞` | 最直观、工程化 | 高 | 强调“为什么现在不能继续完成” |
| `当前关键阻塞` | 更正式 | 高 | 比 `当前阻塞` 更聚焦主要问题 |
| `当前待解决问题` | 更口语 | 中 | 范围稍宽，技术味没那么强 |
| `当前关键缺口` | 偏分析口吻 | 中 | 强调缺少的条件/事实 |
| `当前卡点` | 当前用词 | 中 | 不算错，但容易让人联想到“执行中途卡死” |

### 推荐结论

如果只改一个词，我最推荐：

- `当前阻塞`

原因是：

- 比 `当前卡点` 更中性
- 新计划的第一步也能自然成立
- 对“缺信息 / 缺事实 / 缺路线决策”都适用

## 六、为什么主 LLM 不再产出代码

这是这轮重构后最重要的职责边界。

现在的目标边界已经落到实现里：

- 主 LLM 只输出 JSON 调度命令
- `dispatch_compute` 只携带 `compute_request`
- 计算 Agent 负责生成、审查并执行计算代码

当前职责如下：

| 角色 | 当前职责 | 是否会产出代码 |
| --- | --- | --- |
| 主 LLM | 产出主调度动作和计算意图 | 不会，`dispatch_compute` 中禁止携带 `code` 或完整 `compute_task` |
| 计算 Agent | 生成代码、执行前审查、失败后重写、执行代码 | 会，初始生成和后续重写都由计算 Agent 负责 |
| Lean Agent | 证明执行 | 不负责 Python/C 代码 |

也就是说，当前架构是：

1. 主 LLM 决定“要不要进入计算”
2. 如果进入计算，主 LLM 输出 `compute_request`
3. 调度器把请求写成 `waiting_generation`
4. 计算 Agent 根据 `compute_request` 生成完整 `compute_task`
5. 计算 Agent 执行前审查该任务
6. 审查通过后，计算 Agent 执行 Python/C 代码并回写结果

### 现在为什么更清晰

因为当前协议里 `dispatch_compute` 被定义成：

- 只说“要算什么”
- 不允许携带可执行代码
- 不允许携带完整 `compute_task`

`compute_request` 只包含：

- `title`
- `goal`
- `expected_output`
- `context`
- `language_preference`
- `max_runtime_seconds`
- `estimated_seconds`

完整 `compute_task` 由计算 Agent 在下一步生成，其中才包含 `language`、`explanation`、`code` 和可执行参数。

### 当前实现判断

这轮改造后：

- 主 LLM 不再兼任计算任务编写器
- 计算链路内部形成“生成代码 -> 审查代码 -> 执行代码 -> 汇报结果”的闭环
- 用户意见导致代码变化时，也由计算 Agent 改写任务
- 执行前审查仍然是硬闸门，审查不通过不会执行本地代码

这里没有额外引入一个和计算 Agent 平级的“专门计算任务编写器”；代码生成是计算 Agent 的内部能力。

## 七、对当前结构的开发判断

目前我对这几个问题的判断是：

| 问题 | 现状是否能工作 | 是否建议后续调整 |
| --- | --- | --- |
| `ACTION_TYPES`、`_output_contract()` 和 `MAIN_CONTROLLER_ACTION_GUIDE` 是否一致 | 已对齐 | 后续新增动作时同步更新并保留导入校验 |
| `任务类型` 没有固定清单 | 能工作 | 可先不动，后续若计划质量不稳再收敛枚举 |
| `当前卡点` 这个名字不够准 | 能工作 | 建议改成 `当前阻塞` |
| 主 LLM 同时产出 `compute_task.code` | 已拆分 | 主 LLM 只派发计算意图，计算 Agent 负责代码生成、审查和执行 |

## 八、当前最适合的后续动作

基于这轮讨论，比较顺的后续演进顺序是：

1. 先把命名和文档理清
2. 再决定是否把 `当前卡点` 改成 `当前阻塞`
3. 继续细化计算 Agent 内部的生成、审查、执行日志格式
4. 最后再考虑把“工具选择”纳入主 LLM 两阶段流程

这样改动会更稳，不容易一口气牵动太多协议字段。
