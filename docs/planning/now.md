# 單一研究的操作規則與全模組簡化

本輪以 refactor/import-workflow 上的 6b4543c0 為基準，僅在本機整合。使用者同意同一
Study 的第二個主要修改立即失敗。UI 沿用原本的失敗提示。其他操作、確認、結果格式和
EEG 語意保留。完整規則見[目標架構](../target/architecture.md)。

九個工作階段依序為操作規格、准入與背景工作、狀態發布、UI 綁定、匯入至切分、
訓練至視覺化、Assistant 與 Script、測試和工具、整合。下表沿用專案的跨模組覆核分類。

## 本機整合驗證

本次全範圍重審從 81d597bb 開始。主審查實際差異及反例，施工者修改程式及測試，
非作者覆核。下表記錄實作判斷與有區辨力的測試入口。驗收仍需同一版本的整合證據。
保留現有 UI、命令、查詢、確認、結果格式、EEG 語意、原始資料及使用者設定。
僅在本機整合，不推送或合併。

- 使用單一准入判斷、已提交的發布與既有狀態擁有者。保留跨工作取消與資源重驗。
  同名命令改變身分時拒絕處理。切分使用確認過的預覽規格，保留舊 Recipe 的逐檔對應。
- 保留 Epoch 既有輔助入口、原生截圖與矩陣的判讀條件。測試優先走真實介面，
  同時保留針對清理失敗、訊號交錯、外部程序及檔案競態的故障注入。
- 固定單輪題庫的 source 欄是歷史出處。三題引自 81d597bb 的
  `scripts/validation/stable_assistant_engineering_cases.json`，舊多輪題沒有納入評分。
- 完成前核對靜態檢查、完整測試、公開跨來源訓練、D 槽精靈、E 槽清單和本機模型。
  Windows Git 無法辨識 WSL 的 worktree 指標時，使用相同提交的隔離副本。
  如有失敗，定位後重驗，程式改動需更新覆核版本。正式發布與 CI 另依[驗證契約](../validation/README.md)。

## 清理結案核對

目前為 **已核對**。未決數只涵蓋表列實作覆核。本表不宣稱所有平台與模型驗證已通過。

覆核版本 51141bd1b7ebe20852917d19af7de6fc2994bc84

| 階段 | 施工內容 | 未決數 | 方案與證據 | 測試與觀察 | 作者 | 非作者覆核 |
| --- | --- | --- | --- | --- | --- | --- |
| 0 | 開發指引 | 0 | .agents/skills/code-reviewer/SKILL.md:38 覆核大物件、舊分支及重複責任，保留失敗注入的判別力 | tests/unit/scripts/test_audit_agent_guidance.py:57 核對版本與實際受審範圍 | root | 通過 boundary_check |
| 1 | 模組介面 | 0 | docs/target/architecture.md:47 同 Study 的主要修改由準備至提交或取消共用一個寫入權 | tests/unit/backend/application/test_application_interpretation_concurrency.py:224 同研究拒絕衝突，其他研究可獨立操作 | core_work | 通過 import_work |
| 2 | 腳本與 CI | 0 | scripts/dev/pytest_completion_attestation.py:116 共用計數且核對各 outcome，兩入口仍採明確輸出路徑優先 | tests/unit/scripts/test_run_tests.py:568 即使退出成功也拒絕不完整的結果 | tool_depth | 通過 boundary_check |
| 3 | 應用服務 | 0 | XBrainLab/backend/application/command_gate.py:45 綁定准入名稱與實際命令型別，發布失敗仍可復原 | tests/unit/backend/application/test_confirmation_gate.py:252 名稱變動不能重設研究或刪除資料 | core_work | 通過 import_work |
| 4 | 匯入與標籤 | 0 | XBrainLab/ui/panels/dataset/import_surface.py:127 真實表格處理忙碌與取消，掃描及 Montage 只使用已准入來源 | tests/unit/ui/dataset/test_interpretation_loading.py:316 取消慢速預覽後不得套用過時資料 | import_work | 通過 tools_work |
| 5 | 前處理至切分 | 0 | XBrainLab/ui/dialogs/dataset/data_splitting_preview_dialog.py:1237 由控制項形成切分規格，沿用預覽確認的版本 | tests/unit/ui/dataset/test_data_splitting.py:284 控制項改動立即使舊驗證失效 | import_work | 通過 core_work |
| 6 | 訓練與結果 | 0 | XBrainLab/backend/application/saliency_resource.py:216 預算與模型讀取同一批 epoch，保留各裝置的風險判斷 | tests/unit/backend/application/test_saliency_resource.py:99 模型和批次估算必須使用同一份資料 | core_work | 通過 boundary_check |
| 7 | 評估與顯著圖 | 0 | XBrainLab/ui/panels/visualization/panel.py:782 核對 Fold 和 Run，保留單一與跨 Fold 結果身分 | tests/unit/ui/test_visualization_panel_coverage.py:1450 注入選單更新暫態後不能沿用舊 Run | core_work | 通過 boundary_check |
| 8 | Assistant 與 Python | 0 | XBrainLab/scripting/projection.py:441 由同次訓練記錄產生重播與顯著圖設定，工具契約不變 | tests/integration/io/test_python_script_projection.py:174 使用 Validation 算顯著圖時仍由 Test 評分 | tools_work | 通過 boundary_check |
| 9 | UI 生命週期 | 0 | XBrainLab/ui/main_window.py:1191 側欄初始化失敗後保留尚未結束的工作，完成才釋放 | tests/unit/ui/test_main_window_sync.py:2061 注入關閉失敗並檢查重試上限和終止通知 | tools_work | 通過 boundary_check |
| 10 | 整合 | 0 | XBrainLab/backend/application/training_runtime.py:425 保留取消到實際釋放之間的工作保護 | tests/integration/ui/test_main_window_training_refresh_runtime.py:1650 重算中斷仍保留完成方法，釋放後可重試 | core_work | 通過 boundary_check |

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
