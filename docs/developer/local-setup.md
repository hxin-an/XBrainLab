# 本機開發環境

## 需求

- Python 3.11 或 3.12
- Poetry `>=2.3,<3`
- Git
- Qt、MNE、PyTorch 與本次要使用的 dataset reader 所需平台函式庫

選用的本機 Assistant 需要較多相依套件與儲存空間。只有任務涉及 Assistant runtime 時才安裝。

## 安裝相依套件

Linux／macOS 在 repository root 執行：

```bash
poetry sync
```

需要本機 LLM 時加入對應 dependency group：

```bash
poetry sync --with llm
```

Windows source checkout 的一般入口是下方的 `setup-windows.cmd`，不是這組手動指令。只有 bootstrap 的
明確錯誤需要人工恢復時，才手動選擇一套 PyTorch wheel；沒有 NVIDIA CUDA 需求時使用：

```powershell
poetry config installer.re-resolve true --local
poetry sync -E cpu
```

若 CPU 環境也要執行本機 Assistant，改為 `poetry sync --with llm -E cpu`。不要同時選取 `cpu` 與
`cuda` extras。

### Windows：一個命令建立 source Assistant 環境

對已下載的 Windows 10／11 x64 source checkout，從 repository root 的 PowerShell 執行：

```powershell
.\setup-windows.cmd
```

這是 source/developer bootstrap，**不是 signed installer**。若電腦沒有 CPython 3.12 x64，bootstrap 會先以
WinGet 安裝該小型 prerequisite；其後顯示計畫並只詢問一次。回答 `Y` 才會下載 Poetry 2.3.4、建立 repository-root
`.venv`、同步相依套件及下載模型。預設會準備本機生成模型和 RAG embedding。它不會更新 Git、覆寫 `settings.json`、安裝／更新 NVIDIA driver，或在
確認前建立／替換 project environment。

若由工作站負責生成，請用 `.\setup-windows.cmd -Workstation`。這個選項仍安裝桌面相依套件，
只下載或重用下方的 RAG embedding 並離線驗證，保留現有生成模型快取。可加上 `-PlanOnly`
預覽計畫，當中 `model` 為 `null`。安裝器不會切換已儲存的模式或連線到伺服器，
請在啟動後開啟 **Assistant Settings** 並選擇 **Workstation**。重跑安裝時請保留 `-Workstation`。

Bootstrap 以 NVIDIA driver major version 判斷：R580 或更新版本選取 CUDA 13.0 的 `+cu130` PyTorch wheels；沒有
相容 NVIDIA driver 則選 CPU `+cpu` wheels。它只選取其中一個 Windows extra。預設 Granite 4.0 Micro 3B 模型約
6.82 GB，cache 目的地是 `%LOCALAPPDATA%\XBrainLab\models`；若使用者現有設定已選另一個支援模型，會保留該模型。
`.venv` 位於 checkout root，Poetry cache、model cache 與 setup log 不在 checkout 內。首次安裝通常還需要數 GB
給 `.venv` 和 wheel cache，請先確認磁碟空間。

RAG 另使用固定版本 `sentence-transformers/all-MiniLM-L6-v2`（Apache-2.0；revision
`1110a243fdf4706b3f48f1d95db1a4f5529b4d41`），不是另一個生成模型。Setup 顯示来源、版本、約
0.10 GB 的下載預算與目的地；只取必要 FP32 safetensors／tokenizer／pooling 檔案，不下載其他
權重格式或執行模型庫程式。預設 cache 是 `%LOCALAPPDATA%\XBrainLab\cache\rag\models`，
可用 `XBRAINLAB_RAG_CACHE_DIR` 指定 RAG root（其下分 `models` 與 `vectors`）。
生成模型與 embedding 在 setup 前後共用 20 GB 合計上限檢查；既有下載 owner 仍監控單一
cache 的下載消耗，這不是跨程序原子磁碟配額。中斷留下的下載可重試，setup 不自行刪除 cache。

成功啟動前，setup 另以 CPU／離線子程序載入真 embedding，驗證 bundled corpus、建立或
重用本機索引並取回已知範例；失敗會終止 setup，不顯示完成或啟動 GUI。這是安裝 readiness
smoke，不是模型準確率或論文效果證據，也不取代 `verify_rag.py --strict` 的 source-bound
工程 gate。一般 Assistant 執行期間不會自動下載 embedding；缺 cache 時可不使用 RAG，
但不能據此宣稱「RAG 實驗通過」。要求 RAG 的實驗須先通過離線 gate 並檢查實際 retrieval
evidence，不能把 degraded／缺模型結果當成有效的 RAG 條件。

成功後會啟動 XBrainLab。重跑同一命令會檢查並重用有效 `.venv` 和完整 model cache，而不是重複下載；若 `.venv`
不完整，會在確認後以可辨識的 `.venv.invalid-<timestamp>` 名稱保留，再重新建立。可用的參數如下：

```powershell
# 強制 CPU，即使可使用 CUDA
.\setup-windows.cmd -Cpu

# 已由自動化系統明確授權時才略過唯一確認；不建議日常手動使用
.\setup-windows.cmd -Yes

# 完成 setup 但不啟動 GUI
.\setup-windows.cmd -NoLaunch

# 只顯示計畫；不安裝 Python、不下載、不建立 environment 或啟動
.\setup-windows.cmd -PlanOnly
```

清理只針對確定不再需要的 local state：關閉 XBrainLab 後可刪除 checkout 的 `.venv` 來重建環境；刪除
`%LOCALAPPDATA%\XBrainLab\models` 會使下次預設安裝重新下載生成模型；Poetry cache 與 `%LOCALAPPDATA%\XBrainLab\logs`
可依磁碟需求清理。不要從 WSL 刪除 Windows `.venv`，也不要刪除 dataset、training outputs 或使用者設定。
RAG cache 的 `models` 移除後須重跑 setup；`vectors` 可由保留的 embedding 與 bundled corpus
重建。先關閉使用中的 Assistant／驗證程序，確認實際 cache 路徑後再清理，不刪整個使用者目錄。

### Windows advanced recovery：手動 Poetry

若 bootstrap 的明確錯誤訊息需要人工診斷，才改用下列手動恢復步驟。這會在 repository root 建立 Poetry 管理的
`.venv`，並從官方 PyTorch CUDA 13.0 wheel source 安裝 `torch`、`torchvision`、`torchaudio` 的 `+cu130` 版本：

```powershell
poetry config virtualenvs.in-project true --local
poetry config installer.re-resolve true --local
$python = py -3.12 -c "import sys; print(sys.executable)"
poetry env use $python
poetry sync --with llm -E cuda
```

Project-local `installer.re-resolve=true` 讓 Poetry 依本次選取的 extra 只安裝一套 PyTorch wheel；產生的
`poetry.toml` 是 ignored machine state，不是第二份 dependency truth。可確認 CUDA 是否可用：

```powershell
poetry run python -c "import torch; print(torch.__version__); print(torch.version.cuda); print(torch.cuda.is_available())"
```

Windows 環境已設定完成後，日常可雙擊根目錄 `start.cmd`，或從 PowerShell 執行：

```powershell
.\start.cmd
```

它使用該 checkout 的 `.venv` 與 `run.py`，同一 console 顯示即時 log；不安裝、下載或跑測試。
未指定模型／RAG cache 環境變數時，若本機存在 `D:\XBrainLabCache\models`／`rag` 就重用；
否則沿用產品預設。既有環境變數優先，離線設定僅作用於這次啟動，不改 registry、profile 或
root `settings.json`。缺少 Python 時顯示錯誤，必須自行決定是否執行 setup。
這是日常 source 入口，不替代正式手測的 exact-source／dependency 驗證。

也可沿用已配置好的 Poetry 啟動：

```powershell
poetry run python run.py
```

一般啟動沿用已儲存的推論模式。只有這次要強制使用本機模型時才加上 `--model local`。

Windows CPU 同步使用 `-E cpu`，CUDA 同步使用 `-E cuda`；之後要保留 CUDA 環境時，仍使用
`poetry sync --with llm -E cuda`。這兩個 extra 只適用 Windows，Linux/macOS 維持 PyPI 解析，CI 明確
選取 `cpu`。

同一個 checkout 若同時從 Windows 與 WSL 開發，repo-root `.venv` 是 Windows environment，不能由 WSL
執行或同步。WSL 應覆寫 machine-local 位置，使用自己的 Poetry cached environment：

```bash
POETRY_VIRTUALENVS_IN_PROJECT=false poetry sync
POETRY_VIRTUALENVS_IN_PROJECT=false poetry run python run.py
```

這不會替換 repo-root 的 Windows `.venv`。不要從 WSL 刪除或修改該目錄；Windows 的同步與啟動仍回到
PowerShell 執行。
若要完整重建，先關閉 XBrainLab，以 `poetry env info --path` 確認目標確實是本 repository 的 `.venv`，
再執行 `poetry env remove --all`；這只刪除 Poetry environment，不刪 dataset、Granite model cache或輸出。

不得隱式下載或替換模型。模型 identity、license、quantization、cache 位置與容量上限都屬於產品
決策。

## 多 worktree 共用 Windows 手測環境

已配置好的開發機可用 `scripts/dev/manual_windows.ps1` 重用一套 Windows Python 與本機模型，
不必在每個 worktree 執行 setup 或建立 `.venv`。這是 native Windows source 手測入口，
不是 WSLg launcher 或 signed installer。從包含該腳本的 checkout 執行，例如：

```powershell
$candidateSha = '<交付的完整 40 字元小寫 SHA>'
& .\scripts\dev\manual_windows.ps1 -Action check -Sha $candidateSha `
  -Source 'D:\workspace_v2\projects\lab\xbrainlab-manual' `
  -Python 'D:\workspace_v2\projects\lab\XBrainLab\.venv\Scripts\python.exe' `
  -Cache 'D:\XBrainLabCache'
```

`-Action launch` 使用相同參數啟動 GUI，Python 同步使用目前 PowerShell 作為唯一 live log。
`check` 和 `launch` 要求 source 乾淨且 HEAD 精確符合 SHA，並檢查既有 Python 與 candidate
lock 的直接產品／Assistant 相依；不自動安裝、修復或下載。`launch` 要求 pinned local model
cache；RAG embedding 是產品可選能力，缺少時仍以 offline mode 啟動並由 Assistant 顯示 RAG
unavailable。最終 handoff 的 RAG evidence gate 不因此放寬。路徑可依機器明確指定；不要對含未保存
修改的工作目錄操作。

若要切換專用手測 checkout，先關閉使用它的程式，再以相同參數執行 `-Action prepare`。
它先驗證目標依賴，才將 source checkout 切到指定 commit。prepare／launch／clean 共用 OS lease，
不關閉其他程式、不更改共用環境。從 cache 目錄執行的部署副本必須與已交付 source 的兩個腳本
雜湊一致；程式碼的正式來源是 repository，不是部署副本。

每個 SHA 的設定、Qt 偏好、log、data／cache 與工作目錄隔離在 source 的
`build/manual-runs/<SHA>/`；模型／embedding 仍共用指定 Cache。不要把需要保留的訓練結果留在
該 run 的 `work/output` 中。

`-Action clean` 預設只預覽指定 run 的 `work/output`；只有手測已接受、保留結果已另行匯出後，
才使用 `-Apply -Accepted` 刪除該輸出。其他 source、設定、log、identity evidence 與模型不刪。
符號連結／reparse、身分不符或使用中 source 會被拒絕。此入口不提供 WSL 壓縮／搬移能力。

標準 attested 測試 runner 會為每次子程序建立專屬暫存目錄，僅在完成證據有效且測試成功後
移除；失敗、timeout 或證據不完整時保留。明定 `--basetemp` 不納入 runner 的自動清理；
pytest 本身對該目錄的行為不因此改變。

## 啟動應用程式

```bash
poetry run python run.py
```

Assistant 設定預設保存於 OS 的 per-user XBrainLab config 目錄，Windows 為
`%APPDATA%\XBrainLab\settings.json`；可用 `XBRAINLAB_CONFIG_DIR` 明確指定設定根目錄。
指定時，Qt 視窗／對話框偏好也寫入該目錄下的 `qt-settings/*.ini`；未指定時維持原生 Qt 使用者儲存。
這個 override 不會搬移既有 Qt 偏好，也不會變更 model／RAG cache 位置。

Repository root 的 `settings.json` 是受保護的舊本機設定，僅在 per-user 設定尚不存在時參與
既有一次性匯入；不要 stage、覆寫或 revert。產品不會自動載入 `.env`，需要的環境變數請由
啟動 shell 設定。

## Windows 上透過 WSLg 輸入中文

這個步驟只適用於已配置的開發 checkout：Windows launcher 會在 WSL 的 Qt/XCB runtime 中啟動
XBrainLab，不是 signed Windows installer。Windows 的輸入法不會直接成為 WSLg 內 Linux Qt 視窗的
輸入法；請在 WSL Ubuntu 內設定 IBus Chewing（酷音／注音）。

### 第一次設定（Ubuntu 24.04）

在 WSL Ubuntu terminal 執行一次：

```bash
sudo apt update
sudo apt install ibus ibus-chewing
```

接著在有 WSLg 圖形環境的 WSL terminal 執行：

```bash
ibus-setup
```

在 **Input Method** 分頁選 **Add**，加入 **Chinese → Chewing（酷音／注音）**，再到 Chewing 設定
選取 **標準大千** 鍵盤配置；完成後關閉設定視窗。這是使用者選擇及切換的 IBus engine 與鍵盤配置。
launcher 只檢查 IBus／engine 是否可用；它不會替你執行 `sudo`、安裝套件、選取或改寫全域 engine。

若設定程式沒有立即顯示候選字視窗，先確認 daemon 是否已存在：

```bash
ibus address
```

若此命令失敗，才啟動目前使用者尚未執行的 daemon：

```bash
ibus-daemon --daemonize --xim
```

不要使用 `--replace` 或停止既有 IBus 程序；已有 daemon 時保留它的現況與使用者選取的 engine。
然後重新啟動 XBrainLab。請在 Assistant 輸入框確認可組字、選候選字、退格及切換中英文；組字時
的 Enter 應先確認候選字，而不是送出訊息。

### 正常啟動

從 Windows PowerShell 在 repository root 執行：

```powershell
& .\scripts\launchers\xbrainlab_wsl_launcher.cmd
```

預設使用啟動器所在的 checkout。`XBRAINLAB_REPO_WIN` 可明確指定其他 checkout。
launcher 會在 Qt 啟動前設定 `QT_IM_MODULE=ibus`、`GTK_IM_MODULE=ibus` 及
`XMODIFIERS=@im=ibus`，並檢查 IBus 是否可使用。它仍預設使用 XCB；不要為了輸入法自行改成
Wayland。

### 無法輸入中文時的恢復方式

先關閉 XBrainLab，依序檢查：

1. launcher 是否指出缺少 `ibus` 或 `ibus-chewing`；缺少時執行上方安裝命令。
2. 執行 `ibus engine`；若不是 `chewing`，再次執行 `ibus-setup`，確認已加入並選取
   Chewing（酷音／注音）與標準大千；engine 與鍵盤配置的選取／切換始終由使用者完成。
3. 執行 `ibus address`。只有它失敗時才執行 `ibus-daemon --daemonize --xim`，之後重新從
   launcher 啟動；不要 replace 或終止既有 daemon。若 daemon 無法啟動，保留 terminal 輸出供診斷。
4. 若標準 Qt 文字框與 Assistant 輸入框都不能組字，這仍是 WSLg／IBus／Qt input-method 環境問題，
   不要把它當成 Assistant tool-call 或 Enter 行為問題。

IBus 缺少或暫時失效時，launcher 應保留英文啟動路徑；它不會記錄輸入內容，也不會停止既有的
IBus 程序。WSLg 的成功手測只能支持 WSLg 環境，不能替代 Windows native IME、鍵盤或 DPI
驗收。

## 驗證環境

安裝完成後，不要從完整 regression 開始。到[測試與驗證](testing.md)選擇與預計修改區域相符的
focused test 或 domain runner；該頁也說明 Qt／MNE／PyTorch、文件網站與本機 Granite 的執行條件。

## 產生檔與本機資料

- 開發 artifact 放在 ignored `build/dev-artifacts/`。
- 最終 handoff evidence 放在 ignored `build/handoff-evidence/<full-SHA>/`。
- Dataset storage、model／RAG cache、training output 與 evidence 各有獨立 owner。
- 不提交 cache、本機 dataset、臨時 screenshot 或複製的 runtime output。

把任何產生物解讀成 evidence 前，先閱讀[驗證契約](../validation/README.md)。
