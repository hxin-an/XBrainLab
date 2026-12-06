# XBrainLab Now

## 全系統清理

產品基線為已經 Windows 手測並合併的 f20ed706（PR #168）。桌面入口已改用正式 Windows main。活動中的舊工作樹和唯一研究資料須保護。依序整頓協作規則，再以整合版本重構現有產品和工程工具。

本階段處理既有 skills 與 workflows 互相重複的規則，以及要求舊測試一律有替代品才能刪除的衝突。用 GUI 前處理到 Python 重播及一次性工程腳本實際走讀，驗證技能路由、資料與行為邊界、腳本保留理由與刪除決策。這個切片只改工程指引；產品 UI、公開 Python、Assistant tools 與 EEG 語意照既有契約。驗證採現行 agent-guidance audit、focused tests 及同 head CI。

產品重構覆蓋 GUI、Session、Assistant/RAG、ApplicationService/Study、Import、Preprocess/epoch、Split、Training、Evaluation、Saliency/Visualization、執行環境、診斷、測試、scripts、依賴、CI、設定與文件。用正式入口和實際消費者對帳，再依風險施工。高風險改動由獨立 reviewer 追到行為與資料，整合後一次 Windows 手測。已確認的冗餘應直接移除，保留具體相容路徑與必要資料安全保護。公開行為變更或可能是唯一副本的刪除另提決策。

兩條走讀已定位可重現的問題。Assistant 空白狀態的走查接受已移除的按鈕；前處理命令重播跨多個 recording 保存顯示歷史和已確認的操作。依新的指引進入整合施工，同一個 PR 分別提交指引和工程／產品切片。先審靜態架構規則的重複實作、移除過時的走查替代路徑，再核對 GUI 與領域之間的資料解讀、模型與訓練狀態、顯示結果與公開重播。每處以既有入口測試保證語意，只有可證明重複或過時才簡化。驗收要求行為不變、適用的同版本 CI、獨立覆核及 Windows 集中手測。
