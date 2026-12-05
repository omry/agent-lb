from __future__ import annotations

import sys
from typing import Any, NoReturn


def _facade() -> Any:
    return sys.modules["app.modules.proxy.service"]


def _raise_proxy_budget_exhausted() -> NoReturn:
    _facade()._raise_proxy_budget_exhausted()
    raise AssertionError("proxy budget exhaustion helper returned")
