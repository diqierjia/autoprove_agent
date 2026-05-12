# CryptoAutoProver

CryptoAutoProver 是一个本地运行的密码学与数学证明自动化原型系统。它把浏览器控制台、主调度循环、受限计算 Agent，以及 Lean 4 证明工作区组合在一起，用于把用户目标拆解成计划、计算、证明和最终报告。

## 功能概览

- 基于 Python 标准库的本地 Web 服务和浏览器界面。
- 支持多 workspace 的任务状态与日志记录。
- 主调度器负责规划、计算派发、证明派发、重试、用户介入和最终报告。
- 计算 Agent 支持生成代码、执行前审查、运行时长约束和结果对齐检查。
- Lean Agent 支持把自然语言证明任务转换为 Lean 4 任务并调用 Lake/Lean 检查。
- 内置 Lean 4 工程骨架，依赖 mathlib。

## 目录结构

```text
app/
  agents/          计算 Agent 与 Lean Agent
  core/            调度器、动作校验、日志存储、LLM 客户端、路径配置
  static/          前端页面与样式脚本
  server.py        本地 HTTP 服务入口
data/
  .gitkeep         运行数据目录占位文件
lean_workspace/
  lakefile.toml    Lean 4 工程配置
  CryptoAutoProver.lean
```

运行日志、API 密钥、生成的 Lean 任务、本地计算输出和测试数据不会提交到 git。

## 环境要求

- Python 3.11 或更高版本。
- 通过 `elan` 安装的 Lean 4 / Lake。
- 可访问配置的 LLM API endpoint。
- 项目根目录下的本地 `.env` 文件，至少包含 `API_KEY`。

Python 侧当前只使用标准库，没有第三方运行时依赖。详见 `requirements.txt`。

## 本地配置

在项目根目录创建 `.env` 文件。不要提交这个文件。

```env
API_KEY=your_api_key_here
BASE_URL=https://api.kaopuapi.xyz
MODEL_ID=gpt-5.5
HOST=127.0.0.1
PORT=8766
```

其中 `BASE_URL`、`MODEL_ID`、`HOST`、`PORT` 都有默认值，可以按需覆盖。

如果计算任务需要指定 Python 解释器，可以设置：

```powershell
$env:CRYPTO_PYTHON_EXE="C:\Path\To\python.exe"
```

## 启动方式

```powershell
python app\server.py
```

启动后打开：

```text
http://127.0.0.1:8766
```

默认端口是 `8766`，可以通过 `.env` 或环境变量里的 `PORT` 修改。

## Lean 工作区

Lean 工程位于 `lean_workspace/`，依赖 mathlib `v4.29.0`。

```powershell
cd lean_workspace
lake update
lake build
```

`lean_workspace/CryptoAutoProver/Tasks/*.lean` 是运行过程中生成的任务文件，默认被 git 忽略。

## 许可证

本项目使用 MIT License。版权信息为：

```text
Copyright (c) 2026 diqierjia
```
