# 合作夥伴餐廳寫入 API 規格書（Partner Ingest API）

這份文件提供給可信任的外部整合夥伴（例如 `奶辰吃拉麵` 或自動化腳本）使用。透過單一 REST 端點直接寫入結構化餐廳資料，全程 **零 OpenAI 呼叫**，預設靜默寫入資料庫，並自動處理地區正規化、Google Places 補齊、圖片本機快取與多鍵去重。

## 端點與驗證

- **Endpoint**: `POST https://discord-bottaberogudb.org/api/v1/ingest/restaurants`
- **Live OpenAPI 3.1 JSON**: `https://discord-bottaberogudb.org/api/v1/openapi.json`（公開免驗證、附 `Access-Control-Allow-Origin: *`，僅收錄此合作夥伴寫入端點，不包含任何管理後台路由）
- **Live Swagger UI 互動文件**: `https://discord-bottaberogudb.org/api/v1/docs`（可直接查看欄位範例並貼上 Bearer Token 進行測試；全站預設 `/docs`、`/redoc`、`/openapi.json` 維持停用回傳 `404`）
- **版本庫內建 OpenAPI 規格檔**: [`docs/openapi.partner-ingest.json`](openapi.partner-ingest.json)（由 Pydantic 模型單一來源自動產生，可供 Swagger Editor、Postman、Scalar 或 SDK codegen 直接匯入）
- **Content-Type**: `application/json`
- **Authentication**: `Authorization: Bearer <your_partner_token>`
  - 金鑰由伺服器 `.env` 的 `INGEST_API_KEYS` 管理（格式 `<合作夥伴名稱>:<密鑰>`，以常數時間比對）。
  - 此驗證與管理後台 `/admin` 的 session cookie 完全獨立；請勿將 token 寫入公開程式庫或前端網頁。
  - 若省略 `recommended_by`，系統會自動填入該 token 對應的 `<合作夥伴名稱>`（例如 `奶辰吃拉麵`）。
- **Rate Limit**: 預設每分鐘 `30` 次（依合作夥伴與來源 IP 各自計算，伺服器可由 `INGEST_RATE_LIMIT_PER_MINUTE` 調整）。超額時回傳 `429 Too Many Requests` 與 `Retry-After` 標頭。

## 請求欄位規格（JSON Body）

| 欄位 | 型別 | 必填 | 預設值／正規化行為 | 範例 |
| --- | --- | --- | --- | --- |
| `name` | `string` | 是 | 去除前後空白，最長 200 字元 | `"麺屋 測試"` |
| `area` | `string` | 否 | 支援車站＋步行分鐘正規化（如 `五反田駅徒歩4分` → `五反田`）；省略時可改傳 `nearest_station` 或 `station` | `"五反田駅徒歩4分"` |
| `nearest_station` / `station` | `string` | 否 | `area` 省略時的別名，套用相同地區正規化 | `"池尻大橋駅徒歩5分"` |
| `category` | `string` | 否 | 預設 `"未分類"`，會自動正規化為站內標準分類（如 `拉麵` → `ラーメン`） | `"拉麵"` |
| `visit_status` | `"wishlist" \| "visited"` | 否 | 有提供 `visited_at` 時預設 `"visited"`，否則預設 `"wishlist"` | `"visited"` |
| `visited_at` | `string` | 否 | 接受 `YYYY-MM-DD`、`YYYY.MM.DD`、`YYYY/MM/DD`，正規化為 `YYYY-MM-DD` | `"2026-10-01"` |
| `dish` | `string` | 否 | 點餐品項，會自動整理進評論（若 `comment` 已包含相同文字則不重複） | `"こってり 特別套餐"` |
| `price_jpy` | `int \| string` | 否 | 接受整數（`1630`）或金額字串（`"¥1630"`），整理進評論（若 `comment` 已包含該金額則不重複） | `1630` |
| `comment` | `string` | 否 | 實吃心得或備註（最長 4000 字元） | `"湯頭濃郁，背脂很香"` |
| `instagram_url` | `string` (HTTPS) | 否 | 僅接受 Instagram 貼文／Reels／TV 網址，正規化為 `https://www.instagram.com/p/<code>/` 或 `/reel/<code>/` | `"https://www.instagram.com/p/DhAcncwjz4M/"` |
| `tabelog_url` | `string` (HTTPS) | 否 | 僅接受食べログ餐廳頁網址，自動移除 query 與行動版網域前綴 | `"https://tabelog.com/tokyo/A1316/A131603/13000001/"` |
| `google_place_id` | `string` | 否 | Google Place ID（`ChIJ...`）；若未提供 `google_maps_url` 且 Places API 未回傳 URI，會自動合成標準 `query_place_id` 連結 | `"ChIJU_vi2Wv1GGARCLKhgOQhHkM"` |
| `google_maps_url` | `string` (HTTPS) | 否 | 有效的 HTTPS Google Maps 連結；若內含座標會自動解析 | `"https://www.google.com/maps/search/?api=1&query=..."` |
| `latitude` / `longitude` | `float` | 否 | 必須同時提供；範圍 `-90..90` 與 `-180..180`。明填值優先於 Places API 補齊 | `35.6264`, `139.7234` |
| `lunch_budget_text` | `string` | 否 | 午餐預算文字（自動解析區間） | `"￥1,000～￥1,999"` |
| `dinner_budget_text` | `string` | 否 | 晚餐預算文字（自動解析區間） | `"￥1,000～￥1,999"` |
| `business_hours_text` | `string` | 否 | 營業時間文字，自動解析為結構化時段供「現在營業中／週日有開」篩選 | `"11:00 - 21:00"` |
| `image_url` | `string` (HTTPS) | 否 | 系統會透過白名單網域安全下載並快取至本機（5 MB 上限、magic-bytes 檢查）。下載失敗不會中斷入庫，僅寫入 `warnings` | `"https://storage.googleapis.com/.../ramen.jpg"` |
| `tags` / `keywords` | `string[]` | 否 | 標籤陣列，更新時會與既有標籤合併去重 | `["豚骨", "背脂"]` |
| `recommended_by` | `string` | 否 | 預設為驗證通過的合作夥伴名稱 | `"奶辰吃拉麵"` |
| `notify_discord` | `boolean` | 否 | **預設 `false`（靜默入庫，不發送 Discord 訊息）**；設為 `true` 才發送無提及 Embed 卡片 | `false` |
| `discord_channel_id` | `int \| string` | 否 | 僅在 `notify_discord: true` 時生效；必須位於伺服器允許的頻道名單內，否則回傳 `403` | `"123456789012345678"` |

## 冪等性、多鍵比對與防重複規則

系統在寫入前會依以下優先順序比對既有餐廳，**可安全重試相同請求**：

1. **正規化 `tabelog_url` 完全相同**（有提供時）。
2. **`google_place_id` 相同**（同時比對儲存的 Place ID 與既有 `google_maps_url` 中的 `query_place_id`／`place_id`）。
3. **正規化 `instagram_url` 已存在於既有評論中**（`Instagram: https://www.instagram.com/...`）。
4. **正規化 `(name, area)` 相同**（當任一方尚未填寫 `tabelog_url` 時）。

收斂行為：

- **全新店家**：建立資料並回傳 `HTTP 201 Created`，`action: "created"`。
- **重複送出同一篇貼文／相同內容**：若同一正規化 `instagram_url`（或無 IG URL 時相同評論文字）已存在，**不會重複追加評論**；僅補齊新提供的缺漏欄位（座標、營業時間、預算、本機圖片，或將 `visit_status` 升級為 `visited`）。若完全無異動回傳 `HTTP 200 OK`、`action: "unchanged"`；若有補齊欄位則回傳 `HTTP 200 OK`、`action: "updated"`。
- **同店二訪（新評論或新 IG 貼文）**：保留單一餐廳列、升級 `visit_status`、合併標籤並追加一次新評論，回傳 `HTTP 200 OK`、`action: "updated"`。
- **雙重保存防護**：若合作夥伴的 Discord Bot 同時仍在頻道貼卡片，系統仍可透過 `google_place_id` 與正規化 `instagram_url` 去重；正式切換完成後，管理員可在 `.env` 設定 `INGEST_API_SKIP_BOT_IDS=<bot_user_id>` 讓 Discord 自動保存直接略過該 Bot 訊息。

## 回應格式與狀態碼

成功回應（`201 Created` 或 `200 OK`）：

```json
{
  "ok": true,
  "action": "created",
  "restaurant_id": 65,
  "detail_url": "https://discord-bottaberogudb.org/?shop=65",
  "map_url": "https://discord-bottaberogudb.org/map?shop=65",
  "discord_notified": false,
  "warnings": [],
  "restaurant": {
    "id": 65,
    "name": "平太周 味庵",
    "category": "ラーメン",
    "area": "五反田",
    "visit_status": "visited",
    "recommended_by": "奶辰吃拉麵"
  }
}
```

常見 HTTP 狀態碼：

- `201 Created`：新建立一間餐廳。
- `200 OK`：命中既有餐廳並完成更新（`action: "updated"`）或無異動（`action: "unchanged"`）。
- `400 Bad Request`：JSON 語法錯誤。
- `401 Unauthorized`：缺少或無效的 `Authorization: Bearer` token。
- `403 Forbidden`：`notify_discord: true` 且指定的 `discord_channel_id` 不在允許頻道名單內。
- `422 Unprocessable Entity`：欄位格式或驗證錯誤（例如 `name` 為空、URL 非 HTTPS、經緯度只填其一）。
- `429 Too Many Requests`：超過每分鐘限流上限（可依 `Retry-After` 秒數後重試）。
- `503 Service Unavailable`：伺服器尚未設定 `INGEST_API_KEYS`，端點目前停用。

## 呼叫範例

### `curl`

```bash
curl -X POST "https://discord-bottaberogudb.org/api/v1/ingest/restaurants" \
  -H "Authorization: Bearer ${INGEST_API_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "平太周 味庵",
    "area": "五反田駅徒歩4分",
    "category": "拉麵",
    "visited_at": "2026-10-01",
    "dish": "こってり 特別套餐",
    "price_jpy": 1630,
    "comment": "背脂爆量但意外順口，蒜味超香。",
    "instagram_url": "https://www.instagram.com/p/DhAcncwjz4M/",
    "google_place_id": "ChIJU_vi2Wv1GGARCLKhgOQhHkM",
    "image_url": "https://storage.googleapis.com/ramening-media-prod/heitaishu.jpg",
    "tags": ["背脂", "濃厚"],
    "notify_discord": false
  }'
```

### Python (`requests`)

```python
import os
import requests

ENDPOINT = "https://discord-bottaberogudb.org/api/v1/ingest/restaurants"
TOKEN = os.environ["INGEST_API_TOKEN"]

payload = {
    "name": "平太周 味庵",
    "area": "五反田駅徒歩4分",
    "category": "拉麵",
    "visited_at": "2026-10-01",
    "dish": "こってり 特別套餐",
    "price_jpy": 1630,
    "comment": "背脂爆量但意外順口，蒜味超香。",
    "instagram_url": "https://www.instagram.com/p/DhAcncwjz4M/",
    "google_place_id": "ChIJU_vi2Wv1GGARCLKhgOQhHkM",
    "image_url": "https://storage.googleapis.com/ramening-media-prod/heitaishu.jpg",
    "tags": ["背脂", "濃厚"],
    "notify_discord": False,
}

resp = requests.post(
    ENDPOINT,
    headers={"Authorization": f"Bearer {TOKEN}"},
    json=payload,
    timeout=15,
)
resp.raise_for_status()
data = resp.json()
print(data["action"], data["restaurant_id"], data["detail_url"], data["warnings"])
```

### Node.js (`fetch`)

```js
const endpoint = "https://discord-bottaberogudb.org/api/v1/ingest/restaurants";
const token = process.env.INGEST_API_TOKEN;

const payload = {
  name: "平太周 味庵",
  area: "五反田駅徒歩4分",
  category: "拉麵",
  visited_at: "2026-10-01",
  dish: "こってり 特別套餐",
  price_jpy: 1630,
  comment: "背脂爆量但意外順口，蒜味超香。",
  instagram_url: "https://www.instagram.com/p/DhAcncwjz4M/",
  google_place_id: "ChIJU_vi2Wv1GGARCLKhgOQhHkM",
  image_url: "https://storage.googleapis.com/ramening-media-prod/heitaishu.jpg",
  tags: ["背脂", "濃厚"],
  notify_discord: false,
};

const res = await fetch(endpoint, {
  method: "POST",
  headers: {
    Authorization: `Bearer ${token}`,
    "Content-Type": "application/json",
  },
  body: JSON.stringify(payload),
});

if (!res.ok) {
  throw new Error(`Ingest failed (${res.status}): ${await res.text()}`);
}

const data = await res.json();
console.log(data.action, data.restaurant_id, data.map_url, data.warnings);
```
