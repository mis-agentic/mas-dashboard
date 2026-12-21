"""儀表板後端：只用標準庫。啟動：uv run --project ../mas-e2e-tests python server.py [port]

GET  /api/runs        所有執行的摘要
GET  /api/runs/<id>   一次執行的完整資料（報表、送審請求、審查結果）
GET  /api/config      AI 模式缺哪些前置條件
POST /api/runs        {"mode": "offline"|"ai"} 開始新的一次四步串接（一次只跑一個；ai 會花 token）
只綁 127.0.0.1。
"""

from __future__ import annotations

import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import orchestrator as orch

STATIC = Path(__file__).parent / "static"
_lock = threading.Lock()
_active: str | None = None


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def summary(state: dict) -> dict:
    last = state["attempts"][-1] if state["attempts"] else None
    decision = None
    if last:
        res = _load(orch.RUNS / state["id"] / last["result"]) or {}
        decision = res.get("review", {}).get("decision")
    return {"id": state["id"], "status": state["status"], "created_at": state["created_at"],
            "mode": state.get("mode", "offline"), "decision": decision, "attempts": len(state["attempts"])}


def full(run_id: str) -> dict | None:
    d = orch.RUNS / run_id
    state = _load(d / "state.json")
    if not state:
        return None
    request = _load(d / state["attempts"][-1]["request"]) if state["attempts"] else _load(d / "request-v1.json")
    return {
        "state": state,
        "erp_report": _load(d / "erp_report.json"),
        "market": (_load(d / "strategy_input.json") or {}).get("market"),
        "proposal": (request or {}).get("proposal"),
        "attempts": [{"version": a["version"],
                      "request": (_load(d / a["request"]) or {}).get("proposal"),
                      "result": _load(d / a["result"])} for a in state["attempts"]],
    }


class Handler(BaseHTTPRequestHandler):
    def _json(self, code: int, body) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path in ("/", "/index.html"):
            raw = (STATIC / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif self.path == "/api/config":
            self._json(200, {"ai_missing": orch.ai_missing()})
        elif self.path == "/api/runs":
            states = [s for p in sorted(orch.RUNS.glob("*/state.json"), reverse=True)
                      if (s := _load(p))]
            self._json(200, {"active": _active, "runs": [summary(s) for s in states]})
        elif m := re.fullmatch(r"/api/runs/([\w-]+)", self.path):
            data = full(m.group(1))
            self._json(200 if data else 404, data or {"error": "找不到這次執行"})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        global _active
        if self.path != "/api/runs":
            return self._json(404, {"error": "not found"})
        with _lock:
            if _active:
                return self._json(409, {"error": "已有一個執行在跑", "active": _active})
            length = int(self.headers.get("Content-Length") or 0)
            try:
                mode = json.loads(self.rfile.read(length) or b"{}").get("mode", "offline")
            except ValueError:
                mode = "offline"
            if mode not in ("offline", "ai"):
                return self._json(400, {"error": "mode 只能是 offline 或 ai"})
            if mode == "ai" and (missing := orch.ai_missing()):
                return self._json(400, {"error": "AI 模式缺少：" + "、".join(missing)})
            run = orch.Run.create(mode)
            _active = run.id

        def work() -> None:
            global _active
            try:
                orch.execute(run)
            finally:
                _active = None

        threading.Thread(target=work, daemon=True).start()
        self._json(202, {"id": run.id})

    def log_message(self, fmt, *args) -> None:  # 安靜一點
        pass


if __name__ == "__main__":
    orch.RUNS.mkdir(parents=True, exist_ok=True)
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    print(f"儀表板：http://127.0.0.1:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
