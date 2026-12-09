from __future__ import annotations

import logging
import sys

import pytest

from path_sync._internal.verify import _command_prefix, run_command


def test_run_command_logs_utf8_output(tmp_path, caplog, locale_cp1252):
    caplog.set_level(logging.INFO)
    run_command(
        f'"{sys.executable}" -c "import sys; sys.stdout.buffer.write((chr(193) + chr(10003)).encode())"', tmp_path
    )
    assert "Á✓" in caplog.text


def test_run_command_replaces_undecodable_output(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    run_command(f'"{sys.executable}" -c "import sys; sys.stdout.buffer.write(bytes([255]))"', tmp_path)
    assert "\ufffd" in caplog.text


@pytest.mark.parametrize(
    ("cmd", "prefix"),
    [
        ("uv run pytest", "uv"),
        ("just fmt", "just"),
        ("  just fmt", "just"),
        (r'"C:\Program Files\Git\usr\bin\dos2unix.exe" pyproject.toml', r"C:\Program Files\Git\usr\bin\dos2unix.exe"),
        (r'"C:\tools\fmt.exe"', r"C:\tools\fmt.exe"),
        ('"/opt/my tools/fmt" --check "a b"', "/opt/my tools/fmt"),
        ("'/opt/my tools/fmt' --check", "/opt/my tools/fmt"),
        ('"unclosed path/fmt --check', '"unclosed'),
        ("", ""),
        ("   ", ""),
    ],
)
def test_command_prefix(cmd, prefix):
    assert _command_prefix(cmd) == prefix


def test_run_command_prefix_unquotes_program(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    run_command(f'"{sys.executable}" -c "print(\'x\')"', tmp_path)
    assert f"[{sys.executable}] x" in caplog.text
