"""總控器：把 Risk 發布規範 → ERP 曝險 → Strategy 求解 → Risk 審查 四步串起來。

各 Agent 都走自己的公開 CLI，彼此只交換 JSON 檔（與 mas-e2e-tests/tests/pipeline.py 相同做法）。
Risk 被退回且 required_action=REOPTIMIZE 時，Strategy 會 --revise 升版重算，最多三次。
市場報價與庫存目前沒有真的 Agent，用 mas-e2e-tests/mocks/fx_agent.py 的合成資料。

每個 run 一個資料夾（Risk 只准 DB 與輸出放在 Risk_agent/ 內）：
    Risk_agent/artifacts/dashboard/<run_id>/state.json   ← 儀表板讀這份
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
AGENTS = HERE.parent
ERP, STRATEGY, RISK = AGENTS / "erp-agent", AGENTS / "Optimization-Strategy-Agent", AGENTS / "Risk_agent"
E2E = AGENTS / "mas-e2e-tests"
RUNS = RISK / "artifacts" / "dashboard"
sys.path.insert(0, str(E2E))
from mocks.fx_agent import empty_inventory, market_for  # noqa: E402

STEPS = [
    ("risk_policy", "Risk 發布規範包"),
    ("erp", "ERP 產生曝險報表"),
    ("strategy", "Strategy 求解避險組合"),
    ("risk_review", "Risk 審查與送測"),
]
MAX_REVISIONS = 3


def ai_missing() -> list[str]:
    """AI 模式的前置條件（不回傳任何值，只回缺什麼）。Risk 只讀自己的 Risk_agent/.env。"""
    import importlib.util
    have = {k for k in ("OPENAI_API_KEY", "OPENAI_MODEL") if os.environ.get(k)}
    env = RISK / ".env"
    if env.is_file():
        for line in env.read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            if k.strip() in ("OPENAI_API_KEY", "OPENAI_MODEL") and v.strip():
                have.add(k.strip())
    missing = [k for k in ("OPENAI_API_KEY", "OPENAI_MODEL") if k not in have]
    if importlib.util.find_spec("agents") is None:
        missing.append("套件 openai-agents（requirements-agent.txt）")
    return missing


def taipei_today() -> str:
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def _read(p: Path) -> dict:
    return json.loads(p.read_text(encoding="utf-8"))


def _write(p: Path, v: dict) -> Path:
    p.write_text(json.dumps(v, ensure_ascii=False, indent=1), encoding="utf-8")
    return p


class Run:
    def __init__(self, run_id: str) -> None:
        self.id = run_id
        self.dir = RUNS / run_id
        self.state_path = self.dir / "state.json"

    @classmethod
    def create(cls, mode: str = "offline") -> Run:
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
        r = cls(run_id)
        r.dir.mkdir(parents=True)
        r.state = {
            "id": run_id, "mode": mode, "status": "queued", "created_at": time.time(),
            "steps": [{"key": k, "label": l, "status": "pending", "seconds": None, "error": None}
                      for k, l in STEPS],
            "attempts": [],
        }
        r.save()
        return r

    def save(self) -> None:
        _write(self.state_path, self.state)

    def step(self, key: str) -> dict:
        return next(s for s in self.state["steps"] if s["key"] == key)


def _sh(cmd: list[str], cwd: Path, env: dict | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=600)


def _timed(run: Run, key: str, fn):
    s = run.step(key)
    s["status"], t0 = "running", time.time()
    run.save()
    try:
        out = fn()
    except Exception as exc:  # noqa: BLE001
        s["status"], s["error"] = "failed", str(exc)[-1500:]
        s["seconds"] = round(time.time() - t0, 1)
        run.state["status"] = "failed"
        run.save()
        raise
    s["status"], s["seconds"] = "done", round(time.time() - t0, 1)
    run.save()
    return out


def _check(done: subprocess.CompletedProcess[str], what: str) -> None:
    if done.returncode != 0:
        raise RuntimeError(f"{what} 失敗（exit {done.returncode}）\n{done.stdout[-800:]}\n{done.stderr[-1200:]}")


def execute(run: Run) -> None:
    """依序跑四步；任何一步失敗就停（state.json 會記錄在哪一步、為何失敗）。"""
    mode = run.state["mode"]
    risk_env = {**os.environ, "RISK_DATABASE_URL": f"sqlite:///{run.dir / 'risk.sqlite'}"}
    erp_request = {"entity_ids": ["TW01"], "as_of_date": taipei_today(), "horizon_months": 6,
                   "currencies": None, "include_overdue_summary": True, "scenario": "baseline"}
    run.state["status"] = "running"
    run.save()
    try:
        policy_path = run.dir / "policy.json"

        def publish():
            _check(_sh([sys.executable, "-m", "risk_agent", "publish-rules", "--mode", mode,
                        "--output", str(policy_path)], RISK, risk_env), "Risk publish-rules")
        _timed(run, "risk_policy", publish)

        report_path = run.dir / "erp_report.json"

        def erp():
            _check(_sh(["uv", "run", "--project", ".", "python", str(E2E / "scripts/erp_export_report.py"),
                        "--output", str(report_path), "--request", json.dumps(erp_request),
                        "--idempotency-key", run.id], ERP,
                       {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}), "ERP 匯出")
        _timed(run, "erp", erp)
        report = _read(report_path)

        data = {"erp_context": {"request": erp_request, "idempotency_key": run.id, "report": report},
                "market": market_for(report, snapshot_id=f"MOCK-FX-{run.id}"),
                "inventory": empty_inventory(report["generated_at"])}
        _write(run.dir / "strategy_input.json", data)
        case_id = f"DASH-{run.id}"
        request_path = run.dir / "request-v1.json"

        def solve():
            _check(_sh([sys.executable, "-m", "strategy", "--policy", str(policy_path),
                        "--input", str(run.dir / "strategy_input.json"), "--output", str(request_path),
                        "--case-id", case_id], STRATEGY), "Strategy 求解")
        _timed(run, "strategy", solve)

        # 審查；被退回且可重算就升版（Strategy 與 Risk 迴圈）
        run.step("risk_review")["status"] = "running"
        t0 = time.time()
        run.save()
        for attempt in range(1, MAX_REVISIONS + 2):
            result_path = run.dir / f"result-v{attempt}.json"
            done = _sh([sys.executable, "-m", "risk_agent", "review-and-dispatch", "--mode", mode,
                        "--input", str(request_path), "--output", str(result_path)], RISK, risk_env)
            if done.returncode != 0:
                run.step("risk_review").update(status="failed", error=(done.stdout + done.stderr)[-1500:])
                run.state["status"] = "failed"
                run.save()
                return
            result = _read(result_path)
            run.state["attempts"].append({"version": attempt, "request": request_path.name,
                                          "result": result_path.name})
            run.save()
            decision = result.get("decision") or result.get("review", {}).get("decision")
            action = result.get("required_action") or result.get("review", {}).get("required_action")
            if decision == "APPROVE" or action != "REOPTIMIZE" or attempt > MAX_REVISIONS:
                break
            nxt = run.dir / f"request-v{attempt + 1}.json"
            rev = _sh([sys.executable, "-m", "strategy", "--policy", str(policy_path), "--revise",
                       str(request_path), "--review", str(result_path), "--output", str(nxt)], STRATEGY)
            if rev.returncode != 0:  # exit 3：Strategy 拒絕修正，交給人
                break
            request_path = nxt
        s = run.step("risk_review")
        s["status"], s["seconds"] = "done", round(time.time() - t0, 1)
        run.state["status"] = "done"
        run.save()
    except Exception:  # noqa: BLE001
        if run.state["status"] != "failed":
            run.state["status"] = "failed"
            run.step(next(s["key"] for s in run.state["steps"] if s["status"] == "running"))["error"] = traceback.format_exc()[-1500:]
        run.save()


if __name__ == "__main__":
    r = Run.create(sys.argv[1] if len(sys.argv) > 1 else "offline")
    execute(r)
    print(r.dir)
    print(json.dumps(r.state, ensure_ascii=False, indent=1))
