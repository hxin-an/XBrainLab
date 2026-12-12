# 全系統行為保持清理

## 範圍與基準

使用者接受混合門檻並要求全面清理。以手測候選 `26adaeb7` 與開發指引 `18737a2e` 為比較點。
保留既有 PR 與研究工作樹，沿用一次整合驗收。前版 施工計畫 在 Git 的 `26adaeb7:docs/planning/now.md`，
其證據僅支持原版本。前版有 134 個千行 Python 檔、113 個 C901 超過 15 的函式，
38 份測試有疑似只驗 mock 的斷言。靜態未退步仍可能留下重複責任及自證測試。

依[目標架構](../target/architecture.md)與[現況](../architecture/README.md)核對 GUI、英文 Assistant、
Python Session → ApplicationService → 領域服務 → Study 與發布。沿用既有 owner。
全部功能、UI 文字及互動、EEG 資料語意、公開 API、設定與舊資料、recipe 讀回、確認、取消、
資料一致性及必要 gate 均需保留。沒有可見 UI 變更授權。不得更動研究封存、資料或共用環境。
小提交可逐一回退，單一整合例外不免除切片複雜度與高風險獨立審查。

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

## 本輪判定與剩餘工作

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

下一步依同一提交核對遠端 CI、適用的資料與原生 UI gate，再進行一次整合驗收。
尚未授權更新遠端。舊 PR 的結果不能替代本版。未解決、未驗證或未逐項確認的項目
不得填作已完成。研究封存、使用者設定與共用環境保持原狀。
