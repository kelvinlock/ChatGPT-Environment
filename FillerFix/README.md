# FillerFix：以人工智慧為基礎之個人化口語慣性用語偵測與影片修復系統

上傳一段演講影片或音檔，系統會：

1. **自動診斷**：找出「呃、嗯、那個、然後、就是…」等贅詞和不自然的停頓，依使用場景（授課影片、求職面試、演講簡報）計算口語表達品質指數 Q（含聽感負荷、冗贅詞密度、專業性三項子分數）與語速曲線；評分公式與參數見 [docs/評分模型V1.md](docs/評分模型V1.md)。
2. **人機協作**：每個偵測點都有信心度。信心度 ≥ 0.85 預設修正，0.6～0.85 交給你確認，< 0.6 只放進報告。
3. **智慧修復**：剪掉你接受的贅詞，在剪接處填入舒適噪音並做交叉淡入淡出（不會有爆音），影像用交叉溶接或光流補幀過渡（降低嘴型跳變）。
4. **個人化**：記住你每次接受或拒絕的決定，下次自動調整；也可以自行加入你的口頭禪。
5. **輸出**：修正後的影片（右下角標註「AI 修補技術輔助生成」）和 PDF 診斷報告。

## 安裝

需要 Python 3.10 以上（已在 Python 3.12、Windows 11、RTX 3060 Ti 測試）。FFmpeg 由 `imageio-ffmpeg` 內建，不需要另外安裝。

```powershell
cd fillerfix
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

第一次分析時會自動下載 Whisper large-v3 模型（約 3 GB）。沒有 NVIDIA 顯示卡時會自動改用 CPU，建議加上 `--model small` 或 `--model medium` 以縮短時間。

GPU 加速只支援 NVIDIA CUDA 顯示卡（faster-whisper／CTranslate2 的限制）；AMD、Intel 顯示卡會自動用 CPU（int8），伺服器啟動時終端機會顯示原因與使用的執行緒數。CPU 模式預設使用實體核心數（`Settings.asr_cpu_threads`，0 = 自動），執行緒數只影響速度、不影響辨識結果。伺服器啟動後會在背景預先載入模型；預覽轉檔與嘴型分析與語音辨識同時進行。各階段實際耗時會印在終端機（`[FillerFix 耗時]`），並存入 `analysis.json`、`render.json` 與評估結果的 `timings`。

## 使用方式

### 網頁介面（建議）

直接雙擊 `啟動系統.bat`：視窗會顯示「正在啟動 FillerFix…」，等 http://127.0.0.1:8000 確實回應 FillerFix 頁面後才開啟瀏覽器；若 FillerFix 已在執行就直接開啟現有頁面；啟動失敗、逾時（60 秒）或連接埠被其他程式占用時，視窗會顯示原因。也可以在命令列執行：

```powershell
.venv\Scripts\python.exe -m fillerfix serve
```

用瀏覽器開啟 http://127.0.0.1:8000（可先用 `examples\示範_語音合成.mp4` 試用，這是以 Windows 語音合成產生、含「呃、嗯、然後然後、那個」與一段長停頓的 27 秒測試影片）：

1. 在上傳卡片選擇「素材提供者」，或按「＋ 新增」輸入姓名或代稱。任務歸屬、歷史紀錄篩選與個人慣用語都以提供者區分；切換人員只影響之後的上傳。
2. 拖入影片，等待分析（1 分鐘影片在 RTX 3060 Ti 上約 30～60 秒）。可一次選取或拖放多部，分析期間也能「＋ 追加影片」；多部時會顯示佇列（等待中／分析中／已完成／失敗），依加入順序逐一分析，一部失敗不影響其他，每部影片記下加入當時的素材提供者。
3. 口語表達品質指數 Q 達 80 分時（無法評分時不顯示），清單上方會依系統判定提示，例如「85／100，建議試聽 2 處長停頓」；沒有建議修正項目時顯示「目前無建議修正項目」，另列待確認候選詞的數量。提示不會改動你的決定。右欄每列顯示時間、詞語或停頓、系統判定（建議修正／待確認／候選）與目前決定（刪除／縮短／保留）。「候選」是低信心項目，不計入贅詞統計。展開一列後可「試聽」或改決定。
4. 按「套用接受的修正並輸出」，完成後可在「原始／修正後」之間切換比對，並下載影片與報告。
5. 輸出後可按「評估修正版」：系統以原始影音相同的評分規則（原始分析的設定與當時的個人詞庫快照）重新分析實際輸出的檔案，列出原始分數、修正版分數與差值（P、L、贅詞次數、密度、長停頓）。評估在背景執行，期間可先下載。結果存在 `data/jobs/<工作>/evaluations/<輸出版本>.json`，重新整理或從歷史紀錄重開仍可查看；重新輸出會產生新版本，評估前顯示「尚未評估」。評估完成後 PDF 報告也會加入同一份修正前後分數。輸出摘要的「實際縮短」＝原長 − 新長；它會比「標記移除」少，因為每個剪接處會插入幾格過渡（`transition_seconds`）。「你刪除的贅詞數」與「修正版重新偵測的贅詞次數」分開列出。P 低於 0 會截成 0，報告會列出贅詞與停頓各扣幾分。

### 命令列

```powershell
# 分析並以預設決定直接輸出，同時產生「直接剪」對照版（主觀評估用）
.venv\Scripts\python.exe -m fillerfix analyze 影片.mp4 --user 王老師 --render --baseline

# 指定使用場景（teach 授課影片／interview 求職面試／speech 演講簡報，預設 speech）
.venv\Scripts\python.exe -m fillerfix analyze 影片.mp4 --user 王老師 --usecase teach

# 同類型影片的 Q 分數統計（平均、中位數、標準差；只用資料庫裡實際分析過的任務，沒有資料時顯示 n = 0）
.venv\Scripts\python.exe -m fillerfix stats --usecase teach

# 與人工標註比對（精確率、召回率、F1）
.venv\Scripts\python.exe -m fillerfix evaluate --pred data\jobs\<工作>\analysis.json --ref 標註.json

# 兩位標註者的一致性
.venv\Scripts\python.exe -m fillerfix kappa 標註A.json 標註B.json --duration 60

# 查看或加入個人慣用語
.venv\Scripts\python.exe -m fillerfix profile 王老師 --add 對不對
```

### 執行測試

```powershell
.venv\Scripts\python.exe -m pytest -q
```

## 系統架構

| 層 | 模組 | 檔案 |
| --- | --- | --- |
| 預處理 | FFmpeg 影音分離、16 kHz 歸一化、MediaPipe 唇部關鍵點 | `media.py`、`lips.py` |
| 診斷 | Whisper 字詞級時間戳、能量式 VAD 停頓、詞庫比對＋聲學補抓、語意消歧、V1 情境式綜合評分（Q） | `asr.py`、`vad.py`、`fillers.py`、`semantic.py`、`scoring.py`、`config.py`（評分參數） |
| 修正 | 噪音指紋→舒適噪音→交叉淡化；唇型挑剪接幀；溶接／光流過渡 | `repair_audio.py`、`repair_video.py` |
| 人機協作 | 信心度三級分流、網頁審核介面、個人慣用語檔案（SQLite）、操作紀錄 | `server.py`、`static/`、`profile.py`、`usability.py` |
| 串接 | 分析與輸出流程、背景工作 | `pipeline.py`、`jobs.py`、`cli.py` |
| 報告與評估 | PDF 報告、P/R/F1、Cohen's κ | `report.py`、`evaluate.py` |

詳細設計見 [docs/設計說明.md](docs/設計說明.md)，資料標註見 [docs/標註規範.md](docs/標註規範.md)，實驗流程見 [docs/評估實驗流程.md](docs/評估實驗流程.md)。

## 已知限制

- Whisper 傾向省略「呃、嗯」。系統用提示文字引導保留，並以聲學路線補抓 ASR 沒轉出的填充音；補抓到的項目會標成「需人工確認」。
- 中文時間戳由字詞時間平均分配到每個字，詞彙型贅詞的邊界可能有 ±0.1 秒誤差；剪接點會自動吸附到附近最安靜的位置。
- 影像修復只在剪接處產生 3 格過渡，沒有重新生成口型（Wav2Lip 列為延伸功能，未實作）。側臉角度過大時唇部偵測會失效，系統會改用預設同步分數。
- RoBERTa 語意消歧為選用功能，需另外安裝 `torch` 與 `transformers` 並加上 `--semantic-model`。
