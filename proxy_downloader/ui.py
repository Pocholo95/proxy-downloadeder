"""Shared console instance so every module prints through the same Rich console."""
import threading
from contextlib import contextmanager

from rich.console import Console


class _ThreadConsole:
    """Forwards to one Console, or to the thread's own inside redirect(): the
    web UI downloads several files at once, each with its own log."""

    def __init__(self):
        self._default = Console()
        self._local = threading.local()

    @property
    def current(self):
        """The real Console. Live widgets (Progress) need it, since they draw
        from a thread of their own."""
        return getattr(self._local, "console", None) or self._default

    def __getattr__(self, name):
        return getattr(self.current, name)

    @contextmanager
    def redirect(self, file):
        self._local.console = Console(file=file)
        try:
            yield
        finally:
            self._local.console = None


console = _ThreadConsole()
