from __future__ import annotations

import json
import mimetypes
import os
import re
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

if __package__ in {None, ""}:
    sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.core.blackboard import extract_blackboard
from app.core.log_store import GlobalLogStore, new_id, redact
from app.core.paths import DATA_DIR, STATIC_DIR
from app.core.scheduler import MainScheduler


WORKSPACE_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_CONTEXT_LOCK = threading.RLock()
_CONTEXTS: dict[str, tuple[GlobalLogStore, MainScheduler]] = {}
_WORKSPACE_DIR = DATA_DIR / "workspaces"
_LEGACY_MAIN_LOG = DATA_DIR / "global_log.json"


def _workspace_id(parsed) -> str:
    raw = parse_qs(parsed.query).get("workspace", [""])[0] or ""
    if raw and WORKSPACE_RE.fullmatch(raw):
        return raw
    return _default_workspace_id(create_if_missing=True)


def _workspace_log_path(workspace_id: str) -> Path:
    return _WORKSPACE_DIR / f"{workspace_id}.json"


def _workspace_url(workspace_id: str) -> str:
    return f"/?workspace={workspace_id}"


def _read_json_file(path: Path) -> dict | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _write_json_file(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    with tmp_path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    tmp_path.replace(path)


def _is_effectively_empty_workspace(data: dict | None) -> bool:
    if not isinstance(data, dict):
        return True
    mainline = data.get("mainline") or {}
    return (
        not str(mainline.get("current_goal") or "").strip()
        and not data.get("plans")
        and not data.get("branch_nodes")
        and not data.get("actions")
        and not data.get("agent_results")
        and not data.get("user_interactions")
    )


def _migrate_legacy_main_workspace() -> None:
    if not _LEGACY_MAIN_LOG.exists():
        return
    target = _workspace_log_path("main")
    legacy_data = _read_json_file(_LEGACY_MAIN_LOG)
    if not legacy_data:
        return
    if target.exists() and not _is_effectively_empty_workspace(_read_json_file(target)):
        return
    _write_json_file(target, legacy_data)


def _workspace_entries() -> list[tuple[str, Path]]:
    _migrate_legacy_main_workspace()
    if not _WORKSPACE_DIR.exists():
        return []
    entries: list[tuple[str, Path]] = []
    for path in _WORKSPACE_DIR.glob("*.json"):
        workspace_id = path.stem
        if WORKSPACE_RE.fullmatch(workspace_id):
            entries.append((workspace_id, path))
    return entries


def _default_workspace_id(*, create_if_missing: bool) -> str:
    entries = _workspace_entries()
    if entries:
        entries.sort(key=lambda item: item[1].stat().st_mtime if item[1].exists() else 0, reverse=True)
        return entries[0][0]
    if not create_if_missing:
        return ""
    workspace_id = new_id("workspace")
    GlobalLogStore(_workspace_log_path(workspace_id))
    return workspace_id


def _workspace_summary(workspace_id: str, path: Path) -> dict:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {
            "workspace": workspace_id,
            "title": "无法读取的项目",
            "status": "读取失败",
            "updated_at": None,
            "created_at": None,
            "url": _workspace_url(workspace_id),
            "is_main": False,
            "error": "workspace log could not be read",
        }
    mainline = data.get("mainline") or {}
    raw_goal = str(mainline.get("current_goal") or "").strip()
    is_empty = (
        not raw_goal
        and not data.get("plans")
        and not data.get("branch_nodes")
        and not data.get("actions")
        and not data.get("agent_results")
        and not data.get("user_interactions")
    )
    title = raw_goal.splitlines()[0].strip() if raw_goal else ""
    if not title or title == "通用 Lean 定理验收":
        title = "新项目"
    if len(title) > 64:
        title = f"{title[:61]}..."
    return {
        "workspace": workspace_id,
        "title": title,
        "goal": raw_goal,
        "status": mainline.get("overall_status") or "未开始",
        "plan_version": mainline.get("current_plan_version"),
        "updated_at": data.get("updated_at"),
        "created_at": data.get("created_at"),
        "active_task_count": len(mainline.get("active_task_ids") or []),
        "final_report_generated": bool(mainline.get("final_report_generated")),
        "is_empty": is_empty,
        "url": _workspace_url(workspace_id),
        "is_main": False,
    }


def _list_workspaces() -> list[dict]:
    workspace_paths = _workspace_entries()
    summaries = [_workspace_summary(workspace_id, path) for workspace_id, path in workspace_paths if path.exists()]
    summaries.sort(key=lambda item: item.get("updated_at") or item.get("created_at") or "", reverse=True)
    return summaries


def _delete_workspace(workspace_id: str) -> tuple[bool, str]:
    if not WORKSPACE_RE.fullmatch(workspace_id):
        return False, "invalid workspace id"
    target = _workspace_log_path(workspace_id).resolve()
    workspace_dir = _WORKSPACE_DIR.resolve()
    if workspace_dir not in target.parents:
        return False, "workspace path is outside workspaces directory"
    with _CONTEXT_LOCK:
        context = _CONTEXTS.pop(workspace_id, None)
        if context:
            _store, scheduler = context
            scheduler.stop_auto_loop()
        if not target.exists():
            return False, "workspace not found"
        target.unlink()
    return True, "workspace deleted"


def _context(workspace_id: str, *, create_if_missing: bool = True) -> tuple[GlobalLogStore, MainScheduler] | None:
    path = _workspace_log_path(workspace_id)
    if not create_if_missing and not path.exists():
        return None
    with _CONTEXT_LOCK:
        existing = _CONTEXTS.get(workspace_id)
        if existing:
            return existing
        if not create_if_missing and not path.exists():
            return None
        store = GlobalLogStore(path)
        scheduler = MainScheduler(store)
        scheduler.start_auto_loop()
        _CONTEXTS[workspace_id] = (store, scheduler)
        return store, scheduler


class CryptoAutoProverHandler(BaseHTTPRequestHandler):
    server_version = "CryptoAutoProver/0.1"

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/api/"):
            self._serve_static(parsed.path)
            return
        if parsed.path == "/api/workspaces":
            self._json(HTTPStatus.OK, {"ok": True, "current": _workspace_id(parsed), "workspaces": _list_workspaces()})
            return
        context = _context(_workspace_id(parsed), create_if_missing=False)
        if context is None:
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "workspace not found"})
            return
        store, scheduler = context
        if parsed.path == "/api/blackboard":
            self._json(HTTPStatus.OK, extract_blackboard(store.read()))
            return
        if parsed.path == "/api/log":
            self._json(HTTPStatus.OK, redact(store.read()))
            return
        if parsed.path == "/api/report/final.md":
            report = scheduler.final_report_markdown()
            if not report:
                self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "final report not found"})
                return
            markdown, filename = report
            self._bytes(
                HTTPStatus.OK,
                markdown.encode("utf-8"),
                "text/markdown; charset=utf-8",
                disposition=f'attachment; filename="{filename}"',
            )
            return
        self._serve_static(parsed.path)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        workspace_id = _workspace_id(parsed)
        if parsed.path == "/api/workspaces/new":
            body = self._read_json()
            workspace_id = new_id("workspace")
            context = _context(workspace_id)
            assert context is not None
            store, _scheduler = context
            title = str(body.get("title", "")).strip()
            if title:
                store.update_mainline(current_goal=title)
            self._json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "workspace": workspace_id,
                    "url": _workspace_url(workspace_id),
                    "workspace_summary": _workspace_summary(workspace_id, _workspace_log_path(workspace_id)),
                },
            )
            return
        if parsed.path == "/api/workspaces/delete":
            body = self._read_json()
            target_workspace = str(body.get("workspace", "")).strip()
            ok, message = _delete_workspace(target_workspace)
            self._json(
                HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                {"ok": ok, "workspace": target_workspace, "message": message, "workspaces": _list_workspaces()},
            )
            return
        context = _context(workspace_id, create_if_missing=False)
        if context is None:
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "workspace not found"})
            return
        store, scheduler = context
        if parsed.path == "/api/user-input":
            body = self._read_json()
            result = scheduler.handle_user_input(str(body.get("input", "")))
            self._json(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
            return
        if parsed.path == "/api/main-llm/step":
            body = self._read_json()
            result = scheduler.step(use_llm=bool(body.get("use_llm", True)))
            self._json(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
            return
        if parsed.path.startswith("/api/tasks/") and parsed.path.endswith("/confirm"):
            task_id = parsed.path.removeprefix("/api/tasks/").removesuffix("/confirm").strip("/")
            result = scheduler.confirm_compute_task(unquote(task_id))
            self._json(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
            return
        if parsed.path.startswith("/api/tasks/") and parsed.path.endswith("/pause"):
            task_id = parsed.path.removeprefix("/api/tasks/").removesuffix("/pause").strip("/")
            result = scheduler.pause_compute_task(unquote(task_id))
            self._json(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
            return
        if parsed.path.startswith("/api/tasks/") and parsed.path.endswith("/opinion"):
            task_id = parsed.path.removeprefix("/api/tasks/").removesuffix("/opinion").strip("/")
            body = self._read_json()
            result = scheduler.add_task_opinion(unquote(task_id), str(body.get("opinion", "")))
            self._json(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
            return
        if parsed.path == "/api/intervention/respond":
            body = self._read_json()
            result = scheduler.respond_to_intervention(str(body.get("response", "")))
            self._json(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
            return
        self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def log_message(self, format: str, *args) -> None:
        sys.stdout.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), format % args))

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}

    def _json(self, status: HTTPStatus, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._bytes(status, body, "application/json; charset=utf-8")

    def _bytes(self, status: HTTPStatus, body: bytes, content_type: str, *, disposition: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.end_headers()
        self.wfile.write(body)

    def _serve_static(self, path: str) -> None:
        if path in {"", "/"}:
            target = STATIC_DIR / "index.html"
        else:
            relative = unquote(path).lstrip("/")
            if relative.startswith("static/"):
                relative = relative.removeprefix("static/")
            target = (STATIC_DIR / relative).resolve()
            if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
                self._json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "forbidden"})
                return
        if not target.exists() or not target.is_file():
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    port = int(os.environ.get("PORT", "8766"))
    host = os.environ.get("HOST", "127.0.0.1")
    httpd = ThreadingHTTPServer((host, port), CryptoAutoProverHandler)
    print(f"CryptoAutoProver running at http://{host}:{port}")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
