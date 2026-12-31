# 開発メモ

- `__init__.py` の `calculate` が日ごとの残高を計算します。定期予定は `recurrences.py`、営業日は `workdays.py`、試算は `scenarios.py` を参照してください。
- `db.py` が空の SQLite ファイルを初期化し、構造を検査します。新規作成時は `schema/` の SQL を番号順に適用します。004 は版番号のみを進め、完成時の user_version は 9 です。読込みは `loading.py`、編集と取消は `store.py` が担当します。
- `web.py` の `create_app` が FastAPI の入口です。画面は `templates/` と `static/` にあります。業務日は日本時間です。

起動と架空データの作成は[動作の手順](../README.md)を参照してください。DB はソースツリーの外に置きます。

## 試験

プロジェクト直下で、仮想環境を有効にして実行します。JavaScript の試験には Node.js、起動試験にはループバック接続が必要です。

```sh
python -m pip install -r requirements-web.txt -r requirements-web-dev.txt
python -B -m unittest discover -s tests -t .
node --test tests/planner/*.cjs
```
