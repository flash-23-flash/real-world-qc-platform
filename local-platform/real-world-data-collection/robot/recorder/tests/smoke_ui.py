"""Compatibility entry point for the current isolated recorder browser checks.

The step-completion workflow no longer exists. Keep the historical command usable
without duplicating obsolete assertions; the delegated suite mocks every request.
"""

from pathlib import Path
import runpy


def main():
    runpy.run_path(str(Path(__file__).with_name("smoke_protected_ui.py")), run_name="__main__")


if __name__ == "__main__":
    main()
