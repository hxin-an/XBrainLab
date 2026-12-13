# 全系統行為保持清理

## 基準與範圍

本次從 `a5e88b57` 重新比較，沿用單一 PR #169。舊版已有通過測試的多層轉接、無效欄位、
自證測試及一次性驗證工具風險。前次的工作表、縮減量及 CI 只適用於舊版。
依[目標架構](../target/architecture.md)檢查所有產品、測試、腳本、設定與文件。
維持既有可見操作、文案、布局、功能、資料語意、正式 API、設定與舊資料讀取。
研究封存、本機設定與共用環境不動。小提交獨立回退，保留切片複雜度審查。
使用者指定新 subagent 採 `gpt-6.3-astra`。不新增管理平台，不藉縮碼降低 gate。

## 桌面走查與測試的批次重構

從 `cce9595a` 重寫產品走查、Assistant 畫面、視覺化與相關測試。產品走查保留每步可見狀態、命令摘要與對話，
取消完整命令結果和多份畫面狀態的副本。原始觀察摘要在首次審查時建立，重發不得改寫。
用真實 Qt 訊號取代自行維護的完成次數和模擬生成事件。ChatPanel 用同一份畫面清單驗證各倍率，
視覺化擷取和讀回共用繪圖判定。無產品、UI 或正式命令異動。

Windows 離屏走查保留 36 個階段、44 張圖、26 筆命令。單次 JSON 從 1,663,407 降至 625,725 bytes。
35 張圖完全一致，差異包括來源路徑換行、訓練資料圖與載入動畫。不可據此宣稱原生桌面通過。
非作者提出最後一幀幾何取樣、竄改後重發與過期回覆反例，補測及修正後覆核通過。
本批腳本與測試淨減 842 行，不能據此推算其餘模組。全案 30 萬行為討論中的規模估計，
不靠移除有效驗證湊數。後續先比對跨入口重複的工作及不能合併的必要輸出。

## 交付排程與紀錄的替代方案

從 `3523b553` 保留完整交付 CLI、來源與產物驗證、敏感路徑遮蔽、重跑失效及儀表板撤回。
將兩份命令清單與依位置替換版本的邏輯收為單一登記表。執行器依登記表排序和分組，記錄器直接取得命令。
移除無專案使用者的獨立記錄 CLI、呼叫者重傳命令及指定任意驗證子集的路徑。三個腳本從 2,628 行減至
2,188 行。保留前置與平行階段，否則資料工作可能早於必要 CI 驗證，或在任一組失敗時誤發成功摘要。

兩個 profile 的 41 項登記內容及各自 39 項的分組順序相同。改前後各以替代命令測 84 個排程情境，
包括逐項失敗、跨組同時失敗與最後驗證失敗。另以真實 Git 暫存庫和子程序檢查記錄、重跑與拒絕混入另一版的結果。
非作者指出原測試少了禁止空命令冒充成功的斷言，補回並擴充雙向混用測試後覆核通過。
前版 Linux 全套在 8 個專項選取範圍有 31 個略過，尚不能以全套結果取代專項。試驗未執行實際模型與資料交付。

## 目前要解決的設計問題

第 2 階段從 `182f1710` 重開。舊版填零後仍移除了 5,602 行腳本。誤判來自兩處。
一是只找到呼叫者便保留整條實作，二是把修正途中發現的缺陷當成原重構的完成證據。

每次開工先指明打算移除的工作、仍需產生的結果與較簡單的替代方案。遇到缺陷先記下未完成的替換，
修正後回到該處。測試通過只記在「測試與觀察」。要結束該項，須在「方案與證據」說清楚哪個工作已消失，
或哪個具體輸入讓較簡單的方案失去必要保障。非作者先獨立提出可刪的設計，再核對差異與行為。
只要還有待比較的做法，該項就留在原階段。缺測不構成保留理由，先補能辨別差異的觀察。

桌面驗證保留兩個入口。前者檢查真實 GDF、字型縮放和第一次重繪，後者檢查原生 DPI 及窄視窗。
擷取與回收共用，兩組合計 59 張圖各自對照改前完全相同。真實執行產物取代測試自行拼出的成功清單。
試驗新增共用清單模組，沒有減少執行入口。從 `182f1710` 算，腳本與測試僅淨減 394 行，產品無變動。
試驗證明可以共用實作，尚無證據支持靠逐個合併 helper 達成整體縮減目標。

未決的是整套驗證實際要求的工作量。從 `handoff_gate_spec.py` 的交付要求逆查 CI、文件、網站與維護者用到的
畫面、資料及失敗判斷，優先試刪僅用來轉交的中間結果和重複執行的工作。測試要證明刪除前後保護了相同的失敗。
正式 CLI、必要 gate 和支援的產物仍須維持。重查產品時按相同準則檢查模組內部與專屬測試。

## 施工順序

先寫出使用者或維護者需要的輸出及不可失去的保護，獨立構想簡單做法，再和現況比較。
逐階段核對重構前後的資料所有權、介面、讀寫方向與可刪除的舊路徑。有人呼叫不能證明中間層必要。重寫時連同舊入口與專屬測試一起核對，保留有差異的失敗案例。
每步先跑可觀察基線，改後驗相同契約，遇到漏查類別重查同類。

本輪 Goal 對應 PR #169。階段 0–10 記錄覆蓋範圍，按介面依賴安排工作，寫入範圍互斥即可跨階段並行。
先獨立設計必要行為的最小實作，對照現況列刪除集合、替代成本與驗證方式，按互斥檔案估計全域淨減。
再凍結可觀察基線，分批刪除或重寫。功能覆核比對前後結果，簡潔度覆核另查完整模組含未改處。
漏查重開受影響範圍，缺陷修復後繼續原工作。下一步為工具鏈、產品與測試的全域估算及方案選擇。
每步含測試及 fixtures。另查產品超過 500 行、測試 600 行、腳本 400 行、函式 60 行、
C901 超過 10、參數超過 6、mock 超過 3、連續重複至少 10 行的候選及未命中處。
使用者要求本輪以 a5e88b57 的產品、測試與腳本 Python 實體行合計為基準，淨減至少 20%，挑戰 30%。
按相同範圍重算，搬檔、換格式與刪減有效測試不能充數。未達標時保留差額與阻礙，不能宣告完成。

第 10 階段加查各模組內部重複掃描、重試與解析、狀態副本及腳本重複流程。
產品與腳本分開核算，逐項核對可移除的工作及保留理由，不能用測試縮減替代。

## 清理結案核對

目前為 **checkpoint**。本表每個階段重開一項全域重構覆核。原有例證與署名僅供基線追溯，未決歸零前不得沿用舊結論。
覆核版本 ca0a4cddc7edd7d04996557bdf2a03ad066e77fb
每項填一個責任位置與一個對應測試（路徑:行號），具體說明比較方案及驗證結果。
作者與非作者覆核者分列。未知保留問號。最終以排除本計畫的最後提交為覆核版本。

| 階段 | 施工內容 | 未決數 | 方案與證據 | 測試與觀察 | 作者 | 非作者覆核 |
| --- | --- | ---: | --- | --- | --- | --- |
| 0 | 整理 Harness、Skills、Workflow，消除造成保守施工的規則衝突 | 1 | scripts/dev/audit_agent_guidance.py:312 以單一順序表取代七包整體勾選，允許整段替換，分別檢查實作與測試引用 | tests/unit/scripts/test_audit_agent_guidance.py:86 重現自審截字、自引及空行誤判，修正後含 CI 選路 53 項通過。證據語意由人員覆核 | root | 通過 phase0_counterreview |
| 1 | 重新核對我們討論過的目標架構、資料所有權與模組介面 | 1 | docs/architecture/README.md:20 區分共用提交、版本發布與進度通知，保留領域純函式，列出逆向依賴及關閉耦合 | tests/unit/test_architecture_compliance.py:102 Session、動態讀寫三例先失敗，修正後連同現有產品掃描 31 項通過 | root | 通過 phase1_boundaries |
| 2 | 開發腳本、CI、安裝、工具鏈重構 | 2 | scripts/validation/human_like_walkthrough/capture.py:771 改在最後一幀取樣並移除重複觀察與替身狀態。尚待核對其餘工具鏈。 | tests/unit/scripts/test_capture_human_like_product_walkthrough.py:589 最後一次擷取變更標題時拒絕先前結果。Windows 離屏 366 過、實際報告 80 過。補測過期及重複回覆後聚焦 3 過。 | root、chatwalk、viswalk、walkthrough_tests、cutscale | capture_review 僅通過本批，整階段未決 |
| 3 | Study、ApplicationService、Command、Query、狀態發布重構 | 1 | XBrainLab/backend/study.py:54 版本序列由 Study 持有，服務仍決定何時發布。離開再載入後舊批准不再命中新資料。服務共用命令完成與回復、BIDS 失敗後重試 | tests/integration/backend/test_python_session.py:99 重現跨錄製重設，重建後版本 4→9，拒絕過期與重複回覆。前次 phase3_review 1478 項通過、2 檔案系統限制略過，本次 79、獨立 324 通過 | root | 通過 phase8_review |
| 4 | Import、BIDS、Metadata、Labels、Recipe 重構 | 1 | XBrainLab/backend/application/epoch_handoff.py:39 分離分類投影，移除重複配對，逐檔保留代碼。再次標記時以已驗證副本替換 MNE 和附加事件 | tests/unit/backend/load_data/test_atomic_label_import.py:191 重現兩次標籤對調造成不一致。獨立覆核匯入 251、48、啟動 7、重開後 17 項通過，整合重驗 161 項通過 | root | 通過 p4review |
| 5 | Preprocess、Epoch、Dataset、Data Split 重構 | 1 | XBrainLab/backend/preprocessor/epoch_validation.py:21 由前處理領域統一事件選取、取樣位置，估算與執行共用。重開切分依原設定顯示，捨棄重複矩陣與過期預覽 | tests/unit/backend/application/test_preprocess_command_boundary.py:232 真實 FIF 驗證多對一與名稱衝突。Windows 1333 項通過、略過 14，最後 272 項通過、略過 4，84 組圖示相同 | root | 通過 phase5_review |
| 6 | Training、Model、結果保存重構 | 1 | XBrainLab/backend/training/trainer.py:297 每次啟動只分配一次身分，等待與停止綁定原工作。共用模型目錄與設定欄位，重開前先驗證整組評估與統計 | tests/unit/backend/training/test_trainer.py:898 重現啟動中停止、重跑錯等、損壞分割混入。修正後 Windows 保存 217 通過、9 略過，側欄 266、跨入口 123、覆核 202 通過，型別零診斷 | root | 通過 phase6_review |
| 7 | Evaluation、Saliency、Visualization 重構 | 1 | XBrainLab/backend/training/saliency_update.py:154 訓練紀錄決定選用權重，歸因計畫比對來源與完整性，顯示沿用已核對的跨折樣本與類別，不重讀另一份預測 | tests/unit/backend/training/test_training_plan.py:1496 實算驗證集連續兩方法，確認主指標不變。重現同世代替換、重複與漏寫、標籤及同名 Fold 選取錯誤。Windows 最終獨立覆核 493 項通過，型別零診斷 | root | 通過 phase7_review |
| 8 | Assistant、RAG、Tool Call、Python Script 重構 | 1 | XBrainLab/llm/agent/controller.py:608 以一次終結取代重覆發布，工具批准綁定原研究版本，設定保存成功才採用。共用檢索與提示呈現、腳本回放參數與訓練輪次 | tests/unit/ui/dialogs/test_model_settings.py:1370 實測停用時重開、161 筆檢索與 322 組輸入比對、兩輪腳本重播。Windows 設定 347、工具 434、下載 56、獨立覆核 543 通過，含交集 | root | 通過 phase8_review |
| 9 | UI 共用元件、資源管理、非同步及生命週期重構 | 1 | XBrainLab/ui/main_window.py:288 單一面板載入工作在通知前釋放，取消關閉後恢復等待。Assistant 持有程序計數，移除重複 UI 狀態、共用服務與測試建立方式 | tests/unit/ui/test_main_window_sync.py:1063 四個取消時點、失敗立即重試、同名訊息換角色。Windows 覆核 917、249 通過，含原生繪圖子程序。修正位置測試後重驗 206 通過，型別零診斷，批次重疊 | root | 通過 p9review |
| 10 | 跨模組整合、全域重複設計審查、最終驗證 | 2 | XBrainLab/ui/panels/visualization/panel.py:1137 繪圖問題已驗。未決為整體淨減與新版交付驗證。 | tests/unit/ui/test_visualization_panel_coverage.py:987 延遲回覆前切換先失敗，修正後切換、切回、連切及關閉全部通過。 | 主實作者 | intra_trainvis |

## 跨階段驗收範圍

| 驗收面向 | 待處理的責任與範圍 | 驗證保留或移除的依據 |
| --- | --- | --- |
| 腳本、CI、安裝、設定、文件、工作區 | 核對全部工程入口、實際操作者、輸入及獨有產物。追蹤桌面走讀器，連同其他 GUI 擷取、平台與證據讀回工具核對重複判定。再檢查 Poe、hooks、平台啟動、兩個網站、依賴與可清理副產物。 | 以實際 CI 命令和產物消費者追用途；對保留的不同判定準備能分辨的失敗輸入。保留有獨立用途的原生渲染、來源身分與平台證據。 |
| 測試與 fixtures | 全樹對帳 Git 追蹤的測試、實收案例、平台選取與跳過原因。覆核走讀器專屬測試，再按其餘工作包核對大型 fixture、高 mock、過時斷言及無人觸發的來源規則。 | 保留可觀察失敗；刪除前指出哪個案例仍保護它；必要時以故意損壞的資料或實作確認測試會失敗。關鍵資料與非同步情境用真實 owner。 |
| Study、應用服務、Python Script、資源 | 查清共用提交入口、錄製更換時服務生命週期、Current Study 與持鎖讀取 recipe 的範圍。檢查 ApplicationService 中的領域判定、轉接與混合責任，沿用已有領域 owner。 | 比較 UI、Assistant、Session 的准入、確認和結果。驗證兩 Study 交錯入隊、失敗回復與外部 recipe 變動，核對匯出與重播的實際資料。 |
| Import、metadata、labels、recipe | 從 wizard 各頁與草稿追到 backend 的掃描、確認及套用，核對頁面、編輯器重複狀態與跨檔依賴。分清顯示資料、未提交 choices 及已確認研究。 | 內部／外部／無 label、返回修改、同名 recording、首次確認、取消、重播；比 subject、事件、epochs 及波形。保留逐 recording 語意。 |
| Preprocess、epochs、split、模型、training | 核對處理紀錄與重播、資料複製、策略、候選失效、停止／重跑和訓練結果，包含動態模型目錄。追 GUI 與命令是否重算同一規則。 | 固定輸入和 seed 比對 trial、session、subject、fold 與停用 validation；實測取消後重跑、結果重開，以及資料或正規化洩漏。 |
| Evaluation、Saliency、Visualization | 查讀取 run/fold/subject/class、草稿、快取、背景任務與渲染的責任；比較面板、sidebar 和既有顯示元件應各自持有什麼。 | 切換選取、遲到結果、SmoothGrad、重開既有結果、縮放和關窗。驗證圖層及資料身分，保留獨有的取消及資源回收保障。 |
| Assistant、桌面與啟閉 | 工具暴露與派送、確認、單輪狀態、RAG、開窗交回、停止及重啟；比對產品與驗證工具的接線和本機執行環境。 | 需要確認的工具在未取得批准時會被阻擋、批准後僅執行一次、過期回覆不觸發操作、模型缺失仍可啟動 GUI。沿用已固定的英文工具決策案例。 |

## 檢驗與停止條件

1. 依 Git 全部追蹤檔及入口定義分母。比對既有 evidence 與現況，區分已證實、需要追查、可沿用的證據。未改檔也在分母內。
2. 強制門檻包括零新增未授權跨層依賴、零已證實無用途的內部能力與一次性腳本、零確認重複政策或失去保護的測試、零未決候選。只靠測試或清單互相引用不能證明用途。
3. 千行檔與 C901 超過 15（含 noqa）不得新增或惡化。每個超標項目比較刪除、合併與保留，列獨有用途、具體替代成本及證據。靜態候選包括相同實作、動態引用、單用轉接、高 mock、重複 fixture 與歷史分支。不能單憑行數刪除或移檔過關。
4. 重構先跑基線，再驗相同入口。審核實際 diff、斷言和跨入口資料。高風險及反覆失敗部分由非作者獨立挑戰保留理由與功能回歸。未讀、待查、確認應修或未驗不結案。
5. 分類回報產品、測試、腳本、文件與設定。整合後核對 Ruff、型別、架構、全套測試、文件及適用的同版本平台、來源多樣性、原生 UI、Assistant 與 Script 證據，依[驗證契約](../validation/README.md)區分本機與正式交付。

## 可重跑的關鍵驗證

在安裝專案依賴的工作樹根目錄執行。Windows 請使用短的測試暫存路徑。
平台與來源 gate 的完整條件依[驗證契約](../validation/README.md)。

```sh
python scripts/dev/audit_agent_guidance.py
python tests/architecture_compliance.py
python scripts/dev/run_basedpyright_regression.py
python -m pytest tests/unit/backend/application tests/unit/backend/load_data tests/unit/backend/utils tests/unit/backend/training/record tests/integration/io tests/integration/backend/test_python_session.py
python -m pytest tests/unit/llm tests/unit/ui tests/unit/scripts
python -m scripts.validation.run_public_cross_source_training_smoke --strict --format json
```

正式型別基線須維持零診斷。全產品 mypy 仍包含固定上游 Braindecode 原始碼診斷，
不能改鎖定來源或排除檔案來過關。原生 Windows 以 `QT_QPA_PLATFORM=windows`、
`PYVISTA_OFF_SCREEN=false` 執行 `python -m pytest tests/integration/ui/test_saliency_compute_entrypoints.py -k tab_3d`。
本機驗證未涵蓋原生 macOS、跨主機共用磁碟和所有資料集。

## 尚未達成的目標

本輪 Python 淨減 34,982 行，其中產品 9,877、測試 17,622、腳本 7,483。
腳本從 88 檔減至 79 檔，含 `if __name__ == "__main__"` 的 Python 腳本從 44 檔減至 37 檔。
以 520,988 行為基準，最低目標淨減 104,198 行，尚差 69,216 行。前面各階段的零只適用於當時審過的範圍。
本次重查沒有重做全產品覆核。案例中的 3D 互動輸入仍為模擬，原生操作須另驗。
最終需核對同版 CI、134 個必要匯入案例、原生桌面與模型。Windows 走查須區分限制 CPU、
停用 CUDA 與 CUDA 可見時的執行緒證據。舊版結果不能替代本版。
完成來源審查後核對同提交正式交付證據，完成後一次集中手測。若出現新反例，重開相關階段並重驗。
已授權更新單一整合 PR #169。未授權合併。舊 PR 的結果不能替代本版。未解決、未驗證或未逐項確認的項目
不得填作已完成。研究封存、使用者設定與共用環境保持原狀。
