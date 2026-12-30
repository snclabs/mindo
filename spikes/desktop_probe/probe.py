"""Desktop-control probe: can this machine capture, type into and read a window?

Starts the probe window (app.py) as a separate process and then, from outside:
  1. capture  - takes a screenshot and looks for the window's magenta block
  2. input    - clicks the text field and types; the window reports what arrived
  3. a11y     - reads the label through the operating system's accessibility API

Prints one JSON object. Each of the three results has "ok" and "detail", so a
missing permission or library shows up as a result instead of a crash.
"""

import json
import platform
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

TYPED_TEXT = "hello mindo"
MAGENTA = (255, 0, 255)


def read_state(state_file: Path) -> dict[str, Any]:
    state: dict[str, Any] = json.loads(state_file.read_text(encoding="utf-8"))
    return state


def wait_for_state(state_file: Path, seconds: float) -> dict[str, Any]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if state_file.exists():
            try:
                return read_state(state_file)
            except ValueError:
                pass
        time.sleep(0.2)
    raise TimeoutError("the probe window did not report its state")


def probe_capture() -> dict[str, Any]:
    import mss

    with mss.MSS() as grabber:
        shot = grabber.grab(grabber.monitors[0])
    pixels = shot.rgb
    width, height = shot.size
    hits = 0
    first: tuple[int, int] | None = None
    for y in range(0, height, 4):
        row = pixels[y * width * 3 : (y + 1) * width * 3]
        for x in range(0, width, 4):
            if tuple(row[x * 3 : x * 3 + 3]) == MAGENTA:
                hits += 1
                if first is None:
                    first = (x, y)
    # The block is 120x120 points; sampled every 4 pixels that is ~900 hits at scale 1.
    return {
        "ok": hits >= 400,
        "detail": {"screen": [width, height], "magenta_samples": hits, "first_hit": first},
    }


def probe_input(state_file: Path) -> dict[str, Any]:
    from pynput.keyboard import Controller as Keyboard
    from pynput.mouse import Button
    from pynput.mouse import Controller as Mouse

    state = read_state(state_file)
    x, y = state["field_center"]
    mouse = Mouse()
    mouse.position = (x, y)
    time.sleep(0.3)
    mouse.click(Button.left, 1)
    time.sleep(0.5)
    Keyboard().type(TYPED_TEXT)
    time.sleep(1.0)
    after = read_state(state_file)
    return {
        "ok": after["field_text"] == TYPED_TEXT,
        "detail": {
            "clicked_at": [x, y],
            "arrived": after["field_text"],
            "window_active": after["active"],
            "device_pixel_ratio": after["device_pixel_ratio"],
        },
    }


def a11y_windows(state: dict[str, Any]) -> dict[str, Any]:
    import uiautomation as auto

    window = auto.WindowControl(searchDepth=1, Name=state["title"])
    if not window.Exists(maxSearchSeconds=5):
        return {"ok": False, "detail": "window not found through UI Automation"}
    names = [control.Name for control, _depth in auto.WalkControl(window, maxDepth=4)]
    return {"ok": state["label"] in names, "detail": {"names": names[:20]}}


def a11y_macos(state: dict[str, Any]) -> dict[str, Any]:
    import ApplicationServices as AS

    trusted = bool(AS.AXIsProcessTrusted())
    application = AS.AXUIElementCreateApplication(state["pid"])
    found: list[str] = []

    def walk(element: Any, depth: int) -> None:
        for attribute in ("AXTitle", "AXValue", "AXDescription"):
            error, value = AS.AXUIElementCopyAttributeValue(element, attribute, None)
            if error == 0 and isinstance(value, str) and value:
                found.append(value)
        if depth >= 4:
            return
        error, children = AS.AXUIElementCopyAttributeValue(element, "AXChildren", None)
        if error == 0 and children:
            for child in children:
                walk(child, depth + 1)

    walk(application, 0)
    return {
        "ok": state["label"] in found,
        "detail": {"process_trusted": trusted, "texts": found[:20]},
    }


def a11y_linux(state: dict[str, Any]) -> dict[str, Any]:
    import gi

    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi

    Atspi.init()
    desktop = Atspi.get_desktop(0)
    found: list[str] = []
    applications: list[str] = []

    def walk(node: Any, depth: int) -> None:
        name = node.get_name()
        if name:
            found.append(name)
        if depth >= 5:
            return
        for index in range(node.get_child_count()):
            child = node.get_child_at_index(index)
            if child is not None:
                walk(child, depth + 1)

    for index in range(desktop.get_child_count()):
        application = desktop.get_child_at_index(index)
        if application is None:
            continue
        applications.append(application.get_name() or "")
        walk(application, 0)
    return {
        "ok": state["label"] in found,
        "detail": {"applications": applications, "names": found[:20]},
    }


def probe_a11y(state_file: Path) -> dict[str, Any]:
    state = read_state(state_file)
    readers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
        "Windows": a11y_windows,
        "Darwin": a11y_macos,
        "Linux": a11y_linux,
    }
    return readers[platform.system()](state)


def guarded(step: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return step()
    except Exception as error:
        return {
            "ok": False,
            "detail": {
                "error": f"{type(error).__name__}: {error}",
                "trace": traceback.format_exc().splitlines()[-3:],
            },
        }


def main() -> int:
    here = Path(__file__).parent
    with tempfile.TemporaryDirectory() as folder:
        state_file = Path(folder) / "state.json"
        window = subprocess.Popen([sys.executable, str(here / "app.py"), str(state_file)])  # noqa: S603
        try:
            wait_for_state(state_file, 20)
            time.sleep(2.0)
            results = {
                "system": platform.platform(),
                "python": platform.python_version(),
                "capture": guarded(probe_capture),
                "a11y": guarded(lambda: probe_a11y(state_file)),
                "input": guarded(lambda: probe_input(state_file)),
            }
        finally:
            window.terminate()
            window.wait(timeout=10)
    # ASCII only: the Windows runner's console cannot encode Korean text.
    print(json.dumps(results, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
