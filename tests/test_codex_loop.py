from pathlib import Path

import codex_loop


def test_expand_template_vars():
    text = "Issue #{issue} and {{target}} and #legacy"
    result = codex_loop.expand_template_vars(
        text, {"issue": "123", "target": "auth", "legacy": "old"}
    )
    assert result == "Issue 123 and auth and old"


def test_run_tests_empty_command_skips(tmp_path: Path):
    repo_root = tmp_path / "repo"
    loop_dir = tmp_path / "loop"
    repo_root.mkdir()
    loop_dir.mkdir()

    result = codex_loop.run_tests(
        repo_root=repo_root,
        loop_dir=loop_dir,
        test_command="   ",
        iteration=1,
        shell_mode="cmd",
        dry_run=False,
    )
    assert result.skipped is True
    assert result.exit_code == 0


def test_sanitize_branch_name():
    assert codex_loop.sanitize_branch_name("feature/new") == "feature/new"
    assert codex_loop.sanitize_branch_name("bad name") == "bad-name"
    assert codex_loop.sanitize_branch_name("///") == "codex-branch"


def test_normalize_git_root_path_windows():
    assert (
        codex_loop.normalize_git_root_path("/c/Users/me/repo", platform="win32")
        == "C:/Users/me/repo"
    )
    assert (
        codex_loop.normalize_git_root_path("/cygdrive/c/Users/me/repo", platform="win32")
        == "C:/Users/me/repo"
    )


def test_get_display_width_cjk():
    assert codex_loop._get_display_width("a") == 1
    assert codex_loop._get_display_width("\u3042") == 2
    assert codex_loop._get_display_width("a\u3042") == 3
