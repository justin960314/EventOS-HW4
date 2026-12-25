# EventOS｜活動人力協調與動態調度

EventOS 協助校園活動主辦人匯入排班、辨識缺員與違規、尋找經驗證的替補，並在人工確認後保存新指派。第四次作業整合前三次成果，加入 **FR-08 人力看板**。看板顯示目前排班版本、達標崗位、已滿足的最低人力、缺員人次、硬性違規和 UTC+8 時段圖。看板開啟時直接使用排班規則，即使模型服務暫停也能查看目前排班。

## 期末繳交

| 成果 | 檔案 |
| --- | --- |
| 專案規劃 | [期末專案規劃書](documents/EventOS_HW4_Plan.pdf) |
| 系統技術文件 | [期末技術報告](documents/EventOS_HW4_Technical_Report.pdf) |
| 自我評估 | [期末自我評估](documents/EventOS_HW4_Self_Evaluation.pdf) |
| 期末驗收 | [18 案例及逐筆實際結果](evidence/acceptance.json)、[自動測試](evidence/pytest.txt)、[Podman 驗證](evidence/podman.json) |
| 公開前對抗式檢查 | [檢查與修正紀錄](evidence/public-review.md)、[模型測試結果](evidence/adversarial.json) |
| 作業三對照實驗 | [原始結果](evidence/hw3/experiment.json) |

## 系統需求

- Linux 或具備可用 Podman machine 的 Windows／macOS。Windows 使用 Podman 的 WSL2 虛擬機，先完成安裝和初始化，再執行 `podman machine start`。
- 預留約 8 GiB 可用記憶體和 12 GiB 磁碟空間作為 CPU 部署起點。有 GPU 時可依 Podman 與 Ollama 的平台支援設定。
- 首次建置須能下載基底映像、Python 套件、Ollama 映像及約 2.5 GB 的 Qwen3-4B 量化權重。完成快取後可在本機離線推論。
- 應用程式使用 Python 3.12、Streamlit 1.51.0、Altair 5.5.0 與 Python 內建 SQLite。測試使用 pytest 8.4.2。直接從原始碼開發時使用 Python 3.12。

## Podman 安裝與執行

在本目錄逐行執行。Windows PowerShell 亦可執行下列指令；每一行完成後再執行下一行。

```bash
podman build -t eventos:hw4 .
podman pod create --name eventos-hw4-local --network pasta -p 127.0.0.1:8501:8501
podman volume create --ignore eventos-hw4-models
podman volume create --ignore eventos-hw4-state
podman run -d --name eventos-hw4-ollama --pod eventos-hw4-local -e OLLAMA_NO_CLOUD=1 -e OLLAMA_HOST=127.0.0.1:11434 -v eventos-hw4-models:/root/.ollama docker.io/ollama/ollama@sha256:937b59fe25ffdcc9da5bb392243d72f18b2b8e5ddfdd7a29f015ef8e79fb5ba3
podman exec eventos-hw4-ollama ollama pull qwen3:4b
podman run -d --name eventos-hw4 --pod eventos-hw4-local -v eventos-hw4-state:/app/state:U eventos:hw4
```

開啟 [http://127.0.0.1:8501](http://127.0.0.1:8501)。若已有服務使用本機 8501，可在建立 Pod 時將連接埠改為 `-p 127.0.0.1:8514:8501`，再開啟本機 8514。兩個容器共用 Pod 的迴路位址。主機僅開放網頁埠。確認已存入 SQLite，執行 `podman restart eventos-hw4` 後沿用同一具名 volume。若整個 Pod 已停止，可執行 `podman pod start eventos-hw4-local`。

### 示範操作與預期輸出

1. 以全新 state volume 開啟「示範資料」。v0 應顯示 **12 名人員、15 個崗位、16 筆指派**，最低人力 **16 / 16**、缺員 **0**。展開「時段圖資料表」可查 P05 的人員 S03。
2. 點「臨時缺席」、「執行調度」。系統定位 P05，提出通過驗證的 S04。展開「Agent 執行追蹤」可查工具順序和 `mode: llm`。執行紀錄可下載 JSON。
3. 點「取消方案」會保留 v0。再次執行調度並確認 S04，會更新至 v1。指派歷程、時段圖工具提示與資料表都會顯示 P05 由 S04 接手。
4. 重啟應用容器後重新整理網頁，v1 仍應存在。輸入「S04 P05 缺席，請找替補」會以新指派為目標。在示範資料的可出席設定下，S03 可成為替補。
5. 「無人可替補」以 P09 示範無解；「資訊不足」以 S03 多班示範澄清。兩者都維持原版本。若要觀察看板缺員，可另複製示範四份 CSV，移除 `P13,S08` 這列再上傳。P13 會顯示有效 1 / 需求 2，缺 1 人次。此新資料集從 v0 開始。

修改需求文字後，前次提案會在畫面更新時清除。執行新需求後再確認。Ollama 位址未設定正確時，執行調度會顯示原因，人力看板仍可讀取目前排班。

最低人力覆蓋依崗位計算。超額指派無法抵消另一崗位的缺員。一筆重疊違規會使該人員在兩個相關崗位的指派都無效。「人力達標崗位」依有效人數判斷，有多餘有效人員的崗位仍可能另列硬性違規。時段圖顯示崗位的起訖和有效覆蓋狀態，色彩優先提示缺員，明細提供各崗位指派及技能。每頁最多 50 個崗位，異常清單涵蓋全表。

## 設定及資料格式

| 設定 | 預設值與用途 |
| --- | --- |
| `EVENTOS_OLLAMA_HOST` | `http://127.0.0.1:11434`。允許本機 HTTP 迴路位址及連接埠。未配置代理或憑證。 |
| `EVENTOS_STATE_DB` | `state/eventos.sqlite3`。容器工作目錄為 `/app`，掛載 `/app/state` 供保存。 |
| `OLLAMA_NO_CLOUD` | 本手冊在 Ollama 容器設為 `1`。 |
| `OLLAMA_HOST` | 本手冊在 Ollama 容器設為 `127.0.0.1:11434`。 |
| 模型 | `qwen3:4b`，摘要 `359d7dd4bcdab3d86b87d73ac27966f4dbb9f5efdfcc75d34a8764a09474fae7`。請求逾時上限 180 秒。 |

| 檔案 | 必要欄位 | 填寫方式 |
| --- | --- | --- |
| `staff.csv` | `staff_id,skills` | 技能以直線符號分隔，可留空 |
| `availability.csv` | `staff_id,start_at,end_at` | 同一人可填多列，相鄰或重疊可出席時段會合併 |
| `positions.csv` | `position_id,start_at,end_at,required_skill,required_count` | 每崗位一列，技能不限時留空，需求為正整數 |
| `assignments.csv` | `position_id,staff_id` | 每列是一個人員與崗位的組合 |

每份 CSV 接受 UTF-8（含 BOM），上限 2 MiB、5,000 筆。代號以英文字母開頭，可接英數、連字號及底線，最長 32 字元，以大寫處理。時間採 ISO 8601，例如 `2026-11-20T14:00+08:00`，缺省時區為 UTC+8。區間包含起點、排除終點，背靠背班次無時間重疊。缺席請求只處理一位人員及一個現有指派，跨崗位出席異動須更新可出席資料。

版號依正規化後的原始資料識別。換列順序或 BOM 可讀回同一資料集，改動內容則視為新資料集。保留四份原始 CSV。備份時先停止使用該 volume 的應用程式，再執行 `podman volume export eventos-hw4-state -o eventos-hw4-state.tar`。復原可先建立新的具名 volume、用 `podman volume import 新的-volume eventos-hw4-state.tar` 匯入，再用 `:U` 掛載到 `/app/state`。

## 測試與重現

**自動測試**使用獨立容器，不需要模型或操作現有排班。

```bash
podman run --rm --user 0 eventos:hw4 sh -ec 'pip install -r requirements-dev.txt && python -m pytest -q && pip check'
```

**正式驗收**使用同一 Pod 的真實模型，寫入臨時 SQLite。用有名稱的容器保存結果以供複製。每次重跑請給驗收容器新名稱。

```bash
podman run --name eventos-hw4-cases --pod eventos-hw4-local eventos:hw4 python evaluation/run_acceptance.py --output /tmp/acceptance.json
podman cp eventos-hw4-cases:/tmp/acceptance.json ./acceptance.json
podman rm eventos-hw4-cases
```

**對抗式檢查**使用同一個 Pod 的模型，涵蓋不完整輸入、不相容的時段與代號，以及無解結果。檢查程式在暫存資料庫比對排班是否維持原樣。

```bash
podman run --name eventos-hw4-review --pod eventos-hw4-local eventos:hw4 python evaluation/run_adversarial.py --output /tmp/adversarial.json
podman cp eventos-hw4-review:/tmp/adversarial.json ./adversarial.json
podman rm eventos-hw4-review
```

命令列可讀取與網頁相同的 SQLite 快照或執行獨立規則診斷。

```bash
podman run --rm --pod eventos-hw4-local -v eventos-hw4-state:/app/state:U eventos:hw4 python -m eventos --state-db /app/state/eventos.sqlite3 "檢查目前排班"
podman run --rm eventos:hw4 python -m eventos --rules "檢查目前排班"
```

本機開發可用 `python -m pip install -r requirements.txt -r requirements-dev.txt`，在 Bash 執行 `export PYTHONPATH=src`，或在 PowerShell 執行 `$env:PYTHONPATH = "src"`，然後執行 `python -m pytest -q` 或 `python -m streamlit run src/app.py`。正式需求解析需先在本機啟動 Ollama 並拉取指定權重。

## 除錯

| 現象 | 處理 |
| --- | --- |
| 建置找不到基底映像或下載失敗 | 確認 Podman machine 運行、磁碟空間與首次安裝的網路連線。 |
| 網頁開不了 | 查 `podman ps`、`podman logs eventos-hw4`，確認瀏覽器使用 Pod 對主機公開的埠。 |
| 看板可用，但執行需求顯示模型錯誤 | 用 `podman logs eventos-hw4-ollama`、`podman exec eventos-hw4-ollama ollama list` 核對服務、權重及摘要。檢查應用容器與 Ollama 共用同一 Pod。 |
| 上傳無法建立排班 | 確認同時提供四份檔案、欄名、ID 參照和時間格式。空的指派 CSV 仍須有表頭。 |
| 網頁要求重新調度 | 其他工作階段已確認。使用最新版本重跑需求，再決定是否確認。 |
| 重啟後看見 v0 | 核對 state volume 與原始四份 CSV。缺少掛載或基礎資料內容不同時會分開建立排班。 |

CLI 結束碼 0 為檢查完成或有方案，2 為設定或資料錯誤，3 為需要補充資訊，4 為無替補，5 為狀態讀取失敗，6 為模型失敗。

模型選用與資料來源。[Qwen3-4B 模型卡](https://huggingface.co/Qwen/Qwen3-4B) · [Ollama 模型](https://ollama.com/library/qwen3:4b) · [Ollama 本機模式](https://docs.ollama.com/faq#how-do-i-disable-ollamas-cloud-features)
