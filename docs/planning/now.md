# 全系統行為保持清理

## 範圍與基準

使用者接受混合門檻並要求全面清理。以手測候選 `26adaeb7` 與開發指引 `18737a2e` 為比較點。
沿用已授權更新的 PR #169，保留研究工作樹，集中驗收。前版施工計畫在 Git 的 `26adaeb7:docs/planning/now.md`，
其證據僅支持原版本。前版有 134 個千行 Python 檔、113 個 C901 超過 15 的函式，
38 份測試有疑似只驗 mock 的斷言。靜態未退步仍可能留下重複責任及自證測試。

依[目標架構](../target/architecture.md)與[現況](../architecture/README.md)核對 GUI、英文 Assistant、
Python Session → ApplicationService → 領域服務 → Study 與發布。沿用既有 owner。
全部功能、UI 文字及互動、EEG 資料語意、公開 API、設定與舊資料、recipe 讀回、確認、取消、
資料一致性及必要 gate 均需保留。僅授權下列兩項可見匯入修正。不得更動研究封存、資料或共用環境。
小提交可逐一回退，單一整合例外不免除切片複雜度與高風險獨立審查。

## 本階段施工與結案條件

從 `7975d6b4` 接續，沿用前輪具體反例與保留理由。既有 134 個千行 Python 檔中，
33 個行數已異動。歷史清單只能定位，不能證明目前功能與實作均必要。
本階段對全部工作包負責，包含未變動處、短檔、測試及工具。已確認可修的問題
須實際解決。規則中的日常相鄰建議數量限制不適用於本次範圍內的問題。

## 清理結案核對

目前為 **已核對**。涵蓋原定七包、未改檔及測試分母，採用原入口、故障反例及
改前改後同一批測試。使用者指定本輪新 subagent 一律選 `gpt-6.3-astra`。
此表記錄來源審查，交付另需同提交 CI、來源多樣性與桌面實物證據。

| 工作包 | 未決數 | 下一步或已核對的反例與證據 | 非作者覆核 |
| --- | ---: | --- | --- |
| 1 | 0 | scripts/validation/data_import_capture_contract.py:50 第一頁曾接受跳頁及雙按鈕。兩個走讀器現在拒絕，移除重複比對，241 項通過。清除無使用者的開發型別依賴，Poetry 核對鎖檔通過 | 通過 review_tools |
| 2 | 0 | tests/unit/backend/application/test_application_publication.py:1105 並行讀取曾無法發現寫入完全缺失，現驗最後版本及 stale。另以真 Trainer 驗替換、折順序、拒絕，驗 callback 次數，對帳 10,509 個案例與選跑紀錄 | 通過 review_core |
| 3 | 0 | XBrainLab/backend/application/montage_capability.py:53 重讀座標可被替換成 NaN。改以同一批數值逐列驗證、檢查秩及保存，另以共用 epochs 的多折測試確認資源估算維持分折計算遮罩 | 通過 review_core |
| 4 | 0 | tests/unit/backend/load_data/test_label_carriers.py:1049 三欄事件表原顯示 9 值而載入 3 筆，改共用末欄選擇；實際 288 筆核對至 epochs 和 recipe。tests/unit/ui/dialogs/dataset/import_wizard/test_events.py:487 全排除會恢復舊類，現驗新增、換來源、舊表合併。後端 575 項、精靈與相鄰整合 453 項通過。review_domains、review_mat_final 及 review_match 分別覆核 | 通過 integrated_review |
| 5 | 0 | tests/unit/backend/dataset/test_epochs.py:124 後一錄製事件碼衝突曾改寫前一錄製。雙來源真實 MNE 驗證失敗不殘留、成功聚合及回寫，兩處切分共用種子範圍，560 項綠燈並複驗成功回寫 | 通過 review_core |
| 6 | 0 | XBrainLab/ui/core/figure_canvas.py:48 計時器建立中斷後可清除半建構畫布並保留舊圖，644 項通過。共用索引及跨折順序規則，2,928 組新舊結果及錯誤一致，16 組封存雜湊一致 | 通過 review_domains |
| 7 | 0 | XBrainLab/llm/rag/retriever.py:176 模擬替換檔案曾令雙索引分別收到 161 和 1 筆。現在只讀一次，逐項核對兩路 161 筆一致。離線 13 項、相關測試 372 項通過，快取查詢由 1,251 次降為 52 次 | 通過 review_domains |
| 全局 | 0 | tests/unit/ui/test_visualization.py:1341 真實 VTK 幾何取代複製實作，無 renderer 與重建均驗。原 134 份千行檔和 83 個高複雜函式逐項對帳，現 133 份和 71 個。複核新增匯入反例，確認舊版只有分類表時排除結果亦能送達 | 通過 integrated_review |

覆核版本 046a6bfeaf35a421f3315e5dd40b114c31fda919

原生 Windows 回看 `58418b8d` 時，切回內部標籤雖保留草稿，既有兩表卻重疊。
以 tests/unit/ui/dialogs/dataset/import_wizard/test_events.py 的位置與捲動反例驗證修正。
原生重現同一頁需 661 像素，切換後僅 495。Qt 完成插入後套用原本的捲動規則，
來源往返的高度與可捲動範圍均恢復。精靈測試 148 項通過。第 4 包和全局均再次獨立覆核。

工作包對照下方七包。數量未知記 `?`。每次恢復先選仍能做的項目更新此表。
清零時填「相對檔名:行號 反例與結論」和「通過 覆核者代號」。最後由非作者重算範圍，
改為「目前為 **已核對**」，填入 `git log -1 --format=%H -- . ':(exclude)docs/planning/now.md'`
的完整版本。正式請測前在乾淨工作樹執行 `python scripts/dev/audit_agent_guidance.py check --cleanup`。
缺列、未知、未決、缺具體證據、缺獨立覆核或版本不符都要拒絕。以完整及破損樣本驗證，
普通指引稽核及文件嚴格建置仍須通過。這項檢查只判斷必要紀錄，不代替人工查證。

`bc6536f7` 的 7,033 個測試定義中，高 mock 154 個、無本地 assert 且有 mock 互動 77 個，
重疊 4 個。舊 267 項對應 257 個現行定義，其中 31 個已不符合篩選。反向核對 227 個候選，
另找到 `test_rejects_next_generation_while_model_thread_outlives_streamer`。464 份共用理由中
仍有 38 檔涉及 68 個現行候選。上述數目供定位，驗收要重算並核對斷言。
補測後再掃得 222 個候選，除上述推論測試，還需對上已更名且同時檢查有效與已刪除
Qt 物件的 `test_preview_close_callback_only_closes_live_qt_wrapper`。未命中不代表已具故障敏感性。

本輪從 `d234cd98` 的 7,032 個測試定義、222 個候選接續。匯入修正前合併為 7,024 個定義，
高 mock 154 個、無直接斷言且有 mock 互動 68 個、重疊 4 個，共 218 個候選。
實收由 10,502 改為 10,509（+13 / −6），分批證據與同版全套分列。
兩個匯入修正後 Windows 收集 10,519 例（新增 11、取代 1），原 218 個篩選候選不變。
型別基線及另查的 28 份變更產品檔均無診斷。全產品 mypy 仍有 38 份固定來源
共 186 項既有診斷，未改動上游模型或排除範圍。

依責任並行施工。沿用現有索引逐項記錄位置、問題、處置和驗證。
未處理、已確認、施工中、待驗、退回、外部阻擋皆未結案。已移除與已改善需有驗證。
合理保留必須指出實際消費者、獨有行為、刪除代價、較簡方案的限制及證據。
大檔理由不能代替個別函式的判斷。僅在相關實作、依賴、反例或證據改變時重開。
覆核範圍包括未改檔，需找同類問題。所有有效發現修正後由非作者確認。
未處置項、未驗修正、未解退回或缺乏具體理由的保留項均須歸零。

使用者已確認 `eeebe044` 重現的兩項匯入修正。三欄多列 MAT 標籤預覽同載入取末欄，
保留單列、單欄、時間及事件錨點。Match Labels 尊重全排除，允許編輯新增類別並保留內部草稿。
以真實 GDF、原始標籤向量及 MNE 事件獨立驗證三欄 MAT 讀取、剔除後 epochs 和重播。
第三方來源保留雜湊與授權，不排除診斷來製造綠燈。
集中手測待同版必要證據通過。僅在確需外部決策或資源且無其他可施工項時報阻擋。
合併另需批准。恢復施工先讀此表、核對工作樹和未完成項，沿用有效證據。

## 七個工作包

| 工作包 | 待處理的責任與範圍 | 驗證保留或移除的依據 |
| --- | --- | --- |
| 1. 腳本、CI、安裝、設定、文件、工作區 | 核對全部工程入口、實際操作者、輸入及獨有產物。追蹤桌面走讀器，連同其他 GUI 擷取、平台與證據讀回工具核對重複判定。再檢查 Poe、hooks、平台啟動、兩個網站、依賴與可清理副產物。 | 以實際 CI 命令和產物消費者追用途；對保留的不同判定準備能分辨的失敗輸入。保留有獨立用途的原生渲染、來源身分與平台證據。 |
| 2. 測試與 fixtures | 全樹對帳 Git 追蹤的測試、實收案例、平台選取與跳過原因。覆核走讀器專屬測試，再按其餘工作包核對大型 fixture、高 mock、過時斷言及無人觸發的來源規則。 | 保留可觀察失敗；刪除前指出哪個案例仍保護它；必要時以故意損壞的資料或實作確認測試會失敗。關鍵資料與非同步情境用真實 owner。 |
| 3. Study、應用服務、Python Script、資源 | 查清共用提交入口、錄製更換時服務生命週期、Current Study 與持鎖讀取 recipe 的範圍。檢查 ApplicationService 中的領域判定、轉接與混合責任，沿用已有領域 owner。 | 比較 UI、Assistant、Session 的准入、確認和結果。驗證兩 Study 交錯入隊、失敗回復與外部 recipe 變動，核對匯出與重播的實際資料。 |
| 4. Import、metadata、labels、recipe | 從 wizard 各頁與草稿追到 backend 的掃描、確認及套用，核對頁面、編輯器重複狀態與跨檔依賴。分清顯示資料、未提交 choices 及已確認研究。 | 內部／外部／無 label、返回修改、同名 recording、首次確認、取消、重播；比 subject、事件、epochs 及波形。保留逐 recording 語意。 |
| 5. Preprocess、epochs、split、模型、training | 核對處理紀錄與重播、資料複製、策略、候選失效、停止／重跑和訓練結果，包含動態模型目錄。追 GUI 與命令是否重算同一規則。 | 固定輸入和 seed 比對 trial、session、subject、fold 與停用 validation；實測取消後重跑、結果重開，以及資料或正規化洩漏。 |
| 6. Evaluation、Saliency、Visualization | 查讀取 run/fold/subject/class、草稿、快取、背景任務與渲染的責任；比較面板、sidebar 和既有顯示元件應各自持有什麼。 | 切換選取、遲到結果、SmoothGrad、重開既有結果、縮放和關窗。驗證圖層及資料身分，保留獨有的取消及資源回收保障。 |
| 7. Assistant、桌面與啟閉 | 工具暴露與派送、確認、單輪狀態、RAG、開窗交回、停止及重啟；比對產品與驗證工具的接線和本機執行環境。 | 需要確認的工具在未取得批准時會被阻擋、批准後僅執行一次、過期回覆不觸發操作、模型缺失仍可啟動 GUI。沿用已固定的英文工具決策案例。 |

## 檢驗與停止條件

1. 依 Git 全部追蹤檔及入口定義分母。比對既有 evidence 與現況，區分已證實、需要追查、可沿用的證據。未改檔也在分母內。
2. 強制門檻包括零新增未授權跨層依賴、零已證實無用途的內部能力與一次性腳本、零確認重複政策或失去保護的測試、零未決候選。只靠測試或清單互相引用不能證明用途。
3. 千行檔與 C901 超過 15（含 noqa）不得新增或惡化。每個超標項目比較刪除、合併與保留，列獨有用途、具體替代成本及證據。靜態候選包括相同實作、動態引用、單用轉接、高 mock、重複 fixture 與歷史分支。不能單憑行數刪除或移檔過關。
4. 重構先跑基線，再驗相同入口。審核實際 diff、斷言和跨入口資料。高風險及反覆失敗部分由非作者獨立挑戰保留理由與功能回歸。未讀、待查、確認應修或未驗不結案。
5. 分類回報產品、測試、腳本、文件與設定。整合後核對 Ruff、型別、架構、全套測試、文件及適用的同版本平台、來源多樣性、原生 UI、Assistant 與 Script 證據，依[驗證契約](../validation/README.md)區分本機與正式交付。

## 本輪驗證邊界

從 7975d6b4 起，優先對同時有多個讀取端的資料做實物比對。事件碼跨預覽、套用與
epoch 須一致。外部標籤套用及 recipe 重播共用類別決策。畫面設定確認之後，原對話框
再修改巢狀參數不得改變送出的 Saliency 命令。文字、位置、功能與人工作業流程保持原樣。

驗證工具也要反向測試。跨平台清單涵蓋所有匯入精靈測試。參考圖與擷取位置不得重疊，
偽裝 PNG、錯誤統計、錯誤平台、錯誤版本及缺少任一倍率實物時都不得通過。
內部驗證結果只支持實際執行範圍。靜態索引與留用理由不能當成逐例故障注入。

待決策的舊行為包括三欄 MAT 預覽及 Match Labels 已有 class_map 時的全排除、
新增類別編輯和切換來源後的草稿保留。不得以驗證成功消去這些已重現的反例。
繼續其餘工作。只剩外部決策時只請求該決策。記錄處置並驗證清零前不得請測。

### 整合驗證退回項

PR #169 的 `fe6c50b8` 在 macOS 的目錄監看初始化失敗。Python 3.11 的 kqueue
只提供 close，需由原 ExitStack 管理。Linux 預設倍率影像比對通過，但 Qt 套用樣式表
後物件名稱為空。改在建立主視窗前讀取 Qt 實際接受的基礎樣式。驗證目錄換入與還原、
原生匯入及同版參考圖比較，不變更圖片、像素門檻或讀回條件。

Linux 的實圖測試還須區分工作執行緒結束和 Qt 處理完成通知。驗證已提交圖像的延遲
通知，以及重整先於提交時的取消。保留同步隱藏過期畫面、取消後不可再提交的要求。
Windows 在 CI 分片會額外指定暫存目錄。測試要核對實際子目錄與原始參數，並驗證
輸出的證明仍只記錄原始命令。保留必跑測試與失敗判定。

用 36 個正確操作直接核對工程評測，兩題 stop_training 被 Host 拒絕。合成的
training 狀態缺少正在執行的 run。補上同一份狀態的識別，所有正向題驗到確認或
抑制執行邊界。保留題庫、計分、模型、實際取消政策與研究封存，重新核對原始輸出。

macOS 在 `4e7e2253` 重現 3D 測試先觀察到工作結束，接著檢查新加入的子元件卻尚未顯示。
在原有三秒期限內同時等待 Qt 顯示、場景可用及工作結束，保留錯誤與切換路徑的檢查。

## 前段工作與剩餘驗證

從 `2dba8ce5` 重開審查。舊索引的 464 份測試共用保留說明，無法判定每個案例的必要性。
逐一比對測試函式、呼叫、可觀察斷言與被委派的檢查。缺少局部 assert 時，先追 fixture、
子程序與測試輔助函式。對高 mock、初始即滿足和僅呼叫的案例，實際移除行為驗證其敏感度。
本機索引僅供定位，不代表每個函式均經人工簽核。

| 責任 | 本輪處理與驗收觀察 |
| --- | --- |
| 產品入口 | ApplicationService 保管鎖、准入與發布，QueryStateCommandService 組裝查詢。過期快照或停止後返回的選擇視窗不得執行變更，Script 與 Assistant 走相同契約。 |
| 資料 | 統一 BIDS 檔名、標籤讀取與資源範圍。用真實 FIF、BrainVision、外部標籤驗證預覽及提交間輸入變動不會發布錯誤資料。保留一次末次雜湊與既有延遲讀取，限制見[資料流程](../architecture/data_pipeline.md)。 |
| 訓練與結果 | 核對真實模型參數估算、訓練失敗回復、測試輸出隔離、數值檔案讀回及回復。確認畫面反映正確資料及類別，3D 頁籤與取消重跑要實際觸發。 |
| 工具與交接 | 三個擷取入口共用輸出、發布與失敗回復，保留不同的畫面契約。核對實際 PNG、來源身分、平台選取、長路徑清理及故障案例。 |
| 獨立覆核 | 已用實際資料核對同名目錄換入與還原、連結改指和正常重訪。檢查遺失取消通知、頁面未切換及圖層未更新的反例。 |

EEGLAB 外部波形以檔頭指定的實際資料為準。獨立覆核重現了暫時換入、同名替代、
開頭空白及欄位先後造成的路徑差異。以兩份等長、不同值的波形核對套用結果，
包含正常連結、Windows 目錄接合點及 Linux 監看配額不足時的目錄身分比對。

Windows 在預設工作樹下執行平台 gate 時，pytest 額外疊加使用者和輪次目錄，使模型
測試路徑達 269 字元而無法建立。縮短 runner 自有暫存路徑，保留明確指定的 basetemp、
失敗證據與原有案例選取，重跑預設平台命令核對。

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

下一步核對同提交正式交付證據，完成後一次集中手測。若出現新反例，重開相關工作包並重驗。
已授權更新單一整合 PR #169。未授權合併。舊 PR 的結果不能替代本版。未解決、未驗證或未逐項確認的項目
不得填作已完成。研究封存、使用者設定與共用環境保持原狀。
