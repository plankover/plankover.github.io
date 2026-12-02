import hashlib
import html
import re
from datetime import datetime, timezone

EMOJI = "🔴🟡🟢⚠️✈️🛩️🕒"


def clean_text(text):
    text = html.unescape(text or "")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</?(?:b|i|strong|em|u|s|blockquote|code|pre)[^>]*>", "", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[*_`~]+", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    # Telegram sometimes inserts Braille blank characters around airport labels.
    text = text.replace("\u2800", " ")
    return text.strip()


def parse_radius(text):
    m = re.search(r"(?:/|\bрадиус(?:ом)?\s*)\s*(\d+(?:[.,]\d+)?)\s*(?:\(\s*❔\s*\)\s*)?(?:км|km)\b|\bна расстоянии\s+(\d+(?:[.,]\d+)?)\s*(?:\(\s*❔\s*\)\s*)?(?:км|km)\b", text, re.I)
    if not m:
        return None
    value = next((x for x in m.groups() if x is not None), None)
    return float(value.replace(",", ".")) if value else None


def parse_sector(text):
    for pattern in (r"(?:азимут(?:ы|а)?|сектор)\s*[:=]?\s*(\d{1,3})\s*[°º]?\s*[-–—]\s*(\d{1,3})\s*[°º]?", r"\b(\d{1,3})\s*[°º]\s*[-–—]\s*(\d{1,3})\s*[°º]"):
        m = re.search(pattern, text, re.I)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a <= 360 and b <= 360 and a != b:
                return {"startAzimuth": a, "endAzimuth": b}
    return None


def is_snapshot(text):
    """A snapshot needs a standalone heading, not a heading plus one target."""
    lines = clean_text(text).splitlines()
    if not lines:
        return False
    heading = re.compile(
        r"^\s*(?:🕒\s*)?(?:👆\s*)?(?:список\s+)?"
        r"(?:актуальные\s+ограничени\w*|текущие\s+ограничени\w*)"
        r"(?:\s+на\s+\d{1,2}:\d{2}\s*(?:мск)?)?\s*[:.!—–-]*\s*$",
        re.I,
    )
    return bool(heading.match(lines[0]))


def detect_action(text):
    t = re.sub(r"\s+", " ", clean_text(text).lower()).strip()
    if re.search(r"✅\s*ранее\s+объявлен", t):
        return "CLEAR"
    removal = re.search(r"(?:сняты|снято|отменены|отменено|прекращены|прекращено)", t)
    topic = re.search(r"(?:ограничени|при[её]м|выпуск|работ[ау]\s+аэропорт|аэропорт)", t)
    if removal and topic:
        return "REMOVE"
    if ("открыт" in t or "возобновлен" in t) and "аэропорт" in t:
        return "REMOVE"
    if re.search(r"(?:ограничени\w*|при[её]м\s+и\s+выпуск).{0,180}(?:сняты|снято|отменены|отменено|прекращены|прекращено)", t):
        return "REMOVE"
    if "🔄" in text:
        return "UPDATE"
    if "🔴" in text or "🟡" in text:
        return "ADD"
    if re.search(r"(?:введен[ыо]?|вводятся|действуют|установлен[ыо]?|временно\s+ограничен[ыо]?|ограничен[ыо]?)", t):
        return "ADD"
    return "UNKNOWN"


def parse_target_line(line):
    """Parse the restriction center and separately identify an explicit KTA marker."""
    line = clean_text(line)
    marker_match = re.search(r"[🔴🟡🟢🔄]|⬜️", line)
    if not line or not marker_match:
        return None

    body = line[marker_match.end():].strip()
    # 🔄 may be followed by the new restriction color (e.g. 🔄 🟡 Казань).
    body = re.sub(r"^\s*[🔴🟡🔄]\s*", "", body)
    # An airplane emoji attached directly to the target is the channel's
    # explicit signal that this restriction is tied to an airport/KTA.
    in_kta = bool(re.match(r"(?:🛩️|✈️)\s*", body))
    explicit_airport = bool(re.match(
        r"(?:(?:а\s*/\s*д|аэродром|аэропорт(?:а|у|е|ом)?)\s+|(?:✈️|🛩️|⛔️?|🚫)\s*)",
        body,
        re.I,
    ))

    body = re.sub(r"^(?:а\s*/\s*д|аэродром|аэропорт(?:а|у|е|ом)?)\s+", "", body, flags=re.I)
    body = re.sub(r"^\s*(?:🛩️|✈️|⛔️?|🚫)\s*", "", body)
    # Ignore the radius and sector suffix, but keep parenthetical airport
    # lists so they can be parsed separately below.
    body = re.split(r"\s*/\s*\d|\bрадиус(?:ом)?\s*\d|\bсектор\b|\bазимут", body, maxsplit=1, flags=re.I)[0].strip(" .,:;—–-")

    # Generic plural labels are not one map location.
    if re.match(r"^(?:аэропорты|аэродромы)\b", body, re.I):
        return None

    # A parenthetical group with an ICAO code describes an additional airport
    # when the main target name/code ends before that group. Do not mistake
    # the associated airport's ICAO for the restriction-center ICAO.
    associated_group = next(
        (m for m in re.finditer(r"\(([^()]*)\)", body)
         if re.search(r"\b[A-Z]{4}\b", m.group(1))),
        None,
    )
    if associated_group:
        prefix = body[:associated_group.start()].strip(" ,.:;—–-")
        if prefix and not re.search(r"\b[A-Z]{4}\b", prefix):
            name = re.sub(r"\s+", " ", prefix).strip()
            if name:
                return {
                    "name": name,
                    "icao": None,
                    "kind": "airport" if explicit_airport else "city",
                    "locationHint": None,
                    "inKta": in_kta,
                }

    icao_match = re.search(r"\b([A-Z]{4})\b", body)
    icao = icao_match.group(1) if icao_match else None
    if icao_match:
        before = body[:icao_match.start()].strip(" ,()—–-")
        # Only split the common "City - Airport" form; preserve internal
        # hyphens in names such as Йошкар-Ола and Ростов на-Дону.
        if re.search(r"\s+[-—–]\s+", before):
            name = re.split(r"\s+[-—–]\s+", before)[-1].strip()
        else:
            name = before
        name = re.sub(r",\s*$", "", name).strip()
        if not name:
            return None
        return {
            "name": name,
            "icao": icao,
            "kind": "airport",
            "locationHint": None,
            "inKta": in_kta,
        }

    name = re.sub(r"\s+", " ", body).strip(" ,.:;—–-")
    if not name or len(name) > 100:
        return None
    return {
        "name": name,
        "icao": None,
        "kind": "airport" if explicit_airport else "city",
        "locationHint": None,
        "inKta": in_kta,
    }


def parse_affected_airports(text):
    """Extract airports explicitly listed in parentheses, never by proximity."""
    airports = {}
    for group in re.findall(r"\(([^()]*)\)", clean_text(text)):
        if not re.search(r"\b[A-Z]{4}\b", group):
            continue
        for part in group.split(";"):
            if not re.search(r"\b[A-Z]{4}\b", part):
                continue
            target = parse_target_line("🔴 " + part.strip())
            if not target or not target.get("icao"):
                continue
            icao = target["icao"]
            airports[icao] = {
                "name": target["name"],
                "icao": icao,
                "kind": "airport",
            }
    return list(airports.values())


def _utf16_slice(value, offset, length):
    raw = (value or "").encode("utf-16-le", errors="surrogatepass")
    return raw[offset * 2:(offset + length) * 2].decode("utf-16-le", errors="replace")


def _remove_struck_lines(value, entities):
    """Treat any line touched by a Telegram strikethrough entity as cancelled."""
    value = value or ""
    struck = [
        (int(entity.get("offset", 0)), int(entity.get("offset", 0)) + int(entity.get("length", 0)))
        for entity in entities or []
        if entity.get("type") == "strikethrough"
    ]
    if not struck:
        return value

    # Telegram entity offsets and lengths are measured in UTF-16 code units.
    lines = []
    offset = 0
    for line in value.splitlines(keepends=True):
        line_length = len(line.encode("utf-16-le", errors="surrogatepass")) // 2
        line_end = offset + line_length
        if any(start < line_end and end > offset for start, end in struck):
            lines.append("\n" if line.endswith("\n") else "")
        else:
            lines.append(line)
        offset = line_end
    return "".join(lines)



def _struck_lines(value, entities):
    """Return original lines touched by Telegram strikethrough entities."""
    struck = [
        (int(entity.get("offset", 0)), int(entity.get("offset", 0)) + int(entity.get("length", 0)))
        for entity in entities or []
        if entity.get("type") == "strikethrough"
    ]
    result = []
    offset = 0
    for line in (value or "").splitlines(keepends=True):
        line_end = offset + len(line.encode("utf-16-le", errors="surrogatepass")) // 2
        if any(start < line_end and end > offset for start, end in struck):
            result.append(line.rstrip("\r\n"))
        offset = line_end
    return result

def parse_message(message, published_at=None, source_url=None, entities=None):
    raw_original = message or ""
    struck_lines = _struck_lines(raw_original, entities)
    original = _remove_struck_lines(raw_original, entities)
    # Telegram Bot API represents quoted text as message entities, not HTML.
    quoted_notam = []
    for entity in entities or []:
        if entity.get("type") in {"blockquote", "expandable_blockquote"}:
            quoted = _utf16_slice(raw_original, int(entity.get("offset", 0)), int(entity.get("length", 0)))
            value = clean_text(quoted)
            if value:
                quoted_notam.append(value)
    # Keep compatibility with HTML-formatted archived/test messages.
    for quoted in re.findall(r"<blockquote\b[^>]*>(.*?)</blockquote>", original, flags=re.I | re.S):
        value = clean_text(quoted)
        if value:
            quoted_notam.append(value)
    text = clean_text(original)
    ts = published_at
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        ts = ts.astimezone(timezone.utc).isoformat()
    elif ts is None:
        ts = datetime.now(timezone.utc).isoformat()
    digest = hashlib.sha256(f"{ts}|{text}".encode()).hexdigest()[:16]
    snapshot = is_snapshot(text)

    if re.search(r"✅\s*ранее\s+объявлен", text.lower()):
        return [{"id": digest, "action": "CLEAR", "messageTimestamp": ts, "text": text, "sourceUrl": source_url}]

    # Forecast messages are independent from restriction events. A warning
    # emoji marks an operational forecast even without the 📌 heading.
    forecast_label = "Оперативный" if "⚠️" in text else ("Прогноз" if re.search(r"^\s*📌\s*прогноз\b", text, re.I) else None)
    if forecast_label:
        return [{
            "id": digest,
            "action": "FORECAST",
            "label": forecast_label,
            "messageTimestamp": ts,
            "text": text,
            "sourceUrl": source_url,
        }]


    # A red "Координаты:" post defines a polygonal KOVR.
    # Telegram coordinates are written as latitude, longitude, one vertex per line.
    if re.search(r"^\s*🔴\s*координаты\s*:\s*$", text, re.I | re.M):
        lines = text.splitlines()
        header_index = next(i for i, line in enumerate(lines)
                            if re.match(r"^\s*🔴\s*координаты\s*:\s*$", line, re.I))
        vertices = []
        coordinate_pattern = re.compile(
            r"^\s*(-?\d+(?:[.,]\d+)?)\s*,\s*(-?\d+(?:[.,]\d+)?)\s*$"
        )
        for line in lines[header_index + 1:]:
            if not line.strip():
                continue
            match = coordinate_pattern.match(line)
            if not match:
                if vertices:
                    break
                continue
            lat = float(match.group(1).replace(",", "."))
            lon = float(match.group(2).replace(",", "."))
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                return [{"id": digest, "action": "UNKNOWN", "messageTimestamp": ts,
                         "text": text, "sourceUrl": source_url, "unresolved": True}]
            vertices.append([lon, lat])
        if vertices and vertices[-1] == vertices[0]:
            vertices.pop()
        if len({(point[0], point[1]) for point in vertices}) < 3:
            return [{"id": digest, "action": "UNKNOWN", "messageTimestamp": ts,
                     "text": text, "sourceUrl": source_url, "unresolved": True}]
        vertices.append(vertices[0])
        return [{
            "id": digest,
            "action": "ADD",
            "name": "КОВР",
            "kind": "polygon",
            "type": "full",
            "geometry": {"type": "Polygon", "coordinates": [vertices]},
            "messageTimestamp": ts,
            "sourceUrl": source_url,
            "text": text,
        }]

    # If a removal message contains named green-marked targets, parse those
    # targets first so they can be removed individually. Unnamed removals stay
    # unresolved and therefore do not accidentally clear the whole map.
    overall_action = detect_action(original)
    events = []
    lines = text.splitlines() or [text]

    # Airport reopening notices name the airport(s) in the heading; some
    # posts list several airports on separate dash-prefixed lines.
    if overall_action == "REMOVE":
        header = re.compile(r"^\s*(?:🟢|⬜️)?\s*аэропорт(?:ы)?(?:\s+(.+?))?\s*$", re.I)
        for line_no, line in enumerate(lines):
            match = header.match(line)
            if not match:
                continue
            names_text = (match.group(1) or "").strip(" .,:;—–-")
            candidates = [names_text] if names_text and names_text.casefold() not in {"аэропорты"} else []
            if not candidates:
                for following in lines[line_no + 1:]:
                    bullet = re.match(r"^\s*[—–-]\s*(.+?)\s*$", following)
                    if bullet:
                        candidates.append(bullet.group(1).strip())
                    elif not following.strip():
                        continue
                    elif candidates or re.search(r"сняты|снято|отменены|отменено", following, re.I):
                        break
            for sub_no, candidate in enumerate(candidates):
                target = parse_target_line("🟢 " + candidate)
                if not target:
                    continue
                target["kind"] = "airport"
                key = target.get("icao") or target["name"].casefold()
                eid = hashlib.sha256(f"{digest}|reopen|{key}|{line_no}|{sub_no}".encode()).hexdigest()[:16]
                events.append({"id": eid, "action": "REMOVE", "name": target["name"], "icao": target.get("icao"), "kind": "airport", "type": "full", "messageTimestamp": ts, "sourceUrl": source_url, "text": line})
        if events:
            return events
    failed_snapshot_line = False
    for line_no, line in enumerate(lines):
        # Backward compatibility for messages that explicitly use a NOTAM: line.
        notam_match = re.match(r"^\s*(?:📄\s*)?NOTAM\s*[:：—-]\s*(.+?)\s*$", line, re.I)
        if notam_match and events:
            previous = next((e for e in reversed(events) if e.get("action") == "ADD"), None)
            if previous:
                previous["notamText"] = notam_match.group(1).strip()
            continue

        # A green summary can name several airports in parentheses. Convert
        # each semicolon-separated airport entry into an individual removal.
        multi_green_targets = []
        if "🟢" in line:
            group = re.search(r"\(([^()]*)\)", line)
            if group and len(re.findall(r"\b[A-Z]{4}\b", group.group(1))) >= 2:
                for part in group.group(1).split(";"):
                    if re.search(r"\b[A-Z]{4}\b", part):
                        multi_green_targets.append("🟢 " + part.strip())
        if multi_green_targets:
            for sub_no, subline in enumerate(multi_green_targets):
                target = parse_target_line(subline)
                if not target:
                    continue
                radius = parse_radius(line)
                sector = parse_sector(line)
                key = target.get("icao") or target["name"].casefold()
                eid = hashlib.sha256(f"{digest}|{key}|{line_no}|{sub_no}".encode()).hexdigest()[:16]
                event = {
                    "id": eid,
                    "action": "REMOVE",
                    "name": target["name"],
                    "icao": target.get("icao"),
                    "kind": target["kind"],
                    "type": "full",
                    "radiusKm": radius,
                    "messageTimestamp": ts,
                    "sourceUrl": source_url,
                    "text": subline,
                }
                events.append(event)
            continue

        target = parse_target_line(line)
        if not target:
            if snapshot and re.search(r"[🔴🟡]", line):
                failed_snapshot_line = True
            continue
        radius = parse_radius(line)
        sector = parse_sector(line)
        marker_match = re.search(r"[🔴🟡🟢🔄]", line)
        marker = marker_match.group(0) if marker_match else ""
        status_match = re.match(r"^\s*(?:🔄\s*)?([🔴🟡])", line)
        status_marker = status_match.group(1) if status_match else None
        yellow = status_marker == "🟡"
        line_action = "REMOVE" if marker in {"🟢", "⬜️"} else ("UPDATE" if marker == "🔄" else "ADD")
        key = target.get("icao") or target["name"].casefold()
        eid = hashlib.sha256(f"{digest}|{key}|{line_no}".encode()).hexdigest()[:16]
        uncertain_restriction = bool(re.match(r"^\s*❔\s*[🔴🟡]", line))
        uncertain_radius = bool(re.search(r"\d+(?:[.,]\d+)?\s*\(\s*❔\s*\)\s*(?:км|km)\b", line, re.I))
        event = {
            "id": eid,
            "action": line_action,
            "name": target["name"],
            "icao": target.get("icao"),
            "kind": target["kind"],
            "type": "partial" if yellow or sector else ("full" if status_marker == "🔴" or line_action == "ADD" else None),
            "radiusKm": radius,
            "messageTimestamp": ts,
            "sourceUrl": source_url,
            "text": line,
        }
        if target.get("locationHint"):
            event["locationHint"] = target["locationHint"]
        if sector:
            event["sector"] = {"radiusKm": radius, **sector}
        elif line_action == "UPDATE" and status_marker:
            # An explicit new color without azimuths clears any old sector.
            event["sector"] = None
        affected_airports = parse_affected_airports(line)
        if affected_airports:
            event["affectedAirports"] = affected_airports

        # Airport operation notices use a longer Telegram template without the
        # 🛩️ prefix. Treat only this explicit airport-closure template as KTA.
        airport_closure_notice = (
            line_no == 0
            and bool(re.match(r"^[🔴🟡]\s*аэропорт\b", text, re.I))
            and bool(re.search(
                r"введен[ыо]?.{0,100}ограничени\w* на прием и выпуск воздушных судов",
                text,
                re.I | re.S,
            ))
        )
        event["inKta"] = bool(target.get("inKta") or (overall_action == "ADD" and airport_closure_notice))
        if uncertain_restriction:
            event["uncertain"] = True
        if uncertain_radius:
            event["radiusUncertain"] = True
        if snapshot:
            event["snapshot"] = True
        events.append(event)

    # A partially parsed snapshot must never erase the active map.
    # Keep all recognized zones and mark the snapshot incomplete; the collector
    # will merge these zones into the current state instead of replacing it.
    if snapshot and failed_snapshot_line:
        for event in events:
            if event.get("action") == "ADD":
                event["snapshotIncomplete"] = True
    if snapshot and not events:
        return [{"id": digest, "action": "SNAPSHOT_UNRESOLVED", "messageTimestamp": ts, "text": text, "sourceUrl": source_url}]
    if quoted_notam and events:
        # Attach the quote to the latest active restriction parsed from this
        # message. Keep the full quote apart from Telegram markup.
        previous = next((e for e in reversed(events) if e.get("action") == "ADD"), None)
        if previous:
            previous["notamText"] = "\n".join(quoted_notam)

    # A struck-through restriction line explicitly cancels an earlier ADD.
    for line_no, line in enumerate(struck_lines):
        target = parse_target_line(line)
        if not target:
            continue
        key = target.get("icao") or target["name"].casefold()
        eid = hashlib.sha256(f"{digest}|strikethrough|{key}|{line_no}".encode()).hexdigest()[:16]
        events.append({
            "id": eid,
            "action": "REMOVE",
            "name": target["name"],
            "icao": target.get("icao"),
            "kind": target["kind"],
            "type": "full",
            "messageTimestamp": ts,
            "sourceUrl": source_url,
            "text": clean_text(line),
            "strikethrough": True,
        })

    if events:
        return events
    if re.search(r"^\s*📌\s*прогноз\b", clean_text(text), re.I):
        return [{"id": digest, "action": "FORECAST", "messageTimestamp": ts, "text": clean_text(text), "sourceUrl": source_url}]
    if overall_action in {"ADD", "REMOVE"}:
        return [{"id": digest, "action": overall_action, "messageTimestamp": ts, "text": text, "unresolved": True, "sourceUrl": source_url}]
    return [{"id": digest, "action": "UNKNOWN", "messageTimestamp": ts, "text": text, "sourceUrl": source_url}]
