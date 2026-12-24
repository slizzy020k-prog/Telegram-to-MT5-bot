"""Windows system tray icon (also used for desktop notifications).

Menu choices are put on a queue; the window thread acts on them. Nothing here touches trading.
"""

from __future__ import annotations

import queue
import sys
from typing import Callable, Optional


def app_image(size: int = 64):
    """The application mark, drawn in code so no binary asset is committed."""
    from PIL import Image, ImageDraw

    s = size / 64
    point = lambda *pairs: [(x * s, y * s) for x, y in pairs]
    image = Image.new("RGBA", (size, size), (8, 12, 30, 255))
    draw = ImageDraw.Draw(image)
    draw.polygon(point((32, 4), (58, 18), (58, 46), (32, 60), (6, 46), (6, 18)), outline=(0, 229, 255, 255),
                 width=max(1, int(5 * s)))
    draw.line(point((18, 40), (28, 28), (36, 36), (48, 22)), fill=(0, 255, 178, 255), width=max(1, int(5 * s)))
    return image


class Tray:
    def __init__(self, status: Callable[[], list], image: Callable[[], object]):
        self._status, self._image = status, image
        self.actions: "queue.Queue[str]" = queue.Queue(maxsize=20)
        self._icon = None
        self.error = "" if sys.platform == "win32" else "The system tray is available on Windows only."

    @property
    def available(self) -> bool:
        return not self.error

    @property
    def running(self) -> bool:
        return self._icon is not None

    def _ask(self, action: str):
        def pick(*_args) -> None:
            try:
                self.actions.put_nowait(action)
            except queue.Full:
                pass

        return pick

    def start(self) -> bool:
        if self._icon is not None:
            return True
        if not self.available:
            return False
        try:
            import pystray

            lines = [pystray.MenuItem(lambda _i, n=n: self._status()[n], None, enabled=False) for n in range(3)]
            menu = pystray.Menu(
                *lines, pystray.Menu.SEPARATOR,
                pystray.MenuItem("Open", self._ask("open"), default=True),
                pystray.MenuItem("Pause or resume new signals", self._ask("pause")),
                pystray.MenuItem("Exit application", self._ask("exit")))
            self._icon = pystray.Icon("TelegramMT5Copier", self._image(), "Telegram to MT5 Copier", menu)
            self._icon.run_detached()
        except Exception as exc:
            self._icon = None
            self.error = f"System tray unavailable: {type(exc).__name__}"
            return False
        return True

    def refresh(self) -> None:
        if self._icon is not None:
            try:
                self._icon.update_menu()
            except Exception:
                pass

    def notify(self, title: str, message: str) -> None:
        if self._icon is not None:
            try:
                self._icon.notify(message, title)
            except Exception:
                pass

    def stop(self) -> Optional[bool]:
        icon, self._icon = self._icon, None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                return False
        return True
