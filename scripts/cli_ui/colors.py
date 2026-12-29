"""Detect the active terminal's background without reading settings or blocking input."""
import os
import re
import sys

from prompt_toolkit.output import ColorDepth

from .artwork import lum


def dark(rgb):
    return lum(rgb) < .12


def console_dark(output):
    """Read the current background palette entry in a native Windows console."""
    if sys.platform != "win32" or not hasattr(output, "win32_output"):
        return False
    from ctypes import Structure, byref, sizeof, windll
    from ctypes.wintypes import BOOL, DWORD, WORD
    from prompt_toolkit.win32_types import COORD, SMALL_RECT

    class BufferInfo(Structure):
        _fields_ = [("size", DWORD), ("dimensions", COORD), ("cursor", COORD),
                    ("attributes", WORD), ("window", SMALL_RECT), ("maximum", COORD),
                    ("popup", WORD), ("fullscreen", BOOL), ("palette", DWORD * 16)]

    info = BufferInfo()
    info.size = sizeof(info)
    try:
        if windll.kernel32.GetConsoleScreenBufferInfoEx(output.win32_output.hconsole, byref(info)):
            color = info.palette[(info.attributes >> 4) & 15]
            return dark(tuple((color >> shift) & 255 for shift in (0, 8, 16)))
    except (AttributeError, OSError):
        pass
    return False


def detect(output):
    """Return True for dark, False for text, None to ask Windows Terminal."""
    if ("NO_COLOR" in os.environ or os.getenv("TERM") == "dumb"
            or output.get_default_color_depth() != ColorDepth.TRUE_COLOR):
        return False
    override = os.getenv("AMDOWNLOAD_BACKGROUND", "").lower()
    if override == "light":
        return False
    # Explorer can delegate cmd.exe to Windows Terminal without inheriting
    # WT_SESSION. Ask the actual VT host about its capabilities in either case.
    if sys.platform == "win32" and (os.getenv("WT_SESSION") or hasattr(output, "win32_output")):
        return None
    if override == "dark":
        return True
    hint = os.getenv("COLORFGBG", "").split(";")[-1]
    if hint:
        return hint == "0"
    return console_dark(output)


_PREFIX = "\x1b]11;rgb:"
_REPLY = re.compile(re.escape(_PREFIX) + r"([a-f0-9]{1,4})/([a-f0-9]{1,4})/([a-f0-9]{1,4})(?:\x07|\x1b\\)", re.I)


class BackgroundReply:
    """Consume expected background, device and cell replies, preserving user input."""
    def __init__(self, callback, capabilities=None):
        self.callback = callback
        self.capabilities = capabilities
        self.replies = {"background", "devices", "cell"} if capabilities else {"background"}
        self.pending = []
        self.done = False

    def filter(self, keys, flush=False):
        result = []
        for key in keys:
            if self.done or not self.pending and key.data != "\x1b":
                result.append(key)
                continue
            self.pending.append(key)
            text = "".join(k.data for k in self.pending)
            if "background" in self.replies and (match := _REPLY.fullmatch(text)):
                rgb = tuple(int(v, 16) * 255 / (16 ** len(v) - 1) for v in match.groups())
                if self.capabilities:
                    self.capabilities.original = "rgb:" + "/".join(match.groups())
                self.callback(dark(rgb))
                self.replies.remove("background")
            elif "devices" in self.replies and (match := re.fullmatch(r"\x1b\[\?([\d;]+)c", text)):
                self.capabilities.sixel = "4" in match[1].split(";")[1:]
                self.replies.remove("devices")
            elif "cell" in self.replies and (match := re.fullmatch(r"\x1b\[6;(\d+);(\d+)t", text)):
                self.capabilities.cell = int(match[2]), int(match[1])
                self.replies.remove("cell")
            else:
                if (_PREFIX.startswith(text) or
                        text.startswith(_PREFIX) and re.fullmatch(r"[a-fA-F0-9/]{0,14}\x1b?", text[len(_PREFIX):])
                        or self.capabilities and re.fullmatch(r"\x1b\[\??[\d;]{0,96}", text)):
                    continue
                result.extend(self.pending)
            self.pending.clear()
            self.done = not self.replies
        if flush and self.pending:
            result.extend(self.pending)
            self.pending.clear()
        return result


def probing_input(callback, capabilities):
    from prompt_toolkit.input.win32 import Win32Input

    class ColorInput(Win32Input):
        def read_keys(self):
            return reply.filter(super().read_keys())

        def flush_keys(self):
            return reply.filter(super().flush_keys(), flush=True)

    reply = BackgroundReply(callback, capabilities)
    return ColorInput()
