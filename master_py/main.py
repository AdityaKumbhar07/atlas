"""Entry point for Project Atlas native Qt 6 desktop app."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def main() -> int:
    from PySide6.QtWidgets import QApplication
    from master_py.ui.main_window import AtlasMainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("Project Atlas")
    window = AtlasMainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
