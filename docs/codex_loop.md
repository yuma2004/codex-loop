# codex_loop.py - Codex CLI 擬似サブエージェントループ

## 概要

`codex_loop.py` は、Codex CLI を使用して以下のワークフローを自動化するPythonスクリプトです：

```
Planner → Coder → Tests → Reviewer → (OKならcommit / NGならフィードバックしてループ)
```

成功時には、コミット後に以下のサブエージェントも実行されます：

```
Commit → Documenter → Explainer
```

ChatGPT Pro/Plus のサブスクリプション認証を使用するため、**APIキーは不要**です。

## 前提条件

- Python 3.10以上
- Codex CLI がインストール済み
- `codex login` でChatGPT Pro/Plusにログイン済み
- Gitリポジトリ内で実行

## インストール

### 方法1: pip install（推奨）

```bash
# リポジトリをクローンまたはダウンロード
cd gitworktree-codexCLI

# 開発モードでインストール
pip install -e .

# これで codex-loop コマンドが使えるようになります
codex-loop --help
```

### 方法2: 直接実行

```bash
# Codex CLI のログイン（初回のみ）
codex login

# ログイン状態の確認
codex login status

# 直接実行
python codex_loop.py --goal "機能を追加"
```

## 基本的な使い方

```bash
# 基本的な実行
codex-loop --goal "ユーザー認証機能を追加してください"

# テストコマンドを指定
codex-loop --goal "REST APIを実装" --test "python -m pytest -q"

# ループ回数を指定
codex-loop --goal "バグを修正" --max-iters 5
```

## CLI引数

### Windowsについて

- Windowsネイティブ動作は実験的です。可能ならWSL上での実行を推奨します。
- PowerShell構文でテストを実行したい場合は `--shell powershell` を使ってください。
- Windowsのサンドボックスは実験的です。運用時は権限や書き込み可能ディレクトリに注意してください。

### 出力場所

- 既定では `.codex_loop/` にログ・スキーマ・成果物を出力します。
- `--workdir` で出力先を変更できます。
- `--json` を使うと stdout がJSONLになるため、成果物は `--output-last-message` で保存されるファイルを参照します。
- `--save-prompts` を指定すると `.codex_loop/prompts/` にプロンプトが保存されます。

### デバッグヒント

- `CODEX_PATH` を設定すると Codex 実行バイナリを差し替えできます（例: テスト用のfake codex）。

### 必須引数

| 引数 | 説明 |
|------|------|
| `--goal` | やらせたいこと（日本語OK）※ `--resume` または `--docs-only` 時は不要 |

### オプション引数

| 引数 | デフォルト | 説明 |
|------|------------|------|
| `--max-iters` | 3 | ループ回数上限 |
| `--max-test-failures` | 2 | stop early after N consecutive test failures (0 disables) |
| `--max-repeat-review` | 2 | stop early after N repeated review results (0 disables) |
| `--model` | なし | Codexに渡すモデル上書き |
| `--approval-mode` | never | 承認モード (untrusted/on-failure/on-request/never) |
| `--planner-sandbox` | read-only | Plannerのサンドボックスモード |
| `--coder-sandbox` | workspace-write | Coderのサンドボックスモード |
| `--reviewer-sandbox` | read-only | Reviewerのサンドボックスモード |
| `--test` | 自動検出 | テストコマンド |
| `--branch` | 自動生成 | ブランチ名指定 |
| `--no-branch` | - | ブランチを切らず現在ブランチで実行（非推奨） |
| `--no-commit` | - | 成功してもコミットしない |
| `--dry-run` | - | 実際に実行せずに何をするか表示 |
| `--self-check` | - | codex/git の存在とバージョンを確認 |
| `--resume` | - | 中断した実行を再開 |
| `--from-iter N` | - | 特定のイテレーションから再開 |
| `--interactive` | - | 各ステップで確認 |
| `--no-color` | - | カラー出力を無効化 |
| `--always-color` | - | 常にカラー出力を有効化 |
| `--encoding` | - | サブプロセス出力のデコードに使うエンコーディング |
| `--shell` | auto | Windowsのテストコマンド実行シェル（auto/cmd/powershell） |
| `--workdir` | - | `.codex_loop` の出力先を変更 |
| `--clean` | - | `.codex_loop` を削除して終了 |
| `--version` | - | バージョンを表示して終了 |
| `--template NAME` | - | テンプレートから実行 |
| `--var KEY=VALUE` | - | テンプレート変数（複数指定可） |
| `--save-template NAME` | - | 現在の設定をテンプレート保存 |
| `--list-templates` | - | テンプレート一覧 |
| `--history` | - | 履歴一覧 |
| `--replay ID` | - | 過去の実行を再実行 |
| `--no-docs` | - | Documenter/Explainerをスキップ |
| `--docs-only` | - | 既存の変更に対してDocumenter/Explainerのみ実行 |
| `--enable-search` | - | Codex のWeb検索を許可 |
| `--no-search` | - | Codex のWeb検索を禁止 |
| `--json` | - | Codex のJSONLイベント出力を有効化 |
| `--max-diff-lines` | 400 | max diff lines to include in prompts |
| `--save-prompts` | - | 各ステップのプロンプトを保存 |
| `--return-to-original-branch` | - | 失敗時に元ブランチへ戻す |

### サンドボックスモード

| モード | 説明 |
|--------|------|
| `read-only` | ファイルの読み取りのみ許可 |
| `workspace-write` | ワークスペース内のファイル書き込みを許可 |
| `danger-full-access` | 全てのアクセスを許可（危険） |

## 動作の流れ

### 1. 事前チェック

- Codex CLIのログイン状態を確認
- Gitリポジトリ内かチェック
- 作業ツリーがcleanかチェック（`--resume`/`--docs-only`時はスキップ）
- 新規ブランチを作成（`--no-branch` でスキップ可能）

### 2. Plannerステップ

- コードを変更せずに実装計画を立てる
- 計画は `.codex_loop/plan.json` に保存される
- サンドボックス: `read-only`（推奨）

### 3. Coderステップ

- 計画に基づいてコードを実装
- 前回のレビューフィードバックがあれば考慮
- 変更は `.codex_loop/diff.iterN.patch` に保存される
- サンドボックス: `workspace-write`（推奨）

### 4. Testsステップ

- テストコマンドを実行
- 自動検出（`--test` 未指定時）:
  - Python: `python -m pytest -q`
  - Node.js: `npm test`
  - Go: `go test ./...`
  - Rust: `cargo test`
  - Maven: `mvn test`
  - Makefile: `make test`
- 結果は `.codex_loop/tests.iterN.txt` に保存される

### 5. Reviewerステップ

- コードの変更とテスト結果をレビュー
- 結果は `.codex_loop/review.iterN.json` に保存される
- サンドボックス: `read-only`（推奨）

### 6. 収束判定

- テスト成功 (`exit code == 0`) かつ レビュー承認 (`verdict == "APPROVE"`) で成功
- 成功時: `git commit`（`--no-commit` でスキップ可能）
- 失敗時: フィードバックを次のCoderに渡してループ
- `--max-iters` 到達で終了

### 7. Documenter/Explainerステップ（成功時のみ）

- **Documenter**: エンジニアリング資料を生成（アーキテクチャ図、データフロー図、変更サマリー、設計判断）
- **Explainer**: ジュニアエンジニア向けチュートリアルを生成（ステップバイステップ解説、用語集、FAQ）
- 出力は `.codex_loop/docs/` に保存される

## 出力ファイル

すべての出力は `.codex_loop/` ディレクトリに保存されます（`.gitignore` 対象）：

```
.codex_loop/
├── schemas/
│   ├── plan.schema.json          # 計画のJSONスキーマ
│   ├── review.schema.json       # レビューのJSONスキーマ
│   ├── documenter.schema.json   # DocumenterのJSONスキーマ
│   └── explainer.schema.json    # ExplainerのJSONスキーマ
├── docs/
│   ├── engineering_docs.md      # Documenterの出力（Markdown）
│   ├── engineering_docs.json    # Documenterの出力（JSON）
│   ├── tutorial.md              # Explainerの出力（Markdown）
│   ├── tutorial.json            # Explainerの出力（JSON）
│   ├── documenter.stdout.txt    # Documenterの標準出力
│   └── explainer.stdout.txt     # Explainerの標準出力
├── plan.json                     # Plannerの出力
├── planner.stdout.txt            # Plannerの標準出力
├── state.json                    # 中断時の状態保存
├── coder.iter1.stdout.txt        # Coderの標準出力（イテレーション1）
├── diff.iter1.patch              # git diff（イテレーション1）
├── tests.iter1.txt               # テスト結果（イテレーション1）
├── review.iter1.json             # レビュー結果（イテレーション1）
├── review.iter1.stdout.txt       # Reviewerの標準出力（イテレーション1）
└── ...
```

## 使用例

### Python プロジェクト

```bash
# pytest を使用
codex-loop \
  --goal "ユーザー認証機能を追加してください" \
  --test "python -m pytest -q" \
  --max-iters 5

# ブランチ名を指定
codex-loop \
  --goal "バグ #123 を修正" \
  --branch "fix/issue-123" \
  --test "python -m pytest tests/test_auth.py -v"
```

### Node.js プロジェクト

```bash
# npm test を使用
codex-loop \
  --goal "REST APIエンドポイントを追加" \
  --test "npm test"

# Jest を使用
codex-loop \
  --goal "React コンポーネントを作成" \
  --test "npm run test -- --coverage"
```

### テンプレート使用

テンプレート変数は `#{key}` を推奨（互換として `{{key}}` と `#key` も利用可能）。

```bash
# テンプレート一覧
codex-loop --list-templates

# テンプレートから実行
codex-loop --template bugfix --var issue=123

# テンプレート保存
codex-loop --goal "リファクタリング" --save-template refactor
```

### 中断からの再開

```bash
# 実行中に Ctrl+C で中断した場合
codex-loop --resume

# 特定のイテレーションから再開
codex-loop --resume --from-iter 2
```

### ドライランモード

`--dry-run` は外部コマンド（Codex/Git/テストなど）を実行しません。

```bash
# 実際に実行せずに何をするか確認
codex-loop --goal "テスト" --dry-run
```

### インタラクティブモード

```bash
# 各ステップで確認しながら進行
codex-loop --goal "機能追加" --interactive
```

### 履歴機能

```bash
# 履歴一覧
codex-loop --history

# 過去の実行を再実行
codex-loop --replay 1
```

### テストなし・コミットなし

```bash
# READMEの改善（テストなし、コミットなし）
codex-loop \
  --goal "READMEを改善してください" \
  --no-commit

# ドキュメント生成のみ
codex-loop \
  --goal "APIドキュメントを生成" \
  --no-branch \
  --no-commit
```

### ドキュメント生成のみ

```bash
# `--docs-only` は現在の作業ツリーの差分を使って資料だけ生成します（dirtyでも実行可能）。
# `--no-docs` は成功時のドキュメント生成をスキップします。
# 既存の変更に対してDocumenter/Explainerのみ実行
codex-loop --docs-only --goal "既存の変更のドキュメント化"
```

### モデル指定

```bash
# 特定のモデルを使用
codex-loop \
  --goal "複雑なアルゴリズムを実装" \
  --model "o3" \
  --max-iters 10
```

## プログレス表示

実行中は以下のようなプログレスバーが表示されます：

```
╔═══════════════════════════════════════════════════════════╗
║ codex-loop: ユーザー認証機能を追加                        ║
╠═══════════════════════════════════════════════════════════╣
║ イテレーション: 2/5                                       ║
║ ████████████████░░░░░░░░░░░░░░░░░░░░░░░░ 40%             ║
╠═══════════════════════════════════════════════════════════╣
║ [✓] Planner  [✓] Coder  [◎] Tests  [ ] Reviewer          ║
╚═══════════════════════════════════════════════════════════╝
```

## トラブルシューティング

### "Codex CLIにログインしていません"

```bash
codex login
```

### "作業ツリーがdirtyです"

```bash
# 変更をコミット
git add -A && git commit -m "WIP"

# または一時退避
git stash
```

### "テストコマンドを検出できませんでした"

`--test` オプションで明示的に指定してください：

```bash
codex-loop --goal "..." --test "your-test-command"
```

### 最大イテレーション数に到達

- `.codex_loop/` ディレクトリの内容を確認
- `--max-iters` を増やして再実行
- `--resume` で続きから実行
- 手動で修正してから再実行

### カラー出力が表示されない

- `--no-color` が指定されていないか確認
- ターミナルがANSIエスケープコードをサポートしているか確認

## 注意事項

- このスクリプトは破壊的なコマンドを実行しません
- `git push` は行いません（ローカルで完結）
- 外部サービスへの接続は Codex CLI のログイン機能のみ
- Windows でも動作しますが、macOS/Linux を推奨
- YAMLテンプレート機能を使用する場合は `pip install codex-loop[templates]` を推奨（オプション）

## ライセンス

このスクリプトはプロジェクトのライセンスに従います。
