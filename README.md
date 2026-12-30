# XBrainLab

XBrainLab 是本機 EEG 分析桌面工具，涵蓋匯入、前處理、切分、訓練、評估與 Saliency 視覺化。

[使用者指南](https://hxin-an.github.io/XBrainLab/guide/) · [工程文件](https://hxin-an.github.io/XBrainLab/) · [版本紀錄](CHANGELOG.md)

## Windows 10／11 x64

在解壓或複製的專案根目錄開啟 PowerShell，首次安裝執行

```powershell
.\setup-windows.cmd
```

這是原始碼安裝流程。安裝前請確認[空間、相依套件與本機模型需求](docs/developer/local-setup.md)。
若 Assistant 改由工作站推論，請執行 `.\setup-windows.cmd -Workstation`，並依[工作站說明](workstation/README.md)啟動服務。
完成後從同一目錄啟動

```powershell
.\.venv\Scripts\python.exe run.py
```

## Linux 與 macOS

在已安裝 Poetry 的環境執行

```bash
poetry sync
poetry run python run.py
```

離線閱讀可從[使用指南](user_docs/index.md)或[開發指南](docs/developer/README.md)開始。
本機設定 `settings.json`、研究資料與模型快取請留在本機。
