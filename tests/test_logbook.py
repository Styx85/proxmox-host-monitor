"""Tests for the logbook texts."""

import ast
from pathlib import Path

from custom_components.proxmox_host_monitor import logbook


def test_no_duplicate_keys():
    """A repeated key would silently replace the first text."""
    tree = ast.parse(Path(logbook.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            keys = [key.value for key in node.keys if isinstance(key, ast.Constant)]
            assert len(keys) == len(set(keys))


def test_languages_have_the_same_texts():
    """Every language has every text."""
    assert logbook.TEXTS["de"].keys() == logbook.TEXTS["en"].keys()
    for result in ("ok", "repaired", "uncorrectable", "aborted"):
        assert f"result_{result}" in logbook.TEXTS["en"]
