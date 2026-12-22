# OpenAI API usageレポートの保守

OpenAI API callを追加・変更する場合は、機能の実装と同じ変更単位でusageレポートも更新する。

## 更新項目

### ローカル計測

- 計測の保存先と開始日時はChatbotの起動時に初期化する。`chatbot`だけをロードしても利用量を保存する。
- `api_usage`は保存済み利用量の集計・投稿を担当し、計測の保存先を設定・変更しない。

- API callを `observe_chatbot_api_call` 経由で実行し、安定した `operation` 名、実際のモデル名、
  必要に応じて `item_count` を渡す。
- 新しいusage値が必要なら、`ApiUsageIncrement`、`ChatbotApiUsageDaily`、Repositoryのupsert、
  `FeatureUsage` を一緒に更新する。
- DB列を追加する場合は、`create_chatbot_tables` に既存DB用の `ADD COLUMN IF NOT EXISTS` を追加する。
- 日次レポートは費用と全機能の合計利用量を表示する。新しい `operation` も合計へ含める。
- 機能別・モデル別・キャッシュ別の計測は保存し、通常のレポートでは細かな内訳を表示しない。
- 長期記憶文書の通常更新は `memory_document_update`、文字数超過時の再生成は
  `memory_document_shorten` として分けて計測する。
- `memory_document_update` の `item_count` には同じcallで処理したチャンネル数、
  `memory_document_shorten` には短縮した文書数を記録する。
- 未反映の他チャンネル情報をFunction Callingで取得した後の再生成は
  `draft_generation_pending_memory_followup` として通常の `draft_generation` から分けて計測する。
- Web画像検索は `web_image_search` に検索回数とトークン使用量を記録する。
  1回答ごとに要求候補数と試行回数をAPI呼び出し前に制限する。失敗や空振りでも使用済みの枠を戻さない。
  候補件数と課金対象の検索回数は別々に扱い、金額はAPIの応答に含まれる検索回数から計算する。
  候補の画像を確認して選ぶ処理と選択後の回答生成は、それぞれ `reply_generation` のAPI応答ごとに計測する。
  画像入力は応答の入力トークンに含まれるため、画像生成のリクエストには加算しない。
- DEBUGログでは、operation、モデル、input、cached input、cache write、output、reasoning、totalの各token数と、
  Web検索・Code Interpreterの利用回数を確認できる状態を維持する。

### 単価

- `MODEL_PRICES` に利用モデルとaliasを登録する。custom profileの許可モデルを増やす場合も同時に更新する。
- input、cached input、cache write、output、長文コンテキスト、課金ツールの単価を確認する。
- 適用開始日を保持し、OpenAI公式の[料金表](https://developers.openai.com/api/docs/pricing)を確認した日へ
  `PRICING_VERIFIED_ON` を更新する。

### OpenAI側との照合

- 新しいAPI種別を使う場合は、対応するOrganization Usage APIを
  `OpenAIOrganizationUsageClient.fetch_daily_summary` の取得対象へ追加する。
- Usage APIは `OPENAI_USAGE_PROJECT_ID` で絞り込み、ページネーションを最後まで取得する。
- Usage詳細の取得失敗がCosts APIの確定額取得を妨げない構造を維持する。

## 特典期間の累計

`OPENAI_CREDIT_FIRST_PERIOD` は初回付与日と初回更新日をスラッシュで区切る。
たとえば `2026-01-20/2026-02-12` の場合、初回は1月20日〜2月11日、次は2月12日〜3月11日となる。
更新日が存在しない月は月末を使い、翌月は元の日に戻す。初回付与より前のレポートには累計を表示しない。

日次と同じ `OPENAI_USAGE_PROJECT_ID` のCosts API集計額を使い、期間開始日から対象日の前日までの額に
対象日分を加える。過去の再集計でも対象日より後の費用を含めない。対象日が進行中なら暫定と表示する。
日付はUTCの0時で区切るため、実際の付与時刻と境界日の集計に差が生じる場合がある。
累計の取得だけが失敗しても日次額は表示し、前日分は既存の再試行の対象にする。

## report固有の確認

- 完了済みのUTC日を `/api_usage report` で再集計する。
- 新機能のリクエスト数、入力・出力トークン数、推定額が合計へ反映されることを確認する。
- OpenAI確定額と推定額、進行中・部分集計・取得失敗の表示を確認する。
- 通常は「コスト概要」「利用量」の2項目とし、異常がある場合だけ確認事項を追加する。
- OpenAI Usageとの差が出た場合は、call数とinput・cached・output tokenのどこに差があるか確認する。
- 同じOpenAI ProjectをPapyrus以外から使用した費用は、ローカル計測との差額になる点に注意する。

通常のテスト、静的検証、Discord手動スモークテストは
[`development.md`](../development.md) の手順に従う。

既定の応答生成、長期記憶文書の更新・短縮、添付解析にはGPT-6.2 Solを推論強度 medium で使用する。
GPT-6.2 Solとプロファイル用のGPT-6 Lunaは、通常入力・キャッシュ読み取り・書き込み・出力と、
272,000トークンを超える入力の単価を登録する。過去のレポート用にGPT-6.1 Solの単価も保持する。

## コード実行によるファイル作成

会話で読み込む文書は返信生成の入力に含める。ファイル作成は既存のCode Interpreter利用として計測する。
最終回答が引用したファイルをコンテナから取得してDiscordへ添付する。取得を画像生成や追加のモデル呼び出しとして
計上しない。グラフをPNGで出力した場合も同様とする。ファイル本体は会話の保存対象に含めない。

## 画像生成

- 生成・編集にはGPT Image 2.6 FlareのImages APIを使用し、呼び出しごとのusageを保存する。
  過去のレポートを再集計できるようにGPT Image 2.5 Flareの単価も保持する。
- テキスト入力は100万トークン当たり$5、画像入力は$8、画像出力は$30として推定額に含める。
- 編集も `image_generation` として集計する。`image_input_tokens` は入力トークンの内数として保存し、
  テキスト入力との二重計上を避ける。既存の集計行は0で補完する。
- 本番起動時に `api_usage_daily.image_input_tokens` 列を後方互換で追加する。
- Organization Usageのimagesエンドポイントも取得し、画像生成はリクエスト数で照合する。
  completions・embeddingsのトークン比較から画像生成を除外する。
- completions集計に含まれるGPT Imageモデルも画像生成として照合する。同じモデルがimages集計にも
  含まれる場合は、モデルごとのリクエスト数の大きい方を採用して二重計上を避ける。
- 画像のバイナリは生成中だけ保持し、会話スナップショットにはDiscord添付の情報を保存する。

## GPT-5.6 Lunaの単価補正

2026-10-23に公式料金表を確認し、通常入力$0.20、キャッシュ読み取り$0.02、
書き込み$0.25、出力$1.20（100万トークン当たり）を確認した。
長文入力はそれぞれ$0.40、$0.04、$0.50、$1.80とする。
補正単価は2026-10-19以降の集計に適用する。この日を公式の料金改定日とは扱わず、
それ以前の単価履歴は保持する。古いレポートは必要に応じて手動で再集計する。
