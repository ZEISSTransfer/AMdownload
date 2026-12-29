"""Run a synthetic smoke test inside a dedicated hidden Windows console."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback


def check():
    import ctypes as c
    import time
    from io import BytesIO
    from verify_cli_ui import ROOT, Terminal, Thread, Event, Row, until
    from cli_ui.artwork import decode
    from PIL import Image
    from prompt_toolkit.win32_types import INPUT_RECORD, COORD, CONSOLE_SCREEN_BUFFER_INFO
    k = c.windll.kernel32
    stdin, stdout = k.GetStdHandle(-10), k.GetStdHandle(-11)
    assert sys.stdin.isatty() and sys.stdout.isatty()
    processes = (c.c_ulong * 4)()
    assert k.GetConsoleProcessList(processes, 4) == 1

    def mode(handle):
        value = c.c_ulong()
        assert k.GetConsoleMode(handle, c.byref(value))
        return value.value

    def send(text):
        for char in text:
            rec = INPUT_RECORD()
            rec.EventType = 1
            key = rec.Event.KeyEvent
            key.KeyDown = key.RepeatCount = 1
            key.uChar.UnicodeChar = char
            count = c.c_ulong()
            assert k.WriteConsoleInputW(stdin, c.byref(rec), 1, c.byref(count))
        time.sleep(.2)

    def capture():
        time.sleep(.25)
        info = CONSOLE_SCREEN_BUFFER_INFO()
        assert k.GetConsoleScreenBufferInfo(stdout, c.byref(info))
        width = info.dwSize.X
        buf, count = c.create_unicode_buffer(width+1), c.c_ulong()
        lines = []
        for y in range(info.srWindow.Bottom+1):
            assert k.ReadConsoleOutputCharacterW(stdout, buf, width, COORD(0, y), c.byref(count))
            lines.append(buf.value.rstrip())
        return "\n".join(lines).strip()

    before = mode(stdin), mode(stdout)
    for name in ("AMDOWNLOAD_BACKGROUND", "COLORTERM", "COLORFGBG", "NO_COLOR",
                 "PROMPT_TOOLKIT_COLOR_DEPTH", "WT_SESSION", "TERM"):
        os.environ.pop(name, None)
    ui = Terminal(ROOT)
    thread = Thread(target=ui.run, daemon=True)
    thread.start()
    until(lambda: ui.app.is_running)
    time.sleep(.3)
    send("demo")
    send("\r")
    until(lambda: ui.busy)
    send("中文md")
    until(lambda: ui.buffer.text == "中文md")
    rows = tuple(Row(f"Track {i+1}", "waiting") for i in range(8))
    ui.messages.put((1, "event", Event(("demo", 1), 1, "Loading tracks", rows=rows, album="Ocean", artist="Studio")))
    data = BytesIO()
    Image.linear_gradient("L").convert("RGB").save(data, "PNG")
    ui.messages.put((1, "art", decode(data.getvalue())))
    ui.messages.put((1, "event", Event(("demo", 1), 2, "Downloading", 0, received=45, total=100)))
    states = [capture()]
    assert "45%" in states[0] and "Track 8" in states[0] and "▀" in states[0], states[0]
    info = CONSOLE_SCREEN_BUFFER_INFO()
    assert k.GetConsoleScreenBufferInfo(stdout, c.byref(info))
    window = info.srWindow
    right = window.Right
    if right >= 99:
        window.Right = 79
        assert k.SetConsoleWindowInfo(stdout, True, c.byref(window))
        time.sleep(.7)
        narrow = capture()
        expected = 24 if window.Bottom-window.Top+1 >= 23 else 16
        assert narrow.count("▀") == expected**2//2 and "中文md" in narrow, narrow
        window.Right = right
        assert k.SetConsoleWindowInfo(stdout, True, c.byref(window))
        time.sleep(.7)
        assert capture().count("▀") == states[0].count("▀")
    ui.app.loop.call_soon_threadsafe(ui.key, "f2")
    ui.app.invalidate()
    states.append(capture())
    assert "Track 8" not in states[1] and "45%" in states[1], states[1]
    ui.app.loop.call_soon_threadsafe(ui.key, "f2")
    ui.messages.put((1, "event", Event(("demo", 1), 3, "Result", 0, (Row("Track 1", "failed"),))))
    states.append(capture())
    assert "Failed" in states[2], states[2]
    ui.messages.put((1, "done", ("demo", "RECEIPT")))
    until(lambda: ui.ack == 1)
    states.append(capture())
    assert states[-1].count("RECEIPT") == 1 and "Track 8" not in states[-1], states[-1]
    assert ui.buffer.text == "中文md"
    send("\x03")
    send("\x03")
    thread.join(3)
    assert not thread.is_alive() and ui.normal and before == (mode(stdin), mode(stdout))
    assert capture().count("RECEIPT") == 1
    return "\n\n".join(states)


if __name__ == "__main__" and os.name == "nt":
    if len(sys.argv) == 1:
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        with tempfile.TemporaryDirectory() as temp:
            result = Path(temp) / "result.txt"
            proc = subprocess.run([sys.executable, "-B", __file__, str(result)], startupinfo=startup,
                                  creationflags=subprocess.CREATE_NEW_CONSOLE, timeout=20)
            print(result.read_text(encoding="utf8"))
            sys.exit(proc.returncode)
    try:
        Path(sys.argv[1]).write_text(check(), encoding="utf8")
    except BaseException:
        Path(sys.argv[1]).write_text(traceback.format_exc(), encoding="utf8")
        raise
