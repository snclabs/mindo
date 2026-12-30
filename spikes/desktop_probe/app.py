"""A tiny window for the desktop-control probe.

Shows a solid magenta block, a label and a text field at fixed positions, and
keeps writing its own state (window position, what was typed) to a JSON file
so the probe can compare what it did from outside with what arrived here.
"""

import json
import os
import sys
from pathlib import Path

from PySide6.QtCore import QPoint, QTimer
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QLineEdit, QWidget

LABEL_TEXT = "MINDO-PROBE 한글"
WINDOW_TITLE = "mindo-probe"


def main() -> int:
    state_file = Path(sys.argv[1])
    lifetime_ms = int(sys.argv[2]) if len(sys.argv) > 2 else 40_000

    app = QApplication(sys.argv[:1])
    app.setApplicationName(WINDOW_TITLE)
    window = QWidget()
    window.setWindowTitle(WINDOW_TITLE)
    window.setFixedSize(360, 240)

    block = QFrame(window)
    block.setGeometry(20, 20, 120, 120)
    palette = block.palette()
    palette.setColor(QPalette.ColorRole.Window, QColor(255, 0, 255))
    block.setPalette(palette)
    block.setAutoFillBackground(True)

    label = QLabel(LABEL_TEXT, window)
    label.setGeometry(160, 20, 190, 30)
    label.setAccessibleName(LABEL_TEXT)

    field = QLineEdit(window)
    field.setGeometry(20, 160, 300, 30)
    field.setAccessibleName("probe-input")

    window.move(100, 100)
    window.show()
    window.raise_()
    window.activateWindow()

    def write_state() -> None:
        center = field.mapToGlobal(QPoint(field.width() // 2, field.height() // 2))
        state = {
            "pid": os.getpid(),
            "title": WINDOW_TITLE,
            "label": LABEL_TEXT,
            "field_center": [center.x(), center.y()],
            "field_text": field.text(),
            "active": window.isActiveWindow(),
            "device_pixel_ratio": window.devicePixelRatioF(),
        }
        temporary = state_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(state), encoding="utf-8")
        temporary.replace(state_file)

    timer = QTimer()
    timer.timeout.connect(write_state)
    timer.start(200)
    QTimer.singleShot(lifetime_ms, app.quit)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
