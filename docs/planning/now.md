# 全系統行為保持清理

## 基準與範圍

本次從 `a5e88b57` 重新比較，沿用單一 PR #169。舊版已有通過測試的多層轉接、無效欄位、
自證測試及一次性驗證工具風險。前次的工作表、縮減量及 CI 只適用於舊版。
依[目標架構](../target/architecture.md)檢查所有產品、測試、腳本、設定與文件。
維持既有可見操作、文案、布局、功能、資料語意、正式 API、設定與舊資料讀取。
研究封存、本機設定與共用環境不動。小提交獨立回退，保留切片複雜度審查。
使用者指定新 subagent 採 `gpt-6.3-astra`。不新增管理平台，不藉縮碼降低 gate。

## 施工順序

先寫出使用者或維護者需要的輸出及不可失去的保護，獨立構想簡單做法，再和現況比較。
逐階段核對重構前後的資料所有權、介面、讀寫方向與可刪除的舊路徑。有人呼叫不能證明中間層必要。重寫時連同舊入口與專屬測試一起核對，保留有差異的失敗案例。
每步先跑可觀察基線，改後驗相同契約，遇到漏查類別重查同類。

依下表順序施工。每階段先確認可觀察行為、資料與責任，再決定要重寫或刪除的部分。
同階段可平行審查。驗證與非作者覆核通過才進下一階段。若覆核揭露漏查，先回到最早受影響階段。
每步含測試及 fixtures。另查產品超過 500 行、測試 600 行、腳本 400 行、函式 60 行、
C901 超過 10、參數超過 6、mock 超過 3、連續重複至少 10 行的候選及未命中處。
使用者要求本輪以 a5e88b57 的產品、測試與腳本 Python 實體行合計為基準，淨減至少 20%，挑戰 30%。
按相同範圍重算，搬檔、換格式與刪減有效測試不能充數。未達標時保留差額與阻礙，不能宣告完成。

第 10 階段加查各模組內部重複掃描、重試與解析、狀態副本及腳本重複流程。
產品與腳本分開核算，逐項核對可移除的工作及保留理由，不能用測試縮減替代。

第 10 階段已重現並修正兩種匯入驗證漏檢。搬動清單後，`1e7548e7` 的正式基準雜湊為空。
現在從 main 樹找唯一清單，子程序也先比對案例內容雜湊。已核對舊、新路徑，以及同名案例被替換的反例。
整組重寫匯入、訓練與視覺化測試，補回錯誤分派和非預期更新的斷言。Assistant 共用交接結果、訊號連接與檢索範例驗證。

## 清理結案核對

目前為 **checkpoint**。從第一個未結階段接續，本表是唯一進度來源。
每項填一個責任位置與一個對應測試（路徑:行號），具體說明比較方案及驗證結果。
作者與非作者覆核者分列。未知保留問號。最終以排除本計畫的最後提交為覆核版本。

| 階段 | 施工內容 | 未決數 | 方案與證據 | 測試與觀察 | 作者 | 非作者覆核 |
| --- | --- | ---: | --- | --- | --- | --- |
| 0 | 整理 Harness、Skills、Workflow，消除造成保守施工的規則衝突 | 0 | scripts/dev/audit_agent_guidance.py:312 以單一順序表取代七包整體勾選，允許整段替換，分別檢查實作與測試引用 | tests/unit/scripts/test_audit_agent_guidance.py:86 重現自審截字、自引及空行誤判，修正後含 CI 選路 53 項通過。證據語意由人員覆核 | root | 通過 phase0_counterreview |
| 1 | 重新核對我們討論過的目標架構、資料所有權與模組介面 | 0 | docs/architecture/README.md:20 區分共用提交、版本發布與進度通知，保留領域純函式，列出逆向依賴及關閉耦合 | tests/unit/test_architecture_compliance.py:102 Session、動態讀寫三例先失敗，修正後連同現有產品掃描 31 項通過 | root | 通過 phase1_boundaries |
| 2 | 開發腳本、CI、安裝、工具鏈重構 | 0 | scripts/dev/run_tests.py:459 共用來源修訂雜湊，統一分組指令並拒絕假綠，修復改名漏跑、逾時殘留、錯開工作樹，精簡擷取、來源報表與評測 | tests/unit/scripts/test_run_tests.py:646 核對八組實際分檔及九種錯誤。Windows 擷取 431 項、啟動 45 項通過，432 組新舊評測相同。實測 POSIX 巢狀回收 回查三檔 149 項通過，Windows 略過 2 項 POSIX。 | root | 通過 phase2_challenge |
| 3 | Study、ApplicationService、Command、Query、狀態發布重構 | 0 | XBrainLab/backend/study.py:54 版本序列由 Study 持有，服務仍決定何時發布。離開再載入後舊批准不再命中新資料。服務共用命令完成與回復、BIDS 失敗後重試 | tests/integration/backend/test_python_session.py:99 重現跨錄製重設，重建後版本 4→9，拒絕過期與重複回覆。前次 phase3_review 1478 項通過、2 檔案系統限制略過，本次 79、獨立 324 通過 | root | 通過 phase8_review |
| 4 | Import、BIDS、Metadata、Labels、Recipe 重構 | 0 | XBrainLab/backend/application/epoch_handoff.py:39 分離分類投影，移除重複配對，逐檔保留代碼。再次標記時以已驗證副本替換 MNE 和附加事件 | tests/unit/backend/load_data/test_atomic_label_import.py:191 重現兩次標籤對調造成不一致。獨立覆核匯入 251、48、啟動 7、重開後 17 項通過，整合重驗 161 項通過 | root | 通過 p4review |
| 5 | Preprocess、Epoch、Dataset、Data Split 重構 | 0 | XBrainLab/backend/preprocessor/epoch_validation.py:21 由前處理領域統一事件選取、取樣位置，估算與執行共用。重開切分依原設定顯示，捨棄重複矩陣與過期預覽 | tests/unit/backend/application/test_preprocess_command_boundary.py:232 真實 FIF 驗證多對一與名稱衝突。Windows 1333 項通過、略過 14，最後 272 項通過、略過 4，84 組圖示相同 | root | 通過 phase5_review |
| 6 | Training、Model、結果保存重構 | 0 | XBrainLab/backend/training/trainer.py:297 每次啟動只分配一次身分，等待與停止綁定原工作。共用模型目錄與設定欄位，重開前先驗證整組評估與統計 | tests/unit/backend/training/test_trainer.py:898 重現啟動中停止、重跑錯等、損壞分割混入。修正後 Windows 保存 217 通過、9 略過，側欄 266、跨入口 123、覆核 202 通過，型別零診斷 | root | 通過 phase6_review |
| 7 | Evaluation、Saliency、Visualization 重構 | 0 | XBrainLab/backend/training/saliency_update.py:154 訓練紀錄決定選用權重，歸因計畫比對來源與完整性，顯示沿用已核對的跨折樣本與類別，不重讀另一份預測 | tests/unit/backend/training/test_training_plan.py:1496 實算驗證集連續兩方法，確認主指標不變。重現同世代替換、重複與漏寫、標籤及同名 Fold 選取錯誤。Windows 最終獨立覆核 493 項通過，型別零診斷 | root | 通過 phase7_review |
| 8 | Assistant、RAG、Tool Call、Python Script 重構 | 0 | XBrainLab/llm/agent/controller.py:608 以一次終結取代重覆發布，工具批准綁定原研究版本，設定保存成功才採用。共用檢索與提示呈現、腳本回放參數與訓練輪次 | tests/unit/ui/dialogs/test_model_settings.py:1370 實測停用時重開、161 筆檢索與 322 組輸入比對、兩輪腳本重播。Windows 設定 347、工具 434、下載 56、獨立覆核 543 通過，含交集 | root | 通過 phase8_review |
| 9 | UI 共用元件、資源管理、非同步及生命週期重構 | 0 | XBrainLab/ui/main_window.py:288 單一面板載入工作在通知前釋放，取消關閉後恢復等待。Assistant 持有程序計數，移除重複 UI 狀態、共用服務與測試建立方式 | tests/unit/ui/test_main_window_sync.py:1063 四個取消時點、失敗立即重試、同名訊息換角色。Windows 覆核 917、249 通過，含原生繪圖子程序。修正位置測試後重驗 206 通過，型別零診斷，批次重疊 | root | 通過 p9review |
| 10 | 跨模組整合、全域重複設計審查、最終驗證 | ? | XBrainLab/ui/panels/visualization/panel.py:1137 已提交的繪圖不能取消，完成後只讀取當下選擇。 | tests/unit/ui/test_visualization_panel_coverage.py:987 延遲回覆前切換先失敗，修正後切換、切回、連切及關閉全部通過。 | 主實作者 | intra_trainvis |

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

第 10 階段已重查匯入、繪圖、評測與交付工具。2 萬組 BIDS 候選、648 組固定輸出及 41 組 gate 比對一致。
獨立覆核重現遮擋漏判與巢狀連結風險，已補反例。後續以未決的內部重複、可刪範圍及淨減差額接續。
整合 CI 在 Linux 與 macOS 發現匯入表格的走讀測試仍讀舊物件，Windows 已重現。改查完整路徑及名稱，`01f1372b` 的 24 項 CI 成功，3 項條件略過，後續變更待重驗。
模組內重構時，85 檔標籤的實體路徑解析由 595 次降至至多 171 次，視覺化 16 組幾何與圖像相同。
獨立覆核發現並行重設後取消可能擠掉公開發布版本。248 欄案例先失敗，修回後工作生命週期等 181 通過、2 略過。
桌面與 ChatPanel 驗證共用同幀觀察。另查真實報告 44,898 次欄位變異及跨來源嚴格驗證 4 組，結果符合基準。
85 檔事件清單建構掃描由 363 次降至 1 次，144 組畫面與既有呈現相同。刪除教師資料集報表腳本，改由實際試驗核對 2,245 組標籤、2,243 個 epochs 及 EDF 事件。
刪除終端結果猜測和提示詞匯出器，8 個 pytest gate 保留正式證明，評測入口可預覽，74 組離線與 1 組混合檢索逐項相同。六種矛盾的即時評測紀錄均拒絕。
繼續從實際維護用途核對可整段移除的腳本與專屬測試，保留正式發布證據、資料來源及重播保護。深入檢查匯入索引、准入、視窗續接及其他模組的內部重複和替代測試。
匯入工作階段只需保留現行預覽。非作者覆核發現先掃描 A、B，再預覽 A，可能混入 B 來源。預覽改採該候選的掃描 ID，測試先重現錯誤來源，修正後 Windows 270 項通過，2 項待區分大小寫環境。移除不再可見的歷史預覽與重複識別，保留按 ID 取回的候選和套用資料，驗證釋放、回復、重播與後補標籤。
本批前處理與訓練控制項在 25 組幾何及圖像對照一致。同步更新直接調用預覽的原生壓力測試，8 次 GDF 視窗生命週期驗證通過。
第 10 階段重查模組內部。確認收據只持有已檢查的內容，滿額碰撞不再移除原批准。BIDS 目錄共用投影，新發現的欄位會使舊估算失效。
移除 MOABB 無人使用的無介面重跑紀錄，保留來源驗證、匯入續跑與 Qt 驗證。資料集與格式報表共用入口，兩份 JSON 和基準完全相同。
刪除重複擷取及獨立非同步濾波腳本，保留真實三個 GDF、兩次操作與程序故障偵測。發布重驗搬移後的來源，保留未管理的檔案。Windows 555 項擷取測試通過。
電極選單共用清單並保留獨立搜尋，套用通過驗證的座標。Windows 原生 12 張影像、3 萬組映射相同。主視窗與繪圖生命週期獨立覆核 609 通過，原生 42 次 2D 與 14 次互動 3D 通過。
網站發布原本拒絕產品的巢狀曲線，寫入端則誤收非訓練資料。五項反例已重現並修正，兩端共用判定。視覺化不再清空相同前綴的圖片。Windows 實機保留兩張既有檔案並完成 4 張擷取。
Linux 在 c5f9c702 固定副本連續擷取並驗過兩套 15 張圖。舊標籤掛接改由已審查的計畫補上實際結果，核對 20 份工作流與逐檔重播。真實 36 階段走查與 78 項報告測試通過。
匯入確認每次更新只做一次配對、位置檢查與提交判斷，8 組畫面相同，Windows 離屏 228 項通過。重試寫入與雙程序競爭在 Windows 通過。
走查在 Windows 限制 CPU 執行緒並停用 CUDA 時通過。CUDA 可見時仍有原生執行緒，保留原門檻並繼續查證。
2d3dcafe 的 CI 共 24 項成功，3 項條件略過。後續收斂 UI 的重複介面，移除將有限讀取介面強制轉為完整服務的用法。視覺化 2,795 條原有覆蓋分支都保留，新增 13 條。補上面板建構過早呼叫與按鍵錯誤連動的反例。
同步切換匯入選項不再沿用舊提示。訓練查詢遇到版本前進會拒絕舊資料，複製次數由 3 或 4 次降至 2 次。獨立覆核驗證查詢前中後中斷，後端 599 項通過，2 項待 Linux。
移除原生 CI 全域環境寫入器與第二套證據入口。Windows 原生啟動與 5 面板通過，關閉時剩餘工作和子程序均為零。合併後驗證 138 項通過。跨來源 4 組 JSON 位元組相同，維持 Markdown 介面與既有交付命令。三種縮放各 34 個 ChatPanel 狀態已離屏驗證。
移除重複的 Preprocess 原生壓測入口。兩個 gate 保留，八輪 GDF 時域、頻域、關閉再恢復與圖形所有權改由獨立子程序逐輪驗證。兩份資料矩陣的嚴格 JSON 逐位元組相同。
非專案目錄執行時，三組測試原本共漏選 55 個路徑。已比對全部 16 組選擇器、setup 與 call 略過及 12,000 組判分案例。保留 Windows、WSL 的獨有啟動、隔離及安裝用途。
狀態發布不再重建編輯視窗。保留匯入事件快取，核對 63 個畫面、159 次實際對話框輸入與 44 個後端模組的執行分支。預檢讀取器每次只轉換一次，同長度替換仍拒絕。
Linux UI 在 a9e25df2 發現 3D 完成通知排隊時選擇遺失，Windows 以直接訊號重現。修正後 231 項通過，另 2 項須原生桌面。後端及預檢 2,090 項通過，另 2 項須區分檔名大小寫。
覆核版本 `537beab957538c4b4a238801de3e3599bf71a591`。本輪 Python 淨減 33,027 行，
其中產品 9,877、測試 16,612、腳本 6,538。腳本從 88 檔減至 78 檔，獨立執行入口從 46 個減至 39 個。
距最低目標尚差 71,171 行。保留原分母及差額。下一步核對同版 CI、134 個必要匯入案例、原生桌面與模型。
完成來源審查後核對同提交正式交付證據，完成後一次集中手測。若出現新反例，重開相關階段並重驗。
已授權更新單一整合 PR #169。未授權合併。舊 PR 的結果不能替代本版。未解決、未驗證或未逐項確認的項目
不得填作已完成。研究封存、使用者設定與共用環境保持原狀。
