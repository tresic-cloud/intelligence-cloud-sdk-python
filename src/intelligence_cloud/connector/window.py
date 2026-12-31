"""Asking the person for something (their key, or a typed yes) without it passing through the assistant.

In a terminal: a hidden prompt. Otherwise (the assistant started the connector, so there is no terminal) a small
window of the operating system's own, with a field that is masked for a key. What is typed comes back over a private pipe: it is
never an argument, never in the environment, never in a file and never printed.
"""
from __future__ import annotations

import base64
import getpass
import os
import subprocess
import sys
import warnings
from typing import Any, Callable, Dict, List, Optional, Tuple

from .errors import ConnectorError

TIMEOUT = 600  # seconds the window waits


class Cancelled(ConnectorError):
    def __init__(self, message: str = "The window was closed without a key. Nothing was changed."):
        super().__init__("cancelled", message, 0)


class NoWindow(ConnectorError):
    def __init__(self) -> None:
        super().__init__("no_window", "A window could not be opened on this computer. In a terminal window, run: "
                                      "ic-connector connect", 0)


_MAC = """on run argv
  set hide to (item 4 of argv) is "1"
  activate
  set r to display dialog (item 2 of argv) with title (item 1 of argv) default answer "" hidden answer hide ¬
    buttons {"Cancel", "OK"} default button "OK" cancel button "Cancel" giving up after (item 3 of argv as integer)
  if gave up of r then error "timeout" number 5000
  return text returned of r
end run"""

_WIN = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
$f = New-Object Windows.Forms.Form
$f.Text = $env:IC_WINDOW_TITLE; $f.ClientSize = '480,340'; $f.StartPosition = 'CenterScreen'; $f.TopMost = $true
$f.FormBorderStyle = 'FixedDialog'; $f.MaximizeBox = $false; $f.MinimizeBox = $false
$l = New-Object Windows.Forms.Label; $l.Text = $env:IC_WINDOW_TEXT; $l.SetBounds(12, 12, 456, 245)
$t = New-Object Windows.Forms.TextBox; $t.SetBounds(12, 262, 456, 24)
if ($env:IC_WINDOW_HIDE -ne '0') { $t.UseSystemPasswordChar = $true }
$o = New-Object Windows.Forms.Button; $o.Text = 'OK'; $o.DialogResult = 'OK'; $o.SetBounds(292, 300, 84, 28)
$c = New-Object Windows.Forms.Button; $c.Text = 'Cancel'; $c.DialogResult = 'Cancel'; $c.SetBounds(384, 300, 84, 28)
$f.Controls.AddRange(@($l, $t, $o, $c)); $f.AcceptButton = $o; $f.CancelButton = $c
$f.Add_Shown({ $f.Activate(); $t.Focus() })
if ($f.ShowDialog() -ne 'OK') { exit 10 }
[Console]::Out.Write($t.Text)
"""


def powershell() -> str:
    """By its full path, so a powershell.exe lying in the current folder is never the one started."""
    return os.environ.get("SystemRoot", r"C:\Windows") + r"\System32\WindowsPowerShell\v1.0\powershell.exe"


def command(title: str, text: str, secret: bool = True, platform: str = sys.platform) -> Optional[Tuple[List[str], Dict[str, str]]]:
    """(argv, extra environment) of this system's window. Only wording goes in, never an answer."""
    if platform == "darwin":
        return ["/usr/bin/osascript", "-e", _MAC, title, text, str(TIMEOUT), "1" if secret else "0"], {}
    if platform in ("win32", "cygwin"):
        code = base64.b64encode(_WIN.encode("utf-16-le")).decode()
        return ([powershell(), "-NoProfile", "-STA", "-EncodedCommand", code],
                {"IC_WINDOW_TITLE": title, "IC_WINDOW_TEXT": text, "IC_WINDOW_HIDE": "1" if secret else "0"})
    return None


def ask_in_window(title: str, text: str, secret: bool = True, run: Optional[Callable[..., Any]] = None,
                  platform: str = sys.platform) -> str:
    cmd = command(title, text, secret, platform)
    if cmd is None:
        raise NoWindow()
    argv, extra = cmd
    flags = {"creationflags": 0x08000000} if platform == "win32" else {}  # no console window flashing behind it
    try:
        done = (run or subprocess.run)(argv, env={**os.environ, **extra}, stdin=subprocess.DEVNULL,
                                       capture_output=True, timeout=TIMEOUT + 15, **flags)
    except subprocess.TimeoutExpired:
        raise Cancelled("The window closed after 10 minutes with no key. Nothing was changed.") from None
    except OSError:
        raise NoWindow() from None
    if done.returncode == 0:
        return done.stdout.decode("utf-8", "replace").strip()
    err = done.stderr.decode("utf-8", "replace")
    if "(5000)" in err:
        raise Cancelled("The window closed after 10 minutes with no key. Nothing was changed.")
    if "(-128)" in err or done.returncode == 10:
        raise Cancelled()
    raise NoWindow()


def ask_in_terminal(title: str, text: str, secret: bool = True) -> str:
    print(text)
    if not secret:
        try:
            return input("> ").strip()
        except (EOFError, OSError):
            raise Cancelled() from None
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)  # never fall back to an echoing prompt
        try:
            return getpass.getpass("(hidden) > ").strip()
        except (getpass.GetPassWarning, EOFError, OSError):
            raise Cancelled("This terminal cannot hide what is typed. Nothing was changed.") from None


def clear_clipboard(value: str) -> None:
    """Empty the clipboard if it still holds the key just pasted. Best effort; the key goes in no argument."""
    try:
        if sys.platform == "darwin":
            held = subprocess.run(["/usr/bin/pbpaste"], capture_output=True, timeout=5).stdout.decode().strip()
            if held == value:
                subprocess.run(["/usr/bin/pbcopy"], input=b"", timeout=5)
        elif sys.platform == "win32":
            ps = [powershell(), "-NoProfile", "-STA", "-Command"]
            held = subprocess.run(ps + ["Get-Clipboard"], capture_output=True, timeout=15).stdout.decode().strip()
            if held == value:
                subprocess.run(ps + ["Add-Type -AssemblyName System.Windows.Forms; "
                                     "[Windows.Forms.Clipboard]::Clear()"], timeout=15)
    except Exception:  # noqa: BLE001
        pass


def open_page(url: str) -> None:
    import webbrowser
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001  the address is in the window's text either way
        pass
