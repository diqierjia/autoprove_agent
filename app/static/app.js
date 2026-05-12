const state = {
  blackboard: null,
  projects: [],
  treeRoot: null,
  nodes: new Map(),
  selectedNodeId: null,
  busy: false,
  autoRefreshSkipped: false,
  autoContinueInFlight: false,
  autoContinueAttempts: new Set(),
  logOpen: false,
  goalExpanded: false,
  showEmptyProjects: false,
  interventionModalOpen: false,
  interventionModalActiveId: "",
  interventionModalDismissedId: "",
  expandedSteps: new Set(),
  expandedStepsInitialized: false,
  expandedStepsSeed: "",
  finalReportMarkdown: "",
  finalReportRequested: false,
  treeDrag: {
    active: false,
    moved: false,
    x: 0,
    y: 0,
    left: 0,
    top: 0,
    suppressClick: false,
  },
  restoringScroll: false,
};

const $ = (id) => document.getElementById(id);
const workspaceParam = new URLSearchParams(window.location.search).get("workspace") || "";
const workspaceId = /^[A-Za-z0-9_-]{1,80}$/.test(workspaceParam) ? workspaceParam : "";
const ACTION_TYPE_LABELS = {
  plan: "制定计划",
  dispatch_proof: "派发证明",
  dispatch_compute: "派发计算",
  record_log: "记录状态",
  rollback_branch: "回滚分支",
  request_retry: "请求重试",
  request_user_intervention: "请求介入",
  complete: "完成判断",
};

function workspacePath(path) {
  if (!path.startsWith("/api/")) return path;
  if (!workspaceId) return path;
  const separator = path.includes("?") ? "&" : "?";
  return `${path}${separator}workspace=${encodeURIComponent(workspaceId)}`;
}

function workspaceUrl(id) {
  const url = new URL("/", window.location.origin);
  if (id) {
    url.searchParams.set("workspace", id);
  } else {
    url.searchParams.delete("workspace");
  }
  return url.pathname + url.search;
}

function actionTypeLabel(type) {
  return ACTION_TYPE_LABELS[String(type || "")] || String(type || "调度动作");
}

async function api(path, options = {}) {
  const response = await fetch(workspacePath(path), {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const payload = await response.json();
  if (!response.ok) {
    const error = new Error(payload.error || "请求失败");
    error.status = response.status;
    error.payload = payload;
    throw error;
  }
  return payload;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function text(value, fallback = "-") {
  return value === null || value === undefined || value === "" ? fallback : String(value);
}

function firstLine(value, fallback = "新项目") {
  const line = String(value || "").split(/\r?\n/).find((item) => item.trim());
  if (!line) return fallback;
  return line.length > 72 ? `${line.slice(0, 69)}...` : line;
}

function formatTime(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "-";
  return date.toLocaleString("zh-CN", { hour12: false });
}

function compactId(value) {
  const raw = String(value || "");
  if (!raw) return "-";
  const parts = raw.split("_");
  return parts.length >= 3 ? `${parts[0]}_${parts.at(-1)}` : raw.slice(0, 18);
}

function statusKind(value) {
  const raw = String(value || "").toLowerCase();
  if (raw.includes("介入") || raw.includes("intervention")) return "intervention";
  if (raw.includes("running") || raw.includes("运行") || raw.includes("计算中")) return "running";
  if (raw.includes("失败") || raw.includes("failed") || raw.includes("timeout") || raw.includes("超时") || raw.includes("mismatch") || raw.includes("error")) return "failed";
  if (raw.includes("跳过") || raw.includes("未执行") || raw.includes("skipped")) return "skipped";
  if (raw.includes("等待") || raw.includes("pending") || raw.includes("review") || raw.includes("审查")) return "pending";
  if (raw.includes("success") || raw.includes("完成") || raw.includes("已验证") || raw.includes("接受") || raw.includes("任务完成")) return "success";
  return "pending";
}

function statusLabel(kind, raw) {
  if (raw) return String(raw);
  return {
    success: "成功",
    failed: "失败",
    running: "进行中",
    intervention: "需要介入",
    skipped: "已跳过",
    pending: "等待",
  }[kind] || "等待";
}

function statusIcon(kind) {
  return {
    success: "✓",
    failed: "×",
    running: "↻",
    intervention: "!",
    skipped: "-",
    pending: "·",
  }[kind] || "·";
}

function tagClass(label) {
  const kind = statusKind(label);
  return kind === "pending" ? "" : kind;
}

function makeNode({
  id,
  title,
  status,
  tags = [],
  branchId = "Main",
  goal = "",
  actionSummary = "",
  agent = "系统",
  timestamp = "",
  runningTime = "",
  maxTime = "",
  estimatedTime = "",
  reasoning = "",
  error = "",
  computeResult = "",
  code = "",
  type = "node",
  raw = null,
  children = [],
}) {
  const kind = statusKind(status);
  return {
    id: String(id),
    title: title || "未命名节点",
    status: kind,
    statusText: statusLabel(kind, status),
    tags: tags.filter(Boolean).slice(0, 5),
    branchId,
    goal,
    actionSummary,
    agent,
    timestamp,
    runningTime,
    maxTime,
    estimatedTime,
    reasoning,
    error,
    computeResult,
    code,
    type,
    raw,
    children,
  };
}

function buildTree(data) {
  const main = data.mainline || {};
  const plan = data.current_plan || null;
  const steps = plan?.["执行步骤"] || [];
  const agents = data.current_agent_results || [];
  const pending = data.pending_tasks || [];
  const running = data.running_tasks || [];
  const interventions = data.interventions || [];
  const actions = data.recent_actions || [];
  const planVersion = plan?.["计划版本"] || main.current_plan_version || "未生成计划";
  const rootStatus = data.final_conclusion ? "任务完成" : main.waiting_user_intervention ? "等待用户介入" : main.overall_status || "未开始";
  const root = makeNode({
    id: `plan:${planVersion}`,
    title: plan ? `制定执行计划 ${planVersion}` : "等待输入项目目标",
    status: rootStatus,
    tags: [main.overall_status || "未开始", planVersion],
    branchId: main.current_branch || "branch_main",
    goal: main.current_goal || "新项目尚未提交目标。",
    actionSummary: plan?.["主证明路线"] || main.current_blocker || "提交目标后，主 LLM 会生成计划并自动推进。",
    agent: "主 LLM",
    timestamp: plan?.["创建时间"] || data.updated_at,
    reasoning: plan?.["当前卡点"] || "",
    type: "plan",
    raw: plan,
    children: [],
  });

  const rootActions = actions
    .filter((item) => item.action_type === "plan" && (!item.plan_version || item.plan_version === planVersion))
    .map(actionToNode)
    .sort((left, right) => compareTimestamp(left.timestamp, right.timestamp));
  if (rootActions.length) root.actionChildren = rootActions;

  if (!steps.length) return root;

  root.children = steps.map((step, index) => {
    const stepId = String(step["步骤编号"] || index + 1);
    const relatedAgents = agents.filter((item) => belongsToPlanStep(item, stepId, step));
    const relatedPending = pending.filter((item) => belongsToPlanStep(item, stepId, step));
    const relatedRunning = running.filter((item) => belongsToPlanStep(item, stepId, step));
    const relatedInterventions = interventions.filter((item) => belongsToPlanStep(item, stepId, step));
    const interventionActionIds = new Set(relatedInterventions.map((item) => item.action_id));
    const relatedActions = actions.filter((item) => {
      if (!belongsToPlanStep(item, stepId, step)) return false;
      if (item.action_type === "plan") return false;
      if (item.action_type === "request_user_intervention" && interventionActionIds.has(item.action_id)) return false;
      return true;
    });
    const stepStatus = inferStepStatus({
      data,
      stepId,
      relatedAgents,
      relatedPending,
      relatedRunning,
      relatedInterventions,
      relatedActions,
    });
    const stepNode = makeNode({
      id: `step:${stepId}`,
      title: `${stepId}. ${step["任务类型"] || "步骤"}`,
      status: stepStatus,
      tags: [step["任务类型"] || "步骤", stepStatus],
      branchId: main.current_branch || "branch_main",
      goal: step["内容"] || "",
      actionSummary: step["预期产出"] || "",
      agent: "计划步骤",
      timestamp: plan?.["创建时间"] || data.updated_at,
      reasoning: "",
      type: "step",
      raw: step,
      children: [],
    });

    stepNode.children.push(...relatedActions.slice(-4).map(actionToNode));
    stepNode.children.push(...relatedPending.map(taskToNode));
    stepNode.children.push(...relatedRunning.filter((item) => !relatedPending.some((task) => task.result_id === item.result_id)).map(taskToNode));
    stepNode.children.push(...relatedAgents.map(agentToNode));
    stepNode.children.push(...relatedInterventions.map(interventionToNode));

    const deduped = [];
    const seen = new Set();
    for (const child of stepNode.children) {
      if (seen.has(child.id)) continue;
      seen.add(child.id);
      deduped.push(child);
    }
    stepNode.children = deduped
      .slice(-24)
      .sort((left, right) => compareTimestamp(left.timestamp, right.timestamp));
    return stepNode;
  });

  if (data.final_conclusion) {
    root.children.push(makeNode({
      id: "final-report",
      title: "最终报告",
      status: "任务完成",
      tags: ["最终报告", "可下载"],
      branchId: main.current_branch || "branch_main",
      goal: data.report?.question || main.current_goal || "",
      actionSummary: data.final_conclusion,
      agent: "主 LLM",
      timestamp: data.updated_at,
      reasoning: data.report?.answer || data.final_conclusion,
      type: "report",
      raw: {
        ...(data.report || {}),
        report_markdown: data.final_report_markdown || state.finalReportMarkdown || "",
        report_download_url: resolvedFinalReportUrl(data),
      },
    }));
  }

  return root;
}

function actionChildrenForNode(node) {
  return node.type === "plan" ? (node.actionChildren || []) : (node.children || []);
}

function itemStepId(item) {
  return String(item?.task?.step_id || item?.step_id || "");
}

function belongsToPlanStep(item, stepId, step) {
  // 优先使用后端提供的 resolved_step_id（精确匹配）
  const resolvedId = String(item?.resolved_step_id || "");
  if (resolvedId) return resolvedId === stepId;

  // 无 resolved_step_id 时，尝试从 item 自身字段匹配
  const direct = String(item?.task?.step_id || item?.step_id || item?.payload?.step_id || "") === stepId;
  if (direct) return true;

  // 最后才做模糊匹配（仅用于兼容旧数据）
  const type = String(step["任务类型"] || "").toLowerCase();
  const content = String(step["内容"] || "").toLowerCase();
  const source = String(item?.source_module || item?.action_type || "").toLowerCase();
  const title = String(item?.task?.title || item?.compute_request?.title || item?.payload?.compute_request?.title || item?.payload?.compute_task?.title || item?.payload?.proof_task?.theorem || item?.result_summary || "").toLowerCase();
  if (type.includes("计算") && (source.includes("compute") || source.includes("计算"))) return true;
  if ((type.includes("证明") || content.includes("lean")) && (source.includes("proof") || source.includes("证明"))) return true;
  if ((type.includes("介入") || content.includes("确认")) && (source.includes("intervention") || source.includes("request_user"))) return true;
  return false;
}

function inferStepStatus({ data, stepId, relatedAgents, relatedPending, relatedRunning, relatedInterventions, relatedActions }) {
  if (relatedRunning.length) return "运行中";
  if (relatedPending.length) return "等待审查";
  if (data.active_intervention && String(data.active_intervention.payload?.step_id || data.active_intervention.step_id || "") === stepId) return "等待用户介入";
  if (relatedInterventions.length && (data.mainline || {}).waiting_user_intervention) return "等待用户介入";
  if ((relatedActions || []).some((item) => item.payload?.plan_step_status === "skipped")) return "已跳过";
  const latest = relatedAgents.at(-1);
  if (latest) return latest.status || latest.summary || "完成";
  if (data.final_conclusion) return "未执行";
  if (String((data.mainline || {}).current_step || "") === stepId) return "进行中";
  return "等待";
}

function actionToNode(action) {
  const payload = action.payload || {};
  return makeNode({
    id: `action:${action.action_id}`,
    title: actionTitle(action),
    status: action.action_type === "request_user_intervention" ? "等待用户介入" : "success",
    tags: [actionTypeLabel(action.action_type), action.plan_version].filter(Boolean),
    branchId: action.branch_id || "branch_main",
    goal: payload.compute_request?.goal || payload.compute_task?.explanation || payload.proof_task?.theorem || payload.question || payload.new_goal || "",
    actionSummary: payload.message || payload.summary || payload.reason || "",
    agent: "主 LLM (调度)",
    timestamp: action.timestamp,
    reasoning: stringifySmall(payload.details || payload.context || ""),
    error: "",
    computeResult: "",
    code: payload.compute_task?.code || payload.compute_task?.code_preview || payload.proof_task?.code || "",
    type: "action",
    raw: action,
  });
}

function actionTitle(action) {
  const type = action.action_type;
  const payload = action.payload || {};
  if (type === "plan") return "制定执行计划";
  if (type === "dispatch_compute") return `[派发计算] ${payload.compute_request?.title || payload.compute_task?.title || "未命名"}`;
  if (type === "dispatch_proof") return `[派发证明] ${payload.proof_task?.theorem || "未命名"}`;
  if (type === "record_log") return `[记录日志] ${firstLine(payload.message, "状态更新")}`;
  if (type === "rollback_branch") return `[回滚分支] ${payload.new_goal || "返回上层"}`;
  if (type === "request_retry") return `[请求重试] ${payload.reason || "再次尝试"}`;
  if (type === "request_user_intervention") return `[请求介入] ${firstLine(payload.question, "需要确认")}`;
  if (type === "complete") return `[完成任务] ${firstLine(payload.summary, "达成目标")}`;
  return actionTypeLabel(type);
}

function taskToNode(item) {
  const task = item.task || {};
  const request = item.compute_request || {};
  const runtime = item.runtime || {};
  return makeNode({
    id: `task:${item.result_id}`,
    title: `[执行中] ${task.title || request.title || task.theorem_name || item.summary || "计算任务"}`,
    status: item.status || "等待审查",
    tags: item.labels || [item.status, task.language].filter(Boolean),
    branchId: item.branch_id || "branch_main",
    goal: task.explanation || request.goal || task.statement || item.summary || "",
    actionSummary: item.summary || "任务等待处理。",
    agent: item.source_module || "计算 Agent",
    timestamp: item.updated_at || item.timestamp,
    runningTime: runtime.elapsed_seconds !== undefined ? `${runtime.elapsed_seconds}s` : "",
    maxTime: runtime.max_runtime_seconds ? `${runtime.max_runtime_seconds}s` : "",
    estimatedTime: runtime.estimated_seconds ? `${runtime.estimated_seconds}s` : "",
    reasoning: reviewSummary(item),
    error: item.stderr || item.error || "",
    computeResult: [item.stdout, item.stderr].filter(Boolean).join("\n"),
    code: task.code_preview || task.code || "",
    type: "task",
    raw: item,
  });
}

function agentToNode(item) {
  const task = item.task || {};
  const runtime = item.runtime || {};
  const taskTitle = task.title || task.theorem_name || firstLine(task.goal || task.statement || task.content || "", item.source_module || "任务执行");
  return makeNode({
    id: `agent:${item.result_id}`,
    title: `[执行结果] ${taskTitle}`,
    status: item.status || item.summary || "等待",
    tags: item.labels || [item.status].filter(Boolean),
    branchId: item.branch_id || "branch_main",
    goal: task.explanation || task.goal || task.statement || task.content || "",
    actionSummary: item.summary || "",
    agent: item.source_module || "Agent",
    timestamp: item.updated_at || item.timestamp,
    runningTime: runtime.elapsed_seconds !== undefined ? `${runtime.elapsed_seconds}s` : "",
    maxTime: runtime.max_runtime_seconds ? `${runtime.max_runtime_seconds}s` : "",
    estimatedTime: runtime.estimated_seconds ? `${runtime.estimated_seconds}s` : "",
    reasoning: reviewSummary(item),
    error: [item.error_class, item.stderr].filter(Boolean).join("\n"),
    computeResult: [item.stdout, item.stderr].filter(Boolean).join("\n"),
    code: task.code_preview || task.code || "",
    type: "agent",
    raw: item,
  });
}

function interventionToNode(action) {
  const payload = action.payload || {};
  return makeNode({
    id: `intervention:${action.action_id}`,
    title: payload.question || action.result_summary || "用户介入请求",
    status: "等待用户介入",
    tags: ["用户介入", action.plan_version].filter(Boolean),
    branchId: action.branch_id || "branch_main",
    goal: stringifySmall(payload.context || payload.context_summary || ""),
    actionSummary: action.result_summary || payload.question || "",
    agent: "主 LLM",
    timestamp: action.timestamp,
    reasoning: stringifySmall(payload.options || payload.user_prompt || payload.context || ""),
    type: "intervention",
    raw: action,
  });
}

function reviewSummary(item) {
  const review = item.review_state || {};
  const revision = item.revision_state || {};
  return [
    review.summary || review.latest_review?.summary,
    revision.summary,
  ].filter(Boolean).join("\n");
}

function statusInsight(node, data) {
  const raw = node.raw || {};
  const status = String(raw.status || node.statusText || "").toLowerCase();
  if (status.includes("target_mismatch")) {
    return {
      tone: "yellow",
      title: "当前状态解释",
      text: "Lean 编译本身通过了，但目标一致性检查失败。通常表示它证明的命题不是当前计划要证明的命题，或下发的 Lean statement 为空/过弱，不能当作证明完成。",
    };
  }
  if (raw.error_class === "invalid_proof_task") {
    return {
      tone: "yellow",
      title: "当前状态解释",
      text: "数学证明任务没有携带可编译的 Lean theorem statement，系统已拒绝运行占位定理。下一步应该重新生成明确的 Lean 命题，或先让数学推导模块给出纸面推导。",
    };
  }
  if (node.status === "running") {
    const runtime = raw.runtime || {};
    const started = runtime.started_at ? `开始时间：${formatTime(runtime.started_at)}` : "";
    const max = runtime.max_runtime_seconds ? `最大运行时间：${runtime.max_runtime_seconds}s` : "";
    return {
      tone: "blue",
      title: "当前状态解释",
      text: ["任务仍在后台执行，自动刷新会继续拉取结果。", started, max].filter(Boolean).join("\n"),
    };
  }
  const blocker = data?.status?.current_blocker || data?.mainline?.current_blocker || "";
  if ((node.type === "plan" || node.type === "step") && blocker) {
    return {
      tone: "",
      title: "当前卡点",
      text: blocker,
    };
  }
  return null;
}

function renderStatusInsight(node, data) {
  const insight = statusInsight(node, data);
  return insight ? renderDetailBlock(insight.title, insight.text, insight.tone) : "";
}

function renderAgentDiagnostics(node) {
  if (node.type !== "agent" && node.type !== "task") return "";
  const raw = node.raw || {};
  const task = raw.task || {};
  const rows = [
    ["结果状态", raw.status || node.statusText],
    ["错误分类", raw.error_class],
    ["目标一致", raw.target_aligned === true ? "是" : raw.target_aligned === false ? "否" : ""],
    ["Lean 文件", raw.lean_file],
    ["步骤", task.step_id || raw.resolved_step_id],
    ["最大运行时间", raw.runtime?.max_runtime_seconds ? `${raw.runtime.max_runtime_seconds}s` : ""],
  ].filter(([, value]) => value !== null && value !== undefined && value !== "");
  if (!rows.length) return "";
  return `
    <div class="panel-section">
      <div class="detail-block">
        <h4>执行诊断</h4>
        <div class="diagnostic-grid">
          ${rows.map(([label, value]) => `
            <div class="diagnostic-row">
              <span>${escapeHtml(label)}</span>
              <strong>${escapeHtml(value)}</strong>
            </div>
          `).join("")}
        </div>
      </div>
    </div>
  `;
}

function stringifySmall(value) {
  if (!value) return "";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function indexNodes(root) {
  const nodes = new Map();
  const visit = (node) => {
    nodes.set(node.id, node);
    (node.children || []).forEach(visit);
  };
  visit(root);
  return nodes;
}

function defaultSelectedNode(root, nodes, data) {
  const preferred = [
    data.active_intervention ? `intervention:${data.active_intervention.action_id}` : "",
    ...(data.running_tasks || []).map((item) => `task:${item.result_id}`),
    ...(data.pending_tasks || []).map((item) => `task:${item.result_id}`),
    data.latest_result ? `agent:${data.latest_result.result_id}` : "",
    data.final_conclusion ? "final-report" : "",
    `step:${(data.mainline || {}).current_step || ""}`,
    root.id,
  ].filter(Boolean);
  return preferred.find((id) => nodes.has(id)) || root.id;
}

function ensureExpandedSteps(root, data) {
  const expandableSteps = (root.children || []).filter((node) => node.type === "step" && (node.children || []).length);
  const validStepIds = new Set(expandableSteps.map((node) => node.id));
  if ((root.actionChildren || []).length) validStepIds.add(root.id);
  state.expandedSteps = new Set([...state.expandedSteps].filter((id) => validStepIds.has(id)));

  const currentStepId = `step:${(data.mainline || {}).current_step || ""}`;
  const selectedParentId = findParentStepId(root, state.selectedNodeId);
  const activeStep = expandableSteps.find((node) => ["running", "intervention", "failed"].includes(node.status));
  const candidates = [
    selectedParentId,
    currentStepId,
    activeStep?.id,
    expandableSteps[0]?.id,
  ].filter(Boolean);

  const initialStep = candidates.find((id) => validStepIds.has(id));
  const expansionSeed = `${(data.mainline || {}).current_plan_version || "no-plan"}|${(data.mainline || {}).current_step || ""}`;
  if ((root.actionChildren || []).length) {
    state.expandedSteps.add(root.id);
  }
  if ((!state.expandedStepsInitialized || state.expandedStepsSeed !== expansionSeed) && initialStep) {
    state.expandedSteps.add(initialStep);
  }
  state.expandedStepsInitialized = true;
  state.expandedStepsSeed = expansionSeed;
}

function findParentStepId(root, nodeId) {
  if (!nodeId) return "";
  for (const stepNode of root.children || []) {
    if (stepNode.id === nodeId) return stepNode.id;
    if ((stepNode.children || []).some((child) => child.id === nodeId)) return stepNode.id;
  }
  return "";
}

function compareTimestamp(left, right) {
  const leftTime = Date.parse(left || "");
  const rightTime = Date.parse(right || "");
  const safeLeft = Number.isFinite(leftTime) ? leftTime : 0;
  const safeRight = Number.isFinite(rightTime) ? rightTime : 0;
  return safeLeft - safeRight;
}

function syncInterventionModalState(data) {
  const activeId = data.active_intervention?.action_id || "";
  if (!activeId) {
    state.interventionModalOpen = false;
    state.interventionModalActiveId = "";
    state.interventionModalDismissedId = "";
    return;
  }
  if (state.interventionModalActiveId !== activeId) {
    state.interventionModalActiveId = activeId;
    state.interventionModalOpen = state.interventionModalDismissedId !== activeId;
  }
}

function currentPlanningHint() {
  return state.blackboard?.ui_hints?.planning || {};
}

function resolvedFinalReportUrl(data = state.blackboard) {
  if (!data) return "";
  return data.final_report_download_url || (data.final_conclusion ? "/api/report/final.md" : "");
}

async function ensureFinalReportLoaded() {
  const data = state.blackboard;
  if (!data?.final_conclusion) {
    state.finalReportMarkdown = "";
    state.finalReportRequested = false;
    return;
  }
  if (data.final_report_markdown) {
    state.finalReportMarkdown = data.final_report_markdown;
    state.finalReportRequested = true;
    return;
  }
  if (state.finalReportMarkdown || state.finalReportRequested) return;
  state.finalReportRequested = true;
  try {
    const response = await fetch(workspacePath("/api/report/final.md"));
    if (!response.ok) return;
    const markdown = await response.text();
    state.finalReportMarkdown = markdown;
    if (state.blackboard) {
      state.blackboard.final_report_markdown = markdown;
      if (!state.blackboard.final_report_download_url) {
        state.blackboard.final_report_download_url = "/api/report/final.md";
      }
    }
    render();
  } catch (error) {
    console.warn("final report fetch failed", error);
  }
}

function findInterventionResponse(data, action) {
  const actionId = action?.action_id || action?.raw?.action_id || "";
  if (!actionId) return null;
  return [...(data.user_interactions || [])]
    .reverse()
    .find((item) => String(item.intent_location || "") === `intervention:${actionId}`) || null;
}

function render() {
  const data = state.blackboard;
  if (!data) return;
  const restore = captureInteractiveState();
  const root = buildTree(data);
  const nodes = indexNodes(root);
  state.treeRoot = root;
  state.nodes = nodes;
  if (!state.selectedNodeId || !nodes.has(state.selectedNodeId)) {
    state.selectedNodeId = defaultSelectedNode(root, nodes, data);
  }
  ensureExpandedSteps(root, data);
  syncInterventionModalState(data);

  renderWorkspaceList(state.projects);
  renderHeader(data);
  renderSummary(data);
  renderTree(root);
  renderNodePanel(nodes.get(state.selectedNodeId) || root, data);
  renderRawLog(data.recent_actions || []);
  renderDownloadLink(resolvedFinalReportUrl(data));
  renderInterventionModal(data);
  restoreInteractiveState(restore);
  bindDynamicEvents();
  updateRefreshState();
  scheduleAutoContinue(data);
  void ensureFinalReportLoaded();
}

function renderWorkspaceList(projects) {
  const target = $("workspaceList");
  if (!target) return;
  if (!projects.length) {
    target.innerHTML = `<div class="sidebar-empty">暂无项目</div>`;
    $("workspaceHint").textContent = "点击新建证明任务开始。";
    return;
  }
  const current = projects.find((item) => item.workspace === workspaceId);
  $("workspaceHint").textContent = current ? `当前：${current.title || current.workspace}` : `当前：${workspaceId}`;
  const visibleProjects = [];
  const emptyProjects = [];
  projects.forEach((project) => {
    const id = project.workspace || "main";
    const isCurrent = id === workspaceId;
    if (project.is_empty && !isCurrent) {
      emptyProjects.push(project);
    } else {
      visibleProjects.push(project);
    }
  });
  if (state.showEmptyProjects) visibleProjects.push(...emptyProjects);
  const hiddenEmptyCount = state.showEmptyProjects ? 0 : emptyProjects.length;
  target.innerHTML = `
    ${visibleProjects.map(renderWorkspaceItem).join("")}
    ${emptyProjects.length ? `
      <button class="empty-project-toggle" type="button" data-toggle-empty-projects>
        ${state.showEmptyProjects ? "收起空项目" : `隐藏 ${hiddenEmptyCount} 个空项目`}
      </button>
    ` : ""}
  `;
}

function renderWorkspaceItem(project) {
  const id = project.workspace || "main";
  const active = id === workspaceId;
  const deletable = true;
  return `
    <div class="workspace-row ${active ? "active" : ""}">
      <a class="workspace-item ${active ? "active" : ""}" href="${escapeHtml(workspaceUrl(id))}" title="${escapeHtml(project.goal || project.title || id)}">
        <strong>${escapeHtml(project.title || id)}</strong>
        <span>${escapeHtml(project.status || "未开始")}${project.active_task_count ? ` · ${project.active_task_count} 个运行任务` : ""}</span>
        <small>${escapeHtml(project.updated_at ? formatTime(project.updated_at) : "未同步")}${project.is_empty ? " · 空项目" : ""}</small>
      </a>
      ${deletable ? `<button class="workspace-delete" type="button" data-delete-workspace="${escapeHtml(id)}" title="删除项目及其全局日志">删除</button>` : ""}
    </div>
  `;
}

function renderHeader(data) {
  const main = data.mainline || {};
  const title = firstLine(main.current_goal, "新项目");
  $("projectTitle").textContent = title;
  const badge = $("statusBadge");
  const kind = statusKind(main.overall_status);
  badge.textContent = main.overall_status || "未开始";
  badge.className = `status-badge ${kind === "pending" ? "" : kind}`;
}

function renderSummary(data) {
  const main = data.mainline || {};
  const goal = $("currentGoal");
  goal.textContent = text(main.current_goal, "尚未输入项目目标");
  goal.classList.toggle("expanded", state.goalExpanded);
  const toggle = $("goalToggle");
  if (toggle) {
    toggle.textContent = state.goalExpanded ? "收起" : "展开";
    toggle.hidden = String(main.current_goal || "").length < 80;
  }
  $("currentStep").textContent = text(main.current_step, "无");
  $("currentBlocker").textContent = text(main.current_blocker, "无");
}

function renderTree(root) {
  $("branchTreeCanvas").innerHTML = renderPipeline(root);
}

function renderPipeline(root) {
  const sequence = [root, ...(root.children || [])];
  const branches = collectBranchIds(root);
  return `
    <div class="pipeline" role="list" aria-label="串行推导流水线">
      ${sequence.map((node, index) => `
        ${index ? `<div class="pipeline-link ${linkStatusClass(sequence[index - 1], node)}" aria-hidden="true"><span></span></div>` : ""}
        ${renderPipelineNode(node, index)}
      `).join("")}
    </div>
    ${branches.length > 1 ? renderBranchLegend(branches) : ""}
  `;
}

function renderPipelineNode(node, index) {
  const children = actionChildrenForNode(node);
  const canExpand = (node.type === "step" || node.type === "plan") && children.length > 0;
  const expanded = state.expandedSteps.has(node.id);
  return `
    <div class="pipeline-column ${node.type}" role="listitem">
      ${renderNodeCard(node, { canExpand, expanded, childCount: children.length, index })}
      ${canExpand ? (expanded ? renderActionStack(node) : renderActionRollup(node)) : ""}
    </div>
  `;
}

function renderPlanningIndicator(node) {
  const planning = currentPlanningHint();
  if (node.type !== "plan" || !planning.active) return "";
  return `
    <div class="planning-indicator" aria-label="${escapeHtml(planning.label || "主 LLM 正在制定计划")}">
      <div class="planning-copy">
        <strong>${escapeHtml(planning.label || "主 LLM 正在制定计划")}</strong>
        <small>${escapeHtml(planning.reason || "系统将自动生成或更新计划。")}</small>
      </div>
      <div class="planning-bar" aria-hidden="true"><span></span></div>
    </div>
  `;
}

function renderNodeCard(node, options = {}) {
  const { canExpand = false, expanded = false, childCount = 0, index = 0 } = options;
  const selected = node.id === state.selectedNodeId;
  const classification = classifyNode(node);
  return `
    <article class="node-card ${node.status} ${classification.key} ${selected ? "selected" : ""}" data-node-id="${escapeHtml(node.id)}" role="button" tabindex="0">
      <span class="branch-chip">${escapeHtml(branchLabel(node.branchId))}</span>
      <div class="node-head">
        <span class="node-status-icon">${escapeHtml(statusIcon(node.status))}</span>
        <div class="node-title-wrap">
          <div class="node-kicker">${escapeHtml(stageLabel(node, index))}</div>
          <div class="node-title">${escapeHtml(node.title)}</div>
        </div>
        ${canExpand ? `
          <button class="step-expand" type="button" data-toggle-step="${escapeHtml(node.id)}" aria-expanded="${expanded ? "true" : "false"}" title="${expanded ? "折叠动作" : "展开动作"}">
            <span>${expanded ? "-" : "+"}</span>
            <small>${escapeHtml(childCount)}</small>
          </button>
        ` : `<span class="node-id">${escapeHtml(compactId(node.id))}</span>`}
      </div>
      ${renderTags(node.tags)}
      ${node.actionSummary ? `<div class="node-summary">${escapeHtml(node.actionSummary)}</div>` : ""}
      ${renderPlanningIndicator(node)}
      ${node.type === "report" ? renderReportNodeActions(node) : ""}
      ${canExpand ? `<div class="step-count">${expanded ? "已展开" : "已折叠"} ${escapeHtml(childCount)} 个底层动作/重试</div>` : ""}
      ${node.runningTime || node.maxTime || node.estimatedTime ? `
        <div class="node-metrics">
          ${node.runningTime ? `<span>已运行 ${escapeHtml(node.runningTime)}</span>` : ""}
          ${node.maxTime ? `<span>上限 ${escapeHtml(node.maxTime)}</span>` : ""}
          ${node.estimatedTime ? `<span>预估 ${escapeHtml(node.estimatedTime)}</span>` : ""}
        </div>
      ` : ""}
    </article>
  `;
}

function renderReportNodeActions(node) {
  const downloadUrl = node.raw?.report_download_url || "";
  return `
    <div class="node-inline-actions">
      <button class="button button-primary button-tiny" type="button" data-open-report-node="${escapeHtml(node.id)}">查看报告</button>
      ${downloadUrl ? `<a class="button button-tiny" href="${escapeHtml(workspacePath(downloadUrl))}" download data-download-report>下载报告</a>` : ""}
    </div>
  `;
}

function renderActionStack(stepNode) {
  const children = actionChildrenForNode(stepNode);
  return `
    <div class="action-stack" aria-label="${escapeHtml(stepNode.title)} 的底层动作">
      ${children.map((child, index) => renderActionRow(child, index)).join("")}
    </div>
  `;
}

function renderActionRollup(stepNode) {
  const summary = summarizeActions(actionChildrenForNode(stepNode));
  if (!summary.length) return "";
  return `
    <div class="action-rollup">
      ${summary.map((item) => `<span class="error-chip ${escapeHtml(item.key)}">${escapeHtml(item.label)} ${escapeHtml(item.count)}</span>`).join("")}
    </div>
  `;
}

function renderActionRow(node, index) {
  const selected = node.id === state.selectedNodeId;
  const classification = classifyNode(node);
  const duration = node.runningTime || node.estimatedTime || "";
  const timeLabel = duration || (node.timestamp ? formatTime(node.timestamp) : "");
  return `
    <button class="action-row ${node.status} ${classification.key} ${selected ? "selected" : ""}" data-node-id="${escapeHtml(node.id)}" type="button">
      <span class="action-index">${escapeHtml(index + 1)}</span>
      <span class="action-main">
        <strong>${escapeHtml(actionVerb(node))}</strong>
        <small>${escapeHtml(actionSubtitle(node))}</small>
      </span>
      <span class="action-side">
        <span class="error-chip ${escapeHtml(classification.key)}">${escapeHtml(classification.label)}</span>
        ${timeLabel ? `<span class="action-time">${escapeHtml(timeLabel)}</span>` : ""}
      </span>
    </button>
  `;
}

function summarizeActions(nodes) {
  const order = ["system-error", "math-error", "failed", "intervention", "running", "pending", "success"];
  const counts = new Map();
  nodes.forEach((node) => {
    const item = classifyNode(node);
    counts.set(item.key, { ...item, count: (counts.get(item.key)?.count || 0) + 1 });
  });
  return order.map((key) => counts.get(key)).filter(Boolean);
}

function classifyNode(node) {
  if (node.status === "success") return { key: "success", label: "通过" };
  if (node.status === "running") return { key: "running", label: "运行中" };
  if (node.status === "intervention") return { key: "intervention", label: "用户介入" };
  const raw = node.raw || {};
  const payload = raw.payload || {};
  const review = raw.review_state || {};
  const haystack = [
    node.title,
    node.statusText,
    node.actionSummary,
    node.reasoning,
    node.error,
    node.computeResult ? node.computeResult.slice(0, 1200) : "",
    raw.summary,
    raw.status,
    raw.error_class,
    raw.stderr,
    raw.result_summary,
    raw.reason,
    payload.message,
    payload.question,
    payload.compute_request?.title,
    payload.compute_request?.goal,
    payload.compute_task?.title,
    payload.compute_task?.explanation,
    payload.proof_task?.theorem,
    review.summary,
    review.latest_review?.summary,
  ].filter(Boolean).join(" ").toLowerCase();

  if (/(payload missing|non-json|llm action failed|llm 不可用|返回无效动作|动作校验失败|执行器异常|编译器异常|contract|执行失败|校验失败|解析失败|不合法|不可用)/i.test(haystack)) {
    return { key: "system-error", label: "系统错误" };
  }
  if (/(target_mismatch|target mismatch|tactic.*failed|unsolved goals|goal mismatch|逻辑错误|证明失败|目标一致性.*失败|推导失败|反例)/i.test(haystack)) {
    return { key: "math-error", label: "数学错误" };
  }
  if (node.status === "failed") return { key: "failed", label: "失败" };
  return { key: "pending", label: "等待" };
}

function actionVerb(node) {
  const rawType = node.raw?.action_type || "";
  if (rawType) return actionTypeLabel(rawType);
  if (node.type === "task") return "任务排队/执行";
  if (node.type === "agent" && String(node.agent || "").includes("计算")) return "计算结果";
  if (node.type === "agent" && String(node.agent || "").includes("证明")) return "证明结果";
  if (node.type === "intervention") return "用户介入";
  return node.agent || node.type || "动作";
}

function actionSubtitle(node) {
  const candidates = [node.title, node.actionSummary, node.goal].filter(Boolean);
  return firstLine(candidates.find(Boolean), "查看详情");
}

function stageLabel(node, index) {
  if (node.type === "plan") return "起点 · 主 LLM";
  if (node.type === "report") return "终点 · 最终报告";
  if (node.type === "input") return "等待输入";
  if (node.type === "step") return `步骤 ${index} · ${node.agent || "系统"}`;
  return node.agent || "系统";
}

function branchLabel(value) {
  const id = String(value || "branch_main");
  return id === "branch_main" || id === "Main" ? "主线" : id;
}

function collectBranchIds(root) {
  const ids = new Set();
  const visit = (node) => {
    if (node.branchId) ids.add(node.branchId);
    (node.children || []).forEach(visit);
  };
  visit(root);
  return [...ids];
}

function renderBranchLegend(branches) {
  return `
    <div class="branch-map">
      ${branches.map((branch) => `<span>${escapeHtml(branchLabel(branch))}</span>`).join("")}
    </div>
  `;
}

function linkStatusClass(previous, next) {
  if (previous.status === "failed" || next.status === "failed") return "failed";
  if (next.status === "running") return "running";
  if (next.status === "intervention") return "intervention";
  if (next.status === "skipped") return "skipped";
  if (previous.status === "success" && next.status === "success") return "success";
  return "";
}

function renderTags(tags) {
  if (!tags || !tags.length) return "";
  return `<div class="node-tags">${tags.map((label) => `<span class="tag ${tagClass(label)}">${escapeHtml(label)}</span>`).join("")}</div>`;
}

function isComputeExecutionNode(node) {
  const raw = node.raw || {};
  const task = raw.task || raw.payload?.compute_task || {};
  const request = raw.compute_request || raw.payload?.compute_request || {};
  const text = [
    node.agent,
    node.title,
    node.actionSummary,
    raw.source_module,
    raw.summary,
    task.language,
    task.title,
    request.title,
    request.goal,
  ].filter(Boolean).join(" ").toLowerCase();
  if (task.language && String(task.language).toLowerCase() !== "lean") return true;
  return /(compute|python|c_openmp|openmp|搜索|计算|walsh|bent)/.test(text);
}

function sortNodesByTime(nodes, direction = "desc") {
  const sorted = [...nodes].sort((left, right) => compareTimestamp(left.timestamp, right.timestamp));
  return direction === "desc" ? sorted.reverse() : sorted;
}

function uniqueNodes(nodes) {
  const seen = new Set();
  const result = [];
  nodes.forEach((node) => {
    if (!node || seen.has(node.id)) return;
    seen.add(node.id);
    result.push(node);
  });
  return result;
}

function collectComputeArtifacts(data, focusNode) {
  const agentNodes = (data.current_agent_results || []).map(agentToNode);
  const taskNodes = [...(data.running_tasks || []), ...(data.pending_tasks || [])].map(taskToNode);
  let nodes = uniqueNodes([...agentNodes, ...taskNodes]).filter((node) => isComputeExecutionNode(node) && (node.computeResult || node.code || node.error));
  if (focusNode.type === "task" || focusNode.type === "agent") {
    return isComputeExecutionNode(focusNode) ? [focusNode] : [];
  }
  if (focusNode.type === "step") {
    const stepId = String(focusNode.raw?.["步骤编号"] || focusNode.id.replace("step:", ""));
    nodes = nodes.filter((node) => belongsToPlanStep(node.raw || {}, stepId, focusNode.raw || {}));
  }
  if (focusNode.type === "intervention") {
    nodes = collectInterventionEvidenceNodes(data, focusNode.raw).filter((node) => isComputeExecutionNode(node));
  }
  return sortNodesByTime(nodes, "desc").slice(0, 3);
}

function renderComputeArtifacts(title, nodes) {
  if (!nodes.length) return "";
  return `
    <div class="panel-section">
      <div class="detail-block">
        <h4>${escapeHtml(title)}</h4>
        <div class="artifact-stack">
          ${nodes.map(renderArtifactCard).join("")}
        </div>
      </div>
    </div>
  `;
}

function renderArtifactCard(node) {
  const classification = classifyNode(node);
  return `
    <section class="artifact-card">
      <div class="artifact-head">
        <div>
          <strong>${escapeHtml(node.title)}</strong>
          <span>${escapeHtml(node.agent || "Agent")} · ${escapeHtml(node.timestamp ? formatTime(node.timestamp) : "-")}</span>
        </div>
        <span class="error-chip ${escapeHtml(classification.key)}">${escapeHtml(classification.label)}</span>
      </div>
      ${node.actionSummary ? `<div class="detail-text">${escapeHtml(node.actionSummary)}</div>` : ""}
      ${node.error ? `<div class="artifact-block"><h5>错误输出</h5><pre class="custom-scrollbar">${escapeHtml(node.error)}</pre></div>` : ""}
      ${node.computeResult ? `<div class="artifact-block"><h5>执行输出</h5><pre class="custom-scrollbar">${escapeHtml(node.computeResult)}</pre></div>` : ""}
      ${node.code ? `<div class="artifact-block"><h5>执行代码</h5><pre class="custom-scrollbar">${escapeHtml(node.code)}</pre></div>` : ""}
    </section>
  `;
}

function collectInterventionEvidenceNodes(data, action) {
  const recentActions = (data.recent_actions || []).map(actionToNode);
  const taskNodes = [...(data.running_tasks || []), ...(data.pending_tasks || []), ...(data.current_agent_results || [])]
    .map((item) => item.result_id ? agentOrTaskNode(item) : null)
    .filter(Boolean);
  const stepId = String(action?.payload?.step_id || action?.step_id || "");
  const affected = new Set([stepId, ...(action?.payload?.affected_chain || []).map((item) => String(item))].filter(Boolean));
  let matches = uniqueNodes([
    ...taskNodes.filter((node) => matchesInterventionEvidence(node.raw || {}, stepId, affected)),
    ...recentActions.filter((node) => matchesInterventionEvidence(node.raw || {}, stepId, affected)),
  ]);
  if (!matches.length) {
    matches = uniqueNodes([
      ...taskNodes.filter((node) => node.error || classifyNode(node).key === "system-error" || classifyNode(node).key === "math-error"),
      ...recentActions.filter((node) => node.error || classifyNode(node).key === "system-error" || classifyNode(node).key === "math-error"),
    ]);
  }
  return sortNodesByTime(matches, "desc").slice(0, 4);
}

function agentOrTaskNode(item) {
  const rawStatus = String(item?.status || "").toLowerCase();
  if (rawStatus.includes("waiting") || rawStatus.includes("review") || rawStatus.includes("confirmation")) {
    return taskToNode(item);
  }
  return agentToNode(item);
}

function matchesInterventionEvidence(raw, stepId, affected) {
  const itemStep = String(raw?.task?.step_id || raw?.step_id || raw?.payload?.step_id || "");
  const itemId = String(raw?.result_id || raw?.action_id || "");
  if (stepId && itemStep === stepId) return true;
  if (affected.has(itemStep) || affected.has(itemId)) return true;
  return false;
}

function renderInterventionEvidence(nodes) {
  if (!nodes.length) {
    return `<div class="detail-text">暂时没有定位到直接关联的报错节点，但你仍然可以在这里补充定义、参数或下一步要求。</div>`;
  }
  return `
    <div class="artifact-stack intervention-evidence">
      ${nodes.map(renderArtifactCard).join("")}
    </div>
  `;
}

function renderInterventionModal(data) {
  const host = $("interventionModalHost");
  if (!host) return;
  const action = data.active_intervention || null;
  if (!action || !state.interventionModalOpen) {
    host.hidden = true;
    host.innerHTML = "";
    return;
  }
  const payload = action.payload || {};
  const evidence = collectInterventionEvidenceNodes(data, action);
  host.hidden = false;
  host.innerHTML = `
    <div class="modal-backdrop" data-close-intervention-modal></div>
    <section class="intervention-modal" role="dialog" aria-modal="true" aria-labelledby="interventionModalTitle">
      <div class="modal-head">
        <div>
          <div class="panel-kicker">主 LLM 请求用户介入</div>
          <h3 id="interventionModalTitle" class="panel-title">${escapeHtml(payload.question || action.result_summary || "需要你补充信息")}</h3>
        </div>
        <button class="icon-button" type="button" data-close-intervention-modal title="稍后处理">×</button>
      </div>
      <div class="modal-body custom-scrollbar">
        <div class="detail-block">
          <h4>请求介入的问题</h4>
          <div class="detail-text yellow">${escapeHtml(action.result_summary || payload.question || "请查看当前问题并补充意见。")}</div>
          ${renderMiniCodeBlock("请求背景与报错定位", payload.context || payload.context_summary || "")}
        </div>
        ${Array.isArray(payload.options) && payload.options.length ? `
          <div class="modal-option-list">
            ${payload.options.map((item) => `<div class="modal-option">${escapeHtml(item)}</div>`).join("")}
          </div>
        ` : ""}
        <div class="detail-block">
          <h4>相关报错节点</h4>
          ${renderInterventionEvidence(evidence)}
        </div>
        <div class="detail-block">
          <h4>回复主 LLM</h4>
          <textarea id="interventionModalInput" rows="5" placeholder="输入你希望主 LLM 采纳的定义、修正意见、参数修改或下一步要求"></textarea>
        </div>
      </div>
      <div class="modal-actions">
        <button class="button" type="button" data-focus-intervention-node>定位相关节点</button>
        <button class="button" type="button" data-close-intervention-modal>稍后处理</button>
        <button id="sendInterventionResponse" class="button button-primary" type="button">提交意见</button>
      </div>
    </section>
  `;
}

function renderInterventionNodeDetails(node, data) {
  const action = node.raw || {};
  const payload = action.payload || {};
  const response = findInterventionResponse(data, action);
  const evidence = collectInterventionEvidenceNodes(data, action);
  const responseText = response?.raw_input || "尚未收到用户回复。";
  return `
    ${renderDetailBlock("请求介入的问题", payload.question || action.result_summary || node.title || "需要你补充信息", "yellow")}
    <div class="panel-section">
      <div class="detail-block">
        <h4>请求背景与报错上下文</h4>
        ${payload.context || payload.context_summary ? `<pre class="custom-scrollbar">${escapeHtml(payload.context || payload.context_summary || "")}</pre>` : `<div class="detail-text">当前没有额外上下文说明。</div>`}
        ${evidence.length ? `<div class="artifact-stack compact">${evidence.map(renderArtifactCard).join("")}</div>` : `<div class="detail-text">当前没有定位到直接关联的错误节点。</div>`}
      </div>
    </div>
    ${renderDetailBlock("用户回复", responseText, response ? "blue" : "")}
  `;
}

function renderNodePanel(node, data) {
  const report = data.report || {};
  const finalReportMarkdown = data.final_report_markdown || state.finalReportMarkdown || node.raw?.report_markdown || "";
  const finalReportUrl = resolvedFinalReportUrl(data);
  const activeIntervention = data.active_intervention || null;
  const taskRecord = node.type === "task" ? node.raw : null;
  const computeArtifacts = collectComputeArtifacts(data, node);
  $("nodePanelContent").innerHTML = `
    <div class="panel-section">
      <div class="panel-kicker">${escapeHtml(node.agent || "系统")}</div>
      <h3 class="panel-title">${escapeHtml(node.title)}</h3>
      ${renderTags([node.statusText, ...(node.tags || [])])}
    </div>

    <div class="panel-section compact">
      <div class="panel-meta">
        <div class="meta-box"><span>节点</span><strong>${escapeHtml(compactId(node.id))}</strong></div>
        <div class="meta-box"><span>时间</span><strong>${escapeHtml(node.timestamp ? formatTime(node.timestamp) : "-")}</strong></div>
        <div class="meta-box"><span>分支</span><strong>${escapeHtml(node.branchId || "-")}</strong></div>
        <div class="meta-box"><span>状态</span><strong>${escapeHtml(node.statusText || "-")}</strong></div>
      </div>
    </div>

    <div class="panel-section">
      <div class="composer">
        <div>
          <div class="panel-kicker">输入</div>
          <strong>提交目标或补充意见</strong>
        </div>
        <textarea id="userInput" rows="3" placeholder="输入新的证明/计算目标，或对当前项目补充意见"></textarea>
        <div class="composer-actions">
          <button id="submitInputButton" class="button button-primary">提交</button>
        </div>
      </div>
    </div>

    ${activeIntervention && node.type !== "intervention" ? renderInterventionBox(activeIntervention, data) : ""}
    ${taskRecord ? renderTaskControls(taskRecord) : ""}
    ${node.type === "intervention" ? renderInterventionNodeDetails(node, data) : ""}
    ${renderStatusInsight(node, data)}
    ${renderAgentDiagnostics(node)}
    ${node.type !== "intervention" && node.goal ? renderDetailBlock(node.type === "step" ? "步骤内容" : "任务说明/目标", node.goal, "blue") : ""}
    ${node.type !== "intervention" && node.actionSummary ? renderDetailBlock(node.type === "step" ? "预期产出" : "执行结果/摘要", node.actionSummary) : ""}
    ${node.type !== "intervention" && node.reasoning ? renderDetailBlock("推导与审查记录", node.reasoning) : ""}
    ${node.error ? renderDetailBlock("错误输出", node.error, "yellow") : ""}
    ${node.computeResult ? renderCodeBlock("标准输出 (Stdout)", node.computeResult) : ""}
    ${node.code ? renderCodeBlock(node.type === "action" ? "下发代码" : "运行代码", node.code) : ""}
    ${(node.type === "plan" || node.type === "report") ? renderReportBlock(report, finalReportUrl) : ""}
    ${(node.type === "report" && finalReportMarkdown) ? renderMarkdownReportBlock(finalReportMarkdown, finalReportUrl) : ""}
    ${(["plan", "report", "step", "intervention"].includes(node.type)) ? renderComputeArtifacts("详细计算结果", computeArtifacts) : ""}
  `;
}

function renderDetailBlock(title, value, tone = "") {
  return `
    <div class="panel-section">
      <div class="detail-block">
        <h4>${escapeHtml(title)}</h4>
        <div class="detail-text ${escapeHtml(tone)}">${escapeHtml(value)}</div>
      </div>
    </div>
  `;
}

function renderCodeBlock(title, value) {
  return `
    <div class="panel-section">
      <div class="detail-block">
        <h4>${escapeHtml(title)}</h4>
        <pre class="custom-scrollbar">${escapeHtml(value)}</pre>
      </div>
    </div>
  `;
}

function renderMiniCodeBlock(title, value) {
  if (!value) return "";
  return `
    <div class="artifact-block">
      <h5>${escapeHtml(title)}</h5>
      <pre class="custom-scrollbar">${escapeHtml(typeof value === "string" ? value : stringifySmall(value))}</pre>
    </div>
  `;
}

function renderInterventionBox(action, data) {
  const payload = action.payload || {};
  const evidence = collectInterventionEvidenceNodes(data, action).slice(0, 2);
  const response = findInterventionResponse(data, action);
  return `
    <div class="panel-section">
      <div class="detail-block">
        <h4>请求介入的问题</h4>
        <div class="detail-text yellow">${escapeHtml(payload.question || action.result_summary || "请补充当前步骤所需信息。")}</div>
        ${renderMiniCodeBlock("请求背景与报错上下文", payload.context || payload.context_summary || "")}
        ${evidence.length ? `
          <div class="artifact-stack compact">
            ${evidence.map((node) => `
              <section class="artifact-card compact">
                <div class="artifact-head">
                  <div>
                    <strong>${escapeHtml(node.title)}</strong>
                    <span>${escapeHtml(node.statusText || "-")}</span>
                  </div>
                </div>
                ${renderMiniCodeBlock("相关报错", node.error || node.actionSummary || node.computeResult || "")}
              </section>
            `).join("")}
          </div>
        ` : ""}
        ${response?.raw_input ? `<div class="detail-text blue">${escapeHtml(`用户回复：${response.raw_input}`)}</div>` : ""}
        <div class="composer-actions">
          <button class="button button-primary" type="button" data-open-intervention-modal>打开介入窗口</button>
        </div>
      </div>
    </div>
  `;
}

function renderTaskControls(item) {
  const opinions = item.user_opinions || [];
  const revision = item.revision_state || {};
  const review = item.review_state || {};
  const appliedIds = new Set(revision.applied_opinion_ids || []);
  const hasUnapplied = opinions.some((opinion) => !appliedIds.has(opinion.request_id));
  const autoReviewing = ["waiting_review", "waiting_confirmation", "review_approved"].includes(item.status || "");
  const confirmDisabled = hasUnapplied || autoReviewing ? "disabled" : "";
  const confirmText = hasUnapplied ? "等待改写" : autoReviewing ? "自动审查中" : "审查执行";
  return `
    <div class="panel-section">
      <div class="detail-block">
        <h4>计算任务控制</h4>
        ${revision.summary || hasUnapplied ? `<div class="detail-text yellow">意见处理：${escapeHtml(revision.summary || "意见已记录，等待改写任务。")}</div>` : ""}
        ${review.summary || review.latest_review?.summary ? `<div class="detail-text">LLM 审查：${escapeHtml(review.summary || review.latest_review?.summary)}</div>` : ""}
        ${opinions.length ? `<div class="detail-text">${opinions.map((opinion) => `意见：${escapeHtml(opinion.content || "")}`).join("\n")}</div>` : ""}
        <textarea class="task-opinion" data-opinion-for="${escapeHtml(item.result_id)}" rows="3" placeholder="给这次执行补充意见"></textarea>
        <div class="task-actions">
          <button data-confirm-task="${escapeHtml(item.result_id)}" class="button button-primary" ${confirmDisabled}>${confirmText}</button>
          <button data-pause-task="${escapeHtml(item.result_id)}" class="button">暂停</button>
          <button data-add-opinion="${escapeHtml(item.result_id)}" class="button">添加意见</button>
        </div>
      </div>
    </div>
  `;
}

function renderReportBlock(report, downloadUrl) {
  if (!report) return "";
  const facts = report.computed_facts || {};
  const factHtml = Object.entries(facts).length ? `
    <div class="facts-grid">
      ${Object.entries(facts).map(([key, value]) => `
        <div class="fact"><span>${escapeHtml(key)}</span><strong>${escapeHtml(value)}</strong></div>
      `).join("")}
    </div>
  ` : "";
  return `
    <div class="panel-section">
      <div class="detail-block">
        <div class="detail-head">
          <h4>${escapeHtml(report.state || "项目报告")}</h4>
          ${downloadUrl ? `<a class="button button-primary" href="${escapeHtml(workspacePath(downloadUrl))}" download>下载最终报告</a>` : ""}
        </div>
        ${report.answer ? `<div class="detail-text blue">${escapeHtml(report.answer)}</div>` : ""}
        ${factHtml}
        ${report.process?.length ? `<div class="detail-text">${escapeHtml(report.process.join("\n"))}</div>` : ""}
      </div>
    </div>
  `;
}

function renderMarkdownReportBlock(markdown, downloadUrl) {
  return `
    <div class="panel-section">
      <div class="detail-block">
        <div class="detail-head">
          <h4>报告全文</h4>
          ${downloadUrl ? `<a class="button" href="${escapeHtml(workspacePath(downloadUrl))}" download>下载 Markdown</a>` : ""}
        </div>
        <pre class="custom-scrollbar report-markdown-block">${escapeHtml(markdown)}</pre>
      </div>
    </div>
  `;
}

function renderRawLog(actions) {
  const target = $("rawLogContent");
  if (!target) return;
  if (!actions.length) {
    target.innerHTML = `<div class="log-line"><time>-</time><span>暂无日志</span></div>`;
    return;
  }
  target.innerHTML = actions.slice().reverse().map((action) => {
    const kind = statusKind(`${action.result_summary || ""} ${action.reason || ""}`);
    const cls = kind === "failed" ? "error" : kind === "intervention" || kind === "pending" ? "warn" : "";
    const payload = action.result_summary || action.reason || action.payload?.message || action.action_type || "-";
    return `
      <div class="log-line ${cls}">
        <time>${escapeHtml(action.timestamp ? formatTime(action.timestamp) : "-")}</time>
        <span>${escapeHtml(actionTypeLabel(action.action_type || "log"))} - ${escapeHtml(payload)}</span>
      </div>
    `;
  }).join("");
}

function renderDownloadLink(downloadUrl) {
  const link = $("reportDownload");
  if (!link) return;
  if (!downloadUrl) {
    link.hidden = true;
    link.removeAttribute("href");
    return;
  }
  link.hidden = false;
  link.href = workspacePath(downloadUrl);
}

function openInterventionModal() {
  if (!state.blackboard?.active_intervention) return;
  state.interventionModalDismissedId = "";
  state.interventionModalOpen = true;
  render();
}

function closeInterventionModal({ dismiss = true } = {}) {
  const activeId = state.blackboard?.active_intervention?.action_id || "";
  if (dismiss && activeId) state.interventionModalDismissedId = activeId;
  state.interventionModalOpen = false;
  render();
}

function bindDynamicEvents() {
  document.querySelectorAll("[data-open-intervention-modal]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.preventDefault();
      openInterventionModal();
    });
  });
  document.querySelectorAll("[data-open-report-node]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      state.selectedNodeId = button.dataset.openReportNode;
      render();
    });
  });
  document.querySelectorAll("[data-download-report]").forEach((link) => {
    link.addEventListener("click", (event) => {
      event.stopPropagation();
    });
  });
  document.querySelectorAll("[data-close-intervention-modal]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.preventDefault();
      closeInterventionModal();
    });
  });
  document.querySelectorAll("[data-focus-intervention-node]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.preventDefault();
      const activeId = state.blackboard?.active_intervention?.action_id;
      const nodeId = activeId ? `intervention:${activeId}` : "";
      if (nodeId && state.nodes.has(nodeId)) {
        state.selectedNodeId = nodeId;
      }
      render();
    });
  });
  document.querySelectorAll("[data-toggle-step]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      const id = button.dataset.toggleStep;
      if (state.expandedSteps.has(id)) {
        state.expandedSteps.delete(id);
      } else {
        state.expandedSteps.add(id);
      }
      render();
    });
  });
  document.querySelectorAll("[data-node-id]").forEach((card) => {
    const activate = () => {
      if (state.treeDrag.suppressClick) return;
      state.selectedNodeId = card.dataset.nodeId;
      render();
    };
    card.addEventListener("click", activate);
    card.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        activate();
      }
    });
  });
  $("submitInputButton")?.addEventListener("click", submitUserInput);
  $("sendInterventionResponse")?.addEventListener("click", respondToIntervention);
  document.querySelectorAll("[data-confirm-task]").forEach((button) => {
    button.addEventListener("click", () => confirmTask(button.dataset.confirmTask));
  });
  document.querySelectorAll("[data-pause-task]").forEach((button) => {
    button.addEventListener("click", () => pauseTask(button.dataset.pauseTask));
  });
  document.querySelectorAll("[data-add-opinion]").forEach((button) => {
    button.addEventListener("click", () => addOpinion(button.dataset.addOpinion));
  });
  document.querySelectorAll("[data-delete-workspace]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      deleteWorkspace(button.dataset.deleteWorkspace);
    });
  });
  document.querySelector("[data-toggle-empty-projects]")?.addEventListener("click", () => {
    state.showEmptyProjects = !state.showEmptyProjects;
    render();
  });
}

async function refresh({ force = false } = {}) {
  if (!force && shouldPauseAutoRefresh()) {
    state.autoRefreshSkipped = true;
    updateRefreshState();
    return;
  }
  let blackboard;
  let projects;
  try {
    [blackboard, projects] = await Promise.all([
      api("/api/blackboard"),
      api("/api/workspaces"),
    ]);
  } catch (error) {
    if (error.status === 404 && /workspace not found/i.test(error.message || "")) {
      const fallback = await fetch(workspacePath("/api/workspaces"), { headers: { "Content-Type": "application/json" } });
      if (fallback.ok) {
        const payload = await fallback.json();
        const nextWorkspace = (payload.workspaces || [])[0]?.workspace || "";
        window.location.replace(nextWorkspace ? workspaceUrl(nextWorkspace) : workspaceUrl(""));
        return;
      }
    }
    throw error;
  }
  state.blackboard = blackboard;
  state.finalReportMarkdown = blackboard.final_report_markdown || "";
  state.finalReportRequested = Boolean(state.finalReportMarkdown);
  state.projects = projects.workspaces || [];
  if (!workspaceId && projects.current) {
    window.location.replace(workspaceUrl(projects.current));
    return;
  }
  render();
}

async function step({ automatic = false } = {}) {
  await withBusy(async () => {
    const result = await api("/api/main-llm/step", {
      method: "POST",
      body: JSON.stringify({ use_llm: true }),
    });
    if (!automatic) {
      toast(result.fallback_used ? "已使用本地保守调度推进" : "主 LLM 已推进一步");
    }
    await refresh({ force: true });
  }, { ids: ["stepButton", "refreshButton"] });
}

async function submitUserInput() {
  const input = $("userInput");
  const value = input ? input.value.trim() : "";
  if (!value) {
    toast("请先输入项目目标或意见");
    return;
  }
  await withBusy(async () => {
    const result = await api("/api/user-input", {
      method: "POST",
      body: JSON.stringify({ input: value }),
    });
    if (input) input.value = "";
    toast(`输入已记录：${result.classification || "等待调度"}`);
    await refresh({ force: true });
  }, { ids: ["userInput", "submitInputButton"] });
}

async function respondToIntervention() {
  const input = $("interventionModalInput") || $("interventionResponse");
  const response = input ? input.value.trim() : "";
  if (!response) {
    toast("请先填写介入回复");
    return;
  }
  await withBusy(async () => {
    const result = await api("/api/intervention/respond", {
      method: "POST",
      body: JSON.stringify({ response }),
    });
    if (input) input.value = "";
    state.interventionModalOpen = false;
    state.interventionModalDismissedId = "";
    toast(`介入回复已写入日志：${result.interaction.request_id}`);
    await refresh({ force: true });
  }, { ids: ["interventionModalInput", "sendInterventionResponse"] });
}

async function confirmTask(taskId) {
  await withBusy(async () => {
    await api(`/api/tasks/${encodeURIComponent(taskId)}/confirm`, { method: "POST", body: "{}" });
    toast("已触发计算前审查");
    await refresh({ force: true });
  }, { selectors: scopedTaskSelectors(taskId) });
}

async function pauseTask(taskId) {
  await withBusy(async () => {
    await api(`/api/tasks/${encodeURIComponent(taskId)}/pause`, { method: "POST", body: "{}" });
    toast("任务已暂停");
    await refresh({ force: true });
  }, { selectors: scopedTaskSelectors(taskId) });
}

async function addOpinion(taskId) {
  const input = document.querySelector(`[data-opinion-for="${CSS.escape(taskId)}"]`);
  const opinion = input ? input.value.trim() : "";
  if (!opinion) {
    toast("请先填写意见");
    return;
  }
  await withBusy(async () => {
    const result = await api(`/api/tasks/${encodeURIComponent(taskId)}/opinion`, {
      method: "POST",
      body: JSON.stringify({ opinion }),
    });
    if (input) input.value = "";
    const revision = result.task?.revision_state || {};
    toast(revision.status === "applied" ? "意见已应用到计算任务" : "意见已记录，等待改写");
    await refresh({ force: true });
  }, { selectors: scopedTaskSelectors(taskId) });
}

async function newWorkspace() {
  await withBusy(async () => {
    const result = await api("/api/workspaces/new", { method: "POST", body: "{}" });
    toast("已创建项目，正在切换");
    window.location.assign(workspaceUrl(result.workspace));
  }, { ids: ["newWorkspaceButton"] });
}

async function deleteWorkspace(targetWorkspace) {
  if (!targetWorkspace) {
    toast("缺少项目标识");
    return;
  }
  const project = state.projects.find((item) => item.workspace === targetWorkspace);
  const title = project?.title || targetWorkspace;
  const confirmed = window.confirm(`确定删除项目“${title}”吗？\n\n这会同时删除该项目对应的全局日志文件，删除后不能在应用内恢复。`);
  if (!confirmed) return;
  await withBusy(async () => {
    const result = await api("/api/workspaces/delete", {
      method: "POST",
      body: JSON.stringify({ workspace: targetWorkspace }),
    });
    toast("项目和全局日志已删除");
    if (targetWorkspace === workspaceId) {
      const nextWorkspace = (result.workspaces || [])[0]?.workspace || "";
      window.location.assign(nextWorkspace ? workspaceUrl(nextWorkspace) : workspaceUrl(""));
      return;
    }
    await refresh({ force: true });
  }, { selectors: [`[data-delete-workspace="${CSS.escape(targetWorkspace)}"]`] });
}

function scopedTaskSelectors(taskId) {
  const safeId = CSS.escape(taskId);
  return [
    `[data-confirm-task="${safeId}"]`,
    `[data-pause-task="${safeId}"]`,
    `[data-add-opinion="${safeId}"]`,
    `[data-opinion-for="${safeId}"]`,
  ];
}

function collectBusyElements(options = {}) {
  const elements = [];
  (options.ids || []).forEach((id) => {
    const element = $(id);
    if (element) elements.push(element);
  });
  (options.selectors || []).forEach((selector) => {
    document.querySelectorAll(selector).forEach((element) => elements.push(element));
  });
  (options.elements || []).forEach((element) => {
    if (element) elements.push(element);
  });
  return [...new Set(elements)];
}

function setBusyDisabled(element, busy) {
  if (!element || !("disabled" in element)) return;
  if (busy) {
    if (element.disabled) return;
    element.dataset.busyDisabled = "true";
    element.disabled = true;
    return;
  }
  if (element.dataset.busyDisabled !== "true") return;
  element.disabled = false;
  delete element.dataset.busyDisabled;
}

async function withBusy(fn, options = {}) {
  if (state.busy) return;
  state.busy = true;
  const elements = collectBusyElements(options);
  elements.forEach((element) => setBusyDisabled(element, true));
  try {
    await fn();
  } catch (error) {
    toast(error.message || "操作失败");
  } finally {
    state.busy = false;
    elements.forEach((element) => {
      if (!element.isConnected) return;
      setBusyDisabled(element, false);
    });
  }
}

let toastTimer;
function toast(message) {
  const box = $("toast");
  if (!box) return;
  box.textContent = message;
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    box.hidden = true;
  }, 3200);
}

function scheduleAutoContinue(data) {
  const auto = data.auto_continue || {};
  if (!auto.should_run || !auto.signature) return;
  if (state.busy || state.autoContinueInFlight || shouldPauseAutoRefresh()) return;
  if (state.autoContinueAttempts.has(auto.signature)) return;
  if (state.autoContinueAttempts.size > 200) state.autoContinueAttempts.clear();
  state.autoContinueAttempts.add(auto.signature);
  state.autoContinueInFlight = true;
  window.setTimeout(async () => {
    try {
      if (!state.busy) await step({ automatic: true });
    } finally {
      state.autoContinueInFlight = false;
    }
  }, 250);
}

function shouldPauseAutoRefresh() {
  if (state.busy || state.treeDrag.active || state.interventionModalOpen) return true;
  const active = document.activeElement;
  if (active && (active.tagName === "TEXTAREA" || active.tagName === "INPUT")) return true;
  return [...document.querySelectorAll("textarea")].some((item) => item.value.trim());
}

function updateRefreshState() {
  const node = $("refreshState");
  if (!node) return;
  if (shouldPauseAutoRefresh()) {
    node.textContent = state.autoRefreshSkipped ? "自动刷新已暂停" : "编辑中";
    node.className = "refresh-pill paused";
  } else {
    node.textContent = "自动刷新开启";
    node.className = "refresh-pill";
    state.autoRefreshSkipped = false;
  }
}

function captureInteractiveState() {
  const values = {};
  document.querySelectorAll("textarea").forEach((item) => {
    const key = interactiveKey(item);
    if (key && item.value) values[key] = valueWithSelection(item);
  });
  const active = document.activeElement;
  const activeKey = active instanceof HTMLTextAreaElement ? interactiveKey(active) : "";
  const treeCanvas = document.querySelector(".tree-canvas");
  const scroll = treeCanvas ? {
    left: treeCanvas.scrollLeft,
    top: treeCanvas.scrollTop,
  } : null;
  const modalBody = document.querySelector(".modal-body");
  const modalScroll = modalBody ? {
    top: modalBody.scrollTop,
    left: modalBody.scrollLeft,
  } : null;
  const panelBody = document.querySelector(".node-panel-content");
  const panelScroll = panelBody ? {
    top: panelBody.scrollTop,
    left: panelBody.scrollLeft,
  } : null;
  return { values, activeKey, scroll, modalScroll, panelScroll };
}

function restoreInteractiveState(snapshot) {
  Object.entries(snapshot.values || {}).forEach(([key, entry]) => {
    const target = findInteractiveByKey(key);
    if (!target || target.value) return;
    target.value = entry.value;
    if (typeof entry.start === "number" && typeof entry.end === "number") {
      target.setSelectionRange(entry.start, entry.end);
    }
  });
  const active = findInteractiveByKey(snapshot.activeKey || "");
  if (active) active.focus();
  const treeCanvas = document.querySelector(".tree-canvas");
  if (treeCanvas && snapshot.scroll) {
    treeCanvas.scrollLeft = snapshot.scroll.left || 0;
    treeCanvas.scrollTop = snapshot.scroll.top || 0;
  }
  const modalBody = document.querySelector(".modal-body");
  if (modalBody && snapshot.modalScroll) {
    modalBody.scrollTop = snapshot.modalScroll.top || 0;
    modalBody.scrollLeft = snapshot.modalScroll.left || 0;
  }
  const panelBody = document.querySelector(".node-panel-content");
  if (panelBody && snapshot.panelScroll) {
    panelBody.scrollTop = snapshot.panelScroll.top || 0;
    panelBody.scrollLeft = snapshot.panelScroll.left || 0;
  }
}

function valueWithSelection(node) {
  return {
    value: node.value,
    start: node.selectionStart,
    end: node.selectionEnd,
  };
}

function interactiveKey(node) {
  if (node.id) return `id:${node.id}`;
  if (node.dataset?.opinionFor) return `opinion:${node.dataset.opinionFor}`;
  return "";
}

function findInteractiveByKey(key) {
  if (!key) return null;
  if (key.startsWith("id:")) return $(key.slice(3));
  if (key.startsWith("opinion:")) return document.querySelector(`[data-opinion-for="${CSS.escape(key.slice(8))}"]`);
  return null;
}

function setupStaticEvents() {
  $("refreshButton")?.addEventListener("click", () => refresh({ force: true }));
  $("stepButton")?.addEventListener("click", () => step());
  $("newWorkspaceButton")?.addEventListener("click", newWorkspace);
  $("sidebarToggle")?.addEventListener("click", () => document.body.classList.toggle("sidebar-open"));
  $("logDrawerToggle")?.addEventListener("click", toggleLogDrawer);
  $("logJumpButton")?.addEventListener("click", () => {
    if (!state.logOpen) toggleLogDrawer();
  });
  $("goalToggle")?.addEventListener("click", () => {
    state.goalExpanded = !state.goalExpanded;
    render();
  });
  setupTreeDrag();
  document.addEventListener("focusin", updateRefreshState);
  document.addEventListener("focusout", () => window.setTimeout(updateRefreshState, 0));
  document.addEventListener("input", updateRefreshState);
}

function toggleLogDrawer() {
  state.logOpen = !state.logOpen;
  const drawer = $("logDrawer");
  const label = $("logDrawerState");
  drawer?.classList.toggle("collapsed", !state.logOpen);
  if (label) label.textContent = state.logOpen ? "收起" : "展开";
}

function setupTreeDrag() {
  const canvas = document.querySelector(".tree-canvas");
  if (!canvas) return;
  canvas.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    if (event.target.closest("button, a, textarea, input")) return;
    state.treeDrag.active = true;
    state.treeDrag.moved = false;
    state.treeDrag.suppressClick = false;
    state.treeDrag.x = event.clientX;
    state.treeDrag.y = event.clientY;
    state.treeDrag.left = canvas.scrollLeft;
    state.treeDrag.top = canvas.scrollTop;
    canvas.classList.add("dragging");
    canvas.setPointerCapture?.(event.pointerId);
  });
  canvas.addEventListener("pointermove", (event) => {
    if (!state.treeDrag.active) return;
    const dx = event.clientX - state.treeDrag.x;
    const dy = event.clientY - state.treeDrag.y;
    if (Math.abs(dx) > 4 || Math.abs(dy) > 4) {
      state.treeDrag.moved = true;
      state.treeDrag.suppressClick = true;
    }
    canvas.scrollLeft = state.treeDrag.left - dx;
    canvas.scrollTop = state.treeDrag.top - dy;
    if (state.treeDrag.moved) event.preventDefault();
  });
  const finish = (event) => {
    if (!state.treeDrag.active) return;
    state.treeDrag.active = false;
    canvas.classList.remove("dragging");
    canvas.releasePointerCapture?.(event.pointerId);
    window.setTimeout(() => {
      state.treeDrag.suppressClick = false;
    }, 80);
  };
  canvas.addEventListener("pointerup", finish);
  canvas.addEventListener("pointercancel", finish);
  canvas.addEventListener("pointerleave", finish);
  canvas.addEventListener("click", (event) => {
    if (!state.treeDrag.suppressClick) return;
    event.preventDefault();
    event.stopPropagation();
  }, true);
}

setupStaticEvents();
refresh({ force: true });
setInterval(() => refresh(), 1000);
