import asyncio
from collections import deque
import os
from queue import Empty, SimpleQueue
from threading import Lock, Thread

from prompt_toolkit import Application
from prompt_toolkit.application import run_in_terminal
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.processors import BeforeInput, AfterInput
from prompt_toolkit.output import ColorDepth, create_output

import task_store
from cli_commands import parse
from pipeline_source import parse_apple_music_url
from .artwork import Artwork
from .colors import console_dark, detect, probing_input
from .model import Event, Model, Observer, clean, receipt
from .surface import Surface
from .view import accent, banner, footer, page_size, render

HELP = ("Paste a link and press Enter · tasks · retry [task ID] · open [task ID] · o · exit / quit\n"
        "M / F2 Toggle mini view · D / F3 Details · Ctrl+↑/↓ Browse tracks · PgUp/PgDn Page · Esc Follow · queue · drop number")


def recent(root):
    return "\n".join(f"{clean(t['task_id'])}  {clean(t['status'])}  Retry {t['summary']['retryable']}"
                     for t in task_store.list_task_records(root)) or "No recent tasks"


def describe_job(job):
    kind, value = job
    if kind != "link":
        return f"{kind} {clean(value)}"
    parsed = parse_apple_music_url(value)
    return f"{parsed.url_type} {parsed.target_id}" if parsed else "Shared link"


class Mailbox:
    """Collapse adjacent byte samples without dropping phase or result events."""
    def __init__(self):
        self.items = deque()
        self.lock = Lock()

    def put(self, item):
        token, kind, event = item
        with self.lock:
            if self.items and kind == "event" and event.phase == "Downloading":
                previous_token, previous_kind, previous = self.items[-1]
                if (previous_token == token and previous_kind == kind and previous.key == event.key
                        and previous.index == event.index and previous.phase == event.phase
                        and previous.received <= event.received and previous.seq < event.seq):
                    self.items.pop()
            self.items.append(item)

    def drain(self):
        with self.lock:
            items, self.items = self.items, deque()
        return items


class Terminal:
    def __init__(self, root, *, input=None, output=None):
        self.root = root
        self.jobs = SimpleQueue()
        self.messages = Mailbox()
        self.decoder = Artwork(lambda token, art: self.messages.put((token, "art", art)))
        self.pending = []
        self.token = self.ack = 0
        self.busy = self.mini = self.details = self.confirm = self.closing = False
        self.current = None
        self.model = Model()
        self.review = False
        self.hint = ""
        self.stop_requested = self.finishing = False
        self.buffer = Buffer(multiline=False)
        keys = KeyBindings()
        for key in ("f2", "f3", "pageup", "pagedown", "c-up", "c-down", "escape", "c-c", "c-d", "enter"):
            keys.add(key)(lambda event, k=key: self.key(k))
        editor = BufferControl(buffer=self.buffer, input_processors=[
            BeforeInput(lambda: FormattedText([(self.prompt_style(), "  ❯  ")])),
            AfterInput(lambda: FormattedText([] if self.buffer.text else [("dim", "Enter a command or paste a link")]))])
        layout = Layout(HSplit([
            Window(FormattedTextControl(self.screen), dont_extend_height=True, wrap_lines=False),
            VSplit([Window(editor, height=1, wrap_lines=False),
                    Window(FormattedTextControl(lambda: FormattedText([(self.prompt_style(), "Run ↵")])),
                           width=lambda: 9 if self.app.output.get_size().columns >= 55 else 0, height=1)]),
            Window(FormattedTextControl(self.shortcuts), height=lambda: int(self.app.output.get_size().rows >= 4),
                   wrap_lines=False),
        ]), focused_element=editor)
        output = output or create_output()
        detected = detect(output)
        self.color = bool(detected)
        self.probe = detected is None and input is None
        self.surface = Surface()
        if self.probe:
            input = probing_input(self.set_background, self.surface)
            self.decoder.graphics = True
        self.app = Application(layout=layout, key_bindings=keys, full_screen=False,
                               input=input, output=output, erase_when_done=True, min_redraw_interval=.1,
                               color_depth=ColorDepth.TRUE_COLOR if self.color else None)
        if self.probe:
            self.app.before_render += self.before_render
            self.app.after_render += self.after_render

    def before_render(self, app):
        if app.renderer.last_rendered_screen is None:
            self.surface.image_key = None
        active = self.color and (self.busy or self.review) and not self.finishing and not app.is_done
        self.surface.decorate(app.output, self.model if active else None)

    def after_render(self, app):
        self.surface.paint(app, self.model if self.color and not app.is_done else None)

    def set_background(self, dark):
        self.color = dark
        self.app.invalidate()

    def prompt_style(self):
        active = (self.busy or self.review) and not self.finishing
        return accent(self.model, self.color and active)

    def shortcuts(self):
        width = self.app.output.get_size().columns - 4
        if (self.busy or self.review) and not self.finishing:
            parts = footer(self.model, self.mini, self.details, self.color, width)
        else:
            parts = [("dim", self.hint or ("F2 Mini view    F3 Last task    ? Help" if self.model.rows else
                                           "tasks    retry    ? Help    exit"))]
        return FormattedText([("", "  ")] + parts)

    def screen(self):
        size = self.app.output.get_size()
        if self.confirm:
            return "Enter exit again to discard queued tasks and quit after the current task."
        if self.closing:
            return "Waiting for the current task to finish…"
        if (not self.busy and not self.review) or self.finishing:
            return FormattedText([("", "  ")] + banner(Model(), size.columns-4, self.color) + [("dim", "    Ready")])
        # prompt_toolkit's Win32 output already excludes the right margin.
        columns = size.columns + int(os.name == "nt" and hasattr(self.app.output, "get_win32_screen_buffer_info"))
        return FormattedText(render(self.model, columns, size.rows, self.mini, self.details,
                                    len(self.pending), self.color))

    def key(self, key):
        if self.closing:
            return
        if key == "enter":
            line = self.buffer.text.strip()
            self.buffer.reset()
            if line:
                self.command(line)
        elif key in ("c-c", "c-d"):
            if self.buffer.text:
                self.buffer.reset()
            else:
                self.command("exit")
        elif key in ("f2", "f3"):
            if not self.busy and not self.model.rows:
                self.hint = "F2 Mini view and F3 Details are available once tracks load."
                return
            if not self.busy and not self.review:
                self.review = True
                self.mini = self.details = False
            if key == "f2":
                self.mini = not self.mini
            else:
                self.details = not self.details
        elif key == "escape":
            self.confirm = False
            self.review = False
            self.hint = ""
            self.model.page = None
        elif self.model.rows:
            m = self.model
            step = page_size(m, self.app.output.get_size().rows, self.details)
            pos = max(0, m.event.index) if m.page is None else m.page
            if key in ("c-up", "c-down"):
                step = 1
                self.details = True
            m.page = max(0, min(len(m.rows)-1, pos + (step if key in ("pagedown", "c-down") else -step)))

    async def history(self, text, style=""):
        await run_in_terminal(lambda: self.app.print_text(FormattedText([(style, text + "\n")])))

    async def list_tasks(self):
        try:
            text = await asyncio.to_thread(recent, self.root)
        except Exception:
            text = "Could not read task history"
        await self.history(text)

    def command(self, line):
        cmd, arg = parse(line)
        confirmed, self.confirm = self.confirm, False
        if cmd in ("quit", "exit"):
            if self.busy and not confirmed:
                self.confirm = True
            else:
                self.pending.clear()
                self.closing = True
                if not self.busy:
                    self.app.exit(result=True)
            return
        if cmd in ("m", "d"):
            self.key("f2" if cmd == "m" else "f3")
            return
        if cmd == "tasks":
            self.app.create_background_task(self.list_tasks())
            return
        if cmd in ("help", "?"):
            msg = HELP
        elif cmd == "queue":
            msg = "\n".join(f"{i}. {describe_job(job)}" for i, job in enumerate(self.pending, 1)) or "Queue is empty"
        elif cmd == "drop":
            if arg.isdecimal() and len(arg) < 10 and 1 <= int(arg) <= len(self.pending):
                self.pending.pop(int(arg)-1)
                msg = f"Removed from queue {arg}"
            else:
                msg = "Enter queue to see valid item numbers."
        else:
            if cmd in ("o", "open", "retry"):
                job = ("open" if cmd == "o" else cmd, arg or (self.current if cmd == "o" else None))
            else:
                job = ("link", line)
            self.pending.append(job)
            if not self.busy:
                self.start_next()
            return
        self.app.create_background_task(self.history(msg))

    def start_next(self):
        self.token += 1
        self.busy = True
        self.model = Model()
        self.hint = ""
        self.review = False
        self.mini = self.details = False
        job = self.pending.pop(0)
        self.model.event = Event((), 0, {"open": "Opening folder", "retry": "Loading task"}.get(job[0], "Resolving"))
        self.jobs.put((self.token, job))

    async def pump(self):
        if self.probe:
            # raw_mode and the one input reader are active by the first event-loop tick.
            self.app.output.write_raw("\x1b]11;?\x1b\\\x1b[c\x1b[16t")
            self.app.output.flush()
            # A native console can ignore OSC 11. Its own palette is still
            # usable, but only a confirmed capability reply enables images.
            if not os.getenv("WT_SESSION"):
                asyncio.get_running_loop().call_later(.35, self.native_fallback)
        while True:
            await asyncio.sleep(.05)
            if self.stop_requested:
                self.app.exit(result=False)
                return
            for token, kind, data in self.messages.drain():
                if token != self.token or not self.busy:
                    continue
                if kind == "event":
                    self.model.apply(data)
                elif kind == "art":
                    if not self.model.art:
                        self.model.art = data
                else:
                    tid, message = data
                    self.current = tid or self.current
                    self.finishing = True
                    self.model.page = None
                    self.model.event = Event((), 0, "Last task")
                    await self.history(message, accent(self.model, self.color))
                    self.busy = self.finishing = False
                    self.ack = token
                    if self.closing:
                        self.app.exit(result=True)
                        return
                    self.confirm = False
                    if self.pending:
                        self.start_next()
                self.app.invalidate()

    def native_fallback(self):
        if not self.surface.original and not self.app.is_done:
            self.set_background(console_dark(self.app.output))

    def run(self):
        def failed(loop, context):
            self.failure = context.get("exception")
            if not self.app.is_done:
                self.app.exit(result=False)

        def ready():
            loop = asyncio.get_running_loop()
            loop.set_exception_handler(failed)
            self.app.create_background_task(self.pump())
        try:
            self.normal = self.app.run(pre_run=ready, handle_sigint=False, set_exception_handler=False)
        except Exception as exc:
            self.failure = exc
            self.normal = False
        finally:
            if self.probe:
                self.surface.decorate(self.app.output, None)


def interact(runner, language, summary, terminal=None):
    ui = terminal or Terminal(runner.root)
    thread = Thread(target=ui.run, daemon=True)
    ui.decoder.start()
    thread.start()
    last = None
    try:
        while thread.is_alive():
            try:
                token, (kind, value) = ui.jobs.get(timeout=.1)
            except Empty:
                continue
            if not thread.is_alive():
                break
            runner.observer = Observer(lambda event, t=token: ui.messages.put((t, "event", event)),
                                       lambda data, t=token: ui.decoder.offer(t, data))
            task = None
            try:
                if kind == "open":
                    message = "Folder opened" if runner.open_task(value) else "No folder available"
                else:
                    task = runner.retry_task(value) if kind == "retry" else runner.submit_url(value, language=language)
                    message = receipt(task)
            except (LookupError, ValueError, FileNotFoundError):
                message = "· tasks Task not found · enter tasks to view history · tasks"
            except OSError as error:
                message = f"Local operation failed ({type(error).__name__})"
            finally:
                runner.observer = None
            last = token, task, message
            ui.messages.put((token, "done", (task and task["task_id"], message)))
    finally:
        ui.decoder.close()
        ui.stop_requested = True
        thread.join()
    if last and ui.ack != last[0]:
        print(summary(runner.root, last[1]) if last[1] else last[2])
    return ui.normal
