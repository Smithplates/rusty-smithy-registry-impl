"""Offline registry tests."""

from pathlib import Path

import registry_tools

# Use the checked-in catalog fixtures when running from the implementation.
if Path.cwd() == Path(__file__).resolve().parents[1]:
    registry_tools.ROOT = Path(__file__).resolve().parent / "data/catalog"
