# PDFconverter

網頁版 PDF 轉換器，支援 PDF 轉圖片、圖片與 PDF 排序合併、PDF 頁面保留與刪除。

## 本機啟動

```powershell
pip install -r requirements.txt
python app.py
```

開啟 `http://127.0.0.1:9013`。

## Docker Compose

```powershell
docker compose up -d --build
```

預設服務連接埠是 `9013`，資料會保存在 `./data/storage`。

## GHCR 部署建議

推上 GitHub 後，GitHub Actions 會建置並推送映像檔到 GHCR。
伺服器端可使用：

```bash
docker pull ghcr.io/<github-owner>/<repo-name>:latest
PDFCONVERTER_IMAGE=ghcr.io/<github-owner>/<repo-name>:latest docker compose -f docker-compose.prod.yml up -d
```

第一次使用 GHCR 私有映像檔時，需要先在伺服器執行 `docker login ghcr.io`。
# 上鎖 PDF 支援

所有功能皆支援需要開啟密碼的 PDF。遇到上鎖檔案才會顯示密碼視窗；不同檔案可使用不同密碼，錯誤時可重試，取消則停止處理。密碼不會寫入任務狀態或日誌。

第四個功能「上鎖、解鎖 PDF」支援批次處理。上鎖設定新的開啟密碼並使用 AES-256；解鎖輸出不需要密碼的 PDF。單份下載 PDF，多份下載 ZIP。下載保留期限沿用各功能選項。

開發新 PDF 功能時，依 `AGENTS.md` 套用 `.agents/skills/pdf-password-support/SKILL.md`。


### 圖片與 PDF 壓縮

「壓縮」頁面支援 JPG、PNG、HEIC／HEIF 與 PDF。品質滑桿停止調整 0.7 秒後，會在本站試壓縮，每個檔案同列顯示原始與預估大小。估算非保證，以實際下載大小為準；下載使用該次試壓縮結果，多檔打包成 ZIP。無法縮小時明確提示，原檔不覆蓋。

PNG 使用無損壓縮，滑桿不影響 PNG；HEIC／HEIF 轉為 JPG。PDF 保留文字與頁面結構，主要重新壓縮內嵌圖片，透明圖片略過。需要密碼時沿用既有密碼視窗；取消後可按「重新估算／重試」。加密來源輸出為解鎖副本，數位簽章可能失效。文件不送往外部服務，暫存與結果沿用既有自動清理流程，結果保留 72 小時。大型檔案試壓縮需等待，調整滑桿後會重新上傳試壓縮。


### 壓縮功能隔離驗證

新增 `tools/verify_compression.py`，自動產生真正的 HEIC／HEIF、多影格檔案、損壞檔案與約 100～150 MB 的 PNG／JPG／PDF。驗證上傳、試壓縮、下載位元組數、圖片解碼、PDF 文字與頁數，以及原檔 SHA-256 未變。所有測試資料均為程式產生，不使用個人文件。

有 Docker 的電腦可執行：

```powershell
docker compose -f docker-compose.verify.yml build
docker compose -f docker-compose.verify.yml run --rm compression-verification
```

驗證容器使用專案 Dockerfile 與既有固定版本套件，以 Gunicorn（2 workers、2 threads、300 秒逾時）透過容器內 HTTP 測試。容器停用外部網路、不公開連接埠、不掛載正式資料，報告輸出至 `data/docker-verification/compression-verification.json`。建置映像時仍需下載基底映像及相依套件；這些指令不會啟動正式服務。

無 Docker 時，可使用已安裝所需相依套件的 Python 執行 `python tools/verify_compression.py --in-process`。此模式經過相同 Flask 上傳、壓縮與下載路由，但不涵蓋真實 HTTP、Gunicorn 或 Linux 相依套件。不可把本機通過視為 Docker 已通過。

2026-12-26 本機驗證紀錄見 `outputs/compression-verification-20261226.md`。
