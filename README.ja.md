[繁體中文](README.md) | 日本語

# Discord レストラン記憶 Bot

チャンネルに投稿されたレストランの写真、食べログの URL、Google Maps のリンク、チャットでの感想を整理し、検索・絞り込み・インタラクティブな推薦ができる SQLite データベースと公開 Web ページにまとめる Discord bot です。

## 機能

- 対象のメッセージを右クリックまたは長押しし、「アプリ」→「保存餐廳資訊」（レストラン情報を保存）を選択します。そのメッセージだけを読み取り、店名、カテゴリ、エリア、みんなのコメントを抽出します。返信メッセージの場合は元のメッセージも併せて読み取ります。
- 店名または食べログの情報が見つかれば SQLite に保存し、価格・緯度経度・構造化営業時間の自動取得を試みます。コメントは後から手動で追加できます。
- 対象のコメントを右クリックまたは長押しし、「アプリ」→「保存為餐廳評論」（レストランのコメントとして保存）を選択します。レストランを選ぶと、そのメッセージをそのままコメントとして追加します。
- `/add_comment`：レストランと開始・終了メッセージのリンクを指定し、その範囲の Discord の原文をレストランのコメントとして追加します。
- `/edit_restaurant`：レストラン ID を指定して、店名、カテゴリ、エリア、リンク、コメント、キーワードを編集します。
- `/delete_restaurant`：レストラン ID を指定して、誤って登録されたレストランを削除します。削除するには `confirm` を `True` に設定する必要があります。
- `/mark_visited`：レストランの訪問ステータスを `visited`（訪問済み）または `wishlist`（行きたい）に更新します。
- `/patrol_tabelog`：食べログの営業状態（閉店・移転・掲載保留）を低頻度で巡回し、不足している緯度経度と構造化営業時間も併せて補完します。
- `/backup_db`：現在 VM 上にあるレストランデータベースを SQLite ファイルにバックアップし、Discord に送信します。
- `/enrich_prices`：登録済みの食べログの URL から、ランチ・ディナーの価格を少しずつ取得して補完します。
- `/find_restaurant 拉麵`：キーワードで検索するとレストランの選択メニューが表示され、食べログの URL、Google Maps のリンク、公開地図リンク `/map?shop=ID`、当時の Discord コメントを確認できます。
- `@bot` によるトリガー語不要の自然言語グルメ Q&A と推薦（単一店舗の口コミ・営業時間・推薦者照会、複数店舗の比較、登録件数・推薦者別の集計、日本の駅・ランドマーク距離および徒歩分数フィルター、インタラクティブボタン）。店名やキーワードのみの入力は従来どおり AI を呼ばずに検索 Embed で応答します。
- `/recommend`（`/recommend_restaurant`、`/recommed` を含む）および `/reset`：保存済みデータベースから条件に合うお店を推薦し、`/reset` で現在チャンネルの推薦コンテキストをリセットします。
- `/export_map_csv`：Google My Maps や Google Sheets にインポートできる CSV をエクスポートします。
- `/list_restaurants`：現在保存されているレストランと ID を一覧表示します。
- メッセージに Google Maps のリンクがある場合、bot は URL から店名の解析を試み、その店名から食べログの店舗 URL を検索します。
- `@bot 網頁`、`/web`、`/map`：公開レストランページおよびインタラクティブ地図ページの URL を表示します。

## 自然言語グルメ Q&A・距離検索・インタラクティブボタン

許可されたチャンネルで `@bot` にそのまま話しかけるだけで、固定のトリガー語なしにグルメ Q&A と推薦を利用できます。回答はすべてデータベースに記録された事実のみに基づきます。

- **AI 呼び出しゼロの単純検索**：店名や単純なキーワードだけを送った場合は、OpenAI を呼び出さずに従来の検索 Embed と選択メニューを返します。
- **単一店舗 Q&A**：保存済みの特定店舗について、友人のコメント、予算、営業時間（`Asia/Tokyo` 基準での現在営業中／日曜営業の判定を含む）、推薦者、訪問ステータス、食べログの営業状態を照会できます。
- **複数店舗の比較**：保存済みの 2〜4 店舗（またはエリア・ジャンル条件での複数候補）を並べ、記録済みの事実とリンクを比較表示します。
- **コレクション・推薦者の集計**：総保存件数、特定の友人が推薦した店舗一覧、`wishlist`（行きたい）／`visited`（訪問済み）／閉店などの件数とリストを回答します。
- **駅・ランドマーク距離＆徒歩分数フィルター**：オフライン優先で日本の主要駅・ランドマーク座標（東京・新宿・渋谷・池袋・秋葉原・東京ドーム・スカイツリー・梅田・京都・博多など）を内蔵し、「近く」「徒歩 10 分以内」「500m 以内」「一番近い 3 軒」などの条件で距離と推定徒歩分数を計算して近い順に並べ替えます。各店舗には `/map?shop=ID` への地図ディープリンクを付与し、未登録のランドマークは必要に応じてジオコーディングで補完します。
- **インタラクティブ推薦ボタン**：推薦メッセージには 3 つのアクションボタンが付きます（質問言語に合わせて日本語／繁体字中国語を自動切替）：
  - `🔄 次の候補`（`🔄 換一批`）：重複なしで次の候補セットに切り替えます。
  - `🎲 おまかせ1軒`（`🎲 幫我抽一間`）：現在の候補からランダムに 1 軒を抽選します。
  - `✅ 訪問済みにする`（`✅ 就吃這間`）：お店を選び、モーダルからワンクリックで `visited`（訪問済み）へ更新し、ひとこと感想を追記できます。
- **単一呼び出しの意図ファストパス（Intent Fast-Path）**：前後の会話履歴に依存しない独立リクエストで、エリア・料理・予算・シーン・営業時間帯・訪問ステータス・駅／ランドマーク条件をローカル規則だけで完全に解析できた場合、AI による意図推定ステップをスキップし、標準推薦を 1 回の OpenAI 呼び出しに短縮します。

## 設定

1. `.env.example` を `.env` にコピーします。
2. 以下を入力します。

```env
DISCORD_TOKEN=あなたの Discord bot token
OPENAI_API_KEY=あなたの OpenAI API key
OPENAI_MODEL=gpt-6-luna
OPENAI_REASONING_EFFORT=low
DB_PATH=restaurants.sqlite3
GOOGLE_SHEETS_ID=あなたの Google Sheet ID
GOOGLE_SERVICE_ACCOUNT_FILE=service-account.json
GOOGLE_SHEETS_WORKSHEET=restaurants
GOOGLE_MY_MAPS_URL=あなたの Google My Maps 共有 URL
GOOGLE_MAPS_API_KEY=
GOOGLE_MAPS_SERVER_API_KEY=
ADMIN_PASSWORD=管理画面のパスワード
SESSION_SECRET=自分で生成して保存するランダムなキー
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

デフォルトのモデルは `gpt-6-luna` で、引き続き Chat Completions を使用します。`OPENAI_REASONING_EFFORT` が未設定、空欄、または無効な値の場合は、デフォルトの `low` を使用します。無効な値の場合は警告を記録しますが、元の値は出力しません。`none`、`low`、`medium`、`high`、`xhigh`、`max` を選択でき、`none` も明示的に指定できます。推論を使用する場合は temperature を省略します。モデルがオプションのパラメータを受け付けない場合に、パラメータを一つずつ削除して再試行する仕組みと、モデルごとのキャッシュは維持しています。出力の上限には推論 token も含まれるため、空の応答が返る場合は `max_completion_tokens` を増やしてください。本番運用の前に、代表的なリクエストを使って品質、レイテンシ、コストを評価してください。

`ALLOWED_TEXT_CHANNEL_NAMES` は、通常のメッセージの読み取り、チャットの記憶、レストランの自動保存、右クリックによるレストラン・コメントの保存を、指定したテキストチャンネル内に制限します。デフォルトでは `#食べログ` でのみ有効です。チャンネル ID で制御する場合は、`ALLOWED_TEXT_CHANNEL_IDS` に入力できます。複数の値はカンマで区切ります。

任意の地図・定期巡回設定：
- `GOOGLE_MAPS_API_KEY`：`/map` で公式 Google Maps JavaScript API を有効化します。未設定または読み込み失敗時は自動的に内蔵の紙地図風インタラクティブ地図へフォールバックします。
- `GOOGLE_MAPS_SERVER_API_KEY`：サーバー側で公式 Google Places Essentials（`places.location`）および Geocoding API を使って不足している緯度・経度を補完します。
- `PATROL_LIMIT`（既定 `8`）、`PATROL_DELAY_SECONDS`（既定 `1.5`）、`PATROL_NOTIFY_CHANNEL_ID`、`PATROL_DISCORD_WEBHOOK_URL`：任意の定期巡回スクリプト `patrol_runner.py` および `discord-tabelog-patrol.timer` で使用します。
- `INGEST_API_KEYS`、`INGEST_RATE_LIMIT_PER_MINUTE`（既定 `30`）、`INGEST_NOTIFY_CHANNEL_ID`、`INGEST_API_SKIP_BOT_IDS`：パートナー向けの OpenAI 呼び出しゼロ REST エンドポイント `POST /api/v1/ingest/restaurants` と二重保存防止で使用します。`INGEST_API_KEYS` 未設定時は既定で `503` を返します。

3. パッケージをインストールします。

```bash
pip install -r requirements.txt
```

4. 起動します。

```bash
python bot.py
```

## Discord の権限

Discord Developer Portal で以下を有効にする必要があります。

- Message Content Intent
- bot の権限：Read Message History、Send Messages、Use Slash Commands、Embed Links

`/edit_restaurant`、`/delete_restaurant`、`/sync_google_sheet`、`/backup_db` はサーバー内でのみ使用でき、実行者には「サーバー管理」（Manage Server / `manage_guild`）または「管理者」の権限が必要です。Discord のデフォルトのコマンド権限に加え、プログラムも実行時に権限を確認します。レストラン関連のコマンドには、引き続き `ALLOWED_TEXT_CHANNEL_NAMES` / `ALLOWED_TEXT_CHANNEL_IDS` によるチャンネル制限が適用されます。

## コメントの手動追加

1. 開始メッセージを右クリックし、「メッセージリンクをコピー」を選択します。
2. 終了メッセージを右クリックし、「メッセージリンクをコピー」を選択します。
3. Discord で以下を入力します。

```text
/add_comment restaurant:レストランIDまたはキーワード start_message:開始メッセージのリンク end_message:終了メッセージのリンク
```

キーワードで複数のレストランが見つかった場合、bot はレストラン ID を一覧表示します。次回は `restaurant` をその ID に変更してください。

## レストランの編集と削除

レストランを編集する際は、変更したい項目だけを入力します。空欄の項目は元のデータを保持します。

```text
/edit_restaurant restaurant_id:1 area:秋葉原 category:燒肉
```

誤操作を防ぐため、レストランを削除するには `confirm` を `True` に設定する必要があります。

```text
/delete_restaurant restaurant_id:1 confirm:True
```

## 訪問ステータスと営業時間フィルター

各店舗は `wishlist`（行きたい）と `visited`（訪問済み）の 2 つの訪問ステータスを管理できます。Discord から以下で更新できます。

```text
/mark_visited restaurant_id:1 status:visited
```

推薦メッセージの「✅ 訪問済みにする」ボタンから感想付きで更新したり、管理画面で切り替えたりすることもできます。

営業時間テキストは保存・補完時に構造化スケジュールへ自動解析され、`Asia/Tokyo` タイムゾーン基準で「現在営業中（`現在營業中`）」や「日曜営業（`週日有開`）」の絞り込みと Q&A 判定に利用されます。

## 食べログ営業状態パトロールと定期実行

登録済み店舗の食べログページで閉店・移転・掲載保留が発生していないか確認し、不足している座標と構造化営業時間も併せて補完するには、Discord で低頻度パトロールを実行します（1〜15 件、既定 5 件）：

```text
/patrol_tabelog limit:5
```

管理画面からも同じ巡回を実行できます。GCP VM 上で定期的に自動巡回し、状態変化を通知したい場合は、`patrol_runner.py` と systemd ユニット `discord-tabelog-patrol.service`・`discord-tabelog-patrol.timer` を任意で有効化し、`.env` に `PATROL_LIMIT`、`PATROL_DELAY_SECONDS` および任意の通知先 `PATROL_NOTIFY_CHANNEL_ID` または `PATROL_DISCORD_WEBHOOK_URL` を設定してください。手順は [GCP VM デプロイ手順書](deploy/README_GCP_VM.md) を参照してください。

## データベースのバックアップ

VM 上の `restaurants.sqlite3` は、bot が実際に使用しているメインのデータベースです。Discord で定期的に以下を実行できます。

```text
/backup_db
```

bot は現在のデータベースを `.sqlite3` ファイルにバックアップし、コマンドを実行した人に送信します。重要な更新の後には、ダウンロードして保存しておくことをおすすめします。

## 食べログの価格情報の補完

レストランに食べログの URL が登録されている場合は、ランチ・ディナーの価格を少しずつ取得し、DB に補完できます。

```text
/enrich_prices limit:5
```

食べログに一度に大量のリクエストを送らないよう、1 回につき 5 店舗程度の補完をおすすめします。その後、新しいレストランを保存する際にも、食べログの URL があれば bot が価格の自動取得を試みます。

## 食べログの営業時間の補完

レストランに食べログの URL が登録されている場合は、管理画面で「営業時間を取得して補完」を押すと、営業時間と構造化スケジュールを少しずつ取得し、DB に補完できます（`Asia/Tokyo` 基準の現在営業中・日曜営業フィルターに対応）。

1 回につき 5 店舗程度の補完をおすすめします。食べログのページ変更やリクエストのブロックにより取得できないことがありますが、その場合は既存のデータを上書きしません。後で再試行するか、管理画面から手動で入力できます。

## Google Maps から食べログを検索

レストラン情報を保存する際、メッセージに食べログのリンクがなく、Google Maps のリンクがある場合、bot は以下を試みます。

1. Google Maps の URL から店名を解析します。
2. 店名とエリアで食べログを検索します。
3. 店舗ページと思われる検索結果が見つかったら、`tabelog_url` に保存します。

Google や食べログの公式 API を使用していないため、見つからない場合や誤った候補が見つかる場合があります。見つからなくてもレストランの基本情報は保存されます。後から `/edit_restaurant` または管理画面で、正しい食べログの URL を追加できます。

## 共有マップについて

`/map` はインタラクティブ地図、店舗索引、訪問ステータス絞り込み、距離順ソート、`/map?shop=ID` ディープリンクを提供します。

- `.env` に任意の `GOOGLE_MAPS_API_KEY` を設定すると、`/map` で公式の Google Maps JavaScript API によるネイティブ地図描画が有効になります。未設定または読み込みに失敗した場合は、自動的に内蔵の紙地図風インタラクティブ地図へフォールバックします。
- `.env` に任意の `GOOGLE_MAPS_SERVER_API_KEY` を設定すると、店舗保存・巡回・管理画面での補完時に公式 Google Places Essentials（`places.location`）および Geocoding API で不足している緯度・経度を補完できます。
- 各店舗には Google Maps 検索リンクも自動生成され、`/export_map_csv` による CSV 出力や Google Sheets 同期を使って Google My Maps に取り込むこともできます。

## Google Sheets との同期

My Maps のデータソースには Google Sheets の使用をおすすめします。bot は `/sync_google_sheet` を受け取ると、現在 SQLite に保存されているすべてのレストランを Sheet に同期します。

1. Google Cloud で service account を作成し、JSON キーをダウンロードします。
2. JSON をプロジェクトフォルダに配置します。例：`service-account.json`。
3. Google Sheet を作成し、URL に含まれる Sheet ID をコピーします。
4. service account のメールアドレスをその Google Sheet の共有先に追加し、権限を編集者に設定します。
5. `.env` に以下を入力します。

```env
GOOGLE_SHEETS_ID=あなたの Google Sheet ID
GOOGLE_SERVICE_ACCOUNT_FILE=service-account.json
GOOGLE_SHEETS_WORKSHEET=restaurants
```

6. Discord で `/sync_google_sheet` を入力します。
7. Google My Maps でその Google Sheet をインポートし、`name`、`area`、または `google_maps_url` を位置情報として選択します。

## パートナー店舗取り込み API

`admin_app.py` は OpenAI を一切呼び出さずに構造化データを直接取り込める `POST /api/v1/ingest/restaurants` を提供します。信頼済みパートナーや自動化スクリプトから SQLite へ直接登録し、不足情報を Google Places とローカル画像キャッシュで補完できます。

- **独立した Bearer Token 認証**：`.env` に `INGEST_API_KEYS`（`<パートナー名>:<シークレットトークン>` のカンマ区切り）を設定します。`/admin` のセッション cookie とは分離されており、未設定時は `503`、トークン不正時は `401` を返します。
- **スライディングウィンドウ制限**：`INGEST_RATE_LIMIT_PER_MINUTE`（既定 `30`）でパートナーおよび送信元 IP ごとに制限し、超過時は `429` を返します。
- **既定のサイレント登録と任意の Discord 通知**：`notify_discord` は既定 `false`（Discord へ送信しない）。`true` の場合のみ許可チャンネル（`discord_channel_id` → `INGEST_NOTIFY_CHANNEL_ID` → 許可チャンネル設定）へメンション無効の Embed を送信します。
- **マルチキー冪等性と二重保存防止**：`tabelog_url` → `google_place_id` → 正規化 `instagram_url` → `(name, area)` の優先順で既存店舗を統合し、同一コメントの重複追記を防ぎます。`.env` に `INGEST_API_SKIP_BOT_IDS` を設定すると、`bot.py` の自動保存が API 連携済み外部 Bot の投稿をスキップします（手動の右クリック保存は引き続き利用可能です）。
- **OpenAPI 3.1 仕様とインタラクティブドキュメント**：パートナー取り込みエンドポイントのみを公開する `https://discord-bottaberogudb.org/api/v1/openapi.json`、Swagger UI `https://discord-bottaberogudb.org/api/v1/docs`、およびリポジトリ同梱仕様ファイル [`docs/openapi.partner-ingest.json`](docs/openapi.partner-ingest.json) を提供します（`/admin` などの管理ルートは一切含めず、既定の `/docs`・`/redoc`・`/openapi.json` は引き続き無効化しています）。

詳細なフィールド仕様とサンプルは [パートナー取り込み API 仕様書（繁体字中国語）](docs/PARTNER_INGEST_API.md) を参照してください。

## 管理画面

`admin_app.py` は同じ `restaurants.sqlite3` を読み込み、公開ページと管理画面を提供します。

- `/`：公開の読み取り専用ページです。友人はレストランの閲覧・検索・絞り込みができますが、データは変更できません。
- `/map`：公開のインタラクティブ地図ページです。キーワード・エリア・カテゴリ・訪問ステータスでの絞り込みと `/map?shop=ID` 指定に対応します。
- `/admin`：管理画面です。編集、削除、インポート、同期、巡回には `ADMIN_PASSWORD` が必要です。

### 公開ページと共有リンクパラメータ

公開トップページ `/` では、特定店舗や検索条件をそのまま共有できる URL クエリパラメータに対応しています。

- `/?shop=ID`：指定した ID のレストラン詳細モーダルを直接開きます（`/map?shop=ID` は地図上で該当店舗へフォーカスします）。
- 絞り込み共有パラメータ：`q`（キーワード）、`area`（エリア）、`category`（カテゴリ）、`visit`（`wishlist` または `visited`）、`open_now=1`（`Asia/Tokyo` 基準で現在営業中）、`open_sunday=1`（日曜営業）。例：`/?area=新宿&visit=wishlist&open_now=1` や `/?q=拉麵&category=拉麵&open_sunday=1`。

公開の一覧とマップには管理画面へのリンクはありません。管理者は `/admin` を直接開いてください。未ログイン時にはログインページだけが表示され、ログインに成功すると編集画面全体が利用できるようになります。パスワードはブラウザに保存しません。管理画面では、有効期間が 12 時間の HMAC-SHA256 署名付き cookie（`HttpOnly`、`SameSite=Strict`）を使用し、「ログアウト」ボタンを提供します。HTTPS の場合（ローカルのリバースプロキシによる `X-Forwarded-Proto: https` を含みます）は `Secure` を設定します。従来の `X-Admin-Password` header はサポートしていません。

本番環境では、固定かつ秘匿した `SESSION_SECRET` を設定してください。例えば、`python -c "import secrets; print(secrets.token_hex(32))"` を実行して生成できます。未設定の場合は警告を出し、プロセスごとに一時キーを生成するため、再起動するとログインが無効になります。複数の worker は同じキーを共有する必要があります。ログアウトすると、ブラウザの cookie は即座に削除されます。`SESSION_SECRET` または `ADMIN_PASSWORD` を変更すると、それまでに発行したすべての session cookie が無効になります。

ログインに 5 回失敗すると、その IP を 15 分間ロックします。ログインに成功すると、その IP の失敗記録を消去します。ローカルのリバースプロキシからの `X-Forwarded-For` に限り、最後のアドレスを IP の判定に使用します。失敗記録は各プロセスのメモリに保存します。現在の単一 worker 構成では利用できますが、複数 worker の構成では別途、共有のレート制限を設ける必要があります。既定の API ドキュメントルート `/docs`、`/redoc`、`/openapi.json` は無効化しています（パートナー取り込みエンドポイント専用の `/api/v1/openapi.json` と `/api/v1/docs` のみを別途公開し、管理ルートは一切含めません）。公開 API は Discord の送信元チャンネル、送信元メッセージ、作成者のフィールドを返しません。推薦者は引き続き公開表示されます。

できること：

- すべてのレストランの閲覧・検索、およびエリア・カテゴリ・訪問ステータス・現在営業中・日曜営業での絞り込み
- 店名、カテゴリ、エリア、訪問ステータス、リンク、キーワード、コメント、ランチ・ディナー価格、営業時間の編集
- 価格補完、営業時間補完、食べログ営業状態・座標パトロールの実行
- 誤って登録されたレストランの削除、コメント追加、店舗画像のアップロード
- Google Sheet から SQLite へのインポート、および SQLite から Google Sheet への同期

ローカルでの起動方法：

Windows では、以下を直接ダブルクリックできます。

```text
start_admin.bat
```

管理画面のサービスが起動し、ブラウザが自動で開きます。管理画面を使用している間は、その黒いウィンドウを開いたままにしてください。ウィンドウを閉じると管理画面のサービスも停止します。

または、手動で以下を入力します。

```bash
uvicorn admin_app:app --host 127.0.0.1 --port 8000
```

その後、以下を開きます。

```text
http://127.0.0.1:8000/admin
```

公開の読み取り専用ページ：

```text
http://127.0.0.1:8000
```

VM の本番環境では、Caddy を通じて HTTPS を提供する必要があります。admin service は引き続き `127.0.0.1:8000` で待ち受け、TCP 8000 を外部に公開しないでください。友人は https://discord-bottaberogudb.org/ と https://discord-bottaberogudb.org/map を使用し、管理者は https://discord-bottaberogudb.org/admin を使用します。上記のローカル URL は開発・テスト専用です。

新しい VM への完全な復元手順は、[GCP VM デプロイ手順書](deploy/README_GCP_VM.md) を参照してください。固定 IP、Cloudflare DNS、swap、Windows からのデータ移行、systemd（任意の `discord-tabelog-patrol.timer` を含む）、Caddy について説明しています。**git clone だけでは `.env`、`service-account.json`、`restaurants.sqlite3`、`uploads/` は復元されません**。これらのデータは別途移行する必要があります。更新時には git pull の実行後、`discord-tabelog-bot` と `discord-tabelog-admin` を再起動して、分離されたテンプレートと静的リソースも一緒に更新する必要があります。上記の git 管理外のデータは上書きしないでください。

同期の方向に注意してください。

- 「Google Sheet からインポート」：Google Sheet → SQLite。Sheet で大量のデータを手動追加した後の利用に適しています。
- 「DB を Sheet に同期」：SQLite → Google Sheet。現在のデータベースの内容で Sheet を上書きします。
