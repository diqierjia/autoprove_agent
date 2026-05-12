from __future__ import annotations

from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
APP_DIR = PROJECT_ROOT / "app"
STATIC_DIR = APP_DIR / "static"
DATA_DIR = PROJECT_ROOT / "data"
RUNTIME_DIR = PROJECT_ROOT / "runtime"
LOG_PATH = DATA_DIR / "global_log.json"
LEAN_WORKSPACE = PROJECT_ROOT / "lean_workspace"
LEAN_TASK_DIR = LEAN_WORKSPACE / "CryptoAutoProver" / "Tasks"
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"

