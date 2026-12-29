"""Offline inline terminal tests, including the Windows pipe input implementation."""
import sys
from pathlib import Path
from threading import Thread
import time
import unittest
import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import subprocess
import os
import json
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import cli_ui
cli_ui.activate(ROOT)
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.input.vt100_parser import Vt100Parser
from prompt_toolkit.output import ColorDepth, DummyOutput
from cli_ui.colors import BackgroundReply, detect
from cli_ui.surface import Surface
from cli_ui.app import Mailbox, Terminal, interact
from cli_ui.model import Event, Model, Observer, Row, receipt
from cli_ui.artwork import BRAND, SILVER, BG, mix, lum, theme, decode
from cli_ui.view import fit, page_size, render, transfer
from wcwidth import wcswidth
from PIL import Image
import pipeline
import pipeline_source as source


class Output(DummyOutput):
    text = ""

    def write(self, text):
        self.text += text


def until(condition):
    for _ in range(100):
        if condition():
            return
        time.sleep(.03)
    raise AssertionError("terminal timeout")


class TestColorDetection(unittest.TestCase):
    def test_graphics_negotiation(self):
        for code, supported in [("61;4;6;7", True), ("61;6;7", False)]:
            surface = Surface()
            keys, result = [], []
            parser = Vt100Parser(keys.append)
            parser.feed(f"m\x1b[?{code}c\x1b]11;rgb:0c0c/0c0c/0c0c\x1b\\\x1b[6;20;10t中文\x1bOQ")
            parser.flush()
            reply = BackgroundReply(result.append, surface)
            out = [k for key in keys for k in reply.filter([key])]
            self.assertEqual("".join(k.data for k in out), "m中文\x1bOQ")
            self.assertEqual(result, [True])
            self.assertEqual(surface.sixel, supported)
            self.assertEqual(surface.cell, (10, 20))
            self.assertEqual(surface.original, "rgb:0c0c/0c0c/0c0c")

    def test_probe_with_typing(self):
        for rgb, end, dark in [("1010/1111/1616", "\x1b\\", True), ("FA/FB/FF", "\x07", False)]:
            keys, results = [], []
            parser = Vt100Parser(keys.append)
            parser.feed("中文\x1b]11;rgb:" + rgb + end + "\x1bOQmd")
            parser.flush()
            reply = BackgroundReply(results.append)
            out = [k for key in keys for k in reply.filter([key])]
            self.assertEqual(results, [dark])
            self.assertEqual("".join(k.data for k in out), "中文\x1bOQmd")

    def test_unanswered_probe_preserves_input(self):
        for text in ("\x1b", "\x1b]11;", "\x1b[13~中文", "\x1b[200~paste md\x1b[201~"):
            keys = []
            parser = Vt100Parser(keys.append)
            parser.feed(text)
            parser.flush()
            reply = BackgroundReply(lambda *_: self.fail("unexpected response"))
            self.assertEqual(reply.filter(keys, flush=True), keys)

    def test_depth_and_background(self):
        output = Output()
        for depth in (ColorDepth.MONOCHROME, ColorDepth.ANSI_COLORS_ONLY, ColorDepth.DEPTH_8_BIT):
            with patch.dict(os.environ, {"WT_SESSION": "demo", "COLORTERM": "truecolor",
                                         "AMDOWNLOAD_BACKGROUND": "dark"}, clear=True), \
                    patch.object(output, "get_default_color_depth", return_value=depth):
                self.assertIs(detect(output), False)
        with patch.object(output, "get_default_color_depth", return_value=ColorDepth.TRUE_COLOR):
            for env, expected in [({"NO_COLOR": "1", "WT_SESSION": "demo"}, False),
                                  ({"AMDOWNLOAD_BACKGROUND": "light"}, False),
                                  ({"AMDOWNLOAD_BACKGROUND": "dark"}, True),
                                  ({"COLORFGBG": "15;0"}, True), ({"COLORFGBG": "0;15"}, False),
                                  ({"TERM": "dumb"}, False), ({}, False)]:
                with patch.dict(os.environ, env, clear=True):
                    self.assertIs(detect(output), expected)
            with patch.dict(os.environ, {"WT_SESSION": "demo"}, clear=True), patch.object(sys, "platform", "win32"):
                self.assertIsNone(detect(output))
            with patch.dict(os.environ, {}, clear=True), patch.object(sys, "platform", "win32"), \
                    patch.object(output, "win32_output", object(), create=True):
                self.assertIsNone(detect(output))


class TestTerminal(unittest.TestCase):
    def test_classic_until_cover_and_after_receipt(self):
        from preview_cli import cover
        with create_pipe_input() as pipe:
            ui = Terminal(ROOT, input=pipe, output=Output())
            ui.color = True

            def classic():
                for style, _ in [*ui.screen(), *ui.shortcuts()]:
                    self.assertNotIn("#", style)
                self.assertEqual(ui.prompt_style(), "bold")

            classic()
            ui.command("demo")
            classic()
            m = ui.model
            m.apply(Event(("demo", 1), 1, "Loading tracks", rows=(Row("Glow", "waiting"),)*8,
                          kind="album", region="CN", codec="ALAC"))
            m.apply(Event(("demo", 1), 2, "Downloading", 1, received=1, total=3))
            classic()
            ui.key("f2")
            classic()
            m.art = decode(cover())
            self.assertIn("fg:#", ui.prompt_style())
            self.assertTrue(any("bg:#" in s for s, _ in ui.screen()))
            ui.finishing = True
            classic()
            ui.busy = ui.finishing = False
            classic()
            ui.key("f3")
            self.assertIn("fg:#", ui.prompt_style())
            ui.key("escape")
            classic()

    def test_navigation_and_exit(self):
        with create_pipe_input() as pipe, patch.dict(os.environ, NO_COLOR="1",
                                                     AMDOWNLOAD_BACKGROUND="dark", COLORTERM="truecolor"):
            ui = Terminal(ROOT, input=pipe, output=Output())
            self.assertFalse(ui.color)
            ui.command("demo")
            ui.command("next")
            ui.model.apply(Event(("a", 1), 1, "Loading tracks", rows=(Row("x", "waiting"),)*100))
            ui.key("pagedown")
            pos = ui.model.page
            self.assertGreater(pos, 0)
            ui.command("M")
            ui.command("M")
            self.assertEqual(ui.model.page, pos)
            ui.key("c-up")
            self.assertTrue(ui.details)
            self.assertEqual(ui.model.page, pos-1)
            ui.key("escape")
            self.assertIsNone(ui.model.page)
            ui.command("exit")
            self.assertTrue(ui.confirm and ui.pending)
            ui.command("exit")
            self.assertTrue(ui.closing and not ui.pending)

    def test_gating(self):
        with tempfile.TemporaryDirectory() as directory, patch("pipeline.run_interactive", return_value=0) as plain, \
                patch("cli_ui.app.Terminal", side_effect=ImportError) as terminal, \
                patch.object(sys.stdin, "isatty", return_value=True), patch.object(sys.stdout, "isatty", return_value=True):
            for enabled in ("0", "1"):
                with patch.dict(os.environ, AMDOWNLOAD_UI=enabled, TERM="xterm"):
                    self.assertEqual(pipeline.main("run", [], root=Path(directory)), 0)
            terminal.assert_called_once()
            self.assertEqual(plain.call_count, 2)

    def test_default_interactive(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe, \
                patch.dict(os.environ, TERM="xterm"), patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys.stdout, "isatty", return_value=True), patch("pipeline.run_interactive") as plain:
            os.environ.pop("AMDOWNLOAD_UI", None)
            root = Path(directory)
            terminal = Terminal(root, input=pipe, output=Output())
            pipe.send_text("exit\r")
            with patch("cli_ui.app.Terminal", return_value=terminal) as create:
                self.assertEqual(pipeline.main("run", [], root=root), 0)
                create.assert_called_once_with(root.resolve())
                plain.assert_not_called()
                self.assertTrue(terminal.normal)

    def test_default_bypasses(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, TERM="xterm"), \
                patch("cli_ui.app.Terminal") as terminal, patch("pipeline.run_interactive", return_value=0) as plain, \
                patch.object(sys.stdin, "isatty", return_value=False), patch.object(sys.stdout, "isatty", return_value=True):
            os.environ.pop("AMDOWNLOAD_UI", None)
            root = Path(directory)
            self.assertEqual(pipeline.main("run", [], root=root), 0)
            plain.assert_called_once()
            with patch.object(sys.stdin, "isatty", return_value=True), patch("builtins.print") as output:
                link = "https://music.apple.com/us/music-video/demo/123456"
                self.assertEqual(pipeline.main("run", [link, "--json"], root=root), 1)
                self.assertEqual(json.loads(output.call_args.args[0])["summary"]["skipped"], 1)
                self.assertEqual(pipeline.main("run", [link], root=root), 1)
                self.assertNotIn("\x1b", output.call_args.args[0])
                with patch.dict(os.environ, TERM="dumb"):
                    self.assertEqual(pipeline.main("run", [], root=root), 0)
            terminal.assert_not_called()
            self.assertEqual(plain.call_count, 2)

    def test_serial(self):
        with create_pipe_input() as pipe:
            ui = Terminal(ROOT, input=pipe, output=Output())
            calls = []

            def submit(value, language):
                calls.append((value, language))
                if value == "one":
                    pipe.send_text("two\rthree\rdrop 1\r")
                    until(lambda: ui.pending == [("link", "three")])
                return dict(task_id=value, summary=dict(completed=0, missing=0), tracks=[], status="failed")

            def driver():
                pipe.send_text("one\r")
                until(lambda: ui.ack == 2)
                pipe.send_text("exit\r")

            t = Thread(target=driver, daemon=True)
            t.start()
            runner = SimpleNamespace(root=ROOT, submit_url=submit)
            self.assertTrue(interact(runner, "zh", None, ui))
            self.assertEqual(calls, [("one", "zh"), ("three", "zh")])
            self.assertIsNone(runner.observer)

    def test_fallback_once(self):
        with create_pipe_input() as pipe:
            ui = Terminal(ROOT, input=pipe, output=Output())
            calls = []

            def submit(value, language):
                calls.append(value)
                ui.stop_requested = True
                until(lambda: not ui.app.is_running)
                return dict(task_id=value, summary=dict(completed=0, missing=0), tracks=[], status="failed")

            pipe.send_text("one\r")
            with patch("builtins.print") as report:
                self.assertFalse(interact(SimpleNamespace(root=ROOT, submit_url=submit),
                                          None, lambda *args: "fallback", ui))
                report.assert_called_once_with("fallback")
            self.assertEqual(calls, ["one"])

    def test_draft(self):
        with create_pipe_input() as pipe:
            output = Output()
            ui = Terminal(ROOT, input=pipe, output=output)
            thread = Thread(target=ui.run, daemon=True)
            thread.start()
            try:
                pipe.send_text("demo\r中文md")
                until(lambda: ui.buffer.text == "中文md")
                token, _ = ui.jobs.get(timeout=1)
                ui.messages.put((token, "event", Event(("demo", 1), 1, "Loading tracks", rows=(Row("Tracks", "waiting"),))))
                until(lambda: ui.model.rows)
                ui.messages.put((0, "art", "stale"))
                pipe.send_text("\x1bOQ")
                until(lambda: ui.mini)
                pipe.send_text("\x1bOQ")
                until(lambda: not ui.mini)
                ui.messages.put((token, "done", ("demo", "RECEIPT")))
                until(lambda: ui.ack == token)
                self.assertEqual(output.text.count("RECEIPT"), 1)
                self.assertEqual(ui.buffer.text, "中文md")
                self.assertIsNone(ui.model.art)
                pipe.send_text("\x1b[12~")
                until(lambda: ui.review and ui.mini)
                pipe.send_text("\x1b[13~")
                until(lambda: ui.details)
                pipe.send_text("\x1bOQ\x1bOR")
                until(lambda: not ui.mini and not ui.details)
                self.assertEqual(ui.buffer.text, "中文md")
                self.assertEqual(output.text.count("RECEIPT"), 1)
            finally:
                pipe.send_text("\x03\x03")
                thread.join(2)
            self.assertTrue(ui.normal)


class TestDisplay(unittest.TestCase):
    def test_english_controls_preserve_catalog_labels(self):
        track = dict(title="老人と海", artist="ヨルシカ", album="老人と海 - Single", status="waiting")
        task = dict(task_id="demo", attempt_count=1, tracks=[track], url_type="song", link_region="jp")
        model = Model()
        emit = Observer(model.apply, None)
        emit(task, "Loading tracks")
        emit(task, "Downloading", track, 5, 10)
        for mini in (False, True):
            text = "".join(s for _, s in render(model, 120, 30, mini, True, 0, True))
            for label in ("Single", "Downloading", "50%", track["title"], track["artist"], track["album"]):
                self.assertIn(label, text)
        track["status"] = "imported"
        result = receipt(dict(task, status="imported", summary=dict(completed=1, missing=0, imported=1)))
        self.assertIn(track["album"], result)
        self.assertIn("Added 1", result)

    def test_waiting_for_art(self):
        from preview_cli import cover
        art = decode(cover())
        for count in (1, 8, 100):
            m = Model()
            m.apply(Event(("x", 1), 1, "Loading tracks", rows=(Row("Afterglow", "waiting"),)*count))
            for mini in (True, False):
                for value in (None, art):
                    m.art = value
                    parts = render(m, 120, 30, mini, True, 0, True)
                    if value is None:
                        self.assertFalse(any("#" in style for style, _ in parts))
                    text = "".join(s for _, s in parts)
                    self.assertIn("Afterglow", text)
                    self.assertEqual("▀" in text, value is not None)

    def test_single_and_bitmap(self):
        from preview_cli import cover, read_sixel
        m = Model()
        m.art = decode(cover(), graphics=True)
        for size, data in m.art[2].items():
            self.assertTrue(data.endswith("\x1b\\"))
            image = read_sixel(data)
            self.assertEqual(image.size, (size*10, size*10))
            self.assertEqual(image.getbbox(), (0, 0, size*10, size*10))
            self.assertGreater(image.getpixel((size*7, size*3))[0], 230)
        m.apply(Event(("x", 1), 1, "Loading tracks", rows=(Row("Afterglow", "waiting", "24bit/96kHz"),),
                      album="Tidal Glow", artist="Mira Vale"))
        m.apply(Event(("x", 1), 2, "Downloading", 0, received=77, total=100))
        parts = render(m, 120, 30, False, True, 0, True)
        text = "".join(v for _, v in parts)
        self.assertNotIn("Transfer", text)
        self.assertEqual(text.count("Afterglow"), 1)
        self.assertIn("77%", text)
        self.assertIn("24bit/96kHz", text)
        self.assertNotIn("PgUp", text)
        self.assertTrue(all("bg:" in s for s, v in parts if v != "\n"))

        output = SimpleNamespace(write_raw=unittest.mock.Mock(), flush=unittest.mock.Mock(),
                                 get_size=lambda: (120, 30))
        surface = Surface()
        surface.original = "rgb:0c/0c/0c"
        with patch.object(surface, "set_title"):
            surface.decorate(output, m)
            surface.decorate(output, m)
            output.write_raw.assert_called_once()
            surface.decorate(output, None)
            self.assertIn("11;rgb:0c/0c/0c", output.write_raw.call_args.args[0])
        row = {i: SimpleNamespace(style="class:artwork") for i in range(2, 26)}
        screen = SimpleNamespace(data_buffer={1: row}, get_cursor_position=lambda _: SimpleNamespace(y=15))
        app = SimpleNamespace(renderer=SimpleNamespace(last_rendered_screen=screen), output=output,
                              layout=SimpleNamespace(current_window=None))
        output.write_raw.reset_mock()
        surface.paint(app, m)
        output.write_raw.assert_not_called()
        surface.sixel, surface.cell = True, (10, 20)
        surface.paint(app, m)
        surface.paint(app, m)
        output.write_raw.assert_called_once()
        self.assertIn(m.art[2][24], output.write_raw.call_args.args[0])
        screen.data_buffer = {3: row}
        surface.paint(app, m)
        self.assertEqual(output.write_raw.call_count, 2)
        self.assertIn("\x1b[12A", output.write_raw.call_args.args[0])

    def test_banner_and_resource(self):
        for kind, label in (("album", "Album"), ("song", "Single"), ("playlist", "Playlist")):
            model = Model()
            emit = Observer(model.apply, None)
            track = dict(title="Glow", status="waiting")
            task = dict(task_id="x", attempt_count=1, tracks=[track], url_type=kind, link_region="cn")
            emit(task, "Loading tracks")
            self.assertEqual(model.region, "CN")
            track["catalog_region"] = "jp"
            emit(task, "Downloading", track, 1, 100)
            for color in (True, False):
                lines = "".join(v for _, v in render(model, 120, 30, False, False, 0, color)).splitlines()
                self.assertEqual(wcswidth(lines[0]), 119)
                self.assertIn("AMdownload  /  " + label, lines[0])
                self.assertTrue(lines[0].rstrip().endswith("● JP  ALAC"))
                self.assertEqual(any("Transfer" in line for line in lines), kind != "song")

    def test_playlist_pages(self):
        m = Model()
        rows = tuple(Row(f"Title{i:03}", "waiting") for i in range(90))
        m.apply(Event(("x", 1), 1, "Loading tracks", rows=rows))
        m.apply(Event(("x", 1), 2, "Downloading", 0, received=3, total=9))
        for details in (True, False):
            visible = set()
            for i in range(0, len(rows)+20, page_size(m, 24, details)):
                m.page = min(i, len(rows)-1)
                text = "".join(v for _, v in render(m, 80, 24, False, details, 0, True))
                visible.update(row.title for row in rows if row.title in text)
            self.assertEqual(len(visible), len(rows))

    def test_album_states(self):
        from preview_cli import cover, SONGS
        m = Model()
        rows = tuple(Row(title, "imported" if i < 3 else "waiting") for i, title in enumerate(SONGS))
        m.apply(Event(("demo", 1), 1, "Loading tracks", rows=rows, album="Tidal Glow", artist="Mira Vale"))
        m.art = decode(cover())
        for seq, amount in ((2, 10_000_000), (3, 58_000_000)):
            m.apply(Event(("demo", 1), seq, "Downloading", 3, received=amount, total=64_000_000, when=seq))
        for mini in (False, True):
            parts = render(m, 112, 32, mini, False, 0, True)
            text = "".join(value for _, value in parts)
            self.assertEqual("Transfer" in text, not mini)
            self.assertIn("58.00 / 64.00 MB", text)
            self.assertIn("ETA 1s" if mini else "ETA 1 s", text)
            self.assertIn("Processed 3 / 8", text)
            self.assertIn("Afterglow", text)
            self.assertTrue(any("fg:" in style and "Afterglow" in value for style, value in parts))
            self.assertEqual("04 / 08" in text, not mini)

    def test_mailbox(self):
        mailbox = Mailbox()
        for i, received in enumerate((0, 10, 15, 1, 2, 8)):
            mailbox.put((1, "event", Event(("a", 1), i, "Downloading", 1, received=received)))
        mailbox.put((1, "done", "receipt"))
        first, second, last = mailbox.drain()
        self.assertEqual((first[2].received, second[2].received, last[2]), (15, 8, "receipt"))

    def test_colors(self):
        for level in (0, 255, 120):
            self.assertEqual(theme([(level, level, min(level+3, 255), 255)])[0], SILVER)
        self.assertEqual(theme([(255, 0, 0, 0)])[0], BRAND)
        c, b = theme([(0, 0, 0, 255)] * 99 + [(255, 0, 0, 255)])
        self.assertGreater(c[0], c[1])
        self.assertGreaterEqual((lum(c)+.05)/(lum(mix(BG, c, .11))+.05), 5)
        self.assertNotEqual(c, b)
        self.assertIsNone(decode(b"corrupt"))
        self.assertIsNone(decode(bytes(16*1024**2+1)))

    def test_dimensions(self):
        self.assertEqual(fit("e\u0301中文", 2), "e\u0301…")
        self.assertEqual(fit("👩‍💻中文", 3), "👩‍💻…")
        data = BytesIO()
        Image.new("RGB", (120, 80), "red").save(data, "PNG")
        art = decode(data.getvalue())
        for n in (1, 8, 100):
            m = Model()
            rows = (Row("中文👩‍💻" * 20, "waiting"),) * n
            m.apply(Event(("a", 1), 1, "Loading tracks", rows=rows))
            m.apply(Event(("a", 1), 2, "Downloading", n-1, received=1, total=3))
            m.art = art
            for w, h in ((40, 5), (79, 16), (80, 22), (100, 25), (120, 30)):
                for mini in (True, False):
                    parts = render(m, w, h, mini, True, 1, True)
                    text = "".join(v for _, v in parts)
                    self.assertLessEqual(len(text.splitlines()), h-2)
                    self.assertTrue(all(wcswidth(line) < w for line in text.splitlines()))
                    expected = 0 if w < 80 else 8 if mini else 16 if w < 100 and n > 1 else 24 if w < 110 else 32
                    self.assertEqual(text.count("▀"), expected**2//2)
                    self.assertIn("33%", text)

    def test_progress(self):
        model = Model()
        for i, (done, total) in enumerate(((10, 0), (20, 0), (40, 100), (1, 100)), 1):
            model.apply(Event(("a", 2), i, "Downloading", 0, received=done, total=total, when=i))
            text = "".join(v for _, v in transfer(model, 80, False))
            self.assertEqual("ETA" in text, i == 3)
            self.assertEqual("%" in text, i >= 3)
        model.apply(Event(("a", 1), 10, "旧尝试"))
        model.apply(Event(("a", 2), 2, "过期"))
        self.assertEqual(model.event.seq, 4)
        events = []
        source._sample_progress(SimpleNamespace(status="DOWNLOADING", downloaded_bytes=1, total_bytes=None),
                                lambda *args: events.append(args))
        self.assertEqual(events, [("Downloading", 1, 0)])

    def test_observer(self):
        m = Model()
        track = dict(title="x\x1b\nhttps://invalid/?sig=secret", status="retryable", stage="download_pending")
        task = dict(task_id="abc", attempt_count=1, tracks=[track, track.copy()])
        observer = Observer(m.apply, None)
        observer(task, "Loading tracks")
        self.assertEqual(m.counts["waiting"], 2)
        observer(task, "Result", task["tracks"][1])
        self.assertEqual(m.rows[1].status, "retryable")
        self.assertEqual(m.rows[0].title, "x  [link]")
        text = receipt(dict(**task, summary=dict(completed=0, missing=2, retryable=2), status="retryable"))
        self.assertIn("retry abc", text)
        self.assertNotIn("open", text)
        self.assertNotIn("secret", text)

    def test_cover(self):
        session = source.UpstreamSession.__new__(source.UpstreamSession)
        session._cover_bytes = AsyncMock(return_value=b"existing")
        seen = []
        context = source.CoverContext("id", artwork=seen.append)
        token = source._cover_context.set(context)
        try:
            asyncio.run(session._get_cover(None, None, None))
            context.active = False
            asyncio.run(session._get_cover(None, None, None))
        finally:
            source._cover_context.reset(token)
        self.assertEqual(seen, [b"existing"])
        self.assertEqual(session._cover_bytes.await_count, 2)

    def test_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            events = []
            with pipeline.PipelineRunner(root=Path(directory), observer=Observer(events.append, None)) as runner:
                task = runner.submit_url("https://music.apple.com/us/music-video/demo/123456")
            self.assertEqual([e.phase for e in events], ["Resolving", "Loading tracks", "Saving artwork", "Saving results"])
            self.assertEqual(task["summary"]["skipped"], 1)
            self.assertNotIn("music_runtime", sys.modules)
            result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c",
                "import pipeline,sys,pathlib; pipeline.main('tasks',['--json'],root=pathlib.Path(sys.argv[1]));"
                "assert 'prompt_toolkit' not in sys.modules", directory], cwd=ROOT/"scripts",
                env=dict(os.environ, AMDOWNLOAD_UI="1"), capture_output=True, check=True)
            self.assertEqual(json.loads(result.stdout)[0]["task_id"], task["task_id"])


if __name__ == "__main__":
    unittest.main()
