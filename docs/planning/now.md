# 單一研究的操作規則與全模組簡化

本輪以 refactor/import-workflow 上的 6b4543c0 為基準，僅在本機整合。使用者同意同一
Study 的第二個主要修改立即失敗。UI 沿用原本的失敗提示。其他操作、確認、結果格式和
EEG 語意保留。完整規則見[目標架構](../target/architecture.md)。

九個工作階段依序為操作規格、准入與背景工作、狀態發布、UI 綁定、匯入至切分、
訓練至視覺化、Assistant 與 Script、測試和工具、整合。下表沿用專案的跨模組覆核分類。

主審與施工分離的試行從 b39fefd3 開始。只重審表內第 2、6 至 10 項所列的變更與相鄰
入口。其餘階段沿用 c1c11aa9 的覆核，未重新評定。減少同次讀取與訂閱的同時，保留
檔案複製後的完整性檢查、獨立面板訂閱與取消後的資源保護。舊的訓練歷史字典轉換函式
及兩個中間類別已從內部模組移除，正式查詢的輸出欄位維持不變。

## 清理結案核對

目前為 **已核對**。表內未決數限定本機重構範圍的實作審查。試行已驗證 Windows 原生
視窗、公開 EEG 四組案例及相關整合測試。完整手測前仍需同版的 D、E 槽資料與實際
Assistant 模型驗證。正式發布、遠端 CI、跨平台和合併另依[驗證契約](../validation/README.md)。

覆核版本 ca43bd7aebb7da41c4e36860aa7986c282bdceda

| 階段 | 施工內容 | 未決數 | 方案與證據 | 測試與觀察 | 作者 | 非作者覆核 |
| --- | --- | --- | --- | --- | --- | --- |
| 0 | 開發指引 | 0 | .agents/skills/code-reviewer/SKILL.md:38 保留責任及測試品質規則，修正行數超限 | tests/unit/scripts/test_audit_agent_guidance.py:97 實際專案指引通過公開檢查 | root | 通過 nine_tools |
| 1 | 模組介面 | 0 | docs/target/architecture.md:47 主要修改權屬於 Study | tests/unit/backend/application/test_application_interpretation_concurrency.py:224 同研究拒絕衝突，不同研究可修改 | root | 通過 nine_domains |
| 2 | 腳本與 CI | 0 | scripts/validation/moabb_ui_evidence/contract.py:191 同次網站發布共用來源實測，保留兩份清單 | tests/unit/scripts/test_user_site_evidence_publication.py:902 每次發布均重新量測且不重複讀同一來源 | evidence_builder | 通過 boundary_review |
| 3 | Study 與應用服務 | 0 | XBrainLab/backend/application/service.py:1479 非阻塞取得修改權，準備與發布完成後才釋放 | tests/integration/backend/test_python_script_apply.py:263 通知期間可讀取，不能重入替換雙方研究 | root | 通過 nine_tools |
| 4 | 匯入與標籤 | 0 | XBrainLab/backend/load_data/parsed_cache.py:223 穩定讀取並解析後才綁定路徑 | tests/unit/backend/load_data/test_parsed_cache.py:585 讀取中變動的側檔不留在快取 | nine_domains | 通過 desktop |
| 5 | 前處理至切分 | 0 | XBrainLab/backend/splitting/audit.py:53 各切分共用分區資料，保留來源時間 | tests/unit/backend/dataset/test_split_audit.py:119 重排後仍能找出重疊的 epoch | nine_domains | 通過 desktop |
| 6 | 訓練與結果 | 0 | XBrainLab/backend/application/state_service.py:728 同次發布只列舉一次計畫與執行記錄 | tests/unit/backend/application/test_application_analysis.py:123 兩計畫的分數、索引與獨立副本均正確 | history_builder | 通過 boundary_review |
| 7 | 評估與顯著圖 | 0 | XBrainLab/ui/panels/visualization/panel.py:2899 失效時清空選取與結果說明 | tests/unit/ui/test_visualization_panel_coverage.py:1359 刷新下拉選單前即清除舊結果名稱 | desktop_builder | 通過 boundary_review |
| 8 | Assistant 與 Python | 0 | XBrainLab/ui/components/assistant_runtime_lifecycle.py:1051 真實命令經共用測試傳輸層驗證輪次保留 | tests/unit/ui/components/test_assistant_runtime_lifecycle_service.py:828 取消與錯誤均等對應終態後才接受下一輪 | evidence_builder | 通過 boundary_review |
| 9 | UI 生命週期 | 0 | XBrainLab/ui/main_window.py:924 桌面統一派送，重試期間載入的面板也須完成 | tests/unit/ui/test_main_window.py:136 新開面板未繪製前不得確認 | desktop_builder | 通過 boundary_review |
| 10 | 整合 | 0 | XBrainLab/backend/application/training_runtime.py:425 取消後仍保護使用中的資料 | tests/integration/ui/test_main_window_training_refresh_runtime.py:1650 清理期間拒絕重算，釋放後從面板重試成功 | desktop_builder | 通過 boundary_review |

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
