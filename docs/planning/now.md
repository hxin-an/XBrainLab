# XBrainLab Now

## 第一階段施工：收尾已手測的 Python Script

2026-12-06，以 main 35010831 收尾現有 Python Script 功能。本輪已核准以單一整合 PR 分組審查並集中驗收。範圍涵蓋公開 Session、Current study 重播、桌面套用與回復、相關匯入識別及 Windows 驗證。獨立審查發現桌面待套用的匯入可能被覆蓋；已在共用准入處阻擋並以原候選可繼續套用驗證。首次整合 CI 在 Linux 連續取消與確認 Replace and run 時發現 Qt 原生崩潰，已在相同 Qt 版本重現。修正視窗生命週期，保留按鍵順序、取消為預設、原有確認語意。用可重現的連續操作及同版本 CI 驗收，再做 Windows 原生手測。完成後再依序整理本機位置、協作規則和產品架構。

## Python Script · 完整流程的 Windows 手測

使用者已確認桌面 Python 編輯器及範例的順序與用字。此次驗收以同一支腳本從審查過的 EEG 匯入，經前處理、epoch、比例切分及訓練，再查 Evaluation 並計算 Saliency。公開用法與支援的匯出範圍見 `user_docs/python-scripting.md` 及 `docs/current.md`。

以桌面的 **Python Script → Open Script… → Run** 執行完整範例。GUI 在背景建構新 Study，成功後於原視窗檢視 Fold 1、Run 1 的測試結果與左右手熱圖。在 **Current study** 檢視並匯出實際套用的流程，從匯出檔重跑應使用相同來源、類別、切分和模型設定。

接下來由使用者在 Windows 確認完整腳本的可讀性與同視窗結果。實機驗收資料採五位 PhysioNet 受試者，各取一段 recording，以固定種子和 CPU 訓練一個 epoch。PR 與合併待手測確認。

本輪手測聚焦兩個操作。再次 Start Training 完成後，Current study 應按順序列出兩次訓練，保留中間已計算的 Saliency。按 Run 時確認框以 Cancel 為預設，紅色 Replace and run 在右側。

手測前以實際 EEG 核對不合法前處理、recipe 另存與跨目錄重播、連續載入的電極更新，以及 Windows 讀取 WSL 共享目錄的多受試者資料。
驗證也包含 Windows 深層目錄的訓練權重讀回、重新訓練後的取代確認，逐列標籤時間的預覽與套用一致性、NTFS 快取讀取，以及停止訓練前後的 GUI 更新。

首次開啟 Python Script 時，確認空白 Current study 只顯示 Session 骨架；實際匯入 EEG 後再核對產生的載入指令。

在 Windows 手測多檔 Current study 時，點欄位左側箭頭展開或收合，將指標停在箭頭上查看檔案數。Run 與 Export 應保留所有項目。

## Current study · 桌面手測

檢查直接匯入後編輯資料表、含 Normalize 的前處理、不同切分策略與已儲存的訓練設定。腳本應保留操作順序；同一份資料重播後應得到相同訊號、事件和切分成員。支援項目及需要當次確認的條件見 `user_docs/python-scripting.md`。
