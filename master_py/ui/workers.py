"""QThreadPool background worker helpers — keeps GUI thread strictly non-blocking."""

from __future__ import annotations

import traceback
from typing import Any, Callable

from PySide6.QtCore import QObject, QRunnable, Signal


class WorkerSignals(QObject):
    """Signals emitted from a ``FunctionWorker`` running on ``QThreadPool``."""

    finished = Signal(object)
    error = Signal(str)
    progress = Signal(int, int)


class FunctionWorker(QRunnable):
    """Execute a callable off the main GUI thread."""

    def __init__(
        self,
        fn: Callable[..., Any],
        *args: Any,
        pass_progress: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__()
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.pass_progress = pass_progress
        self.signals = WorkerSignals()

    def run(self) -> None:
        try:
            if self.pass_progress:
                result = self.fn(
                    *self.args,
                    progress_cb=lambda cur, total: self.signals.progress.emit(cur, total),
                    **self.kwargs,
                )
            else:
                result = self.fn(*self.args, **self.kwargs)
        except Exception as exc:
            detail = f"{exc}\n{traceback.format_exc()}"
            self.signals.error.emit(detail)
        else:
            self.signals.finished.emit(result)
