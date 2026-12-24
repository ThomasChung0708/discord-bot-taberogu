繁體中文 | [日本語](README.ja.md)

# Discord 餐廳記憶 Bot

這是一個 Discord 餐廳記憶與推薦系統，用來把大家在頻道裡貼的餐廳照片、食べログ網址、Google Maps 連結與聊天評價整理成可查詢、可篩選、可互動推薦的 SQLite 餐廳資料庫與公開網頁。

## 功能

- 對指定訊息按右鍵或長按，選「應用程式」→「保存餐廳資訊」：只讀取那一則訊息，判斷餐廳名稱、分類、地區、大家的評論；若該訊息是回覆別人的訊息，也會一併讀取原訊息。
- 只要能找到餐廳名稱或食べログ資訊，就會存進 SQLite，並自動嘗試擷取價格、經緯度座標與結構化營業時間；評論可以之後手動追加。
- 對指定評論按右鍵或長按，選「應用程式」→「保存為餐廳評論」：選擇餐廳後，直接把那一則訊息追加成評論。
- `/add_comment`：指定餐廳與開始/結束訊息連結，把那段 Discord 原文追加成餐廳評論。
- `/edit_restaurant`：用餐廳 ID 編輯店名、分類、地區、連結、評論、關鍵字。
- `/delete_restaurant`：用餐廳 ID 刪除錯誤餐廳，必須把 `confirm` 設成 `True` 才會刪除。
- `/mark_visited`：標記餐廳為 `visited`（已吃過／踩點）或 `wishlist`（想去／口袋名單）。
- `/patrol_tabelog`：低頻巡檢食べログ營業狀態（閉店／搬遷／暫停刊登），並順便補齊缺漏座標與結構化營業時間。
- `/backup_db`：把目前 VM 上的餐廳資料庫備份成 SQLite 檔案傳回 Discord。
- `/enrich_prices`：從既有食べログ網址慢慢補抓午餐/晚餐價格。
- `/find_restaurant 拉麵`：用關鍵字查詢，出現餐廳選單；選餐廳後顯示食べログ網址、Google Maps 連結、公開地圖 `/map?shop=ID` 與當時 Discord 評論。
- `@bot` 免觸發詞自然語言餐飲問答與推薦（單店問答、多店比較、收藏與推薦人統計、日本車站／地標距離與步行分鐘數篩選、互動按鈕）；單純輸入店名或關鍵字時仍走傳統嵌入卡片搜尋，不觸發 AI 呼叫。
- `/recommend`（含 `/recommend_restaurant`、`/recommed`）與 `/reset`：從已收藏資料庫推薦餐廳，或清除你在目前頻道的推薦上下文。
- `/export_map_csv`：匯出 CSV，可匯入 Google My Maps 或 Google Sheets。
- `/list_restaurants`：列出目前已儲存的餐廳與 ID。
- 如果訊息裡是 Google Maps 連結，bot 會嘗試從網址解析店名，再反查食べログ店家網址。
- `@bot 網頁`、`/web`、`/map`：顯示公開餐廳網頁與互動地圖網址。

## 自然語言餐飲問答、距離篩選與互動按鈕

在允許頻道中直接 `@bot` 提問即可使用餐飲問答與推薦（無需固定觸發詞），所有回覆皆以資料庫已記錄的事實為準：

- **零 AI 單純搜尋**：只輸入店名或單純關鍵字時，直接回傳傳統餐廳嵌入卡片與選單，不呼叫 OpenAI。
- **單店問答**：點名單一已收藏店家詢問朋友評論、預算、營業時間（依 `Asia/Tokyo` 判斷現在是否營業或週日有無營業）、推薦人、到訪狀態或食べログ營業狀態。
- **多店比較**：同時點名 2–4 間已收藏店家（或指定地區／料理條件進行比較），並列整理已記錄的事實與連結。
- **收藏與推薦人統計**：詢問目前已收藏幾間、某位朋友推薦過哪些店，或依 `wishlist`（口袋名單）／`visited`（已吃過）／閉店等狀態統計與列舉。
- **日本車站／地標距離與步行時間篩選**：離線優先內建日本主要車站與地標座標（東京、新宿、澀谷、池袋、秋葉原、東京巨蛋、晴空塔、梅田、京都、博多等），支援「附近」「走路 10 分鐘內」「500m 以內」「最近 3 間」等條件，自動排序並顯示距離與預估步行分鐘數，同時附上 `/map?shop=ID` 地圖深連結；未收錄地標再視設定進行地理編碼查詢。
- **互動推薦操作按鈕**：推薦結果下方附上三個按鈕（依提問語言自動切換中／日文）：
  - `🔄 換一批`：不重複輪換下一批候選店家。
  - `🎲 幫我抽一間`：從目前候選名單中隨機抽出一間。
  - `✅ 就吃這間`：選擇店家並開啟表單彈窗（Modal），一鍵標記為 `visited`（已吃過）並追加簡短心得。
- **單次呼叫意圖快路徑（Intent Fast-Path）**：對獨立且條件完整的推薦請求（地區、料理、預算、場景、營業時段、到訪狀態或鄰近地標皆可由本地規則完全解析），系統會確定性地跳過 AI 意圖推論步驟，將標準推薦收斂為單次 OpenAI 呼叫以降低延遲與成本。

## 設定

1. 複製 `.env.example` 成 `.env`
2. 填入：

```env
DISCORD_TOKEN=你的 Discord bot token
OPENAI_API_KEY=你的 OpenAI API key
OPENAI_MODEL=gpt-6-luna
OPENAI_REASONING_EFFORT=low
DB_PATH=restaurants.sqlite3
GOOGLE_SHEETS_ID=你的 Google Sheet ID
GOOGLE_SERVICE_ACCOUNT_FILE=service-account.json
GOOGLE_SHEETS_WORKSHEET=restaurants
GOOGLE_MY_MAPS_URL=你的 Google My Maps 分享網址
GOOGLE_MAPS_API_KEY=
GOOGLE_MAPS_SERVER_API_KEY=
ADMIN_PASSWORD=管理後台密碼
SESSION_SECRET=自行產生並保存的隨機金鑰
PUBLIC_WEB_URL=https://discord-bottaberogudb.org/
PUBLIC_MAP_URL=https://discord-bottaberogudb.org/map
AUTO_SAVE_RESTAURANT_LINKS=true
ALLOWED_TEXT_CHANNEL_NAMES=食べログ
ALLOWED_TEXT_CHANNEL_IDS=
BACKUP_OFFSITE_DIR=
PATROL_LIMIT=8
PATROL_DELAY_SECONDS=1.5
PATROL_NOTIFY_CHANNEL_ID=
PATROL_DISCORD_WEBHOOK_URL=
INGEST_API_KEYS=
INGEST_RATE_LIMIT_PER_MINUTE=30
INGEST_NOTIFY_CHANNEL_ID=
INGEST_API_SKIP_BOT_IDS=
```

預設模型為 `gpt-6-luna`，繼續使用 Chat Completions。`OPENAI_REASONING_EFFORT` 未設定、留白或無效時，預設使用 `low`；無效值會記錄警告，但不輸出原值。可選 `none`、`low`、`medium`、`high`、`xhigh`、`max`，`none` 仍可明確指定。使用推理時會省略 temperature；模型拒絕選用參數時，保留逐項移除、重試與每模型快取機制。輸出額度包含推理 token，若出現空回覆請增加 `max_completion_tokens`。上線前請以代表性請求評估品質、延遲與成本。

`ALLOWED_TEXT_CHANNEL_NAMES` 會限制 bot 只在指定文字頻道讀取一般訊息、記憶聊天、自動保存餐廳，以及右鍵保存餐廳/評論。預設只在 `#食べログ` 生效。若想用頻道 ID 控制，可以填 `ALLOWED_TEXT_CHANNEL_IDS`，多個值用逗號分隔。

選用地圖與排程設定：
- `GOOGLE_MAPS_API_KEY`：啟用 `/map` 的原生 Google Maps JavaScript API；留空或載入失敗時自動退回內建紙本風格互動地圖。
- `GOOGLE_MAPS_SERVER_API_KEY`：伺服器端透過官方 Google Places Essentials（`places.location`）與 Geocoding API 補齊缺漏經緯度座標。
- `PATROL_LIMIT`（預設 `8`）、`PATROL_DELAY_SECONDS`（預設 `1.5`）、`PATROL_NOTIFY_CHANNEL_ID`、`PATROL_DISCORD_WEBHOOK_URL`：供選用定時巡檢腳本 `patrol_runner.py` 與 `discord-tabelog-patrol.timer` 使用。
- `INGEST_API_KEYS`、`INGEST_RATE_LIMIT_PER_MINUTE`（預設 `30`）、`INGEST_NOTIFY_CHANNEL_ID`、`INGEST_API_SKIP_BOT_IDS`：供合作夥伴零 OpenAI REST 寫入端點 `POST /api/v1/ingest/restaurants` 與雙重保存防護使用；未設定 `INGEST_API_KEYS` 時端點預設回傳 `503`。

3. 安裝套件：

```bash
pip install -r requirements.txt
```

4. 啟動：

```bash
python bot.py
```

## Discord 權限

Discord Developer Portal 裡需要開：

- Message Content Intent
- bot 權限：Read Message History、Send Messages、Use Slash Commands、Embed Links

`/edit_restaurant`、`/delete_restaurant`、`/sync_google_sheet`、`/backup_db` 僅能在伺服器內使用，執行者必須有「管理伺服器」（Manage Server / `manage_guild`）或「管理員」權限。除了 Discord 的預設指令權限外，程式也會在執行時檢查。餐廳指令仍受 `ALLOWED_TEXT_CHANNEL_NAMES` / `ALLOWED_TEXT_CHANNEL_IDS` 的頻道限制。

## 手動追加評論

1. 對開始訊息按右鍵，選「複製訊息連結」。
2. 對結束訊息按右鍵，選「複製訊息連結」。
3. 在 Discord 輸入：

```text
/add_comment restaurant:餐廳ID或關鍵字 start_message:開始訊息連結 end_message:結束訊息連結
```

如果關鍵字找到多間餐廳，bot 會列出餐廳 ID。下一次把 `restaurant` 改成那個 ID 即可。

## 編輯與刪除餐廳

編輯餐廳時，只需要填想修改的欄位，留空的欄位會保持原本資料。

```text
/edit_restaurant restaurant_id:1 area:秋葉原 category:燒肉
```

刪除餐廳時，為了避免手滑，必須把 `confirm` 設成 `True`：

```text
/delete_restaurant restaurant_id:1 confirm:True
```

## 探店狀態與營業時間篩選

每間餐廳都支援兩種造訪狀態：`wishlist`（想去／口袋名單）與 `visited`（已吃過）。可在 Discord 使用：

```text
/mark_visited restaurant_id:1 status:visited
```

也可以在推薦回覆中按「✅ 就吃這間」按鈕直接標記 `visited` 並附上心得，或在管理後台切換狀態。

系統保存或補抓營業時間時，會自動解析成結構化時段資料，並以 `Asia/Tokyo` 時區判斷「現在營業中」與「週日有開」，供公開網頁篩選與 Discord 問答使用。

## 食べログ狀態巡檢與定時排程

若想檢查已收藏店家在食べログ是否閉店、搬遷或暫停刊登，同時補齊缺漏的座標與結構化營業時間，可在 Discord 執行低頻巡檢（範圍 1–15，預設 5）：

```text
/patrol_tabelog limit:5
```

管理後台亦提供對應的狀態巡檢按鈕。若需要在 GCP VM 上定期低頻巡檢並通知異常變動，可選用 `patrol_runner.py` 搭配 systemd 單元 `discord-tabelog-patrol.service` 與 `discord-tabelog-patrol.timer`，並於 `.env` 設定 `PATROL_LIMIT`、`PATROL_DELAY_SECONDS` 以及選用的 `PATROL_NOTIFY_CHANNEL_ID` 或 `PATROL_DISCORD_WEBHOOK_URL`。安裝與啟用步驟見 [GCP VM 部署手冊](deploy/README_GCP_VM.md)。

## 備份資料庫

VM 上的 `restaurants.sqlite3` 是 bot 真正在使用的主資料庫。可以定期在 Discord 執行：

```text
/backup_db
```

bot 會把目前資料庫備份成 `.sqlite3` 檔案傳給執行指令的人。建議重要更新後下載保存一份。

## 補抓食べログ價格

如果餐廳已經有食べログ網址，可以慢慢把午餐/晚餐價格補進 DB：

```text
/enrich_prices limit:5
```

建議一次補 5 間左右，避免一次對食べログ發太多請求。之後保存新餐廳時，如果有食べログ網址，bot 也會嘗試自動抓價格。

## 補抓食べログ營業時間

如果餐廳已經有食べログ網址，可以在管理後台按「補抓營業時間」慢慢把營業時間與結構化時段補進 DB，以支援 `Asia/Tokyo` 的「現在營業中」與「週日有開」篩選。

建議一次補 5 間左右。食べログ頁面可能改版或擋請求，所以抓不到時不會覆蓋既有資料，可以之後再試或從管理後台手動填入。

## Google Maps 反查食べログ

保存餐廳資訊時，如果訊息裡沒有食べログ連結、但有 Google Maps 連結，bot 會嘗試：

1. 從 Google Maps URL 解析店名。
2. 用店名與地區搜尋食べログ。
3. 找到像店家頁的結果後，存入 `tabelog_url`。

這不是 Google 或食べログ官方 API，所以可能會有找不到或找到錯誤候選的情況。找不到時仍會保存餐廳基本資料，之後可以用 `/edit_restaurant` 或管理後台補上正確食べログ網址。

## 關於共享地圖

`/map` 支援互動地圖、店家索引、探店狀態篩選、依距離排序與 `/map?shop=ID` 單店深連結：

- 若在 `.env` 設定選用的 `GOOGLE_MAPS_API_KEY`，`/map` 會啟用原生 Google Maps JavaScript API 渲染地圖與標記；若未設定或載入失敗，會自動退回內建紙本風格互動地圖。
- 若在 `.env` 設定選用的 `GOOGLE_MAPS_SERVER_API_KEY`，於保存店家、巡檢或後台補抓座標時，會透過官方 Google Places Essentials（`places.location`）與 Geocoding API 補齊缺漏經緯度。
- 目前每筆資料也會自動產生 Google Maps 搜尋連結，並可用 `/export_map_csv` 匯出 CSV 或透過 Google Sheets 同步給 Google My Maps 使用。

## Google Sheets 同步

建議用 Google Sheets 當 My Maps 的資料來源。bot 收到 `/sync_google_sheet` 後會把目前 SQLite 裡的餐廳整張同步到 Sheet。

1. 在 Google Cloud 建立 service account，下載 JSON 金鑰。
2. 把 JSON 放到專案資料夾，例如 `service-account.json`。
3. 建立一張 Google Sheet，複製網址中的 Sheet ID。
4. 把 service account 的 email 加到那張 Google Sheet 的共用名單，權限設為編輯者。
5. 在 `.env` 填入：

```env
GOOGLE_SHEETS_ID=你的 Google Sheet ID
GOOGLE_SERVICE_ACCOUNT_FILE=service-account.json
GOOGLE_SHEETS_WORKSHEET=restaurants
```

6. Discord 輸入 `/sync_google_sheet`。
7. 到 Google My Maps 匯入該 Google Sheet，選 `name`、`area` 或 `google_maps_url` 作為定位資料。

## 合作夥伴餐廳寫入 API

`admin_app.py` 提供零 OpenAI 呼叫的合作夥伴寫入端點 `POST /api/v1/ingest/restaurants`，讓可信任的外部工具（例如 `奶辰吃拉麵` 或個人自動化腳本）直接將結構化餐廳資料寫入 SQLite，並透過 Google Places 補齊缺漏資訊與本機快取圖片：

- **獨立 Bearer Token 驗證**：在 `.env` 設定 `INGEST_API_KEYS`（格式 `<合作夥伴名稱>:<密鑰>`，多組以逗號分隔），與 `/admin` cookie 驗證完全隔離；未設定時回傳 `503`，缺少或錯誤 token 回傳 `401`。
- **滑動視窗限流**：由 `INGEST_RATE_LIMIT_PER_MINUTE`（預設 `30`）依合作夥伴與來源 IP 限流，超額回傳 `429`。
- **預設靜默入庫與可選 Discord 通知**：`notify_discord` 預設為 `false`（不發 Discord 訊息）；設為 `true` 時以無提及 Embed 發送到允許的頻道（`discord_channel_id` → `INGEST_NOTIFY_CHANNEL_ID` → 允許頻道名單）。
- **多鍵冪等與防重複寫入**：依 `tabelog_url` → `google_place_id` → 正規化 `instagram_url` → `(name, area)` 收斂同一店家、不重複追加評論，並可在 `.env` 設定 `INGEST_API_SKIP_BOT_IDS` 讓 `bot.py` 自動保存跳過已改走 API 的外部機器人（右鍵「保存餐廳資訊」仍可使用）。
- **OpenAPI 3.1 規格與互動文件**：提供僅收錄合作夥伴寫入端點的公開規格 `https://discord-bottaberogudb.org/api/v1/openapi.json`、Swagger UI 互動文件 `https://discord-bottaberogudb.org/api/v1/docs`，以及版本庫內建規格檔 [`docs/openapi.partner-ingest.json`](docs/openapi.partner-ingest.json)（不含任何 `/admin` 或管理路由；全站 `/docs`、`/redoc`、`/openapi.json` 仍維持停用）。

完整欄位規格、冪等規則與 `curl`／Python／Node 範例請參閱 [合作夥伴餐廳寫入 API 規格書](docs/PARTNER_INGEST_API.md)。

## 管理後台

`admin_app.py` 會讀取同一份 `restaurants.sqlite3`，並提供公開與管理入口：

- `/`：公開只讀頁，朋友可以查看、搜尋與篩選餐廳，但不能修改資料。
- `/map`：公開互動地圖頁，支援關鍵字、地區、分類、探店狀態篩選與 `/map?shop=ID` 定位。
- `/admin`：管理後台，需要 `ADMIN_PASSWORD` 才能編輯、刪除、匯入、同步與巡檢。

### 公開網頁與分享連結參數

公開首頁 `/` 支援直接分享特定店家或篩選條件的網址參數：

- `/?shop=ID`：直接開啟指定 ID 餐廳的筆記詳情視窗（`/map?shop=ID` 則會於地圖定位並展開該店資訊）。
- 篩選分享參數：`q`（關鍵字）、`area`（地區）、`category`（分類）、`visit`（`wishlist` 或 `visited`）、`open_now=1`（`Asia/Tokyo` 現在營業中）、`open_sunday=1`（週日有開），可自由組合，例如 `/?area=新宿&visit=wishlist&open_now=1` 或 `/?q=拉麵&category=拉麵&open_sunday=1`。

公開清單與地圖不提供後台連結，管理者請自行開啟 `/admin`。未登入時只會收到登入頁，登入成功後才提供完整編輯介面。密碼不儲存在瀏覽器；後台改用有效期 12 小時的 HMAC-SHA256 簽章 cookie（`HttpOnly`、`SameSite=Strict`），並提供「登出」按鈕。HTTPS（含本機反向代理的 `X-Forwarded-Proto: https`）會設定 `Secure`。舊的 `X-Admin-Password` header 已不支援。

正式環境請設定固定且保密的 `SESSION_SECRET`，例如執行 `python -c "import secrets; print(secrets.token_hex(32))"` 產生。未設定時會警告並為每個程序產生暫時金鑰，重啟後登入失效；多個 worker 必須共用同一個金鑰。登出會立即清除瀏覽器 cookie；輪替 `SESSION_SECRET` 或 `ADMIN_PASSWORD` 會使所有先前簽發的 session cookie 失效。

登入失敗達 5 次會鎖定該 IP 15 分鐘；成功登入會清除該 IP 的失敗紀錄。只有來自本機反向代理的 `X-Forwarded-For` 才會用最後一個位址判定 IP。失敗紀錄保存在各程序記憶體；目前的單一 worker 部署適用，多 worker 部署應另設共用限流。全站預設 API 文件路由 `/docs`、`/redoc`、`/openapi.json` 已停用（僅另外對外提供專屬於合作夥伴寫入端點的 `/api/v1/openapi.json` 與 `/api/v1/docs`，不包含任何管理路由）。公開 API 不回傳 Discord 來源頻道、來源訊息或建立者欄位；推薦者仍公開顯示。

可以做的事：

- 查看與搜尋所有餐廳，用地區、分類、探店狀態、「現在營業中」與「週日有開」篩選
- 編輯店名、分類、地區、探店狀態、連結、關鍵字、評論、午餐/晚餐價格與營業時間
- 執行價格補抓、營業時間補抓與食べログ營業狀態／座標巡檢
- 刪除錯誤餐廳、追加評論與上傳店家照片
- 從 Google Sheet 匯入餐廳到 SQLite，或將 SQLite 同步到 Google Sheet

本機啟動：

Windows 可以直接雙擊：

```text
start_admin.bat
```

它會開啟後台服務並自動打開瀏覽器。使用後台時請保持那個黑色視窗開著，關掉視窗後後台就會停止。

或手動輸入：

```bash
uvicorn admin_app:app --host 127.0.0.1 --port 8000
```

然後打開：

```text
http://127.0.0.1:8000/admin
```

公開只讀頁：

```text
http://127.0.0.1:8000
```

VM 正式部署必須透過 Caddy 提供 HTTPS，admin service 維持監聽 `127.0.0.1:8000`，不要對外開放 TCP 8000。朋友使用 https://discord-bottaberogudb.org/ 與 https://discord-bottaberogudb.org/map；管理者使用 https://discord-bottaberogudb.org/admin。以上本機網址僅供開發測試。

新 VM 的完整復原步驟見 [GCP VM 部署手冊](deploy/README_GCP_VM.md)，包含固定 IP、Cloudflare DNS、swap、Windows 資料搬移、systemd（含選用的 `discord-tabelog-patrol.timer`）與 Caddy。**只做 git clone 不會還原 `.env`、`service-account.json`、`restaurants.sqlite3`、`uploads/`**，必須另行搬回這些資料。更新時執行 git pull 後，必須重新啟動 `discord-tabelog-bot` 與 `discord-tabelog-admin`，讓分離的模板與靜態資源一起更新；不要覆寫上述非 git 資料。

注意同步方向：

- 「從 Google Sheet 匯入」：Google Sheet → SQLite，適合你在 Sheet 手動新增很多資料後使用。
- 「DB 同步到 Sheet」：SQLite → Google Sheet，會用目前資料庫內容覆蓋 Sheet。
