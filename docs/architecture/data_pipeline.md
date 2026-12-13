# Data Pipeline Architecture

最後更新：`2026-12-12`

## 可信度

狀態：`partially-verified`

這份文件已對照目前 source code：

- `XBrainLab/backend/load_data/raw_data_loader.py`
- `XBrainLab/backend/load_data/label_import.py`
- `XBrainLab/backend/preprocessor/`
- `XBrainLab/backend/dataset/epochs.py`
- `XBrainLab/backend/dataset/dataset.py`
- `XBrainLab/backend/splitting/allocation.py`
- `XBrainLab/backend/training/`
- `tests/integration/io/test_io_integration.py`
- `tests/integration/pipeline/test_checked_in_real_dataset_validation.py`
- `tests/integration/pipeline/test_public_cross_source_training_smoke.py`

它描述的是目前 pipeline 實際狀態，不是完整 scientific validation。

## 匯入預覽與正式套用

- 格式提示辨識 BIDS events 時容許不同大小寫。只有精確符合 `events.tsv` 或 `*_events.tsv`
  的名稱會自動套用 BIDS 秒數與事件粒度。一般 TSV 依欄位推斷，含 sample 時可能採樣本索引。
- 同一份 MAT 在一次標籤預覽內共用解析結果。另一次預覽或套用仍檢查來源。
- `admit_label_resources` 將已核准的欄位、時間錨點及持續時間綁定至各檔案的完整身分。
  `AdmittedLabelResourceReader.load` 只接受路徑，不能在讀取時換用另一組欄位。
- 正式提交前先記錄檔案身分，再核對內容雜湊，提交時重新比對同一組身分。任何不符都須重新審查。
  Windows 從載入前到最後一次內容驗證完成，對已審查來源與相依檔的父目錄持有防止改名的控制代碼，
  保留區分大小寫的路徑。Linux 以 inotify、macOS 以 kqueue 觀察目錄本身的移動或刪除，
  一般鄰檔新增不影響匯入。權限或事件資源不足而只能核對目錄身分與時間戳時，
  可能因鄰檔異動而要求重審，也無法保證偵測同一時間刻度內的短暫還原。
  網路磁碟由其他主機進行的異動未必會傳入本機事件佇列。
- BrainVision 與外部 EEGLAB 正式讀取前，依檔頭的實際路徑核對資料檔及標記檔。
  路徑經過符號連結或 Windows 目錄接合點時也保護中間連結。若系統無法直接開到審查過的
  FDT，拒絕套用，避免讀取器改用 SET 旁的同名資料檔。
- 部分 MNE 資料延遲載入。提交後仍需保留來源檔案與位置，直到使用結束。
  匯入檢查只涵蓋當次作業，沒有建立整份資料的不可變副本。

## 一句話架構

XBrainLab data pipeline 目前是：

```text
EEG file
  -> read_recording
  -> Raw wrapper
  -> LabelImportService / event handling
  -> PreprocessCommandService / PreprocessStateService + preprocessor classes
  -> Epochs
  -> DatasetGenerator / Dataset masks
  -> TrainingPlanHolder / Trainer
  -> evaluation records / visualization inputs
```

最重要的判斷是：`import 成功`、`label/event 正確`、`dataset generation 成功`、`training smoke 成功` 是不同層級的 evidence，不能混成同一個 claim。

## Local Dataset Storage

`XBrainLab.platform_paths.dataset_storage_layout()` 是本機 dataset hierarchy 的唯一 resolver。
`XBRAINLAB_DATA_DIR` 指向 durable application-data root；所有 EEG corpus 放在其 `datasets/`
child，分為 `source/`、`bids/`、`public-fixtures/`、`manifests/` 與 `quarantine/`。Model cache、
RAG、training output 與 logs 不是 dataset，不得放進這些目錄。

Installed UI 只把這個 hierarchy 當 file dialog 起始位置，不能把它變成 import admission boundary。
CI 未設定 `XBRAINLAB_DATA_DIR` 時，public fixture downloader 仍使用 repo-local ignored cache，保持
clean clone 可重建；本機設定後則使用 central `public-fixtures/`。Migration 採 copy-first：formal
BIDS 以 dataset-relative SHA-256 manifest 驗證，public fixtures 只接受 pinned manifest entries，
staging 完整通過才 atomic publish。工具沒有 delete mode；舊 source 必須留到 product acceptance
與另一次明確 cleanup 授權。

目前 `main` 的 product foundation 有四個明確邊界：formal BIDS discovery 共用 immutable bounded
index 與 content-identified parsed cache；import / preprocess / epoch heavy preparation 不長期持有
shared command lock；長工作以 backend-owned operation ID 發布 stage / cancel / terminal truth；
Training completion 只發布 metrics，Saliency 必須由 visible `Compute Saliency` 明確啟動。
這些 source contract 仍等待 canonical multi-dataset gate 與 Windows 真人流程，不能先寫成資料接受完成。

## 支援格式

目前 loader factory 註冊的格式是：

| Extension | Loader | 備註 |
| --- | --- | --- |
| `.set` | `load_set_file` | EEGLAB，先嘗試 raw，再 fallback epochs。 |
| `.gdf` | `load_gdf_file` | BIOSIG / GDF，含 Graz 2a duplicate channel normalization。 |
| `.fif` | `load_fif_file` | MNE native raw / epochs。 |
| `.fif.gz` | `load_fif_file` | MNE native compressed FIF。 |
| `.edf` | `load_edf_file` | European Data Format。 |
| `.bdf` | `load_bdf_file` | BioSemi BDF。 |
| `.cnt` | `load_cnt_file` | Neuroscan CNT。 |
| `.vhdr` | `load_brainvision_file` | BrainVision header entry。 |

格式是否「支援」要分層理解：

- loader 註冊：程式碼有對應 reader。
- checked-in fixture import：repo 內小檔案可被測試讀取。
- command import：Data Interpretation scan/review/validate/apply 可走同一格式。
- 舊 direct-load / post-load label commands 已移除；歷史 recipe 的 `label_imports` 仍可
  reload、重新審查並經 canonical apply 套用。
- dataset generation：能套 labels / preprocess / epoch / split。
- training smoke：能跑到一個小訓練閉環。
- thesis-grade reproducibility：尚未完成。

## Import Layer

Product import 經 reviewed Data Interpretation；底層格式 dispatch 由 `read_recording` 負責。

```text
DataInterpretationCommandService / DatasetInterpretationPort
  -> read_recording(path)
  -> registered loader by extension
  -> Raw(filepath, mne_object)
  -> RawDataLoader.apply(study)
```

`read_recording` 以副檔名 dispatch loader。如果副檔名沒有註冊，會 raise `UnsupportedFormatError`。如果 loader 失敗，會包成 `FileCorruptedError` 或由原始錯誤往外傳。

Unified `Import Data` 會先以 read-only `catalog_only + source_hint=auto` 回傳 typed
`source_kind`。Formal BIDS 在 loader 前使用 `BidsDatasetIndex` 並開啟既有 subject selector；
generic folder 與 files 直接進既有 Import Review。Index 對使用者明確選取的
root 做 bounded walk，解析唯一 nested formal root，記錄 subject catalog、selected EEG recordings、
entities、events / channels / electrodes / coordsystem / JSON sidecars、warnings 與 completeness。
Scan、subject selection、review/apply、EEGLAB dependency preflight 和 montage preparation 只重用
仍符合目錄身分與檔名清單的 index。查詢單筆 recording 時，核對其繼承路徑上已列舉的目錄；完整投影核對整份清單。掃描中發生變動或清單不完整時，不能用它套用 montage。

Events/channels TSV 在同一 inventory 的祖先目錄中依 recording entities 配對，採最近的
適用整份 TSV；不逐列合併。單一目錄有多份適用 TSV 時保留逐 recording 的歧義，
catalog 仍可開啟，但選到受影響 recording 的候選必須在 Validate 解決，不能任選檔案。
共用 events TSV 仍逐 recording 保留 timing review、placement 與 epoch hint；
Apply 不會把前一份 recording 已過濾／換算的 rows 當成下一份的來源。
明確 label-carrier 選項先按原始 scan 的檔案身分綁定，再縮小實際讀取範圍；
路徑別名不能讓選項遺失，同名但不同來源也不能誤套選項。
Events JSON 也由同一 selected inventory 依 filename entity subset 與祖先目錄配對；
同層多個適用檔案不任選，受影響 carrier 必須先修正歧義。逐層繼承以整個欄位定義
覆寫（含 `Levels`），不是合併該欄位的子鍵。所有適用 JSON 都進入既有 content identity；
detached load 後、atomic publication 前再次確認 retained index，避免途中新增 sidecar
繞過 review。目錄時間未變時仍核對已列舉的檔名。

Small BIDS metadata、JSON、CSV / TSV sidecars 使用 content-identified parsed cache。Cache key 包含
完整 bytes SHA-256、parser ID、schema version、payload size / kind，保留 immutable value 並限制
單檔、總 bytes 與 entry 數。Path/stat 只可作安全捷徑；Windows 仍重新讀完整 payload 再以 content
identity reuse。這個 cache 不略過 resource limit、freshness 或 apply-time source verification。

GDF 有一個目前比較重要的特殊處理：

- MNE 可能自動 rename duplicate GDF channel names。
- 對已知 Graz 2a pattern，XBrainLab 會嘗試恢復 canonical channel labels。
- 如果無法恢復，會留下 runtime detail / runtime signal，避免 channel-sensitive workflow 默默吃到 ambiguous names。

### 適配與資料解讀的責任邊界

以下規則不構成 dataset 名稱白名單，也不代表任意 EEG-BIDS 都可直接使用。
通用 BIDS discovery／inheritance、resource admission、review／apply、recipe 與 epoch handoff
仍是同一條產品路徑；UI、Assistant 和驗證腳本不得另外決定 label 語意。

| 規則／入口 | 依據與作用 | 保留原因與限制 |
| --- | --- | --- |
| GDF reader 的 Graz 2a 名稱還原 | MNE duplicate-name 訊號與完整 25-channel 名稱／順序模式；記錄 normalization detail | 保留已支援來源；名稱模式不是任意資料的電極位置證明，不擴張為通用 montage 推論。 |
| `event_semantics` 的 GDF 安全角色 | 只有該事件來源 suffix 為 GDF 才對 1023／32766 建議 rejected-trial／boundary 角色 | 這是 non-class safety evidence，不把數字碼硬猜成左右手等 class。 |
| label apply 的 rejected-trial annotation | GDF 1023 改名為 `BAD_rejected_trial`，保留原時間、duration、channel scope | 支援後續 epoch 排除；不是 reader 或無標籤匯入都必跑的轉換，不刪原始檔案事件。 |
| 內部事件 class review | 使用者在 Match Labels 選訓練事件、排除其他事件並確認 class | T1／T2 與其他代碼走相同流程，不因名稱要求逐 recording mapping，也不猜測動作意義。 |
| BIDS label field 建議 | 選取範圍內的 TSV 欄位／coverage、JSON Levels 與跨 run 一致性；證據受 row／byte budget 限制 | 明選欄位不覆蓋，截斷證據不推薦；不是訓練任務的語意證明。 |
| MOABB conformance 腳本 | catalog／manifest 綁定的既有 BIDS 走真 Commands、讀回與 fresh recipe replay | 保留跨來源驗證；歷史 loader／conversion 修補見 inventory，不是目前 importer 特例或 fresh conversion 證據。 |

`data_interpretation_internal_events.resolve_run_event_mappings` 是 preview／apply 共用的純查找，
不是新的 admission 或 state owner。完整 recording path 優先，之後只接受選取範圍中唯一的
basename、明確配對 carrier 的 path／唯一 basename，最後是唯一 run／`run-<run>`。
run 值使用同 recording 的已審查 metadata，缺值才沿用既有檔名 token；不得用同名其他
recording 的 metadata 代替。一般內部事件使用明確確認的共用 class map；既有 recipe 的
明確逐檔對應優先覆蓋該檔案的相同事件碼，其餘使用已確認的共用對應。Epoch handoff
依選取檔案實際解析出的 class maps 判定是否有不同的逐檔分類，不再依 T1／T2 名稱分流。
歧義 mapping 不取得套用資格，也不增加 usable classes；沒有明確 class 決定時仍保留
一般 event review／epoch 前置條件，不修改原事件或自動推測動作名稱。

recipe 在 basename 碰撞時保留各 recording 的完整 metadata override key；使用者明確提供
EEG／carrier remap 後，對應的 per-file mapping 同步重建並重新 review，不繞過內容／來源
驗證。原選取範圍中有歧義的 basename 不因部分 remap 而升格為已確認的 per-file choice。
Import apply 仍作用於 detached data，完整驗證後由既有 owner publication；mapping
resolver 不負責寫入資料，也不保存跨 command 快取。

## Label / Event Layer

label import 的底層套用仍集中在 `LabelImportService`，但產品主流程先經過
Data Import 的 scan / preview / validate / apply recipe。

它支援兩種主要模式：

| 模式 | 說明 |
| --- | --- |
| batch mapping | data file path 對 label file path。 |
| sequence mapping | 已 review 的 per-file label sequence 依目標 EEG event order 套用。 |

External labels 由 Data Interpretation 審查 carrier、field、class mapping 和 event/time
placement，經 resource admission 後 materialize；`DataInterpretationApplyService` 以
`LabelImportService` 的 atomic staging/commit 套用並更新 recipe。失敗不能發布部分 label
或 recipe truth。已移除的 post-load label dialog / commands 不再是另一條匯入流程。

這裡的風險是：label/event 正確性不是 import 成功就能保證。它需要 event count、event ID mapping、timestamp/sequence mode 都對上。

### Internal Event Suggestion Evidence Preview

Data Import 的 `Labels inside EEG files` preview 目前不使用單一 dataset 或格式專屬 code
table 來硬猜 class label。後端先讀 EEG 內建 event / annotation，再用下列 evidence 分群；
UI 的 `Suggestion evidence` 欄只顯示短句，完整判斷規則以這裡為準。

| Suggestion evidence | 來源 | 用途 |
| --- | --- | --- |
| `Class-like text` | event description 包含 `left`、`right`、`hand`、`foot`、`feet`、`tongue`、`target`、`non-target`、`nontarget`、`standard`、`deviant` 或 `rest`。 | 建議列為 `Class label` candidate。 |
| `Repeated count` | 尚未有明確語意且仍是 `Review` 的 events；每個 code 的 per-file count 完全一致、每 file 至少 `5` 次、出現在至少 `total_files - 1` 個 selected EEG file；同一 count 的 code 數量在 `2` 到 `12` 之間。 | 建議這組 repeated event codes 可能是 class labels。 |
| `Repeated count + timing` | `Repeated count` 成立，且另外找到一個 event 的 count 等於 candidate group 的 count 總和。 | 建議 repeated group 是 labels，另一個 event 是 trial timing。 |
| `Matches class total` | 非 candidate event 的 count 等於 candidate group 總數。 | 建議列為 `Trial timing`，不當 class label。 |
| `Artifact text` / `Boundary/system text` / `Trial-start text` | description 明確包含 artifact、boundary/system 或 trial-start 類字詞。 | 放到 not-used / timing 類別。 |
| `same count/file`、`count varies/file`、`missing <file>` | per-file count 和 coverage。 | 顯示 coverage 是否穩定，幫助人工確認。 |

若多個 count group 符合，後端選 code 數量最多的群組；數量相同時選 per-file count 較高者。
未進 candidate 的 event 留在 `Other EEG events`；若沒有明確 artifact / boundary / trial-start
語意，維持 `Review`，由使用者確認。

Loaded label files 的 `EEG event order` target suggestion 使用同一批 event evidence，但只作為
UI 預選，不代表已確認：

1. 若 recipe / 使用者 choice 已保存 `target_event_codes`，優先使用保存值。
2. 若保存了非 `trial order` 的 anchor，使用該 anchor。
3. 若 `Class label` candidate group 的總 count 等於 label rows，預選整組 candidate events。
4. 否則若某個非 excluded event count 等於 label rows，預選該 event。
5. 仍無法判斷時不預選，UI 要求使用者選 `Target EEG events`。

這套規則只能產生可審查建議。GDF、EDF、BrainVision、EEGLAB、FIF 等來源都應走同一套
evidence contract；特定資料集若需要 code semantics，應由 sidecar、recipe、preset 或使用者
確認提供，而不是藏在通用 import heuristic。

## Preprocess Layer

preprocess 由 application command/state services 協調 processor classes。

主要 processors 位於 `XBrainLab/backend/preprocessor/`：

- filtering
- resample
- rereference
- normalize
- channel selection
- time epoch
- window epoch

`PreprocessStateService` 的 domain 行為是：

```text
read study.preprocessed_data_list
  -> copy each Raw object
  -> processor.data_preprocess(...)
  -> study.set_preprocessed_data_list(result, force_update=True)
  -> notify preprocess_changed
```

Product command path 再把這個 copy/swap 包進 two-phase transaction：先 snapshot generation /
revision / source fingerprint，在 command lock 外執行 copy、processor / MNE work 與 cooperative
checkpoints；提交前短暫取得 lock，重驗 current state 和 cancel intent，再 atomic swap。Stale、
cancelled 或 preparation failure 不發布 partial preprocess state。Channel selection、filter /
resample / rereference / normalize 與 epoch materialization 共用這個方向；`SET_MONTAGE` 仍是
獨立 confirmed command 邊界。

## Epoch / Dataset Layer

`Epochs` 是 dataset generation 前的統一資料容器。

`preprocessor/epoch_validation.py` 定義事件選取與取樣位置。明確指定已審核的原始事件名稱時，
只選該事件。其餘可用的顯示名稱會展開為對應的所有事件，重複選取只計一次。
應用服務驗證可用性，記憶體估算、邊界檢查和實際切段沿用相同的選取規則與含首尾取樣點的時間窗。
每筆錄製自己的類別對應仍在該筆資料上套用。

Time Epoching 在 `ApplicationService` 進入 MNE materialization 前先檢查所選事件與每段
recording 的邊界。若只有不超過所選事件 `1%` 的尾端／起始事件無法容納完整 window，系統會
建立其餘 epochs，並在 command message、diagnostics 與 preprocessing history 明確記錄排除
數量；這不是靜默丟棄。若排除比例超過 `1%`，或全部事件都會被排除，則阻擋並要求調整
window 或 event selection。直接呼叫底層 `TimeEpoch` 時仍預設禁止 boundary drop，避免繞過
Application Service 的安全判定。

Epoch context 是 fail-closed availability contract，不是 dialog defaults。每個 selected recording
都必須有可讀的 applied timing hint，並且 reviewed import `epoch_handoff` 必須存在、schema 合法、
`ready=true`，其 label source / placement 也要與 runtime hints 相符；任何缺漏、read failure 或
mismatch 都會阻擋 epoch setup。Duration / event-locked truth 由這份 handoff 綁定的 reviewed
placement 與 duration evidence 產生：reviewed interval 有正 duration 時使用 duration mode，跨
selected BIDS runs 採最長 observed duration；BIDS interval 沒有 positive duration 時回到需人工
決定 window 的 event-locked mode。非 BIDS interval 缺 duration 則 blocked，不用通用預設掩蓋。
Raw recordings 可以先以不同 sampling rates 匯入，讓使用者在 Preprocess 明確 resample；在所有
recordings 尚未共享同一 sampling grid 前，Epoch context 會以 recoverable precondition 阻擋建立
epochs 並提供 resampling guidance。已 epoched inputs 仍必須在 loader 邊界共享 sampling rate。
Epochs 合併邊界在修改來源事件編碼前另檢查 channel identity、sampling frequency 與完整
event-relative sample times，拒絕相同shape但不同tmin等不相容時間軸，不套用最後一份來源的時間。

它會：

- 要求輸入資料已經是 epoch，不是 continuous raw。
- 彙整多個 `Raw` 的 subject、session、label、idx、data。
- 統一 event IDs。
- 提供按 subject / session / trial picking 的基礎。

注意：`Epochs` constructor 會對 input `Raw` 做 event normalization，文件中已明確註記這是 in-place 影響。因此這一層後續若要重構，需要小心資料複製與狀態 ownership。

Source-coordinate provenance 由實際 `TimeEpoch`／`WindowEpoch` producer 寫入 MNE metadata；
`Epochs` 彙整時讀取並驗證，不從 preprocessing history 的顯示文字推論來源權威。Epoched
resampling 只更新先前已驗證的 provenance，保留原 recording identity／event sample grid，
更新重採樣後的 rate／window；沒有有效來源或 metadata 的輸入仍是 unverified，不因改變
檔案位置或補一段 history 而升級。既有 metadata schema 與 trial-wise split 的 fail-closed
規則不變。Reader 同時核對目前 rate／time bounds 與 encoded window；FIF 的 float32 rate
與整數 first-sample 捨入只接受其已知序列化結果。再次 resample 前，在 detached copy 還原
已驗證的原時間起點，避免存檔捨入累積成來源 sample 偏移；不更動輸入檔或 live source。

`DatasetGenerator` 以 `DataSplittingConfig` 產生 `Dataset`。

Split 由既有 `DatasetGenerator` materialize、`SplitAudit` 檢查。Trial／Session 先在每位
subject 內分配，Full 合併各 subject 的同一 fold masks，Individual 保留每人的獨立模型。
Subject 僅供 Full，以整位受試者分配；Session identity 為 `(subject, session)`，BIDS run
不自動充當 session。Trial 以 temporal-overlap atomic group 分配，來源時間重疊不能跨集合。

Validation 為 Disable，或 Test 的相同／更細單位：Trial→Trial；Session→Session／Trial；
Subject→Subject／Session／Trial。Test 先隔離，Validation 只取非 Test 資料。相同單位共同
規劃，以原 scope 計算 Test／Validation 比例；較細 Validation 的比例以 Test 後剩餘 scope
計算，Trial／Session 仍逐人分配。非 CV 使用 Ratio／Number；Manual 與專屬 UI／解析分支
刪除，舊 Manual 或逆向混用設定必須重新設定，不靜默轉換。

Number 為各 scope 的確切群組數；Ratio 目標為 `max(1, floor(ratio × group_count))`，不靠
大幅縮減比例湊成功。Train 所需類別、必要集合非空、所有 subject 與原子群隔離均保留；
不足時指出 scope／partition 原因。固定 split seed（預設 42）隨 typed specification 與
fingerprint 保存，訓練結果另記錄 `split_seed`（與模型訓練 seed 區分）；seeded 順序避免
同分挑選固定偏向前面的 recording。類別評分以來源比例為目標：相同單位使用原 scope，
較細 Validation 使用剩餘 scope；
不重採樣、不保證任意 dataset 可行或 holdout 類別完整。

CV Test 使用 exact KFold，Validation 僅 Disable／Ratio／Number。每個 subject scope 都需
具備 K 個可行 folds；Full Trial／Session 將各人的同一折合併成 K 個共用模型，Individual
為每人 K 個。Subject CV 以全體受試者分組。各 scope 的 Test folds 互斥且聯集完整。
分配保留 bounded alternatives 與取消邊界，不是完整 constraint solver。

Preview 與 Train 使用同一 canonical allocation/audit path；receipt 帶 allocation digest，
Train 重建並比對 rows、coverage 與 digest，不一致拒絕啟動。若 Test 缺 class 而 Validation
完整，Saliency 可使用 Validation；兩者皆不完整時該 fold 不產生 Saliency，不影響其他
可用 fold。結果檔讀取不重新套用切分規則，因此既有訓練結果保留原始語意。

`Dataset` 本身主要保存 masks：

- `train_mask`
- `val_mask`
- `test_mask`
- `remaining_mask`

這表示 dataset split 不複製整份 EEG data；它以 mask 指向同一個 `Epochs`。

Data Splitting 的確認邊界只保存 typed split specification、fingerprint 與對應 preview
receipt 和 epoch revision，不在 dialog accept 時建立 masks 或 training tensors。`TrainCommand`
進入 Application Service 後才會依保存的 specification materialize datasets、執行 leakage /
coverage audit，再進入 resource preflight；同一份 epoch revision 與 specification 的成功結果可
重用。若 materialization 或 audit 失敗，既有 dataset、trainer 與 training state 必須保留，不能
在確認設定時先清除。Start Training 會保存 quiescent trainer startup snapshot；即使既有 trainer
以 `append=True` 原地加入 plans 後才失敗，也只移除本次新增 plans。Rollback 先恢復 trainer 再恢復
dataset publication，避免 cleanup failure 留下互不相符的 dataset / trainer pair。

## Training Layer

training flow 目前是：

```text
Study.generate_plan(...)
  -> TrainingManager.generate_plan(datasets, ...)
  -> TrainingPlanHolder(...)
  -> Trainer(training_plan_holders)

Study.train(interact=False/True)
  -> TrainingManager.train(...)
  -> Trainer.run(...)
```

`Trainer` 支援：

- synchronous training：`interact=False`
- background thread training：`interact=True`
- interrupt
- training plan queue
- progress text

應用層共用 `editable_training_fields` 建立設定讀值與提交內容。裝置選擇保留使用者要求，
實際執行裝置及資源檢查另由後端決定。模型身分由 `ModelHolder.from_spec` 從目錄項目建立。
`Trainer` 在啟動工作前鎖定本次 run 的身分與計畫範圍，停止與等待均須對應原工作。

`TrainRecord.load` 在同一個已驗證的目錄中先讀完統計與各分割的評估檔，
再一起更新記憶體。保留舊版僅有評估檔的讀取能力。磁碟上的多個檔案仍依序寫入，
中斷寫入後無法僅靠格式與分割名稱辨識所有跨版本混用。

Training Setting 的 epochs、batch size、learning rate、optimizer 與 evaluation strategy 目前可由
backend deterministic recommendation contract 提供起始值。它依目前 epoch shape、split preview /
materialized summary 與所選 model family 產生保守 starting point。每個欄位都有
`recommended` / `manual` provenance；只有 trusted host 明確記錄的使用者 edit 會在 context
重新計算時逐欄位保留。不能從 submitted value 與 recommendation 不同就推測使用者曾編輯；
未 edited 欄位一律更新 recommendation。它不是 hyperparameter search，也不取代 Start
Training 前的 resource preflight；timed search 只有 future roadmap contract，沒有現行 service /
command / tool implementation。
開啟設定或預覽其他 model／device 的 recommendation 是唯讀查詢，不修改已提交的
recommendation／provenance，也不讓後續 state refresh 暗中增加 publication generation。
實際提交 Training 設定才更新該狀態；split preview receipt 的 generation／epoch 檢查仍保留。

Training completion 預設只寫入 metric-only evaluation，不再 arm 或自動執行 Saliency。
Visualization 的 visible `Compute Saliency` 會送出 explicit `SaliencyCommand`，將 operation
綁到 exact completed run / generation / finished-run count；只有 matching terminal publication
成功後才可顯示 Saliency Map / Spectrogram。取消、較舊 generation 或 producer mismatch 不得覆蓋
目前 selection。Normalize、All Folds 與 plot preparation 仍各自執行 bounded cancel / stale checks；
這不代表 attribution 的 scientific validity 已驗證。

跨 fold 的 Evaluation 與 Saliency 使用同一組已比對測試遮罩的預測紀錄。
有編碼標籤時，需按測試樣本順序相等。跨 fold 顯示只用通過檢查的 test 結果。
單一 run 的歸因若因類別不完整而選 validation，後續增算方法就與該分割原有的歸因合併，
保留原本的主要評估指標。`SaliencyUpdatePlan` 綁定原訓練器的追蹤物件及來源紀錄，
`TrainingManager` 核對工作是否仍擁有發布權。整批紀錄缺漏、重複或被替換時不套用。

Tiny synthetic training integration、checked-in GDF training smoke 與 successful OOM retry
會在測試暫存目錄實際寫出 checkpoint／record／evaluation，並透過正式安全讀取入口重讀。
這些證據涵蓋 persistence，不代表 GUI 關閉後重新開啟結果或完整 user-facing command journey。

## Evidence Matrix

| Evidence | 驗證入口 | 代表意思 | 不代表 |
| --- | --- | --- | --- |
| Real-data IO integration | `tests/integration/io/test_io_integration.py`；Linux CI 與跨來源資料 gate 執行對應案例 | 驗證所選 real fixtures 的多格式 import。 | 當前 source 已通過、完整 training / thesis reproducibility。 |
| Checked-in GDF+MAT dataset generation | tests exist | A01T/A02T/A03T 可 attach labels、preprocess、epoch、generate dataset。 | 所有資料集來源都正確。 |
| Checked-in GDF+MAT training smoke | tests exist | A01T/A02T/A03T 可 one-epoch training smoke。 | accuracy 有意義或 protocol 可發表。 |
| Public cross-source workflow smoke | Downloaded fixtures; required CI and local tests | PhysioNet EDF、BBCI GDF 走 training smoke；SCCN EEGLAB、tiny CNT 保留為 import/preprocess boundary，沒有足夠 reviewed classes 時明確阻止 supervised epoch。 | fixture 一定存在於乾淨 clone，或 thesis-grade reproducibility 完成。 |
| Tiny E2E pipeline smoke | synthetic / Study training integration tests | 驗證最小 train cycle 與暫存 artifact 重讀。 | real-world data 全面可信。 |

這是證據種類與邊界，不是當前測試結果；同版本執行要求由[驗證契約](../validation/README.md)擁有。

## 目前可信結論

- 多格式 loader 註冊清楚，且有 real-data IO integration coverage。
- `ApplicationService / Command API` 能跑多格式 import path；`BackendFacade` module 已移除，
  guard 會擋 product runtime 重新引入。
- checked-in GDF+MAT fixtures 已有 dataset generation 和 one-epoch training smoke tests。
- public fixtures 不隨 Git 提供；required CI 先驗證 pinned manifest，再執行 strict cross-source gate。本機也可執行，但不能當成 checked-in baseline；tiny CNT 不支撐 class-balanced training smoke。
- pipeline 已有工程 smoke，但還不是 thesis validation。

## 目前風險

- label/event correctness 是 data pipeline 的關鍵風險，不應只看 import 成功。
- `Epochs` 會 normalization event IDs 並影響 input `Raw`，後續重構要釐清 ownership。
- `DatasetGenerator` 支援多種 split，但文件還沒逐一映射到正式 thesis protocol。
- 一般本機 public fixture tests 可因未下載資料而 skip；required CI 先 fetch／verify，strict matrix 和 required pytest runner 不接受必要 fixture 缺失。Gate 定義不代表目前 source 已通過。
- training smoke 目前看的是流程閉環和 metrics 存在，不看 scientific performance。

## Reviewed import scope and label evidence

Reviewed import separates scan location from selected EEG scope and persists label-source choices
in the recipe. External carrier pairing is shared by validation, apply and wizard review through
`data_interpretation_pairing.py`; ambiguous or incomplete mapping blocks import rather than skipping
selected recordings. Label placement distinguishes event order, time, interval and event-code modes.

For BIDS time/interval placement, the reviewed label field supplies class meaning at each row's
onset; a generic `value` column need not uniquely identify a class. One-code/one-class validation
still applies to actual event-code placement. Schema, timing, complete-choice and freshness checks
remain independent of that distinction.

Saved import recipes retain complete explicit choices and content identities, but bound regenerable
placement/BIDS preview evidence and selected anchor/duration value histograms to the existing
count/preview projection, preserving aggregate timing statistics. Reload rescans the source
and rebuilds full review evidence before validation and apply. The 1 MiB recipe read limit also applies
before writing: an oversized explicit recipe is rejected without overwriting an existing file.

BIDS field recommendations inspect bounded selected-run coverage, values, sidecar semantics and
cross-run consistency; truncated or insufficient evidence cannot authorize an automatic choice.
Explicit review remains authoritative. `Continue without labels` preserves raw inspection and
preprocessing but publishes a non-supervised-ready handoff instead of manufacturing class semantics.

Future UX／provenance work belongs to the [data interpretation target](../target/data_interpretation_system.md)
and active work to [Now](../planning/now.md), not a dated delivered-slice table in current architecture.
