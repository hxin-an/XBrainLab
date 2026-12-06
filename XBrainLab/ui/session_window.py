"""Open the desktop workflow over an existing Python study."""

from __future__ import annotations

import sys
from threading import current_thread, main_thread
from typing import TYPE_CHECKING

from PyQt6.QtCore import QEventLoop, Qt
from PyQt6.QtWidgets import QApplication, QWidget

from XBrainLab.ui.qt_runtime import configure_qt_platform_for_runtime, run_qt_event_loop

if TYPE_CHECKING:
    from XBrainLab.backend.study import Study


def configure_product_window_lifetime(window: QWidget) -> None:
    """Dispose native child resources when the main window closes."""
    window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)


def configure_application_identity(app: QApplication) -> None:
    """Give native windows and settings the desktop application's identity."""
    app.setOrganizationName("XBrainLab")
    app.setApplicationName("XBrainLab")
    app.setApplicationDisplayName("XBrainLab")


def configure_qt_application_attributes() -> None:
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs, True)


def show_study(study: Study) -> None:
    """Show this study; return to the caller when the desktop window closes."""
    if current_thread() is not main_thread():
        raise RuntimeError("Open the XBrainLab window from the main Python thread.")

    configure_qt_platform_for_runtime()
    app = QApplication.instance()
    owns_app = app is None
    if app is None:
        configure_qt_application_attributes()
        app = QApplication(["XBrainLab"])
        configure_application_identity(app)
        app.setStyle("Fusion")
    if not isinstance(app, QApplication):
        raise RuntimeError("XBrainLab requires a Qt widgets application.")

    from XBrainLab.backend.utils.logger import (  # noqa: PLC0415
        configure_mne_product_logging,
    )
    from XBrainLab.ui.dialog_button_policy import (  # noqa: PLC0415
        install_dialog_button_policy,
    )
    from XBrainLab.ui.main_window import (  # noqa: PLC0415
        MainWindow,
        global_exception_handler,
    )

    configure_mne_product_logging()
    if owns_app:
        install_dialog_button_policy(app)
    previous_hook = sys.excepthook
    if owns_app:
        sys.excepthook = global_exception_handler
    try:
        window = MainWindow(study)
        configure_product_window_lifetime(window)
        if not owns_app:
            window.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        window.show()
        if owns_app:
            run_qt_event_loop(app)
        else:
            # A notebook or embedding application may own QApplication.exec().
            window_loop = QEventLoop()
            window.destroyed.connect(window_loop.quit)
            window_loop.exec()
    finally:
        if owns_app:
            sys.excepthook = previous_hook
