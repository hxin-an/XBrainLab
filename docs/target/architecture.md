# XBrainLab 目標架構

最後更新：`2026-12-20`

這頁描述目標態，不代表目前已完成。現況請看 [目前架構](../architecture/README.md)。

## 邊界與回傳方向

```text
PyQt panels / English Assistant tools / Python Session
    │ commands, queries, confirmation
    ▼
ApplicationService ── admission, execution, commit ──► domain operations
    │                           │                          │
    │                           ▼                          │
    │                   Study (per analysis) ◄── validated results
    │                     DataManager / TrainingManager
    ├── CommandResult ──► initiating client
    └── ApplicationViewPublication ──► Qt observers
```

箭頭表示資料與責任交接。各層可直接傳遞已驗證資料，不要求每條箭頭都有新類別或可變副本。
每個研究有獨立狀態，操作同一研究的入口共用服務。Study 聚合資料與生命週期，
應用服務決定何時可以提交。領域規則應可在沒有視窗、模型推論或全域 Study 的情況下驗證。

| 責任 | 應持有的資料與介面 | 不應重做的決定 |
| --- | --- | --- |
| 桌面、Assistant、Python | 控制項草稿、對話、參數轉換，透過命令與查詢取得結果 | 直接寫入研究、依顯示文字判斷成功或自訂允許條件 |
| 應用服務 | 每個 Study 的准入、確認、取消與提交順序，區分呼叫結果和帶版本的發布 | 解讀 EEG、重算切分、用第二份狀態判斷能力 |
| 匯入與 DataManager | 先準備 recording 與已確認對應，再接收有效資料、前處理結果、epochs 與切分 | 把未確認草稿當現況，重複推斷已確認的事件語意 |
| 前處理與切分 | 針對指定資料與設定執行轉換或分配，交回可提交結果 | 保存畫面狀態或自行發布另一份研究 |
| TrainingManager 與訓練模組 | 設定、訓練工作、各折結果、停止與終止狀態 | 讓進度訊息取代已提交的訓練結果 |
| Evaluation、Saliency、Visualization | 依所選結果身分讀取記錄、計算和呈現，分清運算資料與圖形資源 | 把目前選單當成非同步結果的身分 |
| Script | 從已提交的資料產生 Python，編輯稿獨立；執行後經應用服務驗證替換 | 從控件猜設定、繞過確認直接交換研究 |

### 共享與釋放

- 命令回覆回答這次操作的結果。畫面取得同一版本的狀態與允許操作，舊的發布不能覆蓋新的畫面。
  進度通知只供即時顯示，終止通知須與可讀取結果的版本一致。
- 長任務可在鎖外準備，提交時核對來源、版本與取消狀態。失效、拒絕與取消需可區分。
  資源由建立它的工作、服務或視窗釋放。跨層只傳需要的資料、身分或受限讀取介面。
- 每個規則應只有一個判斷位置。需要座標轉換、檔案驗證、跨執行緒交付或釋放時保留專責介面。
  單純轉送參數且無額外契約的內部包裝應移除。

## 同一研究的操作限制

- GUI、Assistant 與 Python 共享同一 Study 的主要修改權。從開始準備到提交、失敗或取消
  完成，同一時間只允許一項主要修改。衝突立即回傳既有前置條件失敗，不排隊、不改研究。
  匯入與確認套用、修改 metadata、前處理、分段、切分、模型設定、訓練、Saliency
  設定與計算，以及替換或重設研究均需遵守。等待使用者確認期間不占用修改權。
- 訓練及 Saliency 在背景執行期間仍保護其輸入。結束請求不等同工作已釋放。
  停止、取消、已提交狀態、已完成結果與面板切換不因主要修改而排隊。即時讀取若無法安全
  取得，立即回覆目前不可用。檔案目錄唯讀掃描、畫面預覽及繪圖不取得主要修改權。
- 不同 Study 可獨立操作。腳本可在隔離 Study 執行，替換時需核對來源和目標。版本檢查、
  資源確認、取消及失敗復原仍有效。單一寫入限制不假設外部檔案不會改動。

## 核心 contract

每個重要 workflow command 都應有：

- 明確 input schema。
- structured result。
- typed error / blocked reason。
- capability policy。
- changed state / refresh scope。
- human confirmation boundary。

## `ApplicationService` 的角色

`ApplicationService` 是 command spine：

- 接 command。
- 檢查 capability / confirmation。
- 委派 focused service。
- 包裝 state / result envelope。

它不應該吸收所有業務邏輯。

## Removed `BackendFacade`

`BackendFacade` 不再是目標架構的一層；舊 high-level wrapper 已由
`ApplicationService / Command API` 和 focused command services 取代。

- UI、assistant、headless scripts 不應 import 或 instantiate `BackendFacade`。
- 舊 facade API behavior 要保存在 command/service/helper tests，不保留 facade wrapper。
- 不新增第二套 readiness / success / error truth。

如果 `BackendFacade` module 或 facade compatibility tests 被重新加入，它就違反目標架構。

## Data Interpretation 目標

資料入口應該是：

```text
scan -> preview -> validate -> confirm -> apply -> save recipe
```

核心 truth 是 applied interpretation，不是單純「load file」或「attach label」。

## Assistant 目標

assistant 應該：

- 讀 backend state snapshot。
- 使用 backend capability policy。
- 呼叫同一套 command API。
- 收到 structured result。
- 遇到 destructive / long-running / semantic ambiguity 時要求確認。

MCP 已從 active target 與 executable source 退役。舊探索只存在Git history，不定義目標架構，也不
作為release或thesis前置條件；若未來重新啟用，必須另開decision。

## 目前不要誤解

- 這是目標，不是 current truth。
- controller 不需要全部消失，但 product path 不應繞過 command spine。
- 可重播的 Python 由已提交的研究狀態產生。前處理、切分與評估規則由各自的領域模組負責。
