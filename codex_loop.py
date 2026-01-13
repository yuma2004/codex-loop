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
import shlex
import shutil
import signal
import subprocess
import sys
import locale
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple
# ============================================================================
# 定数・型定義
# ============================================================================
__version__ = "1.0.0"
CODEX_LOOP_DIR = ".codex_loop"
SCHEMAS_DIR = "schemas"
DOCS_DIR = "docs"
HISTORY_FILE = "history.json"
STATE_FILE = "state.json"
USER_CONFIG_DIR = Path.home() / ".codex_loop"
TEMPLATES_DIR = USER_CONFIG_DIR / "templates"
DEFAULT_TEMPLATES = {
    "bugfix": "\n".join([
        "name: Bugfix",
        "goal: \"Fix issue #{issue}\"",
        "test: \"python -m pytest -q\"",
        "max_iters: 5",
        "",
    ]),
    "feature": "\n".join([
        "name: Feature",
        "goal: \"Implement #{feature_name}\"",
        "test: \"python -m pytest -q\"",
        "max_iters: 5",
        "",
    ]),
    "refactor": "\n".join([
        "name: Refactor",
        "goal: \"Refactor #{target}\"",
        "test: \"python -m pytest -q\"",
        "max_iters: 3",
        "",
    ]),
    "docs": "\n".join([
        "name: Docs",
        "goal: \"Update documentation for #{target}\"",
        "test: \"\"",
        "max_iters: 2",
        "",
    ]),
}
SandboxMode = Literal["read-only", "workspace-write", "danger-full-access"]
DEFAULT_SUBPROCESS_ENCODING: str | None = None
_codex_path: str | None = None
_codex_use_npx: bool = False

def set_default_encoding(encoding: str | None) -> None:
    global DEFAULT_SUBPROCESS_ENCODING
    DEFAULT_SUBPROCESS_ENCODING = encoding

def get_default_encoding() -> str:
    if DEFAULT_SUBPROCESS_ENCODING:
        return DEFAULT_SUBPROCESS_ENCODING
    try:
        enc = locale.getpreferredencoding(False)
    except Exception:
        enc = None
    return enc or "utf-8"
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
    "additionalProperties": False,
    "properties": {
        "overview": {
            "type": "string",
            "description": "実装計画の概要"
        },
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "integer"},
                    "description": {"type": "string"},
                    "files": {
                        "type": "array",
                        "items": {"type": "string"}
                    }
                },
                "required": ["id", "description", "files"]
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
    "additionalProperties": False,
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
    "additionalProperties": False,
    "properties": {
        "architecture_diagram": {"type": "string"},
        "data_flow_diagram": {"type": "string"},
        "changes_summary": {
            "type": "array",
            "items": {
            "type": "object",
            "additionalProperties": False,
                "properties": {
                    "file": {"type": "string"},
                    "change_type": {"type": "string"},
                    "description": {"type": "string"}
                },
                "required": ["file", "change_type", "description"]
            }
        },
        "design_decisions": {
            "type": "array",
            "items": {"type": "string"}
        }
    },
    "required": ["architecture_diagram", "data_flow_diagram", "changes_summary", "design_decisions"]
}
EXPLAINER_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "overview": {"type": "string"},
        "step_by_step": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "title": {"type": "string"},
                    "explanation": {"type": "string"},
                    "code_snippet": {"type": "string"}
                },
                "required": ["title", "explanation", "code_snippet"]
            }
        },
        "patterns_used": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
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
                "additionalProperties": False,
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
                "additionalProperties": False,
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
    "required": ["overview", "step_by_step", "patterns_used", "glossary", "faq", "next_steps"]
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
    pending_success: bool = False
# ============================================================================
# カラー出力ユーティリティ
# ============================================================================

class ColorOutput:
    """カラー出力管理"""
    
    def __init__(self, enabled: bool = True, force: bool = False):
        self.enabled = enabled and (force or sys.stderr.isatty())
    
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

def set_color_enabled(enabled: bool, force: bool = False) -> None:
    """カラー出力の有効/無効を設定"""
    global _color_output
    _color_output = ColorOutput(enabled, force)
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

def _supports_unicode() -> bool:
    """
    ターミナルがUnicode文字をサポートしているかチェック
    """
    if sys.platform != "win32":
        return True
    
    # Windows Terminal や新しいコンソールはUnicodeをサポート
    # 環境変数でチェック
    if os.environ.get("WT_SESSION"):  # Windows Terminal
        return True
    if os.environ.get("TERM_PROGRAM"):  # VSCode等
        return True
    if os.environ.get("ANSICON"):  # ANSICON使用時
        return True
    
    # コンソールのコードページをチェック
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        # 65001 = UTF-8
        if kernel32.GetConsoleOutputCP() == 65001:
            return True
    except Exception:
        pass
    
    # デフォルトではASCIIフォールバック
    return False

def _get_display_width(text: str) -> int:
    """
    文字列の表示幅を計算する
    
    全角文字（日本語など）は2文字分、半角文字は1文字分として計算
    """
    width = 0
    for char in text:
        # Unicodeのカテゴリーをチェック
        # CJK文字や全角文字は幅2とカウント
        code = ord(char)
        if (
            (0x1100 <= code <= 0x115F) or  # Hangul Jamo
            (0x2E80 <= code <= 0x9FFF) or  # CJK
            (0xAC00 <= code <= 0xD7AF) or  # Hangul Syllables
            (0xF900 <= code <= 0xFAFF) or  # CJK Compatibility Ideographs
            (0xFE10 <= code <= 0xFE1F) or  # Vertical Forms
            (0xFE30 <= code <= 0xFE6F) or  # CJK Compatibility Forms
            (0xFF00 <= code <= 0xFF60) or  # Fullwidth Forms
            (0xFFE0 <= code <= 0xFFE6) or  # Fullwidth Forms
            (0x20000 <= code <= 0x2FFFF)   # CJK Extension
        ):
            width += 2
        else:
            width += 1
    return width

def _pad_to_width(text: str, target_width: int) -> str:
    """
    文字列を指定した表示幅になるようにパディングする
    """
    current_width = _get_display_width(text)
    if current_width >= target_width:
        return text
    return text + " " * (target_width - current_width)

class ProgressBar:
    """プログレスバー表示"""
    
    def __init__(self, width: int = 50, use_unicode: bool | None = None):
        self.width = width
        if use_unicode is None:
            self.use_unicode = _supports_unicode()
        else:
            self.use_unicode = use_unicode
        
        # Unicode文字とASCIIフォールバック
        if self.use_unicode:
            self.filled_char = "█"
            self.empty_char = "░"
            self.box_tl = "╔"
            self.box_tr = "╗"
            self.box_bl = "╚"
            self.box_br = "╝"
            self.box_h = "═"
            self.box_v = "║"
            self.box_lt = "╠"
            self.box_rt = "╣"
            self.check = "✓"
            self.current = "◎"
        else:
            self.filled_char = "#"
            self.empty_char = "-"
            self.box_tl = "+"
            self.box_tr = "+"
            self.box_bl = "+"
            self.box_br = "+"
            self.box_h = "-"
            self.box_v = "|"
            self.box_lt = "+"
            self.box_rt = "+"
            self.check = "x"
            self.current = "*"
    
    def _status_marker(self, status: str) -> str:
        if status == "done":
            return f"[{self.check}]"
        if status == "current":
            return f"[{self.current}]"
        return "[ ]"
    def render(self, current: int, total: int, label: str = "") -> str:
        """プログレスバーをレンダリング"""
        if total == 0:
            percent = 0
        else:
            percent = int((current / total) * 100)
        
        filled = int(self.width * current / total) if total > 0 else 0
        bar = self.filled_char * filled + self.empty_char * (self.width - filled)
        
        result = f"{bar} {percent}%"
        if label:
            result = f"{label}: {result}"
        return result
    
    def render_box(self, goal: str, iteration: int, max_iters: int, 
                   steps: dict[str, bool]) -> str:
        """ボックス形式でプログレスを表示"""
        BOX_WIDTH = 58  # ボックスの内部幅
        
        # ゴール文字列を切り詰め（表示幅ベース）
        goal_display = goal
        goal_width = _get_display_width(goal_display)
        max_goal_width = BOX_WIDTH - 14  # "codex-loop: " の分を引く
        
        if goal_width > max_goal_width:
            # 表示幅がオーバーする場合は切り詰め
            truncated = ""
            current_width = 0
            for char in goal:
                char_width = _get_display_width(char)
                if current_width + char_width > max_goal_width - 3:  # "..." の分
                    break
                truncated += char
                current_width += char_width
            goal_display = truncated + "..."
        
        lines = []
        lines.append(self.box_tl + self.box_h * BOX_WIDTH + self.box_tr)
        
        # ゴール行
        goal_line = f"codex-loop: {goal_display}"
        goal_line_padded = _pad_to_width(goal_line, BOX_WIDTH - 2)
        lines.append(f"{self.box_v} {goal_line_padded} {self.box_v}")
        
        lines.append(self.box_lt + self.box_h * BOX_WIDTH + self.box_rt)
        
        # イテレーション行
        iter_line = f"Iteration: {iteration}/{max_iters}"
        iter_line_padded = _pad_to_width(iter_line, BOX_WIDTH - 2)
        lines.append(f"{self.box_v} {iter_line_padded} {self.box_v}")
        
        # プログレスバー行
        progress = self.render(iteration, max_iters)
        progress_padded = _pad_to_width(progress, BOX_WIDTH - 2)
        lines.append(f"{self.box_v} {progress_padded} {self.box_v}")
        
        lines.append(self.box_lt + self.box_h * BOX_WIDTH + self.box_rt)
        
        # ステップ行
        step_chars = []
        step_chars.append(self._status_marker(steps.get("planner", "pending")))
        step_chars.append("Planner")
        step_chars.append(self._status_marker(steps.get("coder", "pending")))
        step_chars.append("Coder")
        step_chars.append(self._status_marker(steps.get("tests", "pending")))
        step_chars.append("Tests")
        step_chars.append(self._status_marker(steps.get("reviewer", "pending")))
        step_chars.append("Reviewer")
        
        step_line = " ".join(step_chars)
        step_line_padded = _pad_to_width(step_line, BOX_WIDTH - 2)
        lines.append(f"{self.box_v} {step_line_padded} {self.box_v}")
        
        lines.append(self.box_bl + self.box_h * BOX_WIDTH + self.box_br)
        
        return "\n".join(lines)
# ============================================================================
# ユーティリティ関数
# ============================================================================

def find_codex_path() -> tuple[str, bool]:
    """Find the Codex CLI path."""
    env_path = os.environ.get("CODEX_PATH")
    if env_path:
        return env_path, False

    codex_path = shutil.which("codex")
    if codex_path:
        return codex_path, False
    if sys.platform == "win32":
        npm_paths = [
            Path.home() / "AppData" / "Roaming" / "npm" / "codex.cmd",
            Path.home() / "AppData" / "Roaming" / "npm" / "codex",
            Path(os.environ.get("APPDATA", "")) / "npm" / "codex.cmd",
        ]
        for npm_path in npm_paths:
            if npm_path.exists():
                return str(npm_path), False
    return "codex", False

def get_codex_path() -> tuple[str, bool]:
    """
    Codex CLIのパスを取得（キャッシュ付き）
    Returns:
        tuple[str, bool]: (パス, npx経由かどうか)
    """
    global _codex_path, _codex_use_npx
    if _codex_path is None:
        _codex_path, _codex_use_npx = find_codex_path()
    return _codex_path, _codex_use_npx

def _handle_command_not_found(command: str) -> None:
    """Print a friendly error and exit when a command is missing."""
    if command == "codex":
        log_error("Codex CLI not found. Install it and ensure it is on PATH.")
        log_error("  Example: npm install -g @openai/codex  or  pip install codex")
    elif command == "git":
        log_error("Git not found. Install it and ensure it is on PATH.")
        log_error("  https://git-scm.com/downloads")
    else:
        log_error(f"Command not found: {command}")
    log_error("Check your PATH and installation.")
    sys.exit(1)

def _resolve_windows_command(cmd: list[str]) -> list[str]:
    """Windows?cmd.exe??????????????????"""
    if not cmd:
        return cmd
    exe = cmd[0]
    exe_path = exe
    if not Path(exe).is_absolute():
        found = shutil.which(exe)
        if found:
            exe_path = found
    if exe_path.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", exe_path] + cmd[1:]
    return [exe_path] + cmd[1:]

def run_command(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    input_text: str | None = None,
    capture: bool = True,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """???????"""
    # ??????????????
    if not cmd:
        raise ValueError("???????????")
    # codex?????????????????
    is_codex_cmd = cmd[0] == "codex"
    if is_codex_cmd:
        codex_path, use_npx = get_codex_path()
        if use_npx:
            # npx???codex???
            cmd = ["npx", "codex"] + cmd[1:]
        else:
            # ???????????????????????????
            cmd = [codex_path] + cmd[1:]
    try:
        if sys.platform == "win32":
            cmd = _resolve_windows_command(cmd)
        encoding = "utf-8" if is_codex_cmd else get_default_encoding()
        return subprocess.run(
            cmd,
            cwd=cwd,
            input=input_text,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            text=True,
            check=check,
            encoding=encoding,
            errors="replace",  # ???????????????
            shell=False,
        )
    except FileNotFoundError:
        _handle_command_not_found(cmd[0] if isinstance(cmd, list) and cmd else str(cmd))
        raise

def _run_raw_command(cmd: list[str]) -> subprocess.CompletedProcess[str] | None:
    """???????????????????None?"""
    try:
        if sys.platform == "win32":
            cmd = _resolve_windows_command(cmd)
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding=get_default_encoding(),
            errors="replace",
            shell=False,
        )
    except FileNotFoundError:
        return None

def run_self_check() -> int:
    """codex/git ????????????"""
    checks = [
        ("codex", ["codex", "--version"]),
        ("git", ["git", "--version"]),
    ]
    ok_all = True
    for name, cmd in checks:
        result = _run_raw_command(cmd)
        if result is None:
            log_error(f"{name} ????????")
            ok_all = False
            continue
        output = (result.stdout or result.stderr or "").strip()
        if result.returncode != 0:
            log_error(f"{name} ?????????? (exit code: {result.returncode})")
            if output:
                log_error(output)
            ok_all = False
            continue
        log_info(f"{name}: {output}")
    return 0 if ok_all else 1

def check_codex_capabilities(required_flags: list[str]) -> bool:
    """Check codex exec --help for required flags."""
    result = run_command(["codex", "exec", "--help"])
    if result.returncode != 0:
        log_error("Failed to run codex exec --help")
        if result.stderr:
            log_error(result.stderr.strip())
        return False
    help_text = (result.stdout or "") + (result.stderr or "")
    missing = [flag for flag in required_flags if flag not in help_text]
    if missing:
        log_error("Codex CLI is missing required flags: " + ", ".join(missing))
        log_error("Please update Codex CLI.")
        return False
    return True

def codex_supports_flag(flag: str) -> bool:
    """Return True if codex exec --help contains the flag."""
    result = run_command(["codex", "exec", "--help"])
    if result.returncode != 0:
        return False
    help_text = (result.stdout or "") + (result.stderr or "")
    return flag in help_text

def normalize_git_root_path(git_root: str, platform: str | None = None) -> str:
    platform = platform or sys.platform
    if platform == "win32" and git_root.startswith("/"):
        if git_root.startswith("/cygdrive/") and len(git_root) > 11:
            drive_letter = git_root[10].upper()
            return f"{drive_letter}:{git_root[11:]}"
        if len(git_root) >= 3 and git_root[2] == "/":
            drive_letter = git_root[1].upper()
            return f"{drive_letter}:{git_root[2:]}"
    return git_root

def get_git_root() -> Path | None:
    """Gitリポジトリのルートを取得"""
    result = run_command(["git", "rev-parse", "--show-toplevel"])
    if result.returncode != 0:
        return None
    git_root = (result.stdout or "").strip()
    if not git_root:
        return None
    # Windows環境での対応
    # Git for WindowsはUnixスタイルのパス（/c/Users/...）を返すことがある
    git_root = normalize_git_root_path(git_root)
    path = Path(git_root)
    # パスを正規化して返す
    try:
        return path.resolve()
    except Exception:
        return path

def is_git_clean() -> bool:
    """作業ツリーがcleanかチェック"""
    result = run_command(["git", "status", "--porcelain"])
    return result.returncode == 0 and (result.stdout or "").strip() == ""

def return_to_branch(branch_name: str) -> None:
    """Return to the original branch when requested."""
    if not branch_name:
        return
    result = run_command(["git", "checkout", branch_name])
    if result.returncode != 0:
        log_warn(f"Failed to return to branch: {branch_name}")

def get_current_branch() -> str:
    """現在のブランチ名を取得"""
    result = run_command(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    return (result.stdout or "HEAD").strip() if result.returncode == 0 else "HEAD"

def sanitize_branch_name(name: str) -> str:
    """
    ブランチ名をサニタイズする
    
    Gitのブランチ名に使用できない文字を除去・置換する
    """
    # 使用可能な文字以外を除去
    # Git ブランチ名: 英数字、-、_、/、. が許可される
    sanitized = ""
    for char in name:
        if char.isalnum() or char in "-_/.":
            sanitized += char
        elif char == " ":
            sanitized += "-"
        # その他の文字は無視
    
    # 連続するスラッシュや先頭/末尾のスラッシュを除去
    while "//" in sanitized:
        sanitized = sanitized.replace("//", "/")
    sanitized = sanitized.strip("/")
    
    # 先頭/末尾のドットやハイフンを除去
    sanitized = sanitized.strip(".-")
    
    # 空になった場合はデフォルト値
    if not sanitized:
        sanitized = "codex-branch"
    
    return sanitized

def create_branch(branch_name: str) -> str | None:
    """新しいブランチを作成してチェックアウト"""
    # ブランチ名をサニタイズ
    safe_branch_name = sanitize_branch_name(branch_name)
    if safe_branch_name != branch_name:
        log_info(f"ブランチ名をサニタイズしました: {branch_name} -> {safe_branch_name}")
    
    result = run_command(["git", "checkout", "-b", safe_branch_name])
    return safe_branch_name if result.returncode == 0 else None

def get_git_diff() -> str:
    """現在のgit diffを取得"""
    result = run_command(["git", "diff"])
    return (result.stdout or "") if result.returncode == 0 else ""

def get_git_diff_staged() -> str:
    """ステージ済みのgit diffを取得"""
    result = run_command(["git", "diff", "--cached"])
    return (result.stdout or "") if result.returncode == 0 else ""
# ============================================================================
# Codex CLI 関連
# ============================================================================

def get_git_status_porcelain() -> str:
    """git status --porcelain ???"""
    result = run_command(["git", "status", "--porcelain"])
    return (result.stdout or "") if result.returncode == 0 else ""

def get_git_diff_for_review() -> str:
    """??????????????/????/??????????"""
    parts: list[str] = []
    diff = get_git_diff()
    if diff.strip():
        parts.append("## git diff\n" + diff)
    staged = get_git_diff_staged()
    if staged.strip():
        parts.append("## git diff --cached\n" + staged)
    status = get_git_status_porcelain()
    if status.strip():
        parts.append("## git status --porcelain\n" + status)
    if not parts:
        return "(no changes detected)"
    return "\n\n".join(parts)

def get_git_diff_for_docs() -> str:
    parts: list[str] = []
    diff = get_git_diff()
    if diff.strip():
        parts.append(diff)
    staged = get_git_diff_staged()
    if staged.strip():
        parts.append(staged)
    if not parts:
        return "(no changes detected)"
    return "\n".join(parts)


def truncate_text_lines(text: str, max_lines: int) -> str:
    if max_lines <= 0:
        return text
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text
    head = lines[:max_lines]
    note = f"\n... (truncated, {len(lines)} lines total)"
    return "\n".join(head) + note

def check_codex_login() -> tuple[bool, bool]:
    """
    Codex CLIのログイン状態をチェック
    Returns:
        tuple[bool, bool]: (ログイン済みか, ChatGPT認証らしいか)
    """
    if os.environ.get("CODEX_API_KEY"):
        return True, False
    result = run_command(["codex", "login", "status"])
    if result.returncode != 0:
        return False, False
    # stdout/stderrがNoneの場合に備えて空文字列にフォールバック
    stdout = (result.stdout or "").lower()
    stderr = (result.stderr or "").lower()
    output = stdout + stderr
    is_chatgpt = "chatgpt" in output or "pro" in output or "plus" in output
    return True, is_chatgpt

def build_codex_command(
    repo_root: Path,
    sandbox_mode: SandboxMode,
    output_last_message: Path | None = None,
    output_schema: Path | None = None,
    model: str | None = None,
    full_auto: bool = False,
    approval_mode: str | None = None,
    search: bool | None = None,
    json_output: bool = False,
) -> list[str]:
    """Codex CLIコマンドを構築"""
    cmd = ["codex", "exec"]
    # 作業ディレクトリ
    cmd.extend(["--cd", str(repo_root)])
    # カラー出力無効
    cmd.extend(["--color", "never"])
    # サンドボックスモード
    cmd.extend(["--sandbox", sandbox_mode])
    # ????????approval policy / sandbox????
    if full_auto:
        cmd.append("--full-auto")
    if approval_mode:
        cmd.extend(["--ask-for-approval", approval_mode])
    if search is True:
        cmd.append("--search")
    elif search is False:
        cmd.append("--no-search")
    if json_output:
        cmd.append("--json")
    # モデル指定
    if model:
        cmd.extend(["--model", model])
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
    stderr_file: Path | None = None,
    dry_run: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Codex CLIを実行"""
    if dry_run:
        log_dry_run(f"実行予定: {' '.join(cmd)}")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    
    result = run_command(cmd, input_text=prompt)
    
    if stdout_file:
        # stdoutがNoneの場合は空文字列を書き込む
        stdout_file.write_text(result.stdout or "", encoding="utf-8")
    
    if stderr_file:
        stderr_file.write_text(result.stderr or "", encoding="utf-8")
    return result
# ============================================================================
# テンプレート機能
# ============================================================================

def get_builtin_templates_dir() -> Path | None:
    """
    組み込みテンプレートディレクトリを取得
    
    以下の順序で検索:
    1. スクリプトと同じディレクトリの templates/
    2. 現在の作業ディレクトリの templates/
    """
    # スクリプトと同じディレクトリ
    script_dir = Path(__file__).parent
    builtin_dir = script_dir / "templates"
    if builtin_dir.exists() and builtin_dir.is_dir():
        return builtin_dir
    
    # 現在の作業ディレクトリ
    cwd_dir = Path.cwd() / "templates"
    if cwd_dir.exists() and cwd_dir.is_dir():
        return cwd_dir
    
    return None

def ensure_templates_dir() -> Path:
    """ユーザーテンプレートディレクトリを確保"""
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    if not any(TEMPLATES_DIR.glob("*.yaml")):
        for name, content in DEFAULT_TEMPLATES.items():
            (TEMPLATES_DIR / f"{name}.yaml").write_text(content, encoding="utf-8")
    return TEMPLATES_DIR

def list_templates() -> list[str]:
    """利用可能なテンプレート一覧を取得"""
    templates = set()
    
    # ユーザーテンプレート
    user_templates_dir = ensure_templates_dir()
    for f in user_templates_dir.glob("*.yaml"):
        templates.add(f.stem)
    
    # 組み込みテンプレート
    builtin_dir = get_builtin_templates_dir()
    if builtin_dir:
        for f in builtin_dir.glob("*.yaml"):
            templates.add(f.stem)
    
    return sorted(templates)

def load_template(name: str) -> dict[str, Any] | None:
    """テンプレートを読み込む"""
    # まずユーザーテンプレートを検索
    user_template_path = ensure_templates_dir() / f"{name}.yaml"
    
    # 組み込みテンプレートも検索
    builtin_dir = get_builtin_templates_dir()
    builtin_template_path = builtin_dir / f"{name}.yaml" if builtin_dir else None
    
    # ユーザーテンプレートを優先
    template_path: Path | None = None
    if user_template_path.exists():
        template_path = user_template_path
    elif builtin_template_path and builtin_template_path.exists():
        template_path = builtin_template_path
    
    if template_path is None:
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
    except Exception as e:
        log_error(f"テンプレート保存エラー: {e}")
        return False
    log_info(f"テンプレートを保存しました: {template_path}")
    return True

def expand_template_vars(text: str, vars: dict[str, str]) -> str:
    """???????????"""
    result = text
    for key, value in vars.items():
        result = result.replace(f"#{{{key}}}", value)
        result = result.replace(f"{{{{{key}}}}}", value)
        result = result.replace(f"#{key}", value)
    return result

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

def _truncate_to_width(text: str, max_width: int) -> str:
    """
    文字列を指定した表示幅に切り詰める
    """
    current_width = 0
    result = ""
    for char in text:
        char_width = _get_display_width(char)
        if current_width + char_width > max_width:
            break
        result += char
        current_width += char_width
    return result

def show_history() -> None:
    """履歴を表示"""
    history = load_history()
    if not history:
        log_info("履歴がありません。")
        return
    
    # ヘッダー
    header_id = _pad_to_width("ID", 4)
    header_date = _pad_to_width("日時", 18)
    header_goal = _pad_to_width("ゴール", 38)
    header_result = "結果"
    print(f"{header_id} {header_date} {header_goal} {header_result}", file=sys.stderr)
    print("-" * 80, file=sys.stderr)
    
    for entry in reversed(history[-20:]):  # 最新20件
        entry_id = str(entry.get("id", "?"))
        timestamp = entry.get("timestamp", "")
        if timestamp:
            try:
                dt = datetime.fromisoformat(timestamp)
                timestamp = dt.strftime("%Y-%m-%d %H:%M")
            except Exception:
                pass
        
        goal = entry.get("goal", "")
        goal = _truncate_to_width(goal, 36)
        
        result = entry.get("result", "")
        iteration = entry.get("iteration")
        if iteration:
            result = f"{result} (iter {iteration})"
        
        # 各カラムをパディング
        col_id = _pad_to_width(entry_id, 4)
        col_date = _pad_to_width(timestamp, 18)
        col_goal = _pad_to_width(goal, 38)
        
        print(f"{col_id} {col_date} {col_goal} {result}", file=sys.stderr)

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
        "pending_success": state.pending_success,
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
            pending_success=state_dict.get("pending_success", False),
        )
    except Exception as e:
        log_error(f"状態読み込みエラー: {e}")
        return None

def clear_state(loop_dir: Path) -> None:
    """保存された状態を削除"""
    state_file = loop_dir / STATE_FILE
    try:
        if state_file.exists():
            state_file.unlink()
    except Exception:
        pass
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

def append_run_log(loop_dir: Path, message: str) -> None:
    """Append a line to the run log."""
    log_path = loop_dir / "run.log"
    timestamp = datetime.now().isoformat(timespec="seconds")
    try:
        with log_path.open("a", encoding="utf-8", errors="ignore") as handle:
            handle.write(f"{timestamp} {message}\n")
    except Exception:
        pass

def log_file_tail(path: Path, max_lines: int = 40) -> None:
    if not path.exists():
        return
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
        tail = "\n".join(content.splitlines()[-max_lines:])
        if tail:
            log_error(tail)
    except Exception:
        pass

def log_next_file(path: Path) -> None:
    log_info(f"Next file to check: {path}")

def save_prompt(loop_dir: Path, name: str, prompt: str, enabled: bool) -> None:
    """Save prompt text when enabled."""
    if not enabled:
        return
    prompts_dir = loop_dir / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    (prompts_dir / name).write_text(prompt, encoding="utf-8")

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
    sandbox_mode: SandboxMode,
    model: str | None,
    plan_schema_path: Path,
    approval_mode: str | None = None,
    search: bool | None = None,
    json_output: bool = False,
    save_prompts: bool = False,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """Plannerステップを実行"""
    log_step("Planner")
    append_run_log(loop_dir, "planner start")
    
    plan_output_path = loop_dir / "plan.json"
    stdout_path = loop_dir / "planner.stdout.txt"
    stderr_path = loop_dir / "planner.stderr.txt"
    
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
    
    save_prompt(loop_dir, "planner.txt", prompt, save_prompts)
    cmd = build_codex_command(
        repo_root=repo_root,
        sandbox_mode=sandbox_mode,
        output_last_message=plan_output_path,
        output_schema=plan_schema_path,
        model=model,
        approval_mode=approval_mode,
        search=search,
        json_output=json_output,
    )
    
    log_info(f"コマンド: {' '.join(cmd)}")
    result = run_codex(cmd, prompt, stdout_file=stdout_path, dry_run=dry_run, stderr_file=stderr_path)
    append_run_log(loop_dir, f"codex exit {result.returncode}")
    
    if dry_run:
        return {"overview": "[DRY-RUN]", "tasks": [], "test_plan": "", "done_definition": ""}
    
    if result.returncode != 0:
        log_error(f"Plannerが失敗しました (exit code: {result.returncode})")
        log_next_file(stderr_path)
        log_file_tail(stderr_path)
        return None
    
    # 出力されたJSONを読み込む
    if plan_output_path.exists():
        try:
            plan = json.loads(plan_output_path.read_text(encoding="utf-8"))
            log_info(f"計画を保存しました: {plan_output_path}")
            return plan
        except json.JSONDecodeError as e:
            log_error(f"output: {plan_output_path}")
            log_error(f"stdout: {stdout_path}")
            log_error(f"stderr: {stderr_path}")
            log_error(f"計画のJSONパースに失敗: {e}")
            log_next_file(plan_output_path)
            log_file_tail(stderr_path)
            return None
    else:
        log_error("計画ファイルが生成されませんでした")
        log_next_file(stdout_path)
        log_file_tail(stderr_path)
        return None

def run_coder(
    repo_root: Path,
    loop_dir: Path,
    goal: str,
    plan: dict[str, Any],
    feedback: dict[str, Any] | None,
    iteration: int,
    sandbox_mode: SandboxMode,
    model: str | None,
    approval_mode: str | None,
    search: bool | None,
    json_output: bool,
    save_prompts: bool,
    dry_run: bool = False,
) -> bool:
    """Coderステップを実行"""
    log_step("Coder", iteration)
    append_run_log(loop_dir, "coder start")
    
    stdout_path = loop_dir / f"coder.iter{iteration}.stdout.txt"
    stderr_path = loop_dir / f"coder.iter{iteration}.stderr.txt"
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
    prompt += "Rules: Follow RULES.md and avoid dangerous commands.\n"
    
    save_prompt(loop_dir, f"coder.iter{iteration}.txt", prompt, save_prompts)
    cmd = build_codex_command(
        repo_root=repo_root,
        sandbox_mode=sandbox_mode,
        model=model,
        full_auto=True,
        approval_mode=approval_mode,
        search=search,
        json_output=json_output,
    )
    log_info(f"コマンド: {' '.join(cmd)}")
    result = run_codex(cmd, prompt, stdout_file=stdout_path, dry_run=dry_run, stderr_file=stderr_path)
    append_run_log(loop_dir, f"codex exit {result.returncode}")
    
    if dry_run:
        return True
    
    if result.returncode != 0:
        log_error(f"Coderが失敗しました (exit code: {result.returncode})")
        log_next_file(stderr_path)
        log_file_tail(stderr_path)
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

def resolve_shell_mode(shell_mode: str) -> str:
    if shell_mode != "auto":
        return shell_mode
    if sys.platform != "win32":
        return "auto"
    if os.environ.get("PSModulePath") or os.environ.get("POWERSHELL_DISTRIBUTION_CHANNEL"):
        return "powershell"
    return "cmd"

def build_shell_command(command: str, shell_mode: str) -> list[str]:
    if shell_mode == "powershell":
        return ["powershell", "-NoProfile", "-Command", command]
    if shell_mode == "cmd":
        return ["cmd", "/c", command]
    return parse_command(command)

def parse_command(command: str) -> list[str]:
    """??????????????????Windows/Unix????"""
    if sys.platform == "win32":
        # Windows?posix=False?????????????
        return shlex.split(command, posix=False)
    # Unix????shlex.split
    return shlex.split(command)

def run_tests(
    repo_root: Path,
    loop_dir: Path,
    test_command: str | None,
    iteration: int,
    shell_mode: str,
    dry_run: bool = False,
) -> TestResult:
    """Testsステップを実行"""
    log_step("Tests", iteration)
    append_run_log(loop_dir, "tests start")
    
    output_path = loop_dir / f"tests.iter{iteration}.txt"
    explicit_skip = test_command is not None and test_command.strip() == ""
    if explicit_skip:
        test_command = None
    
    # テストコマンドの決定
    if test_command is None and not explicit_skip:
        test_command = detect_test_command(repo_root)
    
    if test_command is None:
        if explicit_skip:
            log_warn("テストコマンドが空のためテストをスキップします。")
            output_path.write_text("テストスキップ: テストコマンドが空です\n", encoding="utf-8")
        else:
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
        build_shell_command(test_command, resolve_shell_mode(shell_mode)),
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
    sandbox_mode: SandboxMode,
    model: str | None,
    review_schema_path: Path,
    approval_mode: str | None = None,
    search: bool | None = None,
    json_output: bool = False,
    save_prompts: bool = False,
    max_diff_lines: int = 400,
    dry_run: bool = False,
) -> ReviewResult | None:
    """Reviewerステップを実行"""
    log_step("Reviewer", iteration)
    append_run_log(loop_dir, "reviewer start")
    
    review_output_path = loop_dir / f"review.iter{iteration}.json"
    stdout_path = loop_dir / f"review.iter{iteration}.stdout.txt"
    stderr_path = loop_dir / f"review.iter{iteration}.stderr.txt"
    
    # git diff を取得
    diff_full = "[DRY-RUN]" if dry_run else get_git_diff_for_review()
    diff = truncate_text_lines(diff_full, max_diff_lines)
    
    # テスト結果の整形
    if test_result.skipped:
        test_info = "テストはスキップされました（テストコマンドが検出されませんでした）"
    else:
        test_info = f"""テストコマンド: {test_result.command}
終了コード: {test_result.exit_code}
出力:
{test_result.output}
"""
    
    diff_path = loop_dir / f"diff.used_for_review.iter{iteration}.patch"
    diff_path.write_text(diff_full, encoding="utf-8")
    tests_path = loop_dir / f"tests.used_for_review.iter{iteration}.txt"
    tests_path.write_text(test_info, encoding="utf-8")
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
    prompt += "\nRules: If changes violate RULES.md, respond with CHANGES_REQUESTED.\n"
    
    save_prompt(loop_dir, f"review.iter{iteration}.txt", prompt, save_prompts)
    cmd = build_codex_command(
        repo_root=repo_root,
        sandbox_mode=sandbox_mode,
        output_last_message=review_output_path,
        output_schema=review_schema_path,
        model=model,
        approval_mode=approval_mode,
        search=search,
        json_output=json_output,
    )
    log_info(f"コマンド: {' '.join(cmd)}")
    result = run_codex(cmd, prompt, stdout_file=stdout_path, dry_run=dry_run, stderr_file=stderr_path)
    append_run_log(loop_dir, f"codex exit {result.returncode}")
    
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
        log_next_file(stderr_path)
        log_file_tail(stderr_path)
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
            log_error(f"output: {review_output_path}")
            log_error(f"stdout: {stdout_path}")
            log_error(f"stderr: {stderr_path}")
            log_error(f"レビュー結果のJSONパースに失敗: {e}")
            log_next_file(review_output_path)
            log_file_tail(stderr_path)
            return None
    else:
        log_error("レビューファイルが生成されませんでした")
        log_next_file(stdout_path)
        log_file_tail(stderr_path)
        return None

def strip_code_fences(text: str) -> str:
    if not text:
        return ""
    cleaned = text.replace("```mermaid", "").replace("```", "")
    return cleaned.strip()

def escape_md_table_cell(text: str) -> str:
    if text is None:
        return ""
    return str(text).replace("|", "\\|")

def run_documenter(
    repo_root: Path,
    loop_dir: Path,
    goal: str,
    plan: dict[str, Any],
    sandbox_mode: SandboxMode,
    model: str | None,
    documenter_schema_path: Path,
    diff_text: str | None = None,
    approval_mode: str | None = None,
    search: bool | None = None,
    json_output: bool = False,
    save_prompts: bool = False,
    max_diff_lines: int = 400,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """Documenterサブエージェントを実行"""
    log_step("Documenter")
    append_run_log(loop_dir, "documenter start")
    
    docs_dir = loop_dir / DOCS_DIR
    docs_dir.mkdir(parents=True, exist_ok=True)
    
    output_path = docs_dir / "engineering_docs.json"
    stdout_path = docs_dir / "documenter.stdout.txt"
    stderr_path = docs_dir / "documenter.stderr.txt"
    
    diff_full = "[DRY-RUN]" if dry_run else (diff_text if diff_text is not None else get_git_diff_for_docs())
    diff = truncate_text_lines(diff_full, max_diff_lines)
    if not dry_run:
        (docs_dir / "diff.used_for_documenter.patch").write_text(diff_full, encoding="utf-8")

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
    
    save_prompt(loop_dir, "documenter.txt", prompt, save_prompts)
    cmd = build_codex_command(
        repo_root=repo_root,
        sandbox_mode=sandbox_mode,
        output_last_message=output_path,
        output_schema=documenter_schema_path,
        model=model,
        approval_mode=approval_mode,
        search=search,
        json_output=json_output,
    )
    log_info(f"コマンド: {' '.join(cmd)}")
    result = run_codex(cmd, prompt, stdout_file=stdout_path, dry_run=dry_run, stderr_file=stderr_path)
    append_run_log(loop_dir, f"codex exit {result.returncode}")
    
    if dry_run:
        return {
            "architecture_diagram": "[DRY-RUN]",
            "data_flow_diagram": "[DRY-RUN]",
            "changes_summary": [],
            "design_decisions": [],
        }
    
    if result.returncode != 0:
        log_error(f"Documenterが失敗しました (exit code: {result.returncode})")
        log_next_file(stderr_path)
        log_file_tail(stderr_path)
        return None
    
    if output_path.exists():
        try:
            doc_data = json.loads(output_path.read_text(encoding="utf-8"))
            
            # Markdownファイルを生成
            architecture = strip_code_fences(doc_data.get("architecture_diagram", ""))
            data_flow = strip_code_fences(doc_data.get("data_flow_diagram", ""))
            md_path = docs_dir / "engineering_docs.md"
            md_content = f"""# Engineering Documentation
## Architecture Overview
```mermaid
{architecture}
```
## Data Flow
```mermaid
{data_flow}
```
## Changes Summary
| File | Type | Description |
|------|------|-------------|
"""
            for change in doc_data.get("changes_summary", []):
                md_content += f"| {escape_md_table_cell(change.get('file', ''))} | {escape_md_table_cell(change.get('change_type', ''))} | {escape_md_table_cell(change.get('description', ''))} |\n"
            md_content += "\n## Design Decisions\n\n"
            for i, decision in enumerate(doc_data.get("design_decisions", []), 1):
                md_content += f"{i}. {decision}\n"
            
            md_path.write_text(md_content, encoding="utf-8")
            log_info(f"エンジニアリング資料を保存しました: {md_path}")
            
            return doc_data
        except Exception as e:
            log_error(f"output: {output_path}")
            log_error(f"stdout: {stdout_path}")
            log_error(f"stderr: {stderr_path}")
            log_error(f"Documenterの出力処理に失敗: {e}")
            log_next_file(output_path)
            log_file_tail(stderr_path)
            return None
    else:
        log_error("Documenterの出力ファイルが生成されませんでした")
        log_next_file(stdout_path)
        log_file_tail(stderr_path)
        return None

def run_explainer(
    repo_root: Path,
    loop_dir: Path,
    goal: str,
    plan: dict[str, Any],
    doc_data: dict[str, Any] | None,
    sandbox_mode: SandboxMode,
    model: str | None,
    explainer_schema_path: Path,
    diff_text: str | None = None,
    approval_mode: str | None = None,
    search: bool | None = None,
    json_output: bool = False,
    save_prompts: bool = False,
    max_diff_lines: int = 400,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """Explainerサブエージェントを実行"""
    log_step("Explainer")
    append_run_log(loop_dir, "explainer start")
    
    docs_dir = loop_dir / DOCS_DIR
    docs_dir.mkdir(parents=True, exist_ok=True)  # ディレクトリが存在することを保証
    output_path = docs_dir / "tutorial.json"
    stdout_path = docs_dir / "explainer.stdout.txt"
    stderr_path = docs_dir / "explainer.stderr.txt"
    
    diff_full = "[DRY-RUN]" if dry_run else (diff_text if diff_text is not None else get_git_diff_for_docs())
    diff = truncate_text_lines(diff_full, max_diff_lines)
    if not dry_run:
        (docs_dir / "diff.used_for_explainer.patch").write_text(diff_full, encoding="utf-8")
    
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
      "code_snippet": "関連するコードスニペット"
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
    
    save_prompt(loop_dir, "explainer.txt", prompt, save_prompts)
    cmd = build_codex_command(
        repo_root=repo_root,
        sandbox_mode=sandbox_mode,
        output_last_message=output_path,
        output_schema=explainer_schema_path,
        model=model,
        approval_mode=approval_mode,
        search=search,
        json_output=json_output,
    )
    log_info(f"コマンド: {' '.join(cmd)}")
    result = run_codex(cmd, prompt, stdout_file=stdout_path, dry_run=dry_run, stderr_file=stderr_path)
    append_run_log(loop_dir, f"codex exit {result.returncode}")
    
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
        log_next_file(stderr_path)
        log_file_tail(stderr_path)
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
                    md_content += f"```\n{step.get('code_snippet', '')}\n```\n\n"
            
            md_content += "## 2. 使われているパターン\n\n"
            for pattern in explain_data.get("patterns_used", []):
                md_content += f"### {pattern.get('name', '')}\n\n"
                md_content += f"{pattern.get('explanation', '')}\n\n"
            
            md_content += "## 3. 用語集\n\n"
            md_content += "| 用語 | 説明 |\n"
            md_content += "|------|------|\n"
            for term in explain_data.get("glossary", []):
                md_content += f"| {escape_md_table_cell(term.get('term', ''))} | {escape_md_table_cell(term.get('definition', ''))} |\n"
            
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
            log_error(f"output: {output_path}")
            log_error(f"stdout: {stdout_path}")
            log_error(f"stderr: {stderr_path}")
            log_error(f"Explainerの出力処理に失敗: {e}")
            log_next_file(output_path)
            log_file_tail(stderr_path)
            return None
    else:
        log_error("Explainerの出力ファイルが生成されませんでした")
        log_next_file(stdout_path)
        log_file_tail(stderr_path)
        return None

def _sanitize_commit_summary(summary: str) -> str:
    """Normalize a summary for a safe commit message."""
    cleaned = " ".join((summary or "").split())
    cleaned = cleaned.replace('"', '').replace("'", '')
    cleaned = "".join(ch for ch in cleaned if ch.isprintable())
    if not cleaned:
        cleaned = "changes"
    return cleaned

def commit_changes(summary: str) -> bool:
    """???????"""
    # .codex_loop ???????????
    run_command(["git", "add", "-A"])
    run_command(["git", "reset", "--", CODEX_LOOP_DIR])
    commit_prefix = "codex-loop: "
    summary_clean = _sanitize_commit_summary(summary)
    max_summary_width = 72 - len(commit_prefix)
    if _get_display_width(summary_clean) > max_summary_width:
        summary_clean = _truncate_to_width(summary_clean, max_summary_width - 3) + "..."
    commit_msg = f"{commit_prefix}{summary_clean}"
    result = run_command(["git", "commit", "-m", commit_msg])
    return result.returncode == 0

def clean_workdir(path: Path) -> bool:
    """Remove the codex loop workdir safely."""
    if not path.exists():
        log_info(f"No workdir to clean: {path}")
        return True
    if path.name != CODEX_LOOP_DIR and CODEX_LOOP_DIR not in str(path):
        log_error(f"Refusing to clean non-codex path: {path}")
        return False
    shutil.rmtree(path)
    log_info(f"Removed workdir: {path}")
    return True

def setup_windows_console() -> None:
    """
    Windows環境でのコンソール設定を行う
    
    - コンソールのコードページをUTF-8に設定
    - 標準出力/標準エラーのエンコーディングを設定
    - 仮想ターミナル処理を有効化（ANSIエスケープシーケンス対応）
    """
    if sys.platform != "win32":
        return
    
    try:
        import ctypes
        
        # コンソールのコードページをUTF-8に設定
        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleCP(65001)  # 入力
        kernel32.SetConsoleOutputCP(65001)  # 出力
        
        # 仮想ターミナル処理を有効化（ANSI エスケープシーケンス対応）
        # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        STD_OUTPUT_HANDLE = -11
        STD_ERROR_HANDLE = -12
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        
        for handle_id in [STD_OUTPUT_HANDLE, STD_ERROR_HANDLE]:
            handle = kernel32.GetStdHandle(handle_id)
            mode = ctypes.c_ulong()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(
                    handle, 
                    mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING
                )
    except Exception:
        # 設定に失敗しても続行可能
        pass
    
    # 標準出力/標準エラーのエンコーディング設定
    try:
        if hasattr(sys.stdout, 'reconfigure'):
            sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        if hasattr(sys.stderr, 'reconfigure'):
            sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
# ============================================================================
# メインループ
# ============================================================================

def main() -> int:
    # Windows コンソール設定
    setup_windows_console()
    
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
        "--max-test-failures",
        type=int,
        default=2,
        help="stop early after N consecutive test failures (0 to disable)",
    )
    parser.add_argument(
        "--max-repeat-review",
        type=int,
        default=2,
        help="stop early after N repeated review results (0 to disable)",
    )
    parser.add_argument(
        "--model",
        help="Codexに渡すモデル上書き",
    )
    parser.add_argument(
        "--approval-mode",
        choices=["untrusted", "on-failure", "on-request", "never"],
        help="approval mode for codex exec (untrusted/on-failure/on-request/never)",
    )
    parser.add_argument(
        "--enable-search",
        action="store_true",
        help="allow web search for codex exec",
    )
    parser.add_argument(
        "--no-search",
        action="store_true",
        help="disallow web search for codex exec",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="enable JSONL events from codex exec",
    )
    parser.add_argument(
        "--max-diff-lines",
        type=int,
        default=400,
        help="max diff lines to include in prompts",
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
        "--workdir",
        help="override .codex_loop output directory",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="remove the .codex_loop workdir and exit",
    )
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="codex/git ????????????",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="show version and exit",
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
        "--return-to-original-branch",
        action="store_true",
        help="return to the original branch on failure",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="カラー出力を無効化",
    )
    parser.add_argument(
        "--always-color",
        action="store_true",
        help="always enable color output",
    )
    parser.add_argument(
        "--encoding",
        help="encoding for subprocess output (default: locale)",
    )
    parser.add_argument(
        "--shell",
        choices=["auto", "cmd", "powershell"],
        default="auto",
        help="shell for test command on Windows (auto/cmd/powershell)",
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
    parser.add_argument(
        "--save-prompts",
        action="store_true",
        help="save prompts to .codex_loop/prompts",
    )
    
    args = parser.parse_args()
    
    # カラー出力設定
    set_color_enabled(not args.no_color, force=args.always_color)
    set_default_encoding(args.encoding)
    search_flag: bool | None = None
    if args.enable_search and not args.no_search:
        search_flag = True
    elif args.no_search and not args.enable_search:
        search_flag = False
    approval_planner = args.approval_mode or "never"
    approval_reviewer = args.approval_mode or "never"
    approval_documenter = args.approval_mode or "never"
    approval_explainer = args.approval_mode or "never"
    approval_coder = args.approval_mode or "on-request"
    json_output = args.json
    if args.version:
        print(__version__)
        return 0
    if args.self_check:
        return run_self_check()
    
    if args.clean:
        workdir = Path(args.workdir).expanduser() if args.workdir else (Path.cwd() / CODEX_LOOP_DIR)
        return 0 if clean_workdir(workdir) else 1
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
            args.goal = expand_template_vars(str(template["goal"]), template_vars)
        if "test" in template:
            args.test = str(template["test"])
        if "max_iters" in template:
            try:
                args.max_iters = int(template["max_iters"])
            except (ValueError, TypeError):
                log_warn(f"テンプレートのmax_itersが無効です: {template['max_iters']}")
                # デフォルト値を維持
    
    if args.test is not None and str(args.test).strip() == "":
        args.test = None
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
    
    # --from-iter が指定された場合は自動的に --resume として扱う
    if args.from_iter and not args.resume:
        args.resume = True
        log_info(f"--from-iter {args.from_iter} が指定されたため、--resume として処理します。")
    
    # ゴール必須チェック
    if not args.goal and not args.resume and not args.docs_only:
        log_error("--goal が必要です（または --resume / --docs-only）")
        return 1
    
    # ========================================================================
    # A) Pre-check
    # ========================================================================
    log_step("Pre-check")
    if sys.platform == "win32":
        log_warn("Windows native execution is experimental; WSL is recommended")
    if args.dry_run:
        log_dry_run("dry-run: skip external commands")
        repo_root = Path.cwd()
    else:
        if os.environ.get("CODEX_API_KEY"):
            log_warn("CODEX_API_KEY is set; skipping login requirement")
        # Codex login check
        log_info("Checking Codex CLI login...")
        is_logged_in, is_chatgpt = check_codex_login()
        if not is_logged_in:
            log_error("Codex CLI is not logged in")
            log_error("Please login with:")
            log_error("  codex login")
            return 1
        log_info("Codex CLI login OK")
        required_flags = ["--sandbox", "--output-last-message", "--output-schema", "--full-auto"]
        if args.approval_mode:
            required_flags.append("--ask-for-approval")
        if args.json:
            required_flags.append("--json")
        if args.enable_search or args.no_search:
            required_flags.append("--search")
        if not check_codex_capabilities(required_flags):
            return 1
        if not codex_supports_flag("--ask-for-approval"):
            if args.approval_mode:
                log_warn("Codex CLI does not support --ask-for-approval; ignoring --approval-mode")
            approval_planner = None
            approval_reviewer = None
            approval_documenter = None
            approval_explainer = None
            approval_coder = None
        if not is_chatgpt:
            log_warn("Non-ChatGPT auth detected (API key?)")
            log_warn("This script assumes ChatGPT Pro/Plus auth")
        # Git repo check
        repo_root = get_git_root()
        if repo_root is None:
            log_error("Run inside a Git repository")
            return 1
        log_info(f"Repo root: {repo_root}")
        # Clean working tree check (skip on resume/docs-only)
        if not args.resume and not args.docs_only and not is_git_clean():
            log_error("Working tree is dirty")
            log_error("Commit or stash changes, then retry")
            log_error("  git status")
            log_error("  git stash")
            return 1
        if not args.resume and not args.docs_only:
            log_info("Working tree is clean")
        if args.resume and not is_git_clean():
            log_warn("Working tree is dirty; resume may affect existing changes")
    # .codex_loop ?????????
    loop_dir = Path(args.workdir).expanduser() if args.workdir else (repo_root / CODEX_LOOP_DIR)
    loop_dir.mkdir(parents=True, exist_ok=True)
    log_info(f"作業ディレクトリ: {loop_dir}")
    
    # グローバル変数を更新（KeyboardInterrupt時の保存用）
    global _current_loop_dir
    _current_loop_dir = loop_dir
    
    # 状態復元
    state: LoopState | None = None
    if args.resume:
        state = load_state(loop_dir)
        if not state:
            log_error("保存された状態が見つかりません。")
            return 1
        args.goal = state.goal
        args.max_iters = state.max_iters
        if not args.dry_run:
            result = run_command(["git", "checkout", state.branch_name])
            if result.returncode != 0:
                log_error(f"Failed to checkout saved branch: {state.branch_name}")
                if result.stderr:
                    log_error(result.stderr.strip())
                return 1
        log_info(f"状態を復元しました: イテレーション {state.current_iteration}/{state.max_iters}")
    
    # ブランチ作成
    original_branch = "HEAD" if args.dry_run else get_current_branch()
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
            created_branch = create_branch(branch_name)
            if not created_branch:
                log_error(f"Failed to create branch: {branch_name}")
                return 1
            branch_name = created_branch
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
            sandbox_mode=args.reviewer_sandbox,
            model=args.model,
            documenter_schema_path=documenter_schema_path,
            dry_run=args.dry_run,
            approval_mode=approval_documenter,
            search=search_flag,
            json_output=json_output,
            save_prompts=args.save_prompts,
            max_diff_lines=args.max_diff_lines,
        )
        if doc_data:
            run_explainer(
                repo_root=repo_root,
                loop_dir=loop_dir,
                goal=args.goal or "[docs-only]",
                plan=plan,
                doc_data=doc_data,
                    sandbox_mode=args.reviewer_sandbox,
                model=args.model,
                explainer_schema_path=explainer_schema_path,
                dry_run=args.dry_run,
                approval_mode=approval_explainer,
                search=search_flag,
                json_output=json_output,
                save_prompts=args.save_prompts,
                max_diff_lines=args.max_diff_lines,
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
        if state.pending_success:
            log_success("Pending success detected. Finalizing.")
            review_summary = ""
            if isinstance(state.feedback, dict):
                review_summary = state.feedback.get("summary", "")
            if not args.no_docs and not args.dry_run:
                diff_for_docs = get_git_diff_for_docs()
                doc_data = run_documenter(
                    repo_root=repo_root,
                    loop_dir=loop_dir,
                    goal=args.goal,
                    plan=plan,
                    sandbox_mode=args.reviewer_sandbox,
                    model=args.model,
                    documenter_schema_path=documenter_schema_path,
                    diff_text=diff_for_docs,
                    dry_run=args.dry_run,
                    approval_mode=approval_documenter,
                    search=search_flag,
                    json_output=json_output,
                    save_prompts=args.save_prompts,
                    max_diff_lines=args.max_diff_lines,
                )
                if doc_data:
                    run_explainer(
                        repo_root=repo_root,
                        loop_dir=loop_dir,
                        goal=args.goal,
                        plan=plan,
                        doc_data=doc_data,
                        sandbox_mode=args.reviewer_sandbox,
                        model=args.model,
                        explainer_schema_path=explainer_schema_path,
                        diff_text=diff_for_docs,
                        dry_run=args.dry_run,
                        approval_mode=approval_explainer,
                        search=search_flag,
                        json_output=json_output,
                        save_prompts=args.save_prompts,
                        max_diff_lines=args.max_diff_lines,
                    )
            if not args.no_commit and not args.dry_run:
                log_info("Committing changes...")
                if commit_changes(review_summary):
                    log_success("Commit completed.")
                else:
                    log_warn("Commit failed.")
            elif args.dry_run:
                log_dry_run("Skipping commit (dry-run).")
            else:
                log_info("--no-commit specified; skipping commit.")
            if not args.dry_run:
                add_history_entry(args.goal, "成功", state.current_iteration)
                clear_state(loop_dir)
            log_info(f"\n作業ディレクトリ: {loop_dir}")
            return 0
        if args.from_iter:
            start_iteration = args.from_iter
            feedback = None
    else:
        plan = run_planner(
            repo_root=repo_root,
            loop_dir=loop_dir,
            goal=args.goal,
            sandbox_mode=args.planner_sandbox,
            model=args.model,
            plan_schema_path=plan_schema_path,
            dry_run=args.dry_run,
            approval_mode=approval_planner,
            search=search_flag,
            json_output=json_output,
            save_prompts=args.save_prompts,
        )
        
        if plan is None:
            log_error("Plannerステップが失敗しました。")
            log_info(f"ログを確認してください: {loop_dir}")
            if args.return_to_original_branch and not args.dry_run:
                return_to_branch(original_branch)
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
    consecutive_test_failures = 0
    repeat_review_count = 0
    last_review_fingerprint: str | None = None
    
    # ========================================================================
    # メインループ: Coder -> Tests -> Reviewer
    # ========================================================================
    for iteration in range(start_iteration, args.max_iters + 1):
        # プログレス表示
        steps_status = {
            "planner": "done",
            "coder": "pending",
            "tests": "pending",
            "reviewer": "pending",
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
            
            # グローバル変数を更新（KeyboardInterrupt時の保存用）
            global _current_state
            _current_state = state
        
        # C) Coderステップ
        steps_status["coder"] = "current"
        print("\n" + progress_bar.render_box(args.goal, iteration, args.max_iters, steps_status), file=sys.stderr)
        if not run_coder(
            repo_root=repo_root,
            loop_dir=loop_dir,
            goal=args.goal,
            plan=plan,
            feedback=feedback,
            iteration=iteration,
            sandbox_mode=args.coder_sandbox,
            model=args.model,
            approval_mode=approval_coder,
            search=search_flag,
            json_output=json_output,
            save_prompts=args.save_prompts,
            dry_run=args.dry_run,
        ):
            log_error("Coderステップが失敗しました。")
            log_info(f"ログを確認してください: {loop_dir}")
            if args.return_to_original_branch and not args.dry_run:
                return_to_branch(original_branch)
            return 1
        
        # インタラクティブ確認
        if args.interactive:
            if not ask_continue("Coder完了。続行しますか?"):
                # 状態を保存してから終了
                if not args.dry_run:
                    interim_state = LoopState(
                        goal=args.goal,
                        plan=plan,
                        current_iteration=iteration - 1,
                        max_iters=args.max_iters,
                        branch_name=branch_name,
                        feedback=feedback,
                    )
                    save_state(loop_dir, interim_state)
                    log_info("状態を保存しました。--resume で再開できます。")
                return 0
        
        # D) Testsステップ
        steps_status["coder"] = "done"
        steps_status["tests"] = "current"
        print("\n" + progress_bar.render_box(args.goal, iteration, args.max_iters, steps_status), file=sys.stderr)
        test_result = run_tests(
            repo_root=repo_root,
            loop_dir=loop_dir,
            test_command=args.test,
            iteration=iteration,
            dry_run=args.dry_run,
            shell_mode=args.shell,
        )
        if test_result.exit_code == 0:
            consecutive_test_failures = 0
        else:
            consecutive_test_failures += 1
            if not args.dry_run:
                tests_path = loop_dir / f"tests.iter{iteration}.txt"
                log_next_file(tests_path)
            if args.max_test_failures > 0 and consecutive_test_failures >= args.max_test_failures:
                log_error(f"テスト失敗が{consecutive_test_failures}回連続したため中断します。")
                if args.return_to_original_branch and not args.dry_run:
                    return_to_branch(original_branch)
                if not args.dry_run:
                    add_history_entry(args.goal, "失敗", iteration)
                return 1
        
        # E) Reviewerステップ
        steps_status["tests"] = "done"
        steps_status["reviewer"] = "current"
        print("\n" + progress_bar.render_box(args.goal, iteration, args.max_iters, steps_status), file=sys.stderr)
        review = run_reviewer(
            repo_root=repo_root,
            loop_dir=loop_dir,
            goal=args.goal,
            plan=plan,
            test_result=test_result,
            iteration=iteration,
            sandbox_mode=args.reviewer_sandbox,
            model=args.model,
            review_schema_path=review_schema_path,
            dry_run=args.dry_run,
            approval_mode=approval_reviewer,
            search=search_flag,
            json_output=json_output,
            save_prompts=args.save_prompts,
            max_diff_lines=args.max_diff_lines,
        )
        
        if review is None:
            log_error("Reviewerステップが失敗しました。")
            log_info(f"ログを確認してください: {loop_dir}")
            if args.return_to_original_branch and not args.dry_run:
                return_to_branch(original_branch)
            return 1
        
        log_info(f"レビュー結果: {review.verdict}")
        log_info(f"  要約: {review.summary}")
        
        success = test_result.exit_code == 0 and review.verdict == "APPROVE"
        review_fingerprint = json.dumps(review.raw_json, sort_keys=True, ensure_ascii=False)
        if review_fingerprint == last_review_fingerprint:
            repeat_review_count += 1
        else:
            repeat_review_count = 0
        last_review_fingerprint = review_fingerprint
        if args.max_repeat_review > 0 and repeat_review_count >= args.max_repeat_review:
            log_error(f"同じレビュー結果が{repeat_review_count}回続いたため中断します。")
            if not args.dry_run:
                log_next_file(loop_dir / f"review.iter{iteration}.json")
            if args.return_to_original_branch and not args.dry_run:
                return_to_branch(original_branch)
            if not args.dry_run:
                add_history_entry(args.goal, "失敗", iteration)
            return 1

        # インタラクティブ確認
        if args.interactive:
            if success:
                if not ask_continue("成功しました。コミット/ドキュメント作成を続行しますか?"):
                    if not args.dry_run:
                        interim_state = LoopState(
                            goal=args.goal,
                            plan=plan,
                            current_iteration=iteration,
                            max_iters=args.max_iters,
                            branch_name=branch_name,
                            feedback=review.raw_json,
                            pending_success=True,
                        )
                        save_state(loop_dir, interim_state)
                        log_info("状態を保存しました。--resume で再開できます。")
                    return 0
            else:
                if not ask_continue("Reviewer完了。続行しますか?"):
                    # 状態を保存してから終了
                    if not args.dry_run:
                        interim_state = LoopState(
                            goal=args.goal,
                            plan=plan,
                            current_iteration=iteration,
                            max_iters=args.max_iters,
                            branch_name=branch_name,
                            feedback=review.raw_json,
                        )
                        save_state(loop_dir, interim_state)
                        log_info("状態を保存しました。--resume で再開できます。")
                    return 0
        
        # 収束条件チェック
        if success:
            log_success("\n" + "="*60)
            log_success("成功！テストが通り、レビューが承認されました。")
            log_success("="*60)
            
            if not args.no_docs and not args.dry_run:
                diff_for_docs = get_git_diff_for_docs()
                doc_data = run_documenter(
                    repo_root=repo_root,
                    loop_dir=loop_dir,
                    goal=args.goal,
                    plan=plan,
                    sandbox_mode=args.reviewer_sandbox,
                    model=args.model,
                    documenter_schema_path=documenter_schema_path,
                    diff_text=diff_for_docs,
                    dry_run=args.dry_run,
                    approval_mode=approval_documenter,
                    search=search_flag,
                    json_output=json_output,
                    save_prompts=args.save_prompts,
                    max_diff_lines=args.max_diff_lines,
                )
                if doc_data:
                    run_explainer(
                        repo_root=repo_root,
                        loop_dir=loop_dir,
                        goal=args.goal,
                        plan=plan,
                        doc_data=doc_data,
                        sandbox_mode=args.reviewer_sandbox,
                        model=args.model,
                        explainer_schema_path=explainer_schema_path,
                        diff_text=diff_for_docs,
                        dry_run=args.dry_run,
                        approval_mode=approval_explainer,
                        search=search_flag,
                        json_output=json_output,
                        save_prompts=args.save_prompts,
                        max_diff_lines=args.max_diff_lines,
                    )
            if not args.no_commit and not args.dry_run:
                log_info("??????????...")
                if commit_changes(review.summary):
                    log_success("???????????")
                else:
                    log_warn("??????????????????????????")
            elif args.dry_run:
                log_dry_run("??????")
            else:
                log_info("--no-commit ?????????????????????")
            if not args.dry_run:
                add_history_entry(args.goal, "成功", iteration)
                clear_state(loop_dir)
            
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
# グローバル状態（KeyboardInterrupt時の保存用）
_current_loop_dir: Path | None = None
_current_state: LoopState | None = None

def _handle_interrupt(signum: int, frame: Any) -> None:
    """Ctrl+C ハンドラー"""
    print("\n", file=sys.stderr)
    log_warn("中断されました。")
    
    if _current_loop_dir and _current_state:
        try:
            save_state(_current_loop_dir, _current_state)
            log_info("状態を保存しました。--resume で再開できます。")
        except Exception as e:
            log_error(f"状態の保存に失敗しました: {e}")
    
    sys.exit(130)  # 128 + SIGINT(2)
if __name__ == "__main__":
    # シグナルハンドラーを設定
    signal.signal(signal.SIGINT, _handle_interrupt)
    
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        # シグナルハンドラーで処理されるはずだが、念のため
        print("\n", file=sys.stderr)
        log_warn("中断されました。")
        sys.exit(130)
