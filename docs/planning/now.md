# 單一研究的操作規則與全模組簡化

本輪以 refactor/import-workflow 上的 6b4543c0 為基準，僅在本機整合。使用者同意同一
Study 的第二個主要修改立即失敗。UI 沿用原本的失敗提示。其他操作、確認、結果格式和
EEG 語意保留。完整規則見[目標架構](../target/architecture.md)。

九個工作階段依序為操作規格、准入與背景工作、狀態發布、UI 綁定、匯入至切分、
訓練至視覺化、Assistant 與 Script、測試和工具、整合。下表沿用專案的跨模組覆核分類。

## 全範圍重構續作

85e11c75 只淨減 1,270 行，原規則下仍有 41 個高模擬測試檔。以 81d597bb 起算，
目標合計淨減至少 20,000 行，完整計入替代實作和新增測試。先分區改用實體資料、
共用案例與可觀察結果，核查所有高模擬命中和新命中。接著移除重複工具、內部狀態、
轉接與重複驗證。不可藉切檔、改名、壓行或刪除有效斷言、資料和必要 gate 達標。
以針對性測試及反例核對每批，再由非作者審核並執行下列同版驗證，未達時保持施工中。

優先重設共享操作邊界。清除訓練期間另一個服務重入，曾在提交前把已發布結果從 1 次
改為 0 次。以 Study 統一寫入與暫緩發布的範圍，保留已提交讀取、停止、關閉與重新啟動的
必要順序。用兩服務重入、不同研究、取消及失敗回復核對。另將背景操作憑據只附加一次，
維持值隔離與型別檢查。Thielen2021 五檔套用後曾重複複製整份結果，第二次耗時 6.27 秒。
以原精靈等候上限核對，保留逐事件的證據。兩項均不改顯示或正式契約。

檢查發布路徑重入。第 2 版觀察者等候另一執行緒提交第 3 版時，後者被交付鎖阻擋。
改由同一個發送者處理最新待送版本，保留失敗重試及畫面簽收。驗證不遞迴、不提前簽收、
舊版本晚到及回呼失敗。工具與測試則以現行命令、案例矩陣與相同故障的檢出能力核對。

關閉服務曾持有快取鎖等候研究資料，反向查詢服務可能互等。只在關閉成功後依實例身分
移除快取，核對途中查詢、關閉失敗、同時重建與舊實例清理。訓練和顯著圖共用管理器鎖，
檢查停止、等待、啟動回復與回呼交錯。除原有高模擬門檻，也逐一檢查單一案例或 fixture
同時替換五處以上依賴的用途，涵蓋間接 patch 和手工組裝的狀態物件。
Assistant 的停止與啟動錯誤只能清除所屬推論的逾時計時。以實際 Qt 計時器核對舊請求
遭拒與新請求仍受保護，並核對有效停止的通知順序。

獨立覆核在 Windows 重現三個跨入口問題。兩個服務共用研究時，一方重設後，另一方仍回報
兩筆已清空的資料，甚至接受舊版本。用同一份發布資料核對原始檔數、明細、確認與失敗回復。
另外，避免訓練啟動回呼同步關閉時等自己，及舊服務關閉時取消重開後的新 Saliency。
保留關閉失敗可重試、不同研究獨立及共用服務重新建立後的版本隔離。
同研究的第二個服務也不得越過畫面簽收提前通知訓練完成或重送同一輪結果。腳本替換前
核對研究內所有已排入的工作，避免舊命令事後清除替換結果。用兩個服務交換先後次序，
分別驗證未簽收、簽收、回呼失敗、使用中及關閉的結果。

若等候簽收已達重試上限，關閉該畫面後仍有其他服務時，舊工作不能拖到下一輪才交付。
同一研究的訓練事件只需擷取一次狀態，各畫面仍須各自簽收。核對初次註冊失敗、第一個
服務離開、最後一個服務釋放、等候中加入及關閉後立即重跑。不得增加第二套計時與重試。
同步範圍的縮減量單獨核算，含訓練與資料邏輯的檔案總行數不能當作可刪的同步程式碼。

補查單一替身內串接多層回傳值的測試。原先逐檔計數無法辨識這類測試。一般操作應經過
實際 Assistant 准入、Qt 訊號、設定視窗或 MNE 事件物件。保留外部模型、GPU、使用者選擇、
故障與競態注入，核對實際命令參數、取消後資料、事件分布及同次請求的結果。

補查服務內的跨執行緒讀取。暫停重設時，另一服務能讀取已提交版本，同服務的另一
執行緒卻收到過期錯誤。限制暫存版本只對實際寫入的服務及執行緒可見。用相同重設命令
驗證共用服務、不同服務及寫入者重入，保留工作取消和關閉規則，不新增鎖或 UI 變更。
擴大檢查的 95 個測試檔中，補強跨折紀錄、渲染時間、回復物件、模型和裝置選擇及資源
釋放。以關閉和重新建立服務驗證重新繫結。合併重複的背景交付和驗收腳本情境，核對
每個故障、參數及斷言，重跑相關套件及跨來源資料。
訓練資源預覽的 close 已負責禁止提交與取消待辦，服務關閉只呼叫一次。保留桌面暫時
封鎖、取消關閉後恢復及獨立服務的生命週期。驗證訓練預覽和關閉測試。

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

目前為 **重審中**。表內引用本機的受審程式版本。各項保留可追溯的施工者和覆核者，
未變更的準則沿用先前審查。整體行數及整合證據仍列在最後一項。

覆核版本 a6016a3dfb1bfea8c248aaf5c68720519b148cdb

| 階段 | 施工內容 | 未決數 | 方案與證據 | 測試與觀察 | 作者 | 非作者覆核 |
| --- | --- | --- | --- | --- | --- | --- |
| 0 | 開發指引 | 0 | .agents/skills/code-reviewer/SKILL.md:38 覆核大物件、舊分支及重複責任，保留失敗注入的判別力 | tests/unit/scripts/test_audit_agent_guidance.py:57 核對版本與實際受審範圍 | root | 通過 boundary_check |
| 1 | 模組介面 | 0 | docs/target/architecture.md:47 同研究的主要修改從準備到提交共用一個寫入權 | tests/unit/backend/application/test_application_interpretation_concurrency.py:224 匯入中拒絕同研究衝突，其他研究獨立，提交後恢復 | peer_store | 通過 sync_review |
| 2 | 腳本與 CI | 0 | scripts/dev/ci_source_provenance.py:177 一次讀取所有來源證據，同時保留檔案與工作集合檢查 | tests/unit/scripts/test_ci_source_provenance.py:164 拒絕缺項及不一致的證據 | tool_arch | 通過 closure_diff |
| 3 | 應用服務 | 0 | XBrainLab/backend/application/application_publication_lifecycle.py:99 共用一次交付及重試，各畫面獨立簽收 | tests/unit/backend/application/test_application_training_lifecycle.py:960 畫面關閉或遭回收後重試，還有其他畫面時必須等待 | terminal_owner | 通過 sync_review |
| 4 | 匯入與標籤 | 0 | XBrainLab/backend/application/pipeline_transaction.py:247 匯入和前處理共用提交與回復所需的同一份快照 | tests/unit/backend/application/test_application_interpretation_rollback.py:103 舊訓練狀態清除失敗時回復資料及已完成的評分 | data_owner | 通過 verify_behaviors121 |
| 5 | 前處理至切分 | 0 | XBrainLab/ui/dialogs/dataset/data_splitting_preview_dialog.py:1199 由控制項形成切分規格，沿用預覽確認的版本 | tests/unit/ui/dataset/test_data_splitting.py:259 控制項改動立即使舊驗證失效 | import_work | 通過 core_work |
| 6 | 訓練與結果 | 0 | XBrainLab/backend/application/saliency_resource.py:216 預算與模型讀取同一批 epoch，保留各裝置的風險判斷 | tests/unit/backend/application/test_saliency_resource.py:99 模型和批次估算必須使用同一份資料 | core_work | 通過 boundary_check |
| 7 | 評估與顯著圖 | 0 | XBrainLab/ui/panels/visualization/panel.py:782 核對 Fold 和 Run，保留單一與跨 Fold 結果身分 | tests/unit/ui/test_visualization_panel_coverage.py:1450 注入選單更新暫態後不能沿用舊 Run | core_work | 通過 boundary_check |
| 8 | Assistant 與 Python | 0 | XBrainLab/scripting/projection.py:441 由同次訓練記錄產生重播與顯著圖設定，工具契約不變 | tests/integration/io/test_python_script_projection.py:174 使用 Validation 算顯著圖時仍由 Test 評分 | tools_work | 通過 boundary_check |
| 9 | UI 生命週期 | 0 | XBrainLab/ui/main_window.py:1966 保留關閉時釋放失敗的重試 | tests/unit/ui/test_main_window_sync.py:1286 釋放成功後才恢復互動 | tools_work | 通過 closure_diff |
| 10 | 整合 | 1 | XBrainLab/backend/study.py:68 重入不得越過外層的發布限制。合計淨減尚未達標 | tests/integration/ui/test_main_window_training_refresh_runtime.py:1650 檢查中斷後的已完成方法和重試。保留原始測試及資料證據的版本 | root | 待核對 |

Assistant 接受設定時才寫入新模型，核對實際派送身分。重啟與
停用要分別核對一次請求和畫面通知，避免第二次要求被拒絕而看不出誤呼叫。
見 tests/unit/ui/components/test_agent_manager.py:389 和同檔第 2088 行。
施工者 runtime_cleanup，覆核者 closure_diff。

跨執行緒讀取的反例見 tests/unit/backend/application/test_application_publication.py:134。
施工者 root，覆核者 review_expanded。保留直接建構服務時各自的關閉語意。
覆核者 ownership_judgment 核對共用入口和預覽取消。原逐檔十次門檻的 41 檔已降到零。
加入 patch.object、monkeypatch 與手工狀態等後仍有 95 檔，已由 broad_ui、
broad_backend、broad_tools 檢查，測試變更與交付案例合併由 review_expanded 覆核。
重點核對改錯裝置、遺漏回復、錯用時間點與漏關引擎時能否失敗。外部推論、GPU、
Windows 安裝和原生圖形仍保留必要隔離。合計淨減距目標仍有差距，未核准刪除有效能力。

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
