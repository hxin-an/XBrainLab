"""QtAgg canvas with an idle redraw owned by its native Qt widget."""

from contextlib import suppress

from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from PyQt6 import sip
from PyQt6.QtCore import QTimer

from XBrainLab.backend.utils.logger import logger


class OwnedDrawFigureCanvas(FigureCanvasQTAgg):
    """Qt canvas whose deferred redraw can be cancelled during teardown."""

    def __init__(self, figure: Figure) -> None:
        super().__init__(figure)
        self._draw_timer = QTimer(self)
        self._draw_timer.setSingleShot(True)
        self._draw_timer.timeout.connect(self._draw_idle)

    def draw_idle(self) -> None:
        if self._draw_pending or self._is_drawing:
            return
        self._draw_pending = True
        self._draw_timer.start(0)

    def _draw_idle(self) -> None:
        """Flush a queued redraw without touching a deleted Qt canvas."""
        if sip.isdeleted(self):
            self._draw_pending = False
            return
        with self._idle_draw_cntx():
            if not self._draw_pending:
                return
            self._draw_pending = False
            try:
                if sip.isdeleted(self) or self.height() <= 0 or self.width() <= 0:
                    return
                self.draw()
            except RuntimeError as error:
                if sip.isdeleted(self) or "has been deleted" in str(error):
                    return
                logger.exception("Qt figure canvas redraw failed")
            except Exception:
                logger.exception("Qt figure canvas redraw failed")

    def cancel_pending_draw(self) -> None:
        # Matplotlib attaches the canvas to its figure before QTimer is built.
        timer = getattr(self, "_draw_timer", None)
        if timer is not None and not sip.isdeleted(timer):
            timer.stop()
            with suppress(TypeError, RuntimeError):
                timer.timeout.disconnect(self._draw_idle)
        self._draw_pending = False
