# 資金計画（公開版）

作品として公開している、1人用の資金計画アプリのソースです。使用・コピー・改変・再配布は許可していません（[ライセンス](#ライセンス)）。

給与や家賃、カードの引落しを登録すると、日ごとの残高と、口座ごとの下限を割る日が分かります。予定と実績の比較、口座間の移動、条件を変えた試算、CSV出力もできます。

## 画面

![日ごとの資金計画](docs/images/table.png)
![残高の見通し](docs/images/outlook.png)
![収入・支出の項目](docs/images/items.png)

画像は、見やすくした別の架空データです。下の手順で作る架空データとは、口座や金額が違います。

## 動作の手順（参考）

どう作られ、どう動くかを示すための記録です。使用を勧めたり許可したりするものではありません。

Python 3.11 以上が前提で、初期設定時にインターネット接続が要ります。コマンドはアプリのフォルダで実行します。

### Windows（PowerShell・コマンドプロンプト共通）

`setup.cmd` が部品を入れ、デスクトップに「資金計画（公開版）」を作ります（ポート8895）。端末からの起動は次のとおりです。

```powershell
.\.venv-cash-planner\Scripts\python.exe -B -m planner.web
```

### macOS・Linux

準備は次の2行です。

```sh
python3 -m venv .venv
.venv/bin/python -B -m pip install -r requirements-web.txt
```

起動は次のとおりです。

```sh
.venv/bin/python -B -m planner.web
```

### 起動後

端末から起動すると、画面は `http://127.0.0.1:8896/table` に出ます。終了は端末で Ctrl+C です。口座・期首残高・項目は設定の画面で登録します。画面ごとの動きは[操作の説明](docs/使い方.md)にあります。

## 架空データでの動作

1行目がホーム直下の `cash-planner-demo` に架空データを作り、2行目がそのデータで起動します。

### Windows（PowerShell・コマンドプロンプト共通）

```powershell
.\.venv-cash-planner\Scripts\python.exe -B -m planner.seed --db "~/cash-planner-demo/planner.db" --today 2027-01-05
.\.venv-cash-planner\Scripts\python.exe -B -m planner.web --db "~/cash-planner-demo/planner.db" --today 2027-01-05
```

### macOS・Linux

```sh
.venv/bin/python -B -m planner.seed --db "~/cash-planner-demo/planner.db" --today 2027-01-05
.venv/bin/python -B -m planner.web --db "~/cash-planner-demo/planner.db" --today 2027-01-05
```

「見通し」に90日後（2027-04-05）の不足が、「試算」に貯蓄から普通へ5万円を移す案が出ます。試算では、同じ日の出金と入金で移動を表しています。

## 保存場所と削除

Windows は `%LOCALAPPDATA%\CashPlanner`、ほかは `~/.local/share/cash-planner` にデータと控えを保存します。アプリの終了後にこのフォルダを削除すると、データも控えも消えます。画面から別に保存した控えやCSVは残ります。架空データは、ホーム直下の `cash-planner-demo` フォルダだけに入ります。
`--db` や `--data` で場所を指定するときは、このアプリ専用のフォルダを指定します。

## 注意と保証

このPCの中だけで動き、入力内容を外へ送りません。銀行との連携やログイン機能はありません。待ち受けは 127.0.0.1 だけです。控えは同じPCの中に置くだけで、PCの故障には備えていません。

税務・投資の助言ではありません。計算の正しさは保証しません。現状のまま公開しており、使った結果について責任を負いません。

## ライセンス

作品として見てもらうために公開しています。著作権は作者にあり、使用・コピー・改変・再配布・販売の許可はしていません。ただし、GitHub の利用規約で認められている、GitHub 上での閲覧とフォークは除きます。

同梱の htmx と、下の表の部品は、それぞれのライセンスに従います。

| 部品 | ライセンス |
| --- | --- |
| FastAPI 0.165.0 | MIT |
| Uvicorn 0.54.0 | BSD-3-Clause |
| Jinja2 3.1.6 | BSD-3-Clause |
| HTTPX 0.28.1（試験用） | BSD-3-Clause |
| htmx 2.0.11（同梱） | [Zero-Clause BSD](planner/static/vendor/htmx-LICENSE.txt) |
