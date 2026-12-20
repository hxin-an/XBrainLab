# 單一研究的操作規則與全模組簡化

本輪以 refactor/import-workflow 上的 6b4543c0 為基準，僅在本機整合。使用者同意同一
Study 的第二個主要修改立即失敗。UI 沿用原本的失敗提示。其他操作、確認、結果格式和
EEG 語意保留。完整規則見[目標架構](../target/architecture.md)。

九個工作階段依序為操作規格、准入與背景工作、狀態發布、UI 綁定、匯入至切分、
訓練至視覺化、Assistant 與 Script、測試和工具、整合。下表沿用專案的跨模組覆核分類。

## 清理結案核對

目前為 **已核對**。表內未決數限定本機重構範圍的實作審查。手測前仍需在同版驗證資料、
原生視窗及實際模型。正式發布、遠端 CI、跨平台和合併另依[驗證契約](../validation/README.md)。

覆核版本 c1c11aa920cc6a39fb794fa7558d5981dfb1dd24

| 階段 | 施工內容 | 未決數 | 方案與證據 | 測試與觀察 | 作者 | 非作者覆核 |
| --- | --- | --- | --- | --- | --- | --- |
| 0 | 開發指引 | 0 | .agents/skills/code-reviewer/SKILL.md:38 保留責任及測試品質規則，修正行數超限 | tests/unit/scripts/test_audit_agent_guidance.py:97 實際專案指引通過公開檢查 | root | 通過 nine_tools |
| 1 | 模組介面 | 0 | docs/target/architecture.md:47 主要修改權屬於 Study | tests/unit/backend/application/test_application_interpretation_concurrency.py:224 同研究拒絕衝突，不同研究可修改 | root | 通過 nine_domains |
| 2 | 腳本與 CI | 0 | scripts/dev/run_tests.py:233 測試分組與執行共用平台清單 | tests/unit/scripts/test_run_tests.py:443 核對 Windows 與其他平台各自的必要案例 | nine_tools | 通過 nine_domains |
| 3 | Study 與應用服務 | 0 | XBrainLab/backend/application/service.py:1480 非阻塞取得修改權，準備與發布完成後才釋放 | tests/integration/backend/test_python_script_apply.py:263 通知期間可讀取，不能重入替換雙方研究 | root | 通過 nine_tools |
| 4 | 匯入與標籤 | 0 | XBrainLab/backend/load_data/parsed_cache.py:223 穩定讀取並解析後才綁定路徑 | tests/unit/backend/load_data/test_parsed_cache.py:585 讀取中變動的側檔不留在快取 | nine_domains | 通過 desktop |
| 5 | 前處理至切分 | 0 | XBrainLab/backend/splitting/audit.py:53 各切分共用分區資料，保留來源時間 | tests/unit/backend/dataset/test_split_audit.py:119 重排後仍能找出重疊的 epoch | nine_domains | 通過 desktop |
| 6 | 訓練與結果 | 0 | XBrainLab/backend/training/training_plan.py:465 共用各分區載入，保持資料取得時機 | tests/unit/backend/training/test_training_plan.py:847 選定模型後才讀取 Test 並保存各分區結果 | nine_domains | 通過 nine_tools |
| 7 | 評估與顯著圖 | 0 | XBrainLab/backend/application/training_runtime.py:423 已取消但仍在清理的運算繼續保護輸入 | tests/unit/backend/application/test_application_analysis.py:645 取消即時生效，工作退出後才允許重算 | root | 通過 nine_domains |
| 8 | Assistant 與 Python | 0 | XBrainLab/llm/tools/application_surface.py:227 工具選擇與參數檢查共享同一版狀態 | tests/unit/llm/tools/test_application_surface.py:142 缺參數時政策與狀態仍取自同一次發布 | root | 通過 nine_tools |
| 9 | UI 生命週期 | 0 | XBrainLab/ui/application_capabilities.py:470 只使用明確綁定的介面 | tests/unit/ui/test_application_capabilities.py:128 儲存的預覽回呼仍能找到目前服務 | desktop | 通過 nine_domains |
| 10 | 整合 | 0 | XBrainLab/ui/panels/visualization/panel.py:2717 同一版目錄讀取只接受一次計算請求 | tests/unit/ui/test_visualization_publication_refresh.py:402 讀取中操作、取消、關閉和例外皆有終態 | nine_domains | 通過 nine_tools |

## 驗收範圍

- 保留檔案身分、確認與回復。匯入和前處理取消後可重試。分段與切分重播時比對類別、
  試次、訊號及 subject。停止訓練可在忙碌時使用，評估讀取已提交結果。若 Saliency
  使用 Validation，匯出重播維持相同分區，評分仍用 Test。
- 用 Windows 原生桌面、真實模型、公開 EEG 跨來源訓練、D 槽精靈與 E 槽必要案例驗證。
  134 套代表案例的範圍限已保留的錄音。未授權項目及尚缺來源的項目各自列記。
- 保留持續使用的安裝、資料、模型、網站及驗收工具。失敗注入、平台差異、原生渲染與
  程序生命週期仍需部分測試替身。共用發布、真實取消和腳本重播均有直接行為測試。
- 舊目標以 a5e88b57 的 520,988 行 Python 為分母，含固定上游。尚未達到 20% 縮減。
  大型檔、超過 60 行的函式、重複片段與替身數仍是維護成本。行數不替代行為驗證，
  不把刪除有效測試、改格式或搬走上游列為節省。先前各輪取捨可由 Git 追溯。

只在本機交付一次整合手測。研究工作樹、共用環境、個人設定、模型和原始資料保持原狀。
