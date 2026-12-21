# mas-dashboard

把四步串起來並用網頁呈現：Risk 發布規範 → ERP 曝險報表 → Strategy 求解 → Risk 審查（被退回且可重算時自動升版，最多三次）→ 核准後送測。

    cd mas-dashboard
    uv run --project ../mas-e2e-tests python server.py      # http://127.0.0.1:8765
    uv run --project ../mas-e2e-tests python orchestrator.py  # 不開網頁，只跑一次

- 兩個按鈕：Offline（零 token）與 AI（花 token；需 `Risk_agent/.env` 填 OPENAI_API_KEY、OPENAI_MODEL，並裝 `Risk_agent/requirements-agent.txt`，缺的話按鈕會停用並說明）。每次執行存在 `Risk_agent/artifacts/dashboard/<時間>/`（`state.json` 與各步 JSON）。
- 前置：`erp-agent` 已 `uv sync`；`mas-e2e-tests` 已 `uv sync`。不需 docker。
- 市場報價與庫存仍是 `mas-e2e-tests/mocks/fx_agent.py` 的合成資料（hedge-data 尚未產出 Risk 要的格式）。
