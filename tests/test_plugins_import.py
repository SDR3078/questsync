"""Both Radicale plugins must import with the runtime requirements installed.

Radicale loads them by name at startup ([auth] type and [storage] type) and
exits if either import fails. That nearly shipped once with every other test
green: Radicale 3.9.1 stopped installing `requests`, which habitica.py imports.
CI installs requirements.txt before running the tests, so this catches it.
"""
import importlib

import pytest


@pytest.mark.parametrize("module", ["questsync.radicale_auth",
                                    "questsync.radicale_storage"])
def test_plugin_imports(module):
    importlib.import_module(module)
