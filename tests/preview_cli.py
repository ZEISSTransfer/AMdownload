"""Visible offline acceptance fixture. No network, backend, task store or library writes."""
import asyncio
from io import BytesIO
import os
import re
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import sleep

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import cli_ui
cli_ui.activate(ROOT)
from PIL import Image, ImageDraw, ImageFont
from cli_ui.app import Terminal, interact

SONGS = ("Wake Signal", "Low Tide", "Amber Sky", "Afterglow", "Night Ferry", "Quiet City", "First Light", "Home Again")


def cover():
    art = Image.new("RGB", (144, 144))
    draw = ImageDraw.Draw(art)
    for y in range(144):
        f = min(y/90, 1)
        draw.line((0, y, 143, y), (int(38+210*f), int(30+75*f), int(90+38*f)))
    draw.ellipse((78, 34, 118, 74), "#ffce76")
    draw.rectangle((0, 88, 143, 143), "#da647a")
    for y in range(90, 144, 4):
        draw.line((80+y%17, y, 107-y%7, y), "#ffce76", 2)
    draw.polygon([(0, 48), (70, 93), (0, 107)], "#502958")
    draw.polygon([(0, 84), (100, 144), (0, 144)], "#221e47")
    draw.polygon([(143, 72), (110, 95), (143, 110)], "#33204b")
    data = BytesIO()
    art.save(data, "PNG")
    return data.getvalue()


class Fixture:
    def __init__(self, root):
        self.root = root
        self.calls = 0

    def submit_url(self, value, language=None):
        self.calls += 1
        rows = [dict(title=title, album="Tidal Glow", artist="Mira Vale",
                     expected=dict(bit_depth=24, sample_rate=96000),
                     status="imported" if i < 3 else "retryable") for i, title in enumerate(SONGS)]
        task = dict(task_id=f"DEMO-{self.calls}", attempt_count=1, tracks=rows,
                    url_type="song" if "--single" in sys.argv else "album", catalog_region="cn")
        if "--single" in sys.argv:
            rows[:] = rows[3:4]
            if "--japanese" in sys.argv:
                rows[0].update(title="老人と海", artist="ヨルシカ", album="老人と海 - Single")
                task["catalog_region"] = "jp"
        self.observer(task, "Loading tracks")
        sleep(.35)  # Exercise text-first layout before artwork arrives.
        self.observer.artwork(cover())
        for i, row in enumerate(rows if len(rows) == 1 else rows[3:], 3):
            for step in range(20 if i == 3 else 4):
                sleep(.55 if len(rows) == 1 else .25)
                self.observer(task, "Downloading", row, (step+1)*(3200000 if i == 3 else 16000000), 64000000)
            self.observer(task, "Verifying and importing", row)
            sleep(.35)
            row.update(status="imported")
            if i == 5:
                row.update(status="retryable", reason="synthetic_timeout")
            self.observer(task, "Result", row)
        self.observer(task, "Saving results")
        sleep(.4)
        if len(rows) == 1:
            task.update(status="imported", summary=dict(completed=1, missing=0, imported=1))
        else:
            task.update(status="partial", summary=dict(completed=7, missing=1, imported=7, retryable=1))
        return task

    retry_task = submit_url

    def open_task(self, value):
        return []


def read_sixel(data):
    """Decode the fixture's emitted SIXEL stream independently for visual regression."""
    header = re.match(r'\x1bP7;1q"1;1;(\d+);(\d+)', data)
    bitmap = Image.new("RGB", (int(header[1]), int(header[2])))
    palette = {}
    x = y = 0
    for token in re.findall(r"#\d+(?:;2;\d+;\d+;\d+)?|!\d+[?-~]|[?-~$-]", data[header.end():-2]):
        if token.startswith("#"):
            index, *values = map(int, token[1:].split(";"))
            if values:
                palette[index] = tuple(round(v*2.55) for v in values[1:])
        elif token == "$":
            x = 0
        elif token == "-":
            x = 0
            y += 6
        else:
            for _ in range(int(token[1:-1]) if token.startswith("!") else 1):
                for bit in range(6):
                    if (ord(token[-1])-63) & (1 << bit):
                        bitmap.putpixel((x, y+bit), palette[index])
                x += 1
    return bitmap


def draw_frame(ui, screen, rows, target):
    """Rasterize the application's own cell grid, excluding the operator's prompt."""
    width = ui.app.output.get_size().columns
    # Show the synthetic prompt and shortcuts, never the user's draft.
    idle = "--idle" in sys.argv
    height = ui.app.output.get_size().rows if idle else rows+2
    image = Image.new("RGB", (width*10, height*20), ui.surface.tint or "#0c0c0c")
    draw = ImageDraw.Draw(image)
    fonts = [ImageFont.truetype(name, 15) for name in ("consola.ttf", "msyh.ttc", "seguisym.ttf")]
    for y in range(rows+2):
        if y == rows and (not idle or ui.buffer.text):
            draw.text((20, y*20+2), "❯", font=fonts[2], fill="#ddddee")
            draw.text((50, y*20+2), "Enter a command or paste a link", font=fonts[1], fill="#9799ac")
            draw.text((width*10-90, y*20+2), "Run", font=fonts[1], fill="#ddddee")
            draw.text((width*10-40, y*20+2), "↵", font=fonts[2], fill="#ddddee")
            continue
        for x, cell in sorted(screen.data_buffer[y].items()):
            if not cell.width:
                continue
            attrs = ui.app.renderer.style.get_attrs_for_style_str(cell.style)
            fg = "#" + attrs.color if len(attrs.color or "") == 6 else "#dedee6"
            if idle:
                fg = "#f2f2f2" if attrs.bold else "#cccccc"
            if attrs.dim:
                fg = "#666666" if idle else "#9f9fad"
            a, b = x*10, y*20
            if len(attrs.bgcolor or "") == 6:
                draw.rectangle((a, b, a+cell.width*10-1, b+19), "#" + attrs.bgcolor)
            if cell.char in "▁▂▃▄▅▆▇█" and cell.char:
                level = "▁▂▃▄▅▆▇█".index(cell.char)+1
                draw.rectangle((a,b+19-round(16*level/8),a+9,b+18),fg)
            elif cell.char == "●":
                draw.ellipse((a+1,b+6,a+8,b+13), fill=fg)
            elif cell.char == "▀":
                draw.rectangle((a, b, a+9, b+9), fg)
            elif cell.char.strip():
                font = fonts[2] if cell.char in ("✓", "❯", "●", "↵") else fonts[int(not cell.char.isascii())]
                draw.text((a, b+10), cell.char, font=font, fill=fg, anchor="lm")
    if idle and not ui.buffer.text:
        pos = screen.get_cursor_position(ui.app.layout.current_window)
        draw.line((pos.x*10, pos.y*20, pos.x*10, pos.y*20+19), fill="#cccccc")
    if ui.surface.image_key:
        _, x, size, _, top = ui.surface.image_key
        bitmap = read_sixel(ui.model.art[2][size])
        image.paste(bitmap, (x*10, top*20))
    image.save(target)


async def preview(ui, report):
    def record(label):
        screen = ui.app.renderer.last_rendered_screen
        input_row = screen.get_cursor_position(ui.app.layout.current_window).y
        lines = ["".join(cell.char for _, cell in sorted(screen.data_buffer[y].items())
                         if cell.width).rstrip() for y in range(input_row)]
        # Never persist a draft typed by the operator.
        with report.open("a", encoding="utf8") as out:
            print(label, ui.app.output.get_size(), "WT", bool(os.getenv("WT_SESSION")), "color", ui.color,
                  "draft", ui.buffer.text == "中文 md", "sixel", bool(ui.surface.image_key),
                  "tint", ui.surface.tint, "custom_colors",
                  any("#" in c.style for row in screen.data_buffer.values() for c in row.values()), file=out)
            print("\n".join(lines), file=out)
        if "--frames" in sys.argv:
            draw_frame(ui, screen, input_row, report.with_name("cli-" + label + ".png"))

    if "--idle" in sys.argv:
        await asyncio.sleep(1)
        record("idle")
        ui.command("exit")
        return
    ui.command("demo")
    if "--manual" in sys.argv:
        previous = None
        while True:
            state = (ui.busy, ui.review, ui.mini, ui.details)
            if state != previous:
                with report.open("a", encoding="utf8") as out:
                    print("active, review, mini, details", state, file=out)
                previous = state
            await asyncio.sleep(.1)
    ui.buffer.insert_text("中文 md")
    await asyncio.sleep(.22)
    record("waiting")
    await asyncio.sleep(1.78)
    record("expanded")
    ui.key("f2")
    ui.app.invalidate()
    await asyncio.sleep(2)
    record("mini")
    ui.key("f2")
    ui.key("f3")
    ui.app.invalidate()
    await asyncio.sleep(2)
    record("details")
    await asyncio.sleep(3)
    record("partial")
    while not ui.ack:
        await asyncio.sleep(.2)
    await asyncio.sleep(.4)
    record("receipt")
    if ui.buffer.text == "中文 md":
        ui.buffer.reset()
        ui.app.invalidate()
    if "--once" in sys.argv and not ui.busy:
        await asyncio.sleep(2)
        ui.command("exit")


if __name__ == "__main__":
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise SystemExit("Run the preview in an interactive terminal.")
    with TemporaryDirectory() as folder:
        if "--delegated" in sys.argv:
            os.environ.pop("WT_SESSION", None)
        if "--dark-preview" in sys.argv:
            os.environ.pop("NO_COLOR", None)
            os.environ["AMDOWNLOAD_BACKGROUND"] = "dark"
        report = ROOT / ("tmp/cli-idle.txt" if "--idle" in sys.argv else "tmp/cli-preview.txt")
        report.parent.mkdir(exist_ok=True)
        report.write_text("", encoding="utf8")
        ui = Terminal(Path(folder))
        hint = "Closes automatically" if "--once" in sys.argv else "Enter demo to replay or exit to quit"
        if "--idle" not in sys.argv:
            print("AMdownload   Offline preview   ·   " + hint)
        if "--manual" in sys.argv:
            print("F2 or m for mini view, F3 or d for details, Esc to return.")
        ui.app.pre_run_callables.append(lambda: ui.app.create_background_task(preview(ui, report)))
        if not interact(Fixture(Path(folder)), None, lambda *_: "Preview ended", ui):
            import traceback
            if getattr(ui, "failure", None):
                with report.open("a", encoding="utf8") as stream:
                    traceback.print_exception(ui.failure, file=stream)
            raise SystemExit("Preview unavailable")
