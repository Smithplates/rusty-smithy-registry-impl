"""Registry validation and registration tools."""

from pathlib import Path

# Capture the trusted checkout before validation enters temporary Git repositories.
ROOT = Path.cwd()
