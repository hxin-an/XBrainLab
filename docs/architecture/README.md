# XBrainLab 目前架構

同一個開啟中的研究由一個 `Study` 持有。桌面操作、Assistant 工具與 Python Session 都透過 `ApplicationService` 對它送出命令或查詢。資料匯入、切分與運算各自有明確的實作位置。

## 命令、資料和畫面如何互動

1. Qt 收集選擇、Assistant 驗證工具輸出、Python Session 翻譯函式參數。三個入口共用 backend 提供的可用操作與確認條件。
2. 同一個 Study 僅允許一項主要修改。應用服務先取得修改權，再短暫鎖住研究資料。準備工作可在資料鎖外執行，提交前再次檢查取消、來源和版本。修改權保留到通知結束，衝突的修改會立即被拒絕。
3. 領域模組接收需要的輸入並傳回資料或結果。DataManager 與 TrainingManager 管理 Study 內的資料與訓練生命週期。對外可見的異動由 Application 提交。
4. 命令呼叫者收到成功、阻擋或錯誤結果。畫面依帶有 revision 的 `ApplicationViewPublication` 更新。訓練進度另行傳遞；訓練完成通知等對應版本可見後才送出。

匯入的準備區持有尚未提交的 recording。外部標籤、逐檔 metadata 與來源識別直接套用到這批 recording；只有完整準備成功，才由 DataManager 接收。完整路徑區分不同資料夾的同名 EEG，舊的純檔名對應須在當批資料中唯一。

匯入與前處理在背景準備資料時，會記下已確認的 Study 版本。正式提交前由 Application 核對該版本。讀取 recipe 時，檔案清單可列出替代檔；採用替代檔須重新審核，確認後才會改動 Study。替換 EEG 時，DataManager 先驗證記錄並組裝 epochs，通過後 Study 才釋放舊 trainer。匯出 Python 時，產生器讀取已套用的匯入選擇、記錄與前處理歷史。

Study 的資料屬性供各模組讀取。更新 recording、epoch 或訓練設定經過所屬 manager 驗證。資料表編輯與匯入共用 recording 提交路徑，避免 metadata 看似更新而下游仍持有先前的錄製。

Evaluation 的模型摘要在命令鎖下取得選定的 plan／run，於鎖外建模。重新核對訓練與模型身分後才發布最新目錄及摘要，因此檢視模型期間仍可停止訓練。

## 資料持有與介面例外

- `Study` 建立兩個 manager 與資料、前處理、訓練和視覺化的狀態服務。服務快取歸同一個 Study，
  由 `application/runtime.py` 負責取得、建立和關閉時解除綁定。Session 的 `study` 可交給桌面，
  Session 本身的操作經由應用服務執行。
- `get_view_publication()` 供 UI 讀取已提交狀態和能力。`QueryStateCommandService` 從同版發布
  產生狀態與摘要。訓練進度另由 `_StudyTrainingTransientUiPort` 訂閱，不能據以判定工作已釋放。
- 領域模組仍有對應用層的具體依賴。資料與前處理提交前使用 `application/owned_work.py`
  核對取消，視覺化讀取 `SaliencyRenderData`。Script 投影讀已確認的記錄及設定，重用資料表的
  正規化方法。這些路徑分別涉及寫入時機、唯讀資料和格式轉換。
- 桌面明確提供 Study 的操作與查詢介面。關閉時由 Assistant manager 回報子程序數目，
  無法確認時保留視窗。訓練和 Saliency 在背景工作期間保護研究輸入，仍可停止或取消，
  已發布的狀態可立即讀取。需要即時資料的查詢遇到鎖定時會回報忙碌。

## 實作位置

| 位置 | 負責的事 |
| --- | --- |
| `ui/`、`llm/`、`session.py` | 桌面互動、本機 Assistant、Python 呼叫入口。 |
| `scripting/` | 將已套用的研究設定轉為 Python、顯示程式，以及執行使用者編輯的腳本。 |
| `backend/application/` | 命令、查詢、操作許可與確認、長工作的取消和提交、狀態發布。 |
| `backend/load_data/` | 找出 EEG 和標籤資源、讀檔、解讀事件、建立待確認的解讀和 recipe。BIDS 目錄索引與 sidecar 解析快取由此處管理。 |
| `backend/dataset/`、`backend/preprocessor/` | recording、epoch 資料結構與前處理。Recording 保留處理紀錄及可重播的指令。 |
| `backend/splitting/` | 以 trial、session 或 subject 分派訓練、驗證、測試樣本，檢查切分與交叉驗證。 |
| `backend/model_base/`、`backend/training/` | 可選模型及其權重、訓練設定、執行與停止。 |
| `backend/evaluation/`、`backend/saliency/`、`backend/visualization/` | 評估完成的 run、計算與核對歸因結果，以及將資料繪製成圖。 |
| `scripts/validation/`、`scripts/dev/`、`scripts/launchers/` | 發布驗證與其資料、開發維護工具、啟動入口。各驗證的適用範圍見驗證文件。 |

## 深入頁面

| File | 用途 |
| --- | --- |
| [backend.md](backend.md) | backend command spine、state/publication、data/result、artifact/privacy current boundary。 |
| [ui.md](ui.md) | PyQt panels、refresh、observer boundary。 |
| [agent.md](agent.md) | in-app assistant、Local / Workstation runtime、tool calls。 |
| [data_pipeline.md](data_pipeline.md) | EEG import / preprocess / dataset / training pipeline。 |
| [Validation](../validation/README.md) | 測試層級、artifact identity 與 evidence 邊界。 |
