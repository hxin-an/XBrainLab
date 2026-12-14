# 全系統行為保持清理

## 基準與範圍

本次從 `a5e88b57` 重新比較，沿用單一 PR #169。舊版已有通過測試的多層轉接、無效欄位、
自證測試及一次性驗證工具風險。前次的工作表、縮減量及 CI 只適用於舊版。
依[目標架構](../target/architecture.md)檢查所有產品、測試、腳本、設定與文件。
維持既有可見操作、文案、布局、功能、資料語意、正式 API、設定與舊資料讀取。
研究封存、本機設定與共用環境不動。小提交獨立回退，保留切片複雜度審查。
使用者指定新 subagent 採 `gpt-6.3-astra`。不新增管理平台，不藉縮碼降低 gate。

## 施工順序與範圍

依介面依賴安排階段 0–10，允許互斥寫入並行。先由非作者設計保留行為的簡單方案，
按互斥檔案估替代成本，再比較實際差異與反例。每批先跑行為基線，再以同一入口核對。
缺陷修理後回到尚未完成的替換。正確性與剩餘複雜度分開審查，兩者都包含未改路徑。
工作從原始入口追到輸出、取消及釋放。以變動的資料、可觀察失敗和獨立消費者判斷保留理由。

## 本批跨模組核對

使用者核准單一整合 PR。唯一變更的正常可見互動是資料表選取失效時，
保留帶原因的警告並重新整理，不由操作處理器重複警告。其餘 UI 設計不變。
另已核准修正匯入預覽與重新驗證例外直出路徑及受試者代號。沿用既有公開診斷規則，
用虛構路徑核對載入提示、警告、錯誤原因、重試及終止結果，不改操作順序。
網站是使用與開發說明的主要入口。清除重複報告、歷史計畫和獨立審查日誌，
保留安裝、契約、目前任務、來源依據和可重跑驗證。核對兩站嚴格建置與導覽。

### 第一輪獨立設計估算

以 5a933218 的 486,006 行為起點。每列互斥，含未改檔。下列保留量為待驗假設，不是已完成或保證可達。
產品保留一個 Study 的命令准入和提交，UI 只保留草稿及繪製狀態。測試以真實消費者和不同失敗行為為單位。
工具維持必要入口、證據及判定，重用既有觀察，保留與產生器分離的失敗檢驗。

| 範圍 | 現行 | 替代後假設 | 優先比較 |
| --- | ---: | ---: | --- |
| 核心與 Python 入口，含上游 29,335 行 | 113,059 | 96,259–104,559 | 匯入單次讀取、預覽與生成的切分規則、結果與資源持有 |
| UI 與 Assistant | 77,471 | 73,521 | 匯入編輯差異、設定欄位、非同步選取與回傳、工具結束處理 |
| 測試扣除 unit/scripts | 219,687 | 196,544–205,544 | 共用真實版本發布、狀態建置與失敗注入，刪測試自證 |
| 工具和 unit/scripts 的 UI 擷取 | 36,391 | 30,391–33,391 | 合併畫面建立、觀察與負例建置，保留 DPI 和原生渲染差異 |
| 資料矩陣及同類測試 | 10,424 | 8,924–9,624 | 分離必要固定預期與派生值，合併重複案例工廠與矩陣轉換 |
| 模型驗證及同類測試 | 6,702 | 5,702–6,302 | 共用評估輸入與終止紀錄，保留每類別獨立分母 |
| 其餘工程工具與同類測試 | 22,272 | 19,272–21,072 | 確認 CI 排程、網站產物、安裝工具與證據的獨有職責 |

上述最樂觀保留量合計 430,613 行，仍高於目標 13,823 行。各列是施工前的推估，不能據此宣告無法再減。
獨立的交付檢查不可因與其他測試使用同一輸入而移除。
每步含測試及 fixtures。另查產品超過 500 行、測試 600 行、腳本 400 行、函式 60 行、
C901 超過 10、參數超過 6、mock 超過 3、連續重複至少 10 行的候選及未命中處。
使用者要求本輪以 a5e88b57 的產品、測試與腳本 Python 實體行合計為基準，淨減至少 20%，挑戰 30%。
按相同範圍重算，搬檔、換格式與刪減有效測試不能充數。未達標時保留差額與阻礙，不能宣告完成。

第 10 階段加查各模組內部重複掃描、重試與解析、狀態副本及腳本重複流程。
產品與腳本分開核算，逐項核對可移除的工作及保留理由，不能用測試縮減替代。

## 清理結案核對

目前為 **checkpoint**。第 0–9 階段的具體修正與跨檔保留理由已核對，表內為各階段的代表性反例。
第 10 階段仍須核對整合版本的實際結果與縮減差額。此表沒有宣告全案交付。

覆核版本 5463fc569f520a0fb5fc4cfbd9fdc2a6a8598051

| 階段 | 施工內容 | 未決數 | 方案與證據 | 測試與觀察 | 作者 | 非作者覆核 |
| --- | --- | --- | --- | --- | --- | --- |
| 0 | Harness、Skills、Workflow | 0 | scripts/dev/audit_agent_guidance.py:391 明確納入未追蹤檔，固定指引換行及校正驗證入口 | tests/unit/scripts/test_audit_agent_guidance.py:296 隱藏未追蹤檔仍須拒絕結案 | root | 通過 tests_design |
| 1 | 架構及模組介面 | 0 | docs/architecture/README.md:22 分開 Study、服務、結果發布與 UI 進度 | tests/unit/test_architecture_compliance.py:102 保留禁止應用層直接取 controller 的規則 | root | 通過 desktop22 |
| 2 | 腳本、CI、安裝 | 0 | scripts/dev/handoff_gate_spec.py:260 驗證與執行共用選取範圍 | tests/unit/scripts/test_handoff_evidence_recorder.py:807 拒收無關通過結果 | root | 通過 gates22 |
| 3 | Study、Command、Query、發布 | 0 | XBrainLab/backend/application/view_publication.py:535 合併重試，保留不穩定時的拒絕 | tests/unit/backend/application/test_application_publication.py:276 狀態與能力同世代 | root | 通過 domain22 |
| 4 | Import、BIDS、Metadata、Labels、Recipe | 0 | XBrainLab/backend/load_data/bids.py:46 一次綁定事件檔，保留重名核對 | tests/unit/backend/load_data/test_atomic_label_import.py:263 交換失敗還原事件與來源 | core_design | 通過 root |
| 5 | Preprocess、Epoch、Dataset、Split | 0 | XBrainLab/backend/application/dataset_generation_service.py:798 重用切分前核對候選與預覽內容 | tests/unit/backend/application/test_deferred_dataset_split.py:693 同摘要不同列須拒絕 | root | 通過 domain22 |
| 6 | Training、Model、結果 | 0 | XBrainLab/backend/application/training_service.py:319 直接傳候選組態，保留一次性確認 | tests/unit/backend/application/test_training_resource_receipt.py:148 變更標籤及遮罩使舊確認失效 | root | 通過 domain22 |
| 7 | Evaluation、Saliency、Visualization | 0 | XBrainLab/backend/saliency/attribution.py:63 共用真實標籤梯度，批次結束後釋放計算圖 | tests/integration/backend/test_saliency_method_accumulation.py:76 重算失敗保留先前結果 | root | 通過 correct22 |
| 8 | Assistant、RAG、工具、Python | 0 | XBrainLab/llm/core/model_download_lifecycle.py:549 完成通知前釋放清除目標 | tests/unit/llm/core/test_model_download_lifecycle.py:646 失敗提示內重試可再啟動 | root | 通過 desktop22 |
| 9 | 共用 UI、資源與非同步 | 0 | XBrainLab/ui/application_publication_renderer.py:103 繪製前先取得待處理版本，拋錯後仍由原計時器重試 | tests/unit/ui/test_application_publication_renderer.py:347 同步更新中掛入新版、關閉或失敗時不覆寫後續工作 | root | 通過 correct22 |
| 10 | 跨模組整合與全域重複設計 | 2 | XBrainLab/ui/application_publication_renderer.py:293 桌面忽略比已確認版本晚抵達的舊通知 | tests/unit/ui/test_application_publication_renderer.py:321 真實背景執行緒先送舊版，GUI 同步送新版後只畫新版 | root | correct22 |

非作者按呼叫與註冊比對後端 189 檔、桌面與語言模型等 198 檔、測試 617 檔與腳本 80 檔。
另計 72 個固定上游檔案。檔案索引不能表示逐行審查，也不表示每個函式均有直接行為測試。
深入覆核包含未修改的替代設計、錯序回呼與失敗注入，保留原生繪製與實際資料的獨立驗證。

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

核對上列版本，Python 共 463,615 行，產品 185,153、測試 231,577、腳本 46,885。
相對 a5e88b57 共減 57,373 行（11.01%），分別減 15,254、33,899、8,220。
20% 仍差 46,825 行。29,335 行固定上游模型計入產品分母。以下結構計數排除該上游，C901 含 noqa。

| 項目 | a5e88b57 | fd62e8f6 | 本批 |
| --- | ---: | ---: | ---: |
| 超過千行的檔案 | 129 | 108 | 103 |
| C901 大於 15 的函式 | 71 | 22 | 0 |
| 超過 60 行的函式 | 1,194 | 858 | 799 |
| 直接含四次以上疑似替換的測試 | 321 | 144 | 19 |
| 展開共用準備後含四次以上替換的測試 | 1,006 | 688 | 392 |
| 疑似替換呼叫，含 setattr 和同名的 patch.* | 4,584 | 3,366 | 2,789 |

展開計數沿可解析的直接呼叫、類別方法及明列的 fixture 參數，每個定義只計一次。
共同的視窗初始化、磁碟與模型隔離、繪圖提交觀察會被多個測試觸及。
此方法忽略部分動態呼叫，也可能計入未實際執行的分支。數字不代表失效測試數。
保留的直接訊號涉及關閉順序、平台與裝置、模型就緒、禁止查詢及多種互斥的失敗注入。

以 tokenize 忽略空白、註解與文件字串，按檔名排序，取連續十個有 token 的來源行。
扣除首次出現及重疊行後，同 token 的產品 11 行、測試 76 行、腳本 0 行，均為匯入片段。
若另忽略識別字、字串及數字，分別為 7,403、10,881 與 2,378 行，含不同設定、用語與預期值。
即使都能消去也不到差額一半，且無法與其他推估相加。這個檢查無法辨認所有語意重複。
資源與 Assistant 的 SHA 計算已共用。集合排序前已逐項轉為可序列化值，另比對 121 組輸入。

接續核對同一提交的 CI、134 個必要案例、原生 UI 及真模型。保留失敗與重驗紀錄。
即使驗證通過，行數目標仍應獨立標示。若無可證實的等價替代，不可用刪除測試、
驗收工具、調整格式或移出上游來填補差額。未經使用者同意不得變更門檻或合併。

## 目前批次

`4b25395f9` 的 24 項 CI、134 組必要資料與 446 項原生測試通過。後續本機版
`fd71a3b51` 改用真實側欄與控制器、拆開選項和繪圖並共用服務等待與失敗處理。
Windows 已驗證原生 3D 和繪圖中斷釋放。測試補充型別診斷由 155 降到 22。
完整驗證仍需對最終版執行。

### 以實際用途重審全部腳本

本機分組驗證後 80 份 Python 工具仍有 46,890 行。從使用者、CI、安裝及交接所需結果
反推必要入口。分組撤除一次性或僅自我引用的工具、重複 CLI、已失效的報告分支及其專屬測試，
合併同一操作與證據的重複實作。逐項核對命令、動態引用、CI 與文件，保持已支援的操作、
結果語意、平台與失敗時拒絕條件。對照產物或測試反例，跑各組直接測試、型別、入口與交叉複核。
先累積本機改動再跑整合 CI。此批不變更產品 UI 或使用者操作。

覆核發現部分匯入失敗可能仍以成功退出，網站重新發布也可能覆寫無法解析的舊 YAML。
補驗單項失敗、未關閉服務、原檔損毀和資產回復。保留不需啟動 Qt 的檔案校驗。

與腳本同步重構產品及測試。從匯入精靈的非同步命令、發布版本和測試替身，以及
共用錯誤訊息、診斷與其重複案例下手。核對失敗、取消、重試與各平台的文字及隱私行為。
