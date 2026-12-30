# 產品目標

桌面介面、Assistant 與 Python 共用同一套命令與資料語意。
已支援的功能見[產品現況](../current.md)，施工範圍見[目前工作](../planning/now.md)。

| 文件 | 用途 |
| --- | --- |
| [requirements.md](requirements.md) | 需求與產品邊界，不寫實作細節。 |
| [architecture.md](architecture.md) | 理想系統架構與 backend command surface。 |
| [data_interpretation_system.md](data_interpretation_system.md) | 資料匯入、label / event 解讀、BIDS、recipe、UI / agent 行為的終局設計。 |
| [agent.md](agent.md) | agent 目標、Local / Workstation runtime、tool-call 驗證方向。 |
| [training.md](training.md) | Class loss weighting、validation early stopping 與可重現 training evidence 邊界。 |
