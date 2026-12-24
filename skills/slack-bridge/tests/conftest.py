from __future__ import annotations

import importlib.machinery
import json
import sys
from pathlib import Path
from typing import Any

import pytest

SKILL_ROOT = Path(__file__).resolve().parents[1]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))


# slack_send waits for its message's outcome, and these tests drive the worker after the call. They load plugin.py under
# names of their own, so every copy starts without that wait, and names the shipped one.
_execute = importlib.machinery.SourceFileLoader.exec_module


def _without_the_wait(loader, module):
    _execute(loader, module)
    if hasattr(module, "OUTCOME_WAIT_SECONDS"):
        module.shipped_wait_seconds, module.OUTCOME_WAIT_SECONDS = module.OUTCOME_WAIT_SECONDS, 0


importlib.machinery.SourceFileLoader.exec_module = _without_the_wait


def pytest_configure(config):
    config.addinivalue_line("markers", "serial: separate-process case requiring exclusive fixture execution")


def _decode_tool_json(result: Any) -> Any:
    """Decode one registered tool's result, asserting the host's `str` ABI.

    Every assertion in these tests runs through here so a handler that silently
    returns a dict again cannot pass: the host would stringify it with repr()
    instead of JSON.
    """

    assert isinstance(result, str), (
        f"registered tool handlers must return str, got {type(result).__name__}"
    )
    return json.loads(result)


@pytest.fixture
def tool_json():
    """Provide the JSON ABI assertion within this skill test subtree."""
    return _decode_tool_json
