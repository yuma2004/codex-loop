#!/usr/bin/env python3
"""
codex_loop.py - Codex CLIを使った擬似サブエージェントループ

Planner -> Coder -> Tests -> Reviewer -> (OKならcommit / NGならフィードバックしてループ)
という流れを1コマンドで実行するスクリプトです。

前提条件:
  - Python 3.10以上
  - Codex CLIがインストール済み
  - `codex login` でChatGPT Pro/Plusにログイン済み（APIキー不要）
  - Gitリポジトリ内で実行

使用例:
  # Python プロジェクトでの使用例
  python codex_loop.py --goal "ユーザー認証機能を追加してください" --test "python -m pytest -q"

  # Node.js プロジェクトでの使用例
  python codex_loop.py --goal "RESTful APIエンドポイントを追加" --max-iters 5

  # テストなしで実行（計画とコード生成のみ）
  python codex_loop.py --goal "READMEを改善してください" --no-commit

  # 特定のブランチ名を指定
  python codex_loop.py --goal "バグ修正" --branch "fix/issue-123"

詳細なドキュメント: docs/codex_loop.md
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple


# ============================================================================
# 定数・型定義
# ============================================================================

CODEX_LOOP_DIR = ".codex_loop"
SCHEMAS_DIR = "schemas"
DOCS_DIR = "docs"
HISTORY_FILE = "history.json"
STATE_FILE = "state.json"
USER_CONFIG_DIR = Path.home() / ".codex_loop"
TEMPLATES_DIR = USER_CONFIG_DIR / "templates"

SandboxMode = Literal["read-only", "workspace-write", "danger-full-access"]
ApprovalMode = Literal["untrusted", "on-failure", "on-request", "never"]

# ANSIカラーコード
class Colors:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    BLUE = "\033[34m"
    YELLOW = "\033[33m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    CYAN = "\033[36m"
    GRAY = "\033[90m"

# JSONスキーマ定義
PLAN_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "properties": {
        "overview": {
            "type": "string",
            "description": "実装計画の概要"
        },
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "description": {"type": "string"},
                    "files": {
                        "type": "array",
                        "items": {"type": "string"}
                    }
                },
                "required": ["id", "description"]
            },
            "description": "実装タスクのリスト"
        },
        "test_plan": {
            "type": "string",
            "description": "テスト計画"
        },
        "done_definition": {
            "type": "string",
            "description": "完了条件の定義"
        }
    },
    "required": ["overview", "tasks", "test_plan", "done_definition"]
}

REVIEW_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["APPROVE", "CHANGES_REQUESTED"],
            "description": "レビュー結果: APPROVEまたはCHANGES_REQUESTED"
        },
        "summary": {
            "type": "string",
            "description": "レビューの要約"
        },
        "blocking_issues": {
            "type": "array",
            "items": {"type": "string"},
            "description": "ブロッキングな問題点のリスト"
        },
        "non_blocking_issues": {
            "type": "array",
            "items": {"type": "string"},
            "description": "ブロッキングでない問題点のリスト"
        },
        "suggested_next_steps": {
            "type": "array",
            "items": {"type": "string"},
            "description": "次のステップの提案"
        }
    },
    "required": ["verdict", "summary", "blocking_issues", "non_blocking_issues", "suggested_next_steps"]
}

DOCUMENTER_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "properties": {
        "architecture_diagram": {"type": "string"},
        "data_flow_diagram": {"type": "string"},
        "changes_summary": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "change_type": {"type": "string"},
                    "description": {"type": "string"}
                },
                "required": ["file", "change_type"]
            }
        },
        "design_decisions": {
            "type": "array",
            "items": {"type": "string"}
        }
    },
    "required": ["architecture_diagram", "changes_summary"]
}

EXPLAINER_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "properties": {
        "overview": {"type": "string"},
        "step_by_step": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "explanation": {"type": "string"},
                    "code_snippet": {"type": "string"}
                },
                "required": ["title", "explanation"]
            }
        },
        "patterns_used": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "explanation": {"type": "string"}
                },
                "required": ["name", "explanation"]
            }
        },
        "glossary": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "term": {"type": "string"},
                    "definition": {"type": "string"}
                },
                "required": ["term", "definition"]
            }
        },
        "faq": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "answer": {"type": "string"}
                },
                "required": ["question", "answer"]
            }
        },
        "next_steps": {
            "type": "array",
            "items": {"type": "string"}
        }
    },
    "required": ["overview", "step_by_step", "glossary"]
}


class TestResult(NamedTuple):
    """テスト実行結果"""
    command: str | None
    exit_code: int
    output: str
    skipped: bool = False


class ReviewResult(NamedTuple):
    """レビュー結果"""
    verdict: str
    summary: str
    blocking_issues: list[str]
    non_blocking_issues: list[str]
    suggested_next_steps: list[str]
    raw_json: dict[str, Any]


class LoopState(NamedTuple):
    """ループ状態"""
    goal: str
    plan: dict[str, Any]
    current_iteration: int
    max_iters: int
    branch_name: str
    feedback: dict[str, Any] | None


# ============================================================================
# カラー出力ユーティリティ
# ============================================================================

class ColorOutput:
    """カラー出力管理"""
    
    def __init__(self, enabled: bool = True):
        self.enabled = enabled and sys.stderr.isatty()
    
    def _colorize(self, text: str, color: str) -> str:
        """テキストに色を付ける"""
        if not self.enabled:
            return text
        return f"{color}{text}{Colors.RESET}"
    
    def info(self, msg: str) -> str:
        return self._colorize(msg, Colors.BLUE)
    
    def warn(self, msg: str) -> str:
        return self._colorize(msg, Colors.YELLOW)
    
    def error(self, msg: str) -> str:
        return self._colorize(msg, Colors.RED)
    
    def success(self, msg: str) -> str:
        return self._colorize(msg, Colors.GREEN)
    
    def step(self, msg: str) -> str:
        return self._colorize(self._colorize(msg, Colors.BOLD), Colors.CYAN)
    
    def gray(self, msg: str) -> str:
        return self._colorize(msg, Colors.GRAY)


# グローバルカラー出力インスタンス
_color_output = ColorOutput()


def set_color_enabled(enabled: bool) -> None:
    """カラー出力の有効/無効を設定"""
    global _color_output
    _color_output = ColorOutput(enabled)


# ============================================================================
# ログ関数（カラー対応）
# ============================================================================

def log_info(msg: str) -> None:
    """情報メッセージを出力"""
    print(f"[INFO] {_color_output.info(msg)}", file=sys.stderr)


def log_warn(msg: str) -> None:
    """警告メッセージを出力"""
    print(f"[WARN] {_color_output.warn(msg)}", file=sys.stderr)


def log_error(msg: str) -> None:
    """エラーメッセージを出力"""
    print(f"[ERROR] {_color_output.error(msg)}", file=sys.stderr)


def log_success(msg: str) -> None:
    """成功メッセージを出力"""
    print(f"[SUCCESS] {_color_output.success(msg)}", file=sys.stderr)


def log_step(step: str, iteration: int | None = None) -> None:
    """ステップ開始を出力"""
    if iteration is not None:
        print(f"\n{'='*60}", file=sys.stderr)
        print(f"[STEP] {_color_output.step(f'{step} (iteration {iteration})')}", file=sys.stderr)
        print(f"{'='*60}", file=sys.stderr)
    else:
        print(f"\n{'='*60}", file=sys.stderr)
        print(f"[STEP] {_color_output.step(step)}", file=sys.stderr)
        print(f"{'='*60}", file=sys.stderr)


def log_dry_run(msg: str) -> None:
    """ドライランメッセージを出力"""
    print(f"[DRY-RUN] {_color_output.gray(msg)}", file=sys.stderr)


# ============================================================================
# プログレス表示
# ============================================================================

class ProgressBar:
    """プログレスバー表示"""
    
    def __init__(self, width: int = 50):
        self.width = width
    
    def render(self, current: int, total: int, label: str = "") -> str:
        """プログレスバーをレンダリング"""
        if total == 0:
            percent = 0
        else:
            percent = int((current / total) * 100)
        
        filled = int(self.width * current / total) if total > 0 else 0
        bar = "█" * filled + "░" * (self.width - filled)
        
        result = f"{bar} {percent}%"
        if label:
            result = f"{label}: {result}"
        return result
    
    def render_box(self, goal: str, iteration: int, max_iters: int, 
                   steps: dict[str, bool]) -> str:
        """ボックス形式でプログレスを表示"""
        lines = []
        lines.append("╔" + "═" * 58 + "╗")
        lines.append(f"║ codex-loop: {goal[:54]:<54} ║")
        lines.append("╠" + "═" * 58 + "╣")
        lines.append(f"║ イテレーション: {iteration}/{max_iters} " + " " * 38 + "║")
        progress = self.render(iteration, max_iters)
        lines.append(f"║ {progress:<56} ║")
        lines.append("╠" + "═" * 58 + "╣")
        
        step_chars = []
        step_chars.append("[✓]" if steps.get("planner") else "[ ]")
        step_chars.append("Planner")
        step_chars.append("[✓]" if steps.get("coder") else "[ ]")
        step_chars.append("Coder")
        step_chars.append("[◎]" if steps.get("tests") else "[ ]")
        step_chars.append("Tests")
        step_chars.append("[✓]" if steps.get("reviewer") else "[ ]")
        step_chars.append("Reviewer")
        
        step_line = " ".join(step_chars)
        lines.append(f"║ {step_line:<56} ║")
        lines.append("╚" + "═" * 58 + "╝")
        
        return "\n".join(lines)


# ============================================================================
# ユーティリティ関数
# ============================================================================

def find_codex_path() -> str:
    """Codex CLIのパスを検索"""
    # 環境変数PATHから探す
    import shutil
    codex_path = shutil.which("codex")
    if codex_path:
        return codex_path
    
    # Windows環境の場合、npmのグローバルパスを確認
    if sys.platform == "win32":
        npm_paths = [
            Path.home() / "AppData" / "Roaming" / "npm" / "codex.cmd",
            Path.home() / "AppData" / "Roaming" / "npm" / "codex",
            Path(os.environ.get("APPDATA", "")) / "npm" / "codex.cmd",
        ]
        for npm_path in npm_paths:
            if npm_path.exists():
                return str(npm_path)
    
    # 見つからない場合はデフォルト
    return "codex"


# Codex CLIのパスをキャッシュ
_codex_path: str | None = None


def get_codex_path() -> str:
    """Codex CLIのパスを取得（キャッシュ付き）"""
    global _codex_path
    if _codex_path is None:
        _codex_path = find_codex_path()
    return _codex_path


def run_command(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    input_text: str | None = None,
    capture: bool = True,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """コマンドを実行"""
    # codexコマンドの場合、フルパスに置き換え
    if cmd and cmd[0] == "codex":
        cmd = [get_codex_path()] + cmd[1:]
    
    # Windows環境では shell=True が必要だが、その場合は capture_output が使えない
    if sys.platform == "win32":
        # コマンドを文字列に変換
        if isinstance(cmd, list):
            cmd_str = subprocess.list2cmdline(cmd)
        else:
            cmd_str = cmd
        
        return subprocess.run(
            cmd_str,
            cwd=cwd,
            input=input_text,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            text=True,
            check=check,
            shell=True,
            encoding="utf-8",
            errors="replace",  # デコードエラーを置換文字で処理
        )
    else:
        return subprocess.run(
            cmd,
            cwd=cwd,
            input=input_text,
            capture_output=capture,
            text=True,
            check=check,
        )


def get_git_root() -> Path | None:
    """Gitリポジトリのルートを取得"""
    result = run_command(["git", "rev-parse", "--show-toplevel"])
    if result.returncode != 0:
        return None
    return Path(result.stdout.strip())


def is_git_clean() -> bool:
    """作業ツリーがcleanかチェック"""
    result = run_command(["git", "status", "--porcelain"])
    return result.returncode == 0 and result.stdout.strip() == ""


def get_current_branch() -> str:
    """現在のブランチ名を取得"""
    result = run_command(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    return result.stdout.strip() if result.returncode == 0 else "HEAD"


def create_branch(branch_name: str) -> bool:
    """新しいブランチを作成してチェックアウト"""
    result = run_command(["git", "checkout", "-b", branch_name])
    return result.returncode == 0


def get_git_diff() -> str:
    """現在のgit diffを取得"""
    result = run_command(["git", "diff"])
    return result.stdout if result.returncode == 0 else ""


def get_git_diff_staged() -> str:
    """ステージ済みのgit diffを取得"""
    result = run_command(["git", "diff", "--cached"])
    return result.stdout if result.returncode == 0 else ""


# ============================================================================
# Codex CLI 関連
# ============================================================================

def check_codex_login() -> tuple[bool, bool]:
    """
    Codex CLIのログイン状態をチェック
    
    Returns:
        tuple[bool, bool]: (ログイン済みか, ChatGPT認証らしいか)
    """
    result = run_command(["codex", "login", "status"])
    
    if result.returncode != 0:
        return False, False
    
    output = result.stdout.lower() + result.stderr.lower()
    is_chatgpt = "chatgpt" in output or "pro" in output or "plus" in output
    
    return True, is_chatgpt


def build_codex_command(
    repo_root: Path,
    approval_mode: ApprovalMode,
    sandbox_mode: SandboxMode,
    output_last_message: Path | None = None,
    output_schema: Path | None = None,
    model: str | None = None,
) -> list[str]:
    """Codex CLIコマンドを構築"""
    cmd = ["codex"]
    
    # グローバルフラグ
    cmd.extend(["--approval-mode", approval_mode])
    
    # モデル指定
    if model:
        cmd.extend(["--model", model])
    
    # execサブコマンド
    cmd.append("exec")
    cmd.extend(["--cd", str(repo_root)])
    cmd.extend(["--color", "never"])
    cmd.extend(["--sandbox", sandbox_mode])
    
    # 出力オプション
    if output_last_message:
        cmd.extend(["--output-last-message", str(output_last_message)])
    
    if output_schema:
        cmd.extend(["--output-schema", str(output_schema)])
    
    # 標準入力からプロンプトを読む
    cmd.append("-")
    
    return cmd


def run_codex(
    cmd: list[str],
    prompt: str,
    *,
    stdout_file: Path | None = None,
    dry_run: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Codex CLIを実行"""
    if dry_run:
        log_dry_run(f"実行予定: {' '.join(cmd)}")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    
    result = run_command(cmd, input_text=prompt)
    
    if stdout_file:
        stdout_file.write_text(result.stdout, encoding="utf-8")
    
    return result


# ============================================================================
# テンプレート機能
# ============================================================================

def ensure_templates_dir() -> Path:
    """テンプレートディレクトリを確保"""
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    return TEMPLATES_DIR


def list_templates() -> list[str]:
    """利用可能なテンプレート一覧を取得"""
    templates_dir = ensure_templates_dir()
    templates = []
    for f in templates_dir.glob("*.yaml"):
        templates.append(f.stem)
    return sorted(templates)


def load_template(name: str) -> dict[str, Any] | None:
    """テンプレートを読み込む"""
    template_path = ensure_templates_dir() / f"{name}.yaml"
    if not template_path.exists():
        return None
    
    try:
        import yaml
        return yaml.safe_load(template_path.read_text(encoding="utf-8"))
    except ImportError:
        # yamlが無い場合は簡易パース
        content = template_path.read_text(encoding="utf-8")
        result: dict[str, Any] = {}
        for line in content.split("\n"):
            if ":" in line:
                key, value = line.split(":", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                result[key] = value
        return result
    except Exception as e:
        log_error(f"テンプレート読み込みエラー: {e}")
        return None


def save_template(name: str, config: dict[str, Any]) -> bool:
    """テンプレートを保存"""
    template_path = ensure_templates_dir() / f"{name}.yaml"
    
    try:
        import yaml
        template_path.write_text(yaml.dump(config, allow_unicode=True), encoding="utf-8")
    except ImportError:
        # yamlが無い場合は簡易形式で保存
        lines = []
        for key, value in config.items():
            if isinstance(value, str):
                lines.append(f"{key}: {value}")
            elif isinstance(value, (int, float, bool)):
                lines.append(f"{key}: {value}")
        template_path.write_text("\n".join(lines), encoding="utf-8")
    
    log_info(f"テンプレートを保存しました: {template_path}")
    return True


def expand_template_vars(text: str, vars: dict[str, str]) -> str:
    """テンプレート変数を展開"""
    result = text
    for key, value in vars.items():
        result = result.replace(f"#{key}", value)
        result = result.replace(f"{{{{{key}}}}}", value)
    return result


# ============================================================================
# 履歴機能
# ============================================================================

def get_history_file() -> Path:
    """履歴ファイルのパスを取得"""
    USER_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    return USER_CONFIG_DIR / HISTORY_FILE


def load_history() -> list[dict[str, Any]]:
    """履歴を読み込む"""
    history_file = get_history_file()
    if not history_file.exists():
        return []
    
    try:
        return json.loads(history_file.read_text(encoding="utf-8"))
    except Exception:
        return []


def save_history(history: list[dict[str, Any]]) -> None:
    """履歴を保存"""
    history_file = get_history_file()
    history_file.write_text(json.dumps(history, indent=2, ensure_ascii=False), encoding="utf-8")


def add_history_entry(goal: str, result: str, iteration: int | None = None) -> int:
    """履歴エントリを追加"""
    history = load_history()
    entry_id = len(history) + 1
    
    entry = {
        "id": entry_id,
        "timestamp": datetime.now().isoformat(),
        "goal": goal,
        "result": result,
        "iteration": iteration,
    }
    
    history.append(entry)
    save_history(history)
    return entry_id


def show_history() -> None:
    """履歴を表示"""
    history = load_history()
    if not history:
        log_info("履歴がありません。")
        return
    
    print(f"{'ID':<4} {'日時':<20} {'ゴール':<40} {'結果'}", file=sys.stderr)
    print("-" * 100, file=sys.stderr)
    
    for entry in reversed(history[-20:]):  # 最新20件
        entry_id = entry.get("id", "?")
        timestamp = entry.get("timestamp", "")
        if timestamp:
            try:
                dt = datetime.fromisoformat(timestamp)
                timestamp = dt.strftime("%Y-%m-%d %H:%M")
            except Exception:
                pass
        
        goal = entry.get("goal", "")[:38]
        result = entry.get("result", "")
        iteration = entry.get("iteration")
        if iteration:
            result = f"{result} (iter {iteration})"
        
        print(f"{entry_id:<4} {timestamp:<20} {goal:<40} {result}", file=sys.stderr)


def get_history_entry(entry_id: int) -> dict[str, Any] | None:
    """履歴エントリを取得"""
    history = load_history()
    for entry in history:
        if entry.get("id") == entry_id:
            return entry
    return None


# ============================================================================
# 状態保存/復元
# ============================================================================

def save_state(loop_dir: Path, state: LoopState) -> None:
    """ループ状態を保存"""
    state_file = loop_dir / STATE_FILE
    state_dict = {
        "goal": state.goal,
        "plan": state.plan,
        "current_iteration": state.current_iteration,
        "max_iters": state.max_iters,
        "branch_name": state.branch_name,
        "feedback": state.feedback,
    }
    state_file.write_text(json.dumps(state_dict, indent=2, ensure_ascii=False), encoding="utf-8")


def load_state(loop_dir: Path) -> LoopState | None:
    """ループ状態を読み込む"""
    state_file = loop_dir / STATE_FILE
    if not state_file.exists():
        return None
    
    try:
        state_dict = json.loads(state_file.read_text(encoding="utf-8"))
        return LoopState(
            goal=state_dict["goal"],
            plan=state_dict["plan"],
            current_iteration=state_dict["current_iteration"],
            max_iters=state_dict["max_iters"],
            branch_name=state_dict["branch_name"],
            feedback=state_dict.get("feedback"),
        )
    except Exception as e:
        log_error(f"状態読み込みエラー: {e}")
        return None


# ============================================================================
# インタラクティブ機能
# ============================================================================

def ask_continue(prompt: str, default: str = "Y") -> bool:
    """続行確認"""
    choices = "[Y/n/s(詳細表示)/q(中断保存)]"
    response = input(f"{prompt} {choices}: ").strip().upper()
    
    if not response:
        response = default
    
    if response == "Q":
        return False
    elif response == "S":
        return True  # 詳細表示は呼び出し側で処理
    elif response == "N":
        return False
    else:
        return True


# ============================================================================
# 各ステップの実装
# ============================================================================

def ensure_schemas(loop_dir: Path) -> tuple[Path, Path, Path, Path]:
    """スキーマファイルを生成・保存"""
    schemas_dir = loop_dir / SCHEMAS_DIR
    schemas_dir.mkdir(parents=True, exist_ok=True)
    
    plan_schema_path = schemas_dir / "plan.schema.json"
    review_schema_path = schemas_dir / "review.schema.json"
    documenter_schema_path = schemas_dir / "documenter.schema.json"
    explainer_schema_path = schemas_dir / "explainer.schema.json"
    
    plan_schema_path.write_text(json.dumps(PLAN_SCHEMA, indent=2, ensure_ascii=False), encoding="utf-8")
    review_schema_path.write_text(json.dumps(REVIEW_SCHEMA, indent=2, ensure_ascii=False), encoding="utf-8")
    documenter_schema_path.write_text(json.dumps(DOCUMENTER_SCHEMA, indent=2, ensure_ascii=False), encoding="utf-8")
    explainer_schema_path.write_text(json.dumps(EXPLAINER_SCHEMA, indent=2, ensure_ascii=False), encoding="utf-8")
    
    return plan_schema_path, review_schema_path, documenter_schema_path, explainer_schema_path


def run_planner(
    repo_root: Path,
    loop_dir: Path,
    goal: str,
    approval_mode: ApprovalMode,
    sandbox_mode: SandboxMode,
    model: str | None,
    plan_schema_path: Path,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """Plannerステップを実行"""
    log_step("Planner")
    
    plan_output_path = loop_dir / "plan.json"
    stdout_path = loop_dir / "planner.stdout.txt"
    
    prompt = f"""あなたはプランナーです。以下のゴールを達成するための実装計画を立ててください。

【ゴール】
{goal}

【重要な制約】
- コードの変更は絶対に行わないでください
- 計画を立てるだけです
- ファイルの読み取りは可能です
- git操作は行わないでください

【出力形式】
必ず以下のJSON形式で出力してください:
{{
  "overview": "実装計画の概要（日本語）",
  "tasks": [
    {{
      "id": 1,
      "description": "タスクの説明",
      "files": ["関連するファイルパス"]
    }}
  ],
  "test_plan": "テスト計画の説明",
  "done_definition": "完了条件の定義"
}}

JSONのみを出力し、他のテキストは含めないでください。
"""
    
    cmd = build_codex_command(
        repo_root=repo_root,
        approval_mode=approval_mode,
        sandbox_mode=sandbox_mode,
        output_last_message=plan_output_path,
        output_schema=plan_schema_path,
        model=model,
    )
    
    log_info(f"コマンド: {' '.join(cmd)}")
    result = run_codex(cmd, prompt, stdout_file=stdout_path, dry_run=dry_run)
    
    if dry_run:
        return {"overview": "[DRY-RUN]", "tasks": [], "test_plan": "", "done_definition": ""}
    
    if result.returncode != 0:
        log_error(f"Plannerが失敗しました (exit code: {result.returncode})")
        log_error(f"stderr: {result.stderr}")
        return None
    
    # 出力されたJSONを読み込む
    if plan_output_path.exists():
        try:
            plan = json.loads(plan_output_path.read_text(encoding="utf-8"))
            log_info(f"計画を保存しました: {plan_output_path}")
            return plan
        except json.JSONDecodeError as e:
            log_error(f"計画のJSONパースに失敗: {e}")
            return None
    else:
        log_error("計画ファイルが生成されませんでした")
        return None


def run_coder(
    repo_root: Path,
    loop_dir: Path,
    goal: str,
    plan: dict[str, Any],
    feedback: dict[str, Any] | None,
    iteration: int,
    approval_mode: ApprovalMode,
    sandbox_mode: SandboxMode,
    model: str | None,
    dry_run: bool = False,
) -> bool:
    """Coderステップを実行"""
    log_step("Coder", iteration)
    
    stdout_path = loop_dir / f"coder.iter{iteration}.stdout.txt"
    diff_path = loop_dir / f"diff.iter{iteration}.patch"
    
    # プロンプト構築
    plan_json = json.dumps(plan, indent=2, ensure_ascii=False)
    
    prompt = f"""あなたはコーダーです。以下の計画に基づいてコードを実装してください。

【ゴール】
{goal}

【実装計画】
```json
{plan_json}
```
"""
    
    if feedback:
        feedback_json = json.dumps(feedback, indent=2, ensure_ascii=False)
        prompt += f"""
【前回のレビューフィードバック】
```json
{feedback_json}
```

上記のフィードバックを踏まえて、問題点を修正してください。
"""
    
    prompt += """
【重要な制約】
- git commit は絶対に行わないでください
- git push は絶対に行わないでください
- 計画に沿ってコードを実装してください
- テストコードも必要に応じて追加してください
"""
    
    cmd = build_codex_command(
        repo_root=repo_root,
        approval_mode=approval_mode,
        sandbox_mode=sandbox_mode,
        model=model,
    )
    
    log_info(f"コマンド: {' '.join(cmd)}")
    result = run_codex(cmd, prompt, stdout_file=stdout_path, dry_run=dry_run)
    
    if dry_run:
        return True
    
    if result.returncode != 0:
        log_error(f"Coderが失敗しました (exit code: {result.returncode})")
        log_error(f"stderr: {result.stderr}")
        return False
    
    # git diff を保存
    diff = get_git_diff()
    diff_path.write_text(diff, encoding="utf-8")
    log_info(f"diffを保存しました: {diff_path}")
    
    return True


def detect_test_command(repo_root: Path) -> str | None:
    """プロジェクトタイプを検出してテストコマンドを推測"""
    checks = [
        # Python
        (["pyproject.toml", "pytest.ini", "setup.py", "requirements.txt"], "python -m pytest -q"),
        # Node.js
        (["package.json"], "npm test"),
        # Go
        (["go.mod"], "go test ./..."),
        # Rust
        (["Cargo.toml"], "cargo test"),
        # Maven
        (["pom.xml"], "mvn test"),
        # Makefile
        (["Makefile"], "make test"),
    ]
    
    for files, command in checks:
        for f in files:
            if (repo_root / f).exists():
                return command
    
    return None


def run_tests(
    repo_root: Path,
    loop_dir: Path,
    test_command: str | None,
    iteration: int,
    dry_run: bool = False,
) -> TestResult:
    """Testsステップを実行"""
    log_step("Tests", iteration)
    
    output_path = loop_dir / f"tests.iter{iteration}.txt"
    
    # テストコマンドの決定
    if test_command is None:
        test_command = detect_test_command(repo_root)
    
    if test_command is None:
        log_warn("テストコマンドを検出できませんでした。テストをスキップします。")
        output_path.write_text("テストスキップ: テストコマンドが検出されませんでした\n", encoding="utf-8")
        return TestResult(
            command=None,
            exit_code=0,
            output="テストスキップ",
            skipped=True,
        )
    
    log_info(f"テストコマンド: {test_command}")
    
    if dry_run:
        log_dry_run(f"テスト実行: {test_command}")
        return TestResult(
            command=test_command,
            exit_code=0,
            output="[DRY-RUN]",
            skipped=False,
        )
    
    # テスト実行
    result = run_command(
        shlex.split(test_command),
        cwd=repo_root,
    )
    
    output = f"Command: {test_command}\nExit Code: {result.returncode}\n\n"
    output += "=== STDOUT ===\n"
    output += result.stdout or "(empty)\n"
    output += "\n=== STDERR ===\n"
    output += result.stderr or "(empty)\n"
    
    output_path.write_text(output, encoding="utf-8")
    log_info(f"テスト結果を保存しました: {output_path} (exit code: {result.returncode})")
    
    return TestResult(
        command=test_command,
        exit_code=result.returncode,
        output=output,
        skipped=False,
    )


def run_reviewer(
    repo_root: Path,
    loop_dir: Path,
    goal: str,
    plan: dict[str, Any],
    test_result: TestResult,
    iteration: int,
    approval_mode: ApprovalMode,
    sandbox_mode: SandboxMode,
    model: str | None,
    review_schema_path: Path,
    dry_run: bool = False,
) -> ReviewResult | None:
    """Reviewerステップを実行"""
    log_step("Reviewer", iteration)
    
    review_output_path = loop_dir / f"review.iter{iteration}.json"
    stdout_path = loop_dir / f"review.iter{iteration}.stdout.txt"
    
    # git diff を取得
    diff = get_git_diff()
    
    # テスト結果の整形
    if test_result.skipped:
        test_info = "テストはスキップされました（テストコマンドが検出されませんでした）"
    else:
        test_info = f"""テストコマンド: {test_result.command}
終了コード: {test_result.exit_code}
出力:
{test_result.output}
"""
    
    plan_json = json.dumps(plan, indent=2, ensure_ascii=False)
    
    prompt = f"""あなたはコードレビュアーです。以下の変更をレビューしてください。

【ゴール】
{goal}

【実装計画】
```json
{plan_json}
```

【コードの変更（git diff）】
```diff
{diff}
```

【テスト結果】
{test_info}

【レビュー基準】
1. 計画通りに実装されているか
2. コードの品質（可読性、保守性）
3. テストが通っているか
4. バグや問題点がないか

【出力形式】
必ず以下のJSON形式で出力してください:
{{
  "verdict": "APPROVE" または "CHANGES_REQUESTED",
  "summary": "レビューの要約（日本語）",
  "blocking_issues": ["ブロッキングな問題点のリスト"],
  "non_blocking_issues": ["ブロッキングでない問題点のリスト"],
  "suggested_next_steps": ["次のステップの提案"]
}}

- テストが失敗している場合は必ず CHANGES_REQUESTED にしてください
- ブロッキングな問題がある場合は CHANGES_REQUESTED にしてください
- JSONのみを出力し、他のテキストは含めないでください
"""
    
    cmd = build_codex_command(
        repo_root=repo_root,
        approval_mode=approval_mode,
        sandbox_mode=sandbox_mode,
        output_last_message=review_output_path,
        output_schema=review_schema_path,
        model=model,
    )
    
    log_info(f"コマンド: {' '.join(cmd)}")
    result = run_codex(cmd, prompt, stdout_file=stdout_path, dry_run=dry_run)
    
    if dry_run:
        return ReviewResult(
            verdict="APPROVE",
            summary="[DRY-RUN]",
            blocking_issues=[],
            non_blocking_issues=[],
            suggested_next_steps=[],
            raw_json={},
        )
    
    if result.returncode != 0:
        log_error(f"Reviewerが失敗しました (exit code: {result.returncode})")
        log_error(f"stderr: {result.stderr}")
        return None
    
    # 出力されたJSONを読み込む
    if review_output_path.exists():
        try:
            review_data = json.loads(review_output_path.read_text(encoding="utf-8"))
            log_info(f"レビュー結果を保存しました: {review_output_path}")
            
            return ReviewResult(
                verdict=review_data.get("verdict", "CHANGES_REQUESTED"),
                summary=review_data.get("summary", ""),
                blocking_issues=review_data.get("blocking_issues", []),
                non_blocking_issues=review_data.get("non_blocking_issues", []),
                suggested_next_steps=review_data.get("suggested_next_steps", []),
                raw_json=review_data,
            )
        except json.JSONDecodeError as e:
            log_error(f"レビュー結果のJSONパースに失敗: {e}")
            return None
    else:
        log_error("レビューファイルが生成されませんでした")
        return None


def run_documenter(
    repo_root: Path,
    loop_dir: Path,
    goal: str,
    plan: dict[str, Any],
    approval_mode: ApprovalMode,
    sandbox_mode: SandboxMode,
    model: str | None,
    documenter_schema_path: Path,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """Documenterサブエージェントを実行"""
    log_step("Documenter")
    
    docs_dir = loop_dir / DOCS_DIR
    docs_dir.mkdir(parents=True, exist_ok=True)
    
    output_path = docs_dir / "engineering_docs.json"
    stdout_path = docs_dir / "documenter.stdout.txt"
    
    diff = get_git_diff()
    plan_json = json.dumps(plan, indent=2, ensure_ascii=False)
    
    prompt = f"""あなたはエンジニアリングドキュメント作成者です。以下の変更について、リファクタリングしやすいようにエンジニアリング資料を作成してください。

【ゴール】
{goal}

【実装計画】
```json
{plan_json}
```

【コードの変更（git diff）】
```diff
{diff}
```

【出力形式】
必ず以下のJSON形式で出力してください:
{{
  "architecture_diagram": "Mermaid形式のアーキテクチャ図（flowchart形式）",
  "data_flow_diagram": "Mermaid形式のデータフロー図（sequenceDiagramまたはflowchart形式）",
  "changes_summary": [
    {{
      "file": "ファイルパス",
      "change_type": "New/Modified/Deleted",
      "description": "変更内容の説明"
    }}
  ],
  "design_decisions": [
    "設計判断の説明1",
    "設計判断の説明2"
  ]
}}

- アーキテクチャ図はコンポーネント間の関係を可視化してください
- データフロー図はデータの流れを可視化してください
- 変更サマリーは全ての変更ファイルを含めてください
- 設計判断はなぜこの設計にしたかを説明してください
- JSONのみを出力し、他のテキストは含めないでください
"""
    
    cmd = build_codex_command(
        repo_root=repo_root,
        approval_mode=approval_mode,
        sandbox_mode=sandbox_mode,
        output_last_message=output_path,
        output_schema=documenter_schema_path,
        model=model,
    )
    
    log_info(f"コマンド: {' '.join(cmd)}")
    result = run_codex(cmd, prompt, stdout_file=stdout_path, dry_run=dry_run)
    
    if dry_run:
        return {
            "architecture_diagram": "[DRY-RUN]",
            "data_flow_diagram": "[DRY-RUN]",
            "changes_summary": [],
            "design_decisions": [],
        }
    
    if result.returncode != 0:
        log_error(f"Documenterが失敗しました (exit code: {result.returncode})")
        log_error(f"stderr: {result.stderr}")
        return None
    
    if output_path.exists():
        try:
            doc_data = json.loads(output_path.read_text(encoding="utf-8"))
            
            # Markdownファイルを生成
            md_path = docs_dir / "engineering_docs.md"
            md_content = f"""# Engineering Documentation

## Architecture Overview

```mermaid
{doc_data.get('architecture_diagram', '')}
```

## Data Flow

```mermaid
{doc_data.get('data_flow_diagram', '')}
```

## Changes Summary

| File | Type | Description |
|------|------|-------------|
"""
            for change in doc_data.get("changes_summary", []):
                md_content += f"| {change.get('file', '')} | {change.get('change_type', '')} | {change.get('description', '')} |\n"
            
            md_content += "\n## Design Decisions\n\n"
            for i, decision in enumerate(doc_data.get("design_decisions", []), 1):
                md_content += f"{i}. {decision}\n"
            
            md_path.write_text(md_content, encoding="utf-8")
            log_info(f"エンジニアリング資料を保存しました: {md_path}")
            
            return doc_data
        except Exception as e:
            log_error(f"Documenterの出力処理に失敗: {e}")
            return None
    else:
        log_error("Documenterの出力ファイルが生成されませんでした")
        return None


def run_explainer(
    repo_root: Path,
    loop_dir: Path,
    goal: str,
    plan: dict[str, Any],
    doc_data: dict[str, Any] | None,
    approval_mode: ApprovalMode,
    sandbox_mode: SandboxMode,
    model: str | None,
    explainer_schema_path: Path,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """Explainerサブエージェントを実行"""
    log_step("Explainer")
    
    docs_dir = loop_dir / DOCS_DIR
    output_path = docs_dir / "tutorial.json"
    stdout_path = docs_dir / "explainer.stdout.txt"
    
    diff = get_git_diff()
    plan_json = json.dumps(plan, indent=2, ensure_ascii=False)
    
    doc_context = ""
    if doc_data:
        doc_context = f"""
【エンジニアリング資料】
```json
{json.dumps(doc_data, indent=2, ensure_ascii=False)}
```
"""
    
    prompt = f"""あなたはジュニアエンジニア向けのチュートリアル作成者です。以下の変更について、ジュニアエンジニアでも理解できるようにチュートリアル形式で説明してください。

【ゴール】
{goal}

【実装計画】
```json
{plan_json}
```

【コードの変更（git diff）】
```diff
{diff}
```
{doc_context}
【出力形式】
必ず以下のJSON形式で出力してください:
{{
  "overview": "変更の概要（日本語、簡潔に）",
  "step_by_step": [
    {{
      "title": "ステップのタイトル",
      "explanation": "詳細な説明",
      "code_snippet": "関連するコードスニペット（オプション）"
    }}
  ],
  "patterns_used": [
    {{
      "name": "パターン名",
      "explanation": "パターンの説明と使われている理由"
    }}
  ],
  "glossary": [
    {{
      "term": "用語",
      "definition": "定義"
    }}
  ],
  "faq": [
    {{
      "question": "質問",
      "answer": "回答"
    }}
  ],
  "next_steps": [
    "次のステップ1",
    "次のステップ2"
  ]
}}

- ステップバイステップでは、コードの動作を順を追って説明してください
- 用語集では、初心者が知らないかもしれない専門用語を説明してください
- FAQでは、予想される疑問に答えてください
- 次のステップでは、学習を深めるための提案をしてください
- JSONのみを出力し、他のテキストは含めないでください
"""
    
    cmd = build_codex_command(
        repo_root=repo_root,
        approval_mode=approval_mode,
        sandbox_mode=sandbox_mode,
        output_last_message=output_path,
        output_schema=explainer_schema_path,
        model=model,
    )
    
    log_info(f"コマンド: {' '.join(cmd)}")
    result = run_codex(cmd, prompt, stdout_file=stdout_path, dry_run=dry_run)
    
    if dry_run:
        return {
            "overview": "[DRY-RUN]",
            "step_by_step": [],
            "patterns_used": [],
            "glossary": [],
            "faq": [],
            "next_steps": [],
        }
    
    if result.returncode != 0:
        log_error(f"Explainerが失敗しました (exit code: {result.returncode})")
        log_error(f"stderr: {result.stderr}")
        return None
    
    if output_path.exists():
        try:
            explain_data = json.loads(output_path.read_text(encoding="utf-8"))
            
            # Markdownファイルを生成
            md_path = docs_dir / "tutorial.md"
            md_content = f"""# チュートリアル: {goal}

## このチュートリアルで学べること

{explain_data.get('overview', '')}

## 1. 全体像を理解しよう

"""
            
            for i, step in enumerate(explain_data.get("step_by_step", []), 1):
                md_content += f"### {i}. {step.get('title', '')}\n\n"
                md_content += f"{step.get('explanation', '')}\n\n"
                if step.get('code_snippet'):
                    md_content += f"```python\n{step.get('code_snippet')}\n```\n\n"
            
            md_content += "## 2. 使われているパターン\n\n"
            for pattern in explain_data.get("patterns_used", []):
                md_content += f"### {pattern.get('name', '')}\n\n"
                md_content += f"{pattern.get('explanation', '')}\n\n"
            
            md_content += "## 3. 用語集\n\n"
            md_content += "| 用語 | 説明 |\n"
            md_content += "|------|------|\n"
            for term in explain_data.get("glossary", []):
                md_content += f"| {term.get('term', '')} | {term.get('definition', '')} |\n"
            
            md_content += "\n## 4. よくある質問\n\n"
            for faq in explain_data.get("faq", []):
                md_content += f"**Q: {faq.get('question', '')}**\n\n"
                md_content += f"A: {faq.get('answer', '')}\n\n"
            
            md_content += "## 5. 次のステップ\n\n"
            for step in explain_data.get("next_steps", []):
                md_content += f"- [ ] {step}\n"
            
            md_path.write_text(md_content, encoding="utf-8")
            log_info(f"チュートリアルを保存しました: {md_path}")
            
            return explain_data
        except Exception as e:
            log_error(f"Explainerの出力処理に失敗: {e}")
            return None
    else:
        log_error("Explainerの出力ファイルが生成されませんでした")
        return None


def commit_changes(summary: str) -> bool:
    """変更をコミット"""
    # .codex_loop を除外してステージング
    run_command(["git", "add", "-A"])
    run_command(["git", "reset", "--", CODEX_LOOP_DIR])
    
    # コミットメッセージを72文字程度に収める
    commit_msg = f"codex-loop: {summary}"
    if len(commit_msg) > 72:
        commit_msg = commit_msg[:69] + "..."
    
    result = run_command(["git", "commit", "-m", commit_msg])
    return result.returncode == 0


# ============================================================================
# メインループ
# ============================================================================

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Codex CLIを使った擬似サブエージェントループ",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
使用例:
  # Python プロジェクト
  python codex_loop.py --goal "ユーザー認証機能を追加" --test "python -m pytest -q"

  # Node.js プロジェクト
  python codex_loop.py --goal "REST APIを実装" --max-iters 5

  # テストなし・コミットなし
  python codex_loop.py --goal "READMEを改善" --no-commit

  # テンプレートから実行
  python codex_loop.py --template bugfix --var issue=123

  # 履歴を確認
  python codex_loop.py --history
""",
    )
    
    parser.add_argument(
        "--goal",
        help="やらせたいこと（日本語OK）",
    )
    parser.add_argument(
        "--max-iters",
        type=int,
        default=3,
        help="ループ回数上限（デフォルト: 3）",
    )
    parser.add_argument(
        "--model",
        help="Codexに渡すモデル上書き",
    )
    parser.add_argument(
        "--approval-mode",
        choices=["untrusted", "on-failure", "on-request", "never"],
        default="never",
        help="承認モード（デフォルト: never）",
    )
    parser.add_argument(
        "--planner-sandbox",
        choices=["read-only", "workspace-write", "danger-full-access"],
        default="read-only",
        help="Plannerのサンドボックスモード（デフォルト: read-only）",
    )
    parser.add_argument(
        "--coder-sandbox",
        choices=["read-only", "workspace-write", "danger-full-access"],
        default="workspace-write",
        help="Coderのサンドボックスモード（デフォルト: workspace-write）",
    )
    parser.add_argument(
        "--reviewer-sandbox",
        choices=["read-only", "workspace-write", "danger-full-access"],
        default="read-only",
        help="Reviewerのサンドボックスモード（デフォルト: read-only）",
    )
    parser.add_argument(
        "--test",
        help="テストコマンド（例: python -m pytest -q）",
    )
    parser.add_argument(
        "--branch",
        help="ブランチ名指定",
    )
    parser.add_argument(
        "--no-branch",
        action="store_true",
        help="ブランチを切らず現在ブランチで実行（非推奨）",
    )
    parser.add_argument(
        "--no-commit",
        action="store_true",
        help="成功してもコミットしない",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="実際に実行せずに何をするか表示",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="中断した実行を再開",
    )
    parser.add_argument(
        "--from-iter",
        type=int,
        help="特定のイテレーションから再開",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="各ステップで確認",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="カラー出力を無効化",
    )
    parser.add_argument(
        "--template",
        help="テンプレートから実行",
    )
    parser.add_argument(
        "--var",
        action="append",
        help="テンプレート変数（KEY=VALUE形式、複数指定可）",
    )
    parser.add_argument(
        "--save-template",
        help="現在の設定をテンプレート保存",
    )
    parser.add_argument(
        "--list-templates",
        action="store_true",
        help="テンプレート一覧",
    )
    parser.add_argument(
        "--history",
        action="store_true",
        help="履歴一覧",
    )
    parser.add_argument(
        "--replay",
        type=int,
        help="過去の実行を再実行",
    )
    parser.add_argument(
        "--no-docs",
        action="store_true",
        help="Documenter/Explainerをスキップ",
    )
    parser.add_argument(
        "--docs-only",
        action="store_true",
        help="既存の変更に対してDocumenter/Explainerのみ実行",
    )
    
    args = parser.parse_args()
    
    # カラー出力設定
    set_color_enabled(not args.no_color)
    
    # 履歴表示
    if args.history:
        show_history()
        return 0
    
    # テンプレート一覧
    if args.list_templates:
        templates = list_templates()
        if templates:
            log_info("利用可能なテンプレート:")
            for t in templates:
                print(f"  - {t}", file=sys.stderr)
        else:
            log_info("テンプレートがありません。")
        return 0
    
    # テンプレート読み込み
    template_vars: dict[str, str] = {}
    if args.var:
        for var in args.var:
            if "=" in var:
                key, value = var.split("=", 1)
                template_vars[key] = value
    
    if args.template:
        template = load_template(args.template)
        if not template:
            log_error(f"テンプレートが見つかりません: {args.template}")
            return 1
        
        # テンプレート変数を展開
        if "goal" in template:
            args.goal = expand_template_vars(template["goal"], template_vars)
        if "test" in template:
            args.test = template["test"]
        if "max_iters" in template:
            args.max_iters = template["max_iters"]
    
    # テンプレート保存
    if args.save_template:
        if not args.goal:
            log_error("--goal が必要です")
            return 1
        config = {
            "name": args.save_template,
            "goal": args.goal,
            "test": args.test or "",
            "max_iters": args.max_iters,
        }
        save_template(args.save_template, config)
        return 0
    
    # 履歴から再実行
    if args.replay:
        entry = get_history_entry(args.replay)
        if not entry:
            log_error(f"履歴エントリが見つかりません: {args.replay}")
            return 1
        args.goal = entry.get("goal", "")
        log_info(f"履歴から再実行: {args.goal}")
    
    # ゴール必須チェック
    if not args.goal and not args.resume and not args.docs_only:
        log_error("--goal が必要です（または --resume / --docs-only）")
        return 1
    
    # ========================================================================
    # A) 事前チェック
    # ========================================================================
    log_step("事前チェック")
    
    # Codex ログイン状態チェック
    log_info("Codex CLIのログイン状態を確認中...")
    is_logged_in, is_chatgpt = check_codex_login()
    
    if not is_logged_in:
        log_error("Codex CLIにログインしていません。")
        log_error("以下のコマンドでログインしてください:")
        log_error("  codex login")
        return 1
    
    log_info("Codex CLIにログイン済みです。")
    
    if not is_chatgpt:
        log_warn("ChatGPT認証ではなくAPIキー認証の可能性があります。")
        log_warn("このスクリプトはChatGPT Pro/Plus認証を想定しています。")
    
    # Gitリポジトリチェック
    repo_root = get_git_root()
    if repo_root is None:
        log_error("Gitリポジトリ内で実行してください。")
        return 1
    
    log_info(f"リポジトリルート: {repo_root}")
    
    # 作業ツリーがcleanかチェック（resume/docs-only時はスキップ）
    if not args.resume and not args.docs_only and not is_git_clean():
        log_error("作業ツリーがdirtyです。")
        log_error("コミットまたはスタッシュしてからやり直してください。")
        log_error("  git status で状態を確認")
        log_error("  git stash で一時退避")
        return 1
    
    if not args.resume and not args.docs_only:
        log_info("作業ツリーはcleanです。")
    
    # .codex_loop ディレクトリを作成
    loop_dir = repo_root / CODEX_LOOP_DIR
    loop_dir.mkdir(parents=True, exist_ok=True)
    log_info(f"作業ディレクトリ: {loop_dir}")
    
    # 状態復元
    state: LoopState | None = None
    if args.resume:
        state = load_state(loop_dir)
        if not state:
            log_error("保存された状態が見つかりません。")
            return 1
        args.goal = state.goal
        args.max_iters = state.max_iters
        log_info(f"状態を復元しました: イテレーション {state.current_iteration}/{state.max_iters}")
    
    # ブランチ作成
    original_branch = get_current_branch()
    if not args.no_branch and not args.resume and not args.docs_only:
        if args.branch:
            branch_name = args.branch
        else:
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            branch_name = f"codex/loop-{timestamp}"
        
        if args.dry_run:
            log_dry_run(f"ブランチ作成: {branch_name}")
        else:
            log_info(f"ブランチを作成: {branch_name}")
            if not create_branch(branch_name):
                log_error(f"ブランチの作成に失敗しました: {branch_name}")
                return 1
    elif args.resume and state:
        branch_name = state.branch_name
    else:
        log_warn("--no-branch が指定されました。現在のブランチで実行します。")
        branch_name = original_branch
    
    # スキーマファイルを生成
    plan_schema_path, review_schema_path, documenter_schema_path, explainer_schema_path = ensure_schemas(loop_dir)
    log_info(f"スキーマを生成しました: {plan_schema_path.parent}")
    
    # docs-onlyモード
    if args.docs_only:
        log_step("Documenter/Explainerのみ実行")
        plan = {"overview": "[docs-only]", "tasks": [], "test_plan": "", "done_definition": ""}
        doc_data = run_documenter(
            repo_root=repo_root,
            loop_dir=loop_dir,
            goal=args.goal or "[docs-only]",
            plan=plan,
            approval_mode=args.approval_mode,
            sandbox_mode=args.reviewer_sandbox,
            model=args.model,
            documenter_schema_path=documenter_schema_path,
            dry_run=args.dry_run,
        )
        if doc_data:
            run_explainer(
                repo_root=repo_root,
                loop_dir=loop_dir,
                goal=args.goal or "[docs-only]",
                plan=plan,
                doc_data=doc_data,
                approval_mode=args.approval_mode,
                sandbox_mode=args.reviewer_sandbox,
                model=args.model,
                explainer_schema_path=explainer_schema_path,
                dry_run=args.dry_run,
            )
        log_info(f"\n作業ディレクトリ: {loop_dir}")
        return 0
    
    # ========================================================================
    # B) Plannerステップ
    # ========================================================================
    if state:
        plan = state.plan
        feedback = state.feedback
        start_iteration = state.current_iteration + 1
        if args.from_iter:
            start_iteration = args.from_iter
    else:
        plan = run_planner(
            repo_root=repo_root,
            loop_dir=loop_dir,
            goal=args.goal,
            approval_mode=args.approval_mode,
            sandbox_mode=args.planner_sandbox,
            model=args.model,
            plan_schema_path=plan_schema_path,
            dry_run=args.dry_run,
        )
        
        if plan is None:
            log_error("Plannerステップが失敗しました。")
            log_info(f"ログを確認してください: {loop_dir}")
            return 1
        
        log_info("計画:")
        log_info(f"  概要: {plan.get('overview', 'N/A')}")
        log_info(f"  タスク数: {len(plan.get('tasks', []))}")
        
        feedback = None
        start_iteration = 1
        
        # インタラクティブ確認
        if args.interactive:
            if not ask_continue("Planner完了。続行しますか?"):
                # 状態を保存
                state = LoopState(
                    goal=args.goal,
                    plan=plan,
                    current_iteration=0,
                    max_iters=args.max_iters,
                    branch_name=branch_name,
                    feedback=None,
                )
                save_state(loop_dir, state)
                log_info("状態を保存しました。--resume で再開できます。")
                return 0
    
    # プログレスバー初期化
    progress_bar = ProgressBar()
    
    # ========================================================================
    # メインループ: Coder -> Tests -> Reviewer
    # ========================================================================
    for iteration in range(start_iteration, args.max_iters + 1):
        # プログレス表示
        steps_status = {
            "planner": iteration > 1 or state is not None,
            "coder": False,
            "tests": False,
            "reviewer": False,
        }
        print("\n" + progress_bar.render_box(args.goal, iteration, args.max_iters, steps_status), file=sys.stderr)
        
        log_info(f"\n{'#'*60}")
        log_info(f"# イテレーション {iteration}/{args.max_iters}")
        log_info(f"{'#'*60}")
        
        # 状態保存
        if not args.dry_run:
            state = LoopState(
                goal=args.goal,
                plan=plan,
                current_iteration=iteration - 1,
                max_iters=args.max_iters,
                branch_name=branch_name,
                feedback=feedback,
            )
            save_state(loop_dir, state)
        
        # C) Coderステップ
        steps_status["coder"] = True
        if not run_coder(
            repo_root=repo_root,
            loop_dir=loop_dir,
            goal=args.goal,
            plan=plan,
            feedback=feedback,
            iteration=iteration,
            approval_mode=args.approval_mode,
            sandbox_mode=args.coder_sandbox,
            model=args.model,
            dry_run=args.dry_run,
        ):
            log_error("Coderステップが失敗しました。")
            log_info(f"ログを確認してください: {loop_dir}")
            return 1
        
        # インタラクティブ確認
        if args.interactive:
            if not ask_continue("Coder完了。続行しますか?"):
                return 0
        
        # D) Testsステップ
        steps_status["tests"] = True
        test_result = run_tests(
            repo_root=repo_root,
            loop_dir=loop_dir,
            test_command=args.test,
            iteration=iteration,
            dry_run=args.dry_run,
        )
        
        # E) Reviewerステップ
        steps_status["reviewer"] = True
        review = run_reviewer(
            repo_root=repo_root,
            loop_dir=loop_dir,
            goal=args.goal,
            plan=plan,
            test_result=test_result,
            iteration=iteration,
            approval_mode=args.approval_mode,
            sandbox_mode=args.reviewer_sandbox,
            model=args.model,
            review_schema_path=review_schema_path,
            dry_run=args.dry_run,
        )
        
        if review is None:
            log_error("Reviewerステップが失敗しました。")
            log_info(f"ログを確認してください: {loop_dir}")
            return 1
        
        log_info(f"レビュー結果: {review.verdict}")
        log_info(f"  要約: {review.summary}")
        
        # インタラクティブ確認
        if args.interactive:
            if not ask_continue("Reviewer完了。続行しますか?"):
                return 0
        
        # 収束条件チェック
        if test_result.exit_code == 0 and review.verdict == "APPROVE":
            log_success("\n" + "="*60)
            log_success("成功！テストが通り、レビューが承認されました。")
            log_success("="*60)
            
            if not args.no_commit and not args.dry_run:
                log_info("変更をコミットします...")
                if commit_changes(review.summary):
                    log_success("コミットが完了しました。")
                    
                    # Documenter/Explainer実行
                    if not args.no_docs:
                        doc_data = run_documenter(
                            repo_root=repo_root,
                            loop_dir=loop_dir,
                            goal=args.goal,
                            plan=plan,
                            approval_mode=args.approval_mode,
                            sandbox_mode=args.reviewer_sandbox,
                            model=args.model,
                            documenter_schema_path=documenter_schema_path,
                            dry_run=args.dry_run,
                        )
                        if doc_data:
                            run_explainer(
                                repo_root=repo_root,
                                loop_dir=loop_dir,
                                goal=args.goal,
                                plan=plan,
                                doc_data=doc_data,
                                approval_mode=args.approval_mode,
                                sandbox_mode=args.reviewer_sandbox,
                                model=args.model,
                                explainer_schema_path=explainer_schema_path,
                                dry_run=args.dry_run,
                            )
                else:
                    log_warn("コミットに失敗しました（変更がない可能性があります）。")
            elif args.dry_run:
                log_dry_run("コミット予定")
            else:
                log_info("--no-commit が指定されたため、コミットをスキップします。")
            
            # 履歴に追加
            if not args.dry_run:
                add_history_entry(args.goal, "成功", iteration)
            
            log_info(f"\n作業ディレクトリ: {loop_dir}")
            return 0
        
        # 失敗時: フィードバックを次のCoderに渡す
        log_info("レビューで問題が指摘されました。次のイテレーションに進みます。")
        if review.blocking_issues:
            log_info("ブロッキングな問題:")
            for issue in review.blocking_issues:
                log_info(f"  - {issue}")
        
        feedback = review.raw_json
    
    # max-itersに到達
    log_error(f"\n最大イテレーション数 ({args.max_iters}) に到達しました。")
    
    # 履歴に追加
    if not args.dry_run:
        add_history_entry(args.goal, "失敗", args.max_iters)
    
    log_info(f"作業ディレクトリを確認してください: {loop_dir}")
    log_info("手動で続行するか、--max-iters を増やして再実行してください。")
    
    return 1


if __name__ == "__main__":
    sys.exit(main())
