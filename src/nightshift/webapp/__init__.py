"""The NightShift desktop window: an HTML page in the system web view, via pywebview."""
import sys
from pathlib import Path

from ..errors import NightShiftError
from .api import Api

STATIC = Path(__file__).parent / "static"


def launch(home: Path) -> int:
    try:
        import webview
    except ImportError as exc:
        raise NightShiftError("The desktop window needs pywebview: pip install pywebview", "dependency") from exc
    api = Api(home)
    window = webview.create_window(
        "NightShift AI", str(STATIC / "index.html"), js_api=api,
        width=1220, height=820, min_size=(900, 640), background_color="#211745", text_select=True,
        frameless=sys.platform.startswith("linux"), easy_drag=False,
    )
    api.window = window
    try:
        # Linux has no system web view; the linux-desktop extra supplies Qt's.
        webview.start(private_mode=True, gui="qt" if sys.platform.startswith("linux") else None)
    except webview.errors.WebViewException as exc:
        raise NightShiftError(f"Could not open the desktop window: {exc}", "dependency") from exc
    finally:
        api.cancel_github_sign_in()
    return 0
