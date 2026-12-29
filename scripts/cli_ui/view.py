from math import ceil

from wcwidth import iter_graphemes, wcswidth

from .artwork import BG, mix, rgb

LABELS = {"waiting": "· Waiting", "imported": "✓ Added", "already_in_library": "✓ Existing",
          "retryable": "! Retry", "failed": "× Failed", "needs_review": "! Review", "skipped": "– Skipped"}


def fit(s, width):
    if width < 1:
        return ""
    if wcswidth(s) <= width:
        return s
    result = []
    for cluster in iter_graphemes(s):
        width -= wcswidth(cluster)
        if width < 1:
            break
        result.append(cluster)
    return "".join(result) + "…"


def accent(model, color):
    return "bold fg:" + rgb(model.art[0][0]) if color and model.art else "bold"


def metrics(model, width=None):
    e = model.event
    info = f"{e.received / 1e6:.2f}" + (f" / {e.total / 1e6:.2f}" if e.total else "") + " MB"
    if model.speed:
        info += f"  {model.speed / 1e6:.2f} MB/s"
        if e.total > e.received:
            seconds = ceil((e.total - e.received) / model.speed)
            if width:
                eta = f"ETA {seconds} s"
                return info + " " * max(2, width-wcswidth(info+eta)) + eta
            info += f"  ETA {seconds}s"
    return info


def meter(model, length, color):
    e = model.event
    palette = model.art[0] if color and model.art else None
    filled = min(length, length * e.received // e.total)
    return [(("fg:" + rgb(mix(*palette, i/max(1, length-1))) if palette else "", "━")
             if i < filled else ("dim", "─")) for i in range(length)]


def transfer(model, width, color):
    e = model.event
    if e.phase != "Downloading":
        return [("", e.phase)]
    info = metrics(model)
    if not e.total:
        return [("", fit("Downloading · " + info, width))]
    label = f"Downloading {min(100, 100*e.received//e.total)}% "
    n = min(36, max(0, width - wcswidth(label + info) - 2))
    parts = [(accent(model, color), fit(label, width))]
    parts.extend(meter(model, n, color))
    parts.append(("", fit("  " + info, width - n - wcswidth(label))))
    return parts


def single(m, row, picture, width, details, color):
    """Use the area beside the cover for the recording, not a one-item table."""
    key = accent(m, color)
    e = m.event
    size = len(picture) * 2
    gap = 4 if picture else 0
    space = width - size - gap
    status = LABELS.get(row.status, row.status) if e.phase in ("Result", "Last task") else e.phase
    body = [[(key, row.title)], [("bold", m.artist)], [("", m.album)],
            [("dim", row.quality or "Quality pending")]]
    if size >= 24:
        body.insert(0, [])
        body.insert(4, [])
    body.append([])
    if e.phase == "Downloading":
        if e.total:
            body.append([(key, f"Downloading   {min(100, 100*e.received//e.total)}%")])
            body.append(meter(m, min(space, 72), color))
            body.append([("", metrics(m))])
        else:
            body.append(transfer(m, space, color))
    else:
        body.append([(key, status)])
    if details:
        body.extend([[("", row.reason)] if row.reason else [], [("dim", row.folder or "Destination pending")]])
    lines = []
    for j in range(max(len(body), len(picture))):
        parts = list(picture[j]) if j < len(picture) else [("", " " * size)]
        parts.append(("", " " * gap))
        lines.append(parts + (body[j] if j < len(body) else []))
    return lines


KINDS = {"album": "Album", "song": "Single", "playlist": "Playlist", "music-video": "Music video"}
OK = "fg:#6cdbac"


def kind_of(m):
    return KINDS.get(m.kind, "Single" if len(m.rows) == 1 else "Album" if m.rows else "")


def banner(m, width, color):
    color = color and m.art is not None
    # The bars follow real progress events, never a simulated audio signal.
    bars = ("▂▅▇▃", "▃▇▅▂", "▅▃▆▇", "▂▆▇▄")[m.event.seq % 4 if m.event.phase == "Downloading" else 0]
    logo = [("bold fg:" + rgb(mix(*m.art[0], t)) if color else "bold", bar)
            for bar, t in zip(bars, (.0, .24, .0, .36))]
    left = logo + [("bold", " AMdownload")]
    if kind_of(m):
        left.extend([("dim", "  /  "), ("", kind_of(m))])
    right = "  ".join(filter(None, [m.region, m.codec]))
    if right:
        gap = width - sum(wcswidth(s) for _, s in left) - wcswidth(right) - 2
        if gap > 0:
            left.extend([("", " " * gap), (OK if color else "", "● "), ("bold", right)])
    return left


def footer(m, mini, details, color, width):
    key = accent(m, color)
    review = m.event.phase == "Last task"
    parts = [(key, "M"), ("dim", " Expand    " if mini else " Collapse    "),
             (key, "D"), ("dim", " Hide details    " if details else " Details    ")]
    if len(m.rows) > 1 and width >= 68:
        parts.extend([(key, "PgUp/Dn"), ("dim", " Page    ")])
    if review or len(m.rows) > 1:
        parts.extend([(key, "Esc"), ("dim", " Back    " if review else " Follow    ")])
    if width >= sum(wcswidth(s) for _, s in parts) + 14:
        parts.append((key, "queue"))
    gap = width - sum(wcswidth(s) for _, s in parts) - 6
    if gap > 0:
        parts.extend([("", " "*gap), (key, "?"), ("dim", " Help")])
    return parts


def frame(lines, width, m):
    main = m.art[0][0]
    base = mix(BG, main, .026)
    out = []
    for y, parts in enumerate(lines):
        if y:
            out.append(("", "\n"))
        bg = rgb(mix(base, main, .045 if y == 0 else 0))
        out.append(("bg:" + bg, "  "))
        remaining = width - 4
        for style, value in parts:
            value = fit(value, remaining)
            if not value:
                continue
            if "bg:" not in style:
                style += " bg:" + bg
            if "dim" in style:
                style = style.replace("dim", "fg:#9799ac")
            elif "fg:" not in style:
                style += " fg:#ececf5"
            out.append((style.strip(), value))
            remaining -= wcswidth(value)
        out.append(("bg:" + bg, " " * (remaining+2)))
    return out


def track_line(m, i, space, color):
    row, e = m.rows[i], m.event
    active = i == e.index and e.phase != "Result"
    status = {"waiting": "·", "imported": "✓", "already_in_library": "✓ Existing"}.get(
        row.status, LABELS.get(row.status, row.status))
    label, style = "dim", "underline" if i == m.page else ""
    badge = {"imported": OK, "already_in_library": OK, "failed": "fg:#ff9189",
             "needs_review": "fg:#ffce76", "retryable": "fg:#ffce76"}.get(row.status, "dim") if color else ""
    if active:
        status = f"{min(100, 100*e.received//e.total)}%" if e.phase == "Downloading" and e.total else e.phase
        label = style = badge = "bold reverse"
        if color:
            a = m.art[0][0]
            label = style = badge = f"bold fg:{rgb(a)} bg:{rgb(mix(BG, a, .11))}"
    number = ("▌" if active else " ") + f"{i+1:02}  "
    room = space - wcswidth(status + number) - 1
    title = fit(row.title, room-1)
    return [(label, number), (style, title + " "*(room-wcswidth(title))), (badge, status+" ")]


def table_heading(room):
    return 2 if room >= 6 else 1 if room >= 3 else 0


def page_size(m, height, details):
    # Reserve input, shortcuts, banner, separator, stage and summary.
    room = height - 6
    if m.event.phase == "Downloading":
        room -= 2 if m.event.total else 1
    if details and height >= 16:
        room -= 2
    return max(1, room - table_heading(room))


def album(m, picture, width, room, color, current):
    left = max(len(picture)*2, min(30, width//3))
    gap = 6 if width >= 90 else 4
    right = width-left-gap
    meta = [list(row) for row in picture]
    if picture and room >= len(meta)+4:
        meta.append([])
    quality = current.quality if m.event.index >= 0 else ""
    if quality.startswith("ALAC "):
        quality = quality[5:].replace("bit/", " bit / ").replace("kHz", " kHz")
    count = "1 track" if len(m.rows) == 1 else f"{len(m.rows)} tracks"
    meta += [[(accent(m, color), m.album)], [("", m.artist)], [("dim", quality or count)]]
    n = len(m.rows)
    focus = m.page if m.page is not None else max(0, m.event.index)
    heading = table_heading(room)
    length = max(1, room-heading)
    start = max(0, min(n-length, focus-length//2))
    end = min(n, start+length)
    listing = []
    if heading:
        name = "Tracks" if end-start == n else f"Tracks  {start+1}–{end} / {n}"
        listing.append([("dim", name+" "*(right-wcswidth(name)-9)+"Transfer ")])
        if heading == 2:
            listing.append([("fg:#383946" if color else "", "─"*right)])
    for i in range(start, end):
        if i != start and n*2-1 <= length:
            listing.append([])
        listing.append(track_line(m, i, right, color))
    result = []
    for j in range(min(room, max(len(listing), len(meta)))):
        parts = meta[j] if j < len(meta) else []
        if len(parts) == 1:
            parts = [(parts[0][0], fit(parts[0][1], left))]
        pad = left+gap-sum(wcswidth(s) for _, s in parts)
        result.append(parts + [("", " "*pad)] + (listing[j] if j < len(listing) else []))
    return result


def render(m, columns, height, mini, details, queued, color):
    width = max(1, columns - 1)
    budget = max(1, height - 2)
    # Keep the same margins while waiting for artwork, using native CLI colors.
    framed = color and width >= 79
    color = color and m.art is not None
    key = accent(m, color)
    e, counts, n = m.event, m.counts, len(m.rows)
    pos = min(n - 1, max(0, e.index))
    current = m.rows[pos] if n else None
    compact = mini or width < 79 or budget < 12
    review = e.phase == "Last task"
    waiting = f"    Waiting {queued}" if queued else ""
    panel_width = width
    if framed:
        width -= 4
    rule = [("fg:#393a46" if color else "", "─"*width)]
    lines = [banner(m, width, color)]
    position = f"   {pos+1:02} / {n:02}" if e.index >= 0 and n > 1 and not compact else ""
    stage = [(key, "❯ "), ("", e.phase), ("dim", position+waiting)]
    if not compact:
        lines.append(rule)
        if n > 1 and m.album:
            available = width - sum(wcswidth(s) for _, s in stage) - 3
            name = fit(m.album, available)
            stage.append(("dim", " "*(available+3-wcswidth(name))+name))
        lines.append(stage)
    elif budget >= 7 or not n:
        lines.append(stage)
    if n:
        success = counts["imported"] + counts["already_in_library"]
        stats = f"Processed {n-counts['waiting']} / {n}  ·  OK {success}  ·  Retry {counts['retryable']}"
        show_detail = details and budget >= (8 if compact else 14)
        solo = n == 1 and kind_of(m) == "Single"
        tail = []
        if not compact and not solo:
            if e.phase == "Downloading" and e.total:
                pct = f"{min(100, 100*e.received//e.total)}%"
                tail.append([("", "Track     ")] + meter(m, width-16, color) + [(key, pct.rjust(6))])
                tail.append([("dim", metrics(m, width))])
            elif e.phase == "Downloading":
                tail.append(transfer(m, width, color))
            tail.append([("dim", stats)])
        if show_detail and (compact or not solo):
            selected = m.page if m.page is not None else pos
            row = m.rows[selected]
            status = e.phase if selected == e.index and e.phase != "Result" else LABELS.get(row.status)
            tail += [[("", "  ".join(filter(None, (f"#{selected+1}", status, row.quality, row.reason, row.title))))],
                     [("dim", row.folder or "Destination pending")]]
        room = budget-len(lines)-len(tail)
        extra = 0 if compact or solo else 3
        size = 8 if compact else next((s for s in (32, 24, 16)
            if columns >= (110 if s == 32 else 80) and room >= s//2+extra), 0)
        picture = m.art[1][size] if framed and m.art and size and room >= size//2 else ()
        if compact:
            body = [[(key, m.album if review else f"{pos+1}/{n}  {current.title}")]]
            if room >= 4:
                body.append([("", m.artist if review else m.album + "  ·  " + m.artist)])
            if room >= 3:
                body.append([("", stats)])
            body.append([("dim", "Esc Back to input")] if review else transfer(m, width-(size+2 if picture else 0), color))
            for i, parts in enumerate(body):
                if picture:
                    parts = list(picture[i]) + [("", "  ")] + parts
                lines.append(parts)
        else:
            content = (single(m, current, picture, width, show_detail, color) if solo
                       else album(m, picture, width, room, color, current))
            spare = room - len(content)
            if spare >= 2:
                lines.append([])
            lines.extend(content)
            if spare >= 1:
                lines.append(rule)
            if spare >= 3 and tail:
                tail.append(rule)
        lines.extend(tail)
    if len(lines) > budget:
        lines = [lines[0]] + (lines[-(budget-1):] if budget > 1 else [])
    if framed and color:
        return frame(lines, panel_width, m)
    out = []
    for i, parts in enumerate(lines):
        if i:
            out.append(("", "\n"))
        if framed:
            out.append(("", "  "))
        remaining = width
        for style, value in parts:
            value = fit(value, remaining)
            out.append((style, value))
            remaining -= wcswidth(value)
        if framed:
            out.append(("", "  "))
    return out
