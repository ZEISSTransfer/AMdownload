"""Session-local Windows Terminal decorations and bitmap overlay."""
from .artwork import BG, mix, rgb


class Surface:
    def __init__(self):
        self.original = None
        self.sixel = False
        self.cell = None
        self.image_key = self.tint = self.title = self.progress = None
        self.saved_title = None

    @staticmethod
    def write(output, data):
        if data:
            output.write_raw(data)
            output.flush()

    def set_title(self, value):
        if self.title == value:
            return
        from ctypes import create_unicode_buffer, windll
        if self.saved_title is None:
            buf = create_unicode_buffer(32768)
            windll.kernel32.GetConsoleTitleW(buf, len(buf))
            self.saved_title = buf.value
        windll.kernel32.SetConsoleTitleW(self.saved_title if value is None else value)
        self.title = value

    def decorate(self, output, model):
        if not self.original:
            return
        tint = progress = title = None
        if model is not None:
            title = "AMdownload"
            if model.album:
                title += "  ·  " + model.album[:70]
            if model.art:
                tint = rgb(mix(BG, model.art[0][0], .16))
            e = model.event
            if e.phase == "Downloading":
                progress = f"1;{min(100, 100*e.received//e.total)}" if e.total else "3;0"
        self.set_title(title)
        data = ""
        if tint != self.tint:
            data += f"\x1b]11;{tint or self.original}\x1b\\"
            self.tint = tint
        if progress != self.progress:
            data += f"\x1b]9;4;{progress or '0;0'}\x1b\\"
            self.progress = progress
        self.write(output, data)

    def paint(self, app, model):
        """Overlay the reserved cells once, preserving the prompt's real cursor."""
        screen = app.renderer.last_rendered_screen
        if not (screen and self.sixel and self.cell == (10, 20) and model and model.art):
            self.image_key = None
            return
        for top, row in sorted(screen.data_buffer.items()):
            cells = [x for x, c in row.items() if "class:artwork" in c.style]
            if cells:
                break
        else:
            self.image_key = None
            return
        data = model.art[2].get(len(cells))
        if not data:
            self.image_key = None
            return
        pos = screen.get_cursor_position(app.layout.current_window)
        key = id(model.art), min(cells), len(cells), app.output.get_size(), top
        if self.image_key == key or pos.y < top + len(cells)//2:
            return
        # The image is entirely above the prompt, so SIXEL cannot scroll the pane.
        self.write(app.output, f"\x1b7\x1b[{pos.y-top}A\x1b[{min(cells)+1}G{data}\x1b8")
        self.image_key = key
