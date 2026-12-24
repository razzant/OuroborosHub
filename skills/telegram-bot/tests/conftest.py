"""Keep skill-local imports valid when pytest starts from the Hub root, and let a send answer at once."""

import importlib.machinery
import pathlib
import sys

SKILL_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

# A send waits for its message's outcome, and these tests drive the worker after the call. Most of them load plugin.py
# under a name of their own, so every copy of the tools module starts without that wait, and names the shipped one.
_execute = importlib.machinery.SourceFileLoader.exec_module


def _without_the_wait(loader, module):
    _execute(loader, module)
    if module.__name__.endswith("telegram_bot.tools"):
        module.shipped_wait_seconds, module.OUTCOME_WAIT_SECONDS = module.OUTCOME_WAIT_SECONDS, 0


importlib.machinery.SourceFileLoader.exec_module = _without_the_wait
