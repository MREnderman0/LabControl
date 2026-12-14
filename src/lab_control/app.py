from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

ICON_PATH = Path(__file__).parent / "ui/styles/sciagent.ico"


def configure_app_icon(app: QApplication) -> None:
    from PySide6.QtGui import QIcon

    app.setWindowIcon(QIcon(str(ICON_PATH)))


def load_stylesheet() -> str:
    """Runtime theme; ``@assets@`` points at the bundled SVG check marks and spin arrows."""
    styles = Path(__file__).parent / "ui" / "styles"
    return (styles / "card_workspace.qss").read_text(encoding="utf-8").replace("@assets@", styles.as_posix())


def load_ui_font() -> str:
    """Load a Windows CJK font when Qt does not expose system fonts directly."""
    candidates = (
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts/msyh.ttc",
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts/NotoSansSC-VF.ttf",
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts/simsun.ttc",
    )
    for font_path in candidates:
        if font_path.exists():
            font_id = QFontDatabase.addApplicationFont(str(font_path))
            if font_id >= 0:
                families = QFontDatabase.applicationFontFamilies(font_id)
                if families:
                    return families[0]
    return "Microsoft YaHei UI"


def ui_font(point_size: int = 10) -> QFont:
    """Segoe UI Variable for Latin text and digits (Segoe UI on Windows 10), the CJK font for Chinese."""
    cjk = load_ui_font()
    font = QFont(cjk, point_size)
    font.setFamilies(["Segoe UI Variable Text", "Segoe UI", cjk])
    return font


def main() -> int:
    import argparse

    from PySide6.QtWidgets import QMessageBox

    from lab_control.application.config import load_startup_config
    from lab_control.application.runtime import ApplicationRuntime
    from lab_control.ui.real_window import RealWindow

    parser = argparse.ArgumentParser(description="LabControl real instrument overview")
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("LabControl.Desktop")
    app = QApplication(sys.argv)
    configure_app_icon(app)
    app.setApplicationName("LabControl")
    from lab_control.ui.widgets.publication_figure import prepare_publication_font

    app.setFont(ui_font())
    prepare_publication_font()
    app.setStyle("Fusion")
    app.setStyleSheet(load_stylesheet())
    try:
        configurations = load_startup_config(args.config)
        runtime = ApplicationRuntime(configurations)
        runtime.startup_config_path = args.config.resolve() if args.config else None
    except Exception as exc:
        QMessageBox.critical(None, "启动失败", str(exc))
        return 2
    window = RealWindow(runtime)
    window.show()
    # Every transport is scanned once after the window is shown.  LAN discovery
    # is optional, but serial/VISA discovery must not depend on that setting.
    QTimer.singleShot(0, getattr(window, "prepare_first_run", window.scan))
    result = app.exec()
    runtime.close()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
