import json, os, re, time, urllib.error, urllib.parse, urllib.request
from html.parser import HTMLParser
from datetime import datetime, timezone, timedelta
from pathlib import Path
from parser import parse_message

ROOT=Path(__file__).resolve().parent.parent
DATA=ROOT/"data"; DATA_FILE=DATA/"data.json"; HISTORY_FILE=DATA/"messages.json"
STATE_FILE=DATA/"state.json"; CACHE_FILE=DATA/"coordinates.json"
TOKEN=os.environ.get("TELEGRAM_BOT_TOKEN","").strip()
CHANNEL=os.environ.get("TELEGRAM_CHANNEL","@PlanKoverTDay").strip()
API=f"https://api.telegram.org/bot{TOKEN}"

def now(): return datetime.now(timezone.utc).isoformat()
def dt(v):
    try:
        x=datetime.fromisoformat((v or "").replace("Z","+00:00"))
        return x.replace(tzinfo=timezone.utc) if x.tzinfo is None else x.astimezone(timezone.utc)
    except (ValueError,TypeError): return None
def read(path,default):
    try:
        with path.open(encoding="utf-8") as f:return json.load(f)
    except (OSError,json.JSONDecodeError):return default
def write(path,obj):
    path.parent.mkdir(parents=True,exist_ok=True); tmp=path.with_suffix(path.suffix+".tmp")
    with tmp.open("w",encoding="utf-8") as f:json.dump(obj,f,ensure_ascii=False,indent=2);f.write("\n")
    tmp.replace(path)
def canonical(obj):
    return json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(",",":"))
def build_data_payload(existing,restrictions,channel,updated_at):
    # Preserve updatedAt when the actual map content is unchanged, so periodic
    # polls without new Telegram activity do not create pointless commits.
    if existing.get("source")==channel and canonical(existing.get("restrictions",[]))==canonical(restrictions):
        return existing
    return {"updatedAt":updated_at,"source":channel,"restrictions":restrictions}
def api(method,params=None):
    if not TOKEN:raise RuntimeError("Не задан TELEGRAM_BOT_TOKEN в GitHub Secrets.")
    req=urllib.request.Request(f"{API}/{method}",data=urllib.parse.urlencode(params or {}).encode(),headers={"Content-Type":"application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req,timeout=35) as r:result=json.loads(r.read().decode())
    except urllib.error.HTTPError as e:raise RuntimeError(f"Telegram API HTTP {e.code}: {e.read().decode(errors='replace')}") from e
    if not result.get("ok"):raise RuntimeError(f"Telegram API error: {result}")
    return result["result"]
def message_url(m):
    username=m.get("chat",{}).get("username"); mid=m.get("message_id")
    if username and mid:return f"https://t.me/{username}/{mid}"
    channel=CHANNEL.removeprefix("@")
    return f"https://t.me/{channel}/{mid}" if channel and mid else None
def polling_timeout():
    """Return a long-poll timeout that stays below the HTTP request timeout."""
    try:
        return min(25, max(0, int(os.environ.get("TELEGRAM_LONG_POLL_TIMEOUT_SECONDS", "0"))))
    except (TypeError, ValueError):
        return 0

def fetch_updates(offset):
    updates=api("getUpdates",{"offset":offset+1,"timeout":polling_timeout(),"allowed_updates":json.dumps(["channel_post","edited_channel_post"])})
    new_offset=offset; msgs=[]
    for u in updates:
        if isinstance(u.get("update_id"),int):new_offset=max(new_offset,u["update_id"])
        m=u.get("channel_post") or u.get("edited_channel_post")
        if m:msgs.append(m)
    return msgs,new_offset


class _PublicFeedPostParser(HTMLParser):
    """Extract message IDs from Telegram's public channel preview HTML."""
    def __init__(self, channel):
        super().__init__(convert_charrefs=True)
        self.channel = channel.casefold().lstrip("@")
        self.ids = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        post = values.get("data-post", "")
        if "/" not in post:
            return
        username, raw_id = post.rsplit("/", 1)
        if username.casefold().lstrip("@") == self.channel and raw_id.isdigit():
            self.ids.append(int(raw_id))


def fetch_public_feed_page(url):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; PlanKoverToday/1.0; public channel check)",
            "Accept": "text/html,application/xhtml+xml",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return getattr(response, "status", 200), response.read().decode("utf-8", errors="replace")


def check_public_message(channel, message_id, fetch_page=None):
    """Return present, missing, or unknown; unknown must never remove history.

    The query is positioned immediately after message_id. A valid preview page
    containing only older posts proves the requested ID is absent. Empty pages,
    errors, malformed HTML, and ignored pagination are inconclusive.
    """
    try:
        message_id = int(message_id)
    except (TypeError, ValueError):
        return "unknown"
    username = str(channel or "").strip().lstrip("@")
    if not username or message_id < 1:
        return "unknown"

    query = urllib.parse.urlencode({"before": message_id + 1})
    url = f"https://t.me/s/{urllib.parse.quote(username)}?{query}"
    try:
        status, page = (fetch_page or fetch_public_feed_page)(url)
        if status != 200 or not isinstance(page, str) or not page:
            return "unknown"
        parser = _PublicFeedPostParser(username)
        parser.feed(page)
        ids = parser.ids
        if not ids:
            return "unknown"
        # If Telegram ignored the before= cursor, the response is not evidence.
        if max(ids) > message_id:
            return "unknown"
        if message_id in ids:
            return "present"
        if max(ids) < message_id:
            return "missing"
    except Exception as error:
        print(f"Public history check inconclusive for message {message_id}: {error}")
    return "unknown"


def _event_source_message_id(event, channel):
    source = event.get("sourceUrl") if isinstance(event, dict) else None
    if not isinstance(source, str):
        return None
    try:
        parsed = urllib.parse.urlparse(source)
        if parsed.netloc.casefold() not in {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}:
            return None
        parts = [part for part in parsed.path.split("/") if part]
        username = str(channel or "").strip().lstrip("@")
        if len(parts) != 2 or parts[0].casefold() != username.casefold() or not parts[1].isdigit():
            return None
        return int(parts[1])
    except (TypeError, ValueError):
        return None


PUBLIC_HISTORY_CHECK_INTERVAL_SECONDS = 15 * 60


def public_history_check_due(state, current=None, interval_seconds=PUBLIC_HISTORY_CHECK_INTERVAL_SECONDS):
    """Run the expensive Telegram public-history audit at most once per interval."""
    last_check = dt(state.get("lastPublicHistoryCheckAt")) if isinstance(state, dict) else None
    current_time = dt(current or now())
    if last_check is None or current_time is None:
        return True
    return (current_time - last_check).total_seconds() >= interval_seconds


def check_public_history_deletions(history, active, channel, checker=None):
    """Remove archived records only when a public preview proves their ID is absent."""
    source_ids = set()
    for event in active:
        message_id = _event_source_message_id(event, channel)
        if message_id is not None:
            source_ids.add(message_id)

    check = checker or check_public_message
    deleted = set()
    checked = 0
    inconclusive = 0
    for message_id in sorted(source_ids, reverse=True):
        status = check(channel, message_id)
        checked += 1
        if status == "missing":
            deleted.add(message_id)
            print(f"Deleted Telegram post confirmed: {message_id}")
        elif status != "present":
            inconclusive += 1
        # Public preview is a shared endpoint. Keep requests comfortably spaced.
        if len(source_ids) > 1:
            time.sleep(0.35)

    if deleted:
        def keep_record(record):
            if not isinstance(record, dict) or record.get("messageId") is None:
                return True
            try:
                return int(record.get("messageId")) not in deleted
            except (TypeError, ValueError):
                return True

        history = [record for record in history if keep_record(record)]
    return history, sorted(deleted), checked, inconclusive
# Manually verified coordinates for ambiguous place names and airports.
# Novoselovka is in Ekaterinovsky District, Saratov Oblast; its 150 km
# restriction explicitly references Saratov and Penza airports.
CURATED_COORDS = {
    # Москва: фиксируем центр города, а не геометрический центр его территории.
    "place:москва": {"lat": 55.7522, "lon": 37.6156},
    # Большое, Завидово: фиксируем координаты посадочной площадки.
    "airport:place:большое, завидово": {"lat": 56.5536, "lon": 36.5595},
    # Русь, Завидово: координаты КТА, предоставленные пользователем.
    "airport:place:русь, завидово": {"lat": 56.5101859, "lon": 36.2418848},
    "place:новоселовка": {"lat": 51.9489, "lon": 44.2678},
    # Медведица, Жирновский район, Волгоградская область.
    "place:медведица": {"lat": 51.079559, "lon": 44.8182885},
    # Плёс, Фёдоровский район, Саратовская область.
    "place:плёс": {"lat": 51.292837, "lon": 47.777662},
    "place:плес": {"lat": 51.292837, "lon": 47.777662},
    "icao:URKG": {"lat": 44.58209, "lon": 38.01248},
}


def cache_coords(name,icao,cache,airport=False):
    name=(name or "").strip(); icao=(icao or "").strip().upper()
    if not name:return None
    key=f"icao:{icao}" if icao else (f"airport:place:{name.casefold()}" if airport else f"place:{name.casefold()}")
    curated = CURATED_COORDS.get(key)
    if curated:
        if cache.get(key) != curated:
            cache[key] = curated
            write(CACHE_FILE, cache)
        return curated
    old=cache.get(key)
    if isinstance(old,dict) and "lat" in old and "lon" in old:return old
    if isinstance(old,dict) and old.get("notFoundAt"):
        stamp=dt(old["notFoundAt"])
        if stamp and datetime.now(timezone.utc)-stamp<timedelta(days=30):return None
    queries=[f"{name} airport, Russia",f"{name}, Russia"] if icao or airport or name.casefold().startswith("аэропорт ") else [f"{name}, Russia"]
    for query in queries:
        params=urllib.parse.urlencode({"q":query,"format":"jsonv2","limit":5,"countrycodes":"ru"})
        req=urllib.request.Request(f"https://nominatim.openstreetmap.org/search?{params}",headers={"User-Agent":"PlankoverAirspaceMap/1.0 (public GitHub Pages project)"})
        try:
            time.sleep(1.1)
            with urllib.request.urlopen(req,timeout=20) as r:results=json.loads(r.read().decode())
            if results:
                result=results[0]
                if icao or airport:
                    for candidate in results:
                        cls=str(candidate.get("class","")).lower(); typ=str(candidate.get("type","")).lower(); display=str(candidate.get("display_name","")).lower()
                        if "aeroway" in cls or "aerodrome" in typ or "airport" in display:
                            result=candidate;break
                coords={"lat":float(result["lat"]),"lon":float(result["lon"])}
                cache[key]=coords;write(CACHE_FILE,cache);return coords
        except Exception as e:print(f"Не удалось найти координаты для {query}: {e}")
    cache[key]={"notFoundAt":now()};write(CACHE_FILE,cache);return None
def resolve_event_coords(event, cache):
    """Resolve restriction center and explicitly affected airports.

    Saransk was once published with Cheboksary's ICAO code (UWKS).
    Resolve it by its explicit name so the wrong code cannot move its marker.
    Do not change the global UWKS coordinates: they belong to Cheboksary.
    """
    def airport_coords(item):
        name=(item.get("name") or "").strip().casefold()
        if item.get("kind") == "airport" and name in {"саранск", "аэропорт саранск"}:
            return {"lat": 54.1274695, "lon": 45.2152086}
        return cache_coords(item.get("name"),item.get("icao"),cache,airport=item.get("kind")=="airport")

    coords=airport_coords(event)
    if coords:
        event["lat"],event["lon"]=coords["lat"],coords["lon"]
    else:
        event.pop("lat",None);event.pop("lon",None)

    for airport in event.get("affectedAirports",[]):
        coords=airport_coords(airport)
        if coords:
            airport["lat"],airport["lon"]=coords["lat"],coords["lon"]
        else:
            airport.pop("lat",None);airport.pop("lon",None)
    return event

def key(e):
    geometry=e.get("geometry")
    if isinstance(geometry,dict) and geometry.get("type")=="Polygon":
        return "polygon:"+canonical(geometry)
    icao=(e.get("icao") or "").strip().upper(); name=(e.get("name") or "").strip().casefold()
    return f"icao:{icao}" if icao else f"place:{name}"
def active_key(e):
    base = key(e)
    sector = e.get('sector') or {}
    geom = e.get('radiusKm')
    return base + ':' + canonical(geom)

def build_active(history):
    active={}
    forecasts=[]
    forecasts_by_id={}
    had_active_since_forecast=False
    history=sorted(history,key=lambda r:dt(r.get("timestamp")) or datetime.min.replace(tzinfo=timezone.utc))
    for rec in history:
        events=rec.get("events",[])
        if any(e.get("action")=="SNAPSHOT_UNRESOLVED" for e in events):
            print(f"Snapshot skipped (could not parse all lines): {rec.get('sourceUrl') or rec.get('messageId')}")
            continue
        # Forecast posts accumulate independently from restriction updates.
        for e in events:
            if e.get("action")=="FORECAST":
                # Keep only the newest forecast; a new post replaces the previous one.
                forecasts_by_id.clear()
                fid=str(rec.get("messageId") or e.get("id") or rec.get("timestamp"))
                forecasts_by_id[fid]={"label":e.get("label") or ("Оперативный" if "⚠️" in (e.get("text") or rec.get("text","")) else "Прогноз"),"timestamp":rec.get("timestamp") or e.get("messageTimestamp"),"text":e.get("text") or rec.get("text",""),"sourceUrl":e.get("sourceUrl") or rec.get("sourceUrl")}
        snapshot_events=[e for e in events if e.get("snapshot") and e.get("action")=="ADD" and e.get("name")]
        if snapshot_events:
            incomplete = any(e.get("snapshotIncomplete") for e in snapshot_events)
            previously_active=bool(active)
            # Complete snapshots replace the active state. Incomplete snapshots
            # only refresh recognized zones; unknown lines must not delete zones.
            if not incomplete:
                active={}
            for event in snapshot_events:
                active[active_key(event)]=dict(event)
            if previously_active and not active:
                forecasts_by_id.clear()
            if active: had_active_since_forecast=True
            continue
        for e in events:
            action=e.get("action")
            if action=="CLEAR":
                active.clear()
                forecasts_by_id.clear()
                had_active_since_forecast=False
            elif action=="REMOVE":
                was_active=bool(active)
                targets=e.get("targets") or ([e] if e.get("name") else [])
                # Explicit green-marked targets cancel matching restrictions,
                # whether the target is an airport or a city/place.
                removed_icaos = {str(t.get("icao") or "").strip().upper() for t in targets if t.get("icao")}
                removed_names = {re.sub(r"[^а-яa-z0-9]", "", str(t.get("name") or "").casefold()) for t in targets if t.get("name")}
                for active_id, restriction in list(active.items()):
                    ri=str(restriction.get('icao') or '').strip().upper()
                    rn=re.sub(r'[^а-яa-z0-9]','',str(restriction.get('name') or '').casefold())
                    if ri in removed_icaos or rn in removed_names: active.pop(active_id,None)
                if removed_icaos or removed_names:
                    for active_id, restriction in list(active.items()):
                        affected=restriction.get("affectedAirports",[])
                        rn=re.sub(r"[^а-яa-z0-9]","",str(restriction.get("name") or "").casefold())
                        direct=rn in removed_names
                        linked=any(str(x.get("icao") or "").strip().upper() in removed_icaos or re.sub(r"[^а-яa-z0-9]","",str(x.get("name") or "").casefold()) in removed_names for x in affected)
                        if direct or linked: active.pop(active_id,None)
                if was_active and not active and had_active_since_forecast:
                    forecasts_by_id.clear()
                    had_active_since_forecast=False
            elif action == "UPDATE" and e.get("name"):
                # 🔄 updates the matching active object. Fields not supplied
                # in an update-only line remain unchanged; an explicit new
                # color/radius/sector replaces the corresponding old values.
                def same_target(left, right):
                    left_icao = str(left.get("icao") or "").strip().upper()
                    right_icao = str(right.get("icao") or "").strip().upper()
                    if left_icao and right_icao:
                        return left_icao == right_icao
                    normalize = lambda value: re.sub(r"[^а-яa-z0-9]", "", str(value or "").casefold())
                    left_name, right_name = normalize(left.get("name")), normalize(right.get("name"))
                    return bool(left_name and right_name and left_name == right_name)

                matched = None
                for active_id, current in list(active.items()):
                    if same_target(current, e):
                        matched = dict(current)
                        active.pop(active_id, None)
                updated = matched or {}
                for field, value in e.items():
                    if matched and value is None and not (
                        field == "sector" and "sector" in e
                    ):
                        continue
                    # If the update omits an airport ICAO, retain the
                    # established airport identity and its kind.
                    if matched and field == "kind" and matched.get("icao") and not e.get("icao"):
                        continue
                    updated[field] = value
                updated["action"] = "ADD"
                if not updated.get("type"):
                    updated["type"] = "full"
                active[active_key(updated)] = updated
                had_active_since_forecast=True
            elif action == "ADD" and e.get("name"):
                active[active_key(e)]=dict(e)
                had_active_since_forecast=True
    forecasts=sorted(forecasts_by_id.values(),key=lambda f:dt(f.get("timestamp")) or datetime.min.replace(tzinfo=timezone.utc))
    return list(active.values()),forecasts


def apply_admin_overrides(public, cache):
    """Apply persistent, explicitly-authored admin corrections after Telegram parsing."""
    overrides = read(DATA / "admin-overrides.json", {"version": 1, "items": []})
    items = overrides.get("items", []) if isinstance(overrides, dict) else []
    result = [dict(item) for item in public]

    def matches(event, target):
        if not isinstance(target, dict):
            return False
        if target.get("id") and str(event.get("id")) == str(target["id"]):
            return True
        if target.get("icao") and str(event.get("icao") or "").upper() == str(target["icao"]).upper():
            return True
        if target.get("name"):
            norm = lambda value: re.sub(r"[^а-яa-z0-9]", "", str(value or "").casefold())
            return norm(event.get("name")) == norm(target.get("name"))
        return False

    for item in items:
        if not isinstance(item, dict):
            continue
        action = item.get("action")
        if action == "remove":
            target = item.get("target") or {}
            result = [event for event in result if not matches(event, target)]
        elif action == "update":
            target = item.get("target") or {}
            patch = item.get("patch") or {}
            allowed = {"name", "type", "kind", "icao", "lat", "lon", "radiusKm", "sector", "geometry"}
            safe_patch = {key: value for key, value in patch.items() if key in allowed}
            result = [dict(event, **safe_patch) if matches(event, target) else event for event in result]
        elif action == "add":
            event = dict(item.get("event") or {})
            event["id"] = str(item.get("id") or event.get("id") or hashlib.sha256(canonical(event).encode()).hexdigest()[:16])
            event["source"] = "admin"
            event["sourceUrl"] = None
            # Directly added airports must use the same airplane-marker path
            # as airport restrictions parsed from Telegram.
            if event.get("kind") == "airport":
                event["inKta"] = True
            if not (isinstance(event.get("lat"), (int, float)) and isinstance(event.get("lon"), (int, float))):
                event = resolve_event_coords(event, cache)
            result = [existing for existing in result if not matches(existing, {"id": event["id"]})]
            result.append(event)
    return result

def prune_admin_overrides(events):
    """Drop manual overrides when Telegram explicitly cancels their target."""
    if not events:
        return
    path = DATA / "admin-overrides.json"
    overrides = read(path, {"version": 1, "items": []})
    items = overrides.get("items", []) if isinstance(overrides, dict) else []
    if any(event.get("action") == "CLEAR" for event in events if isinstance(event, dict)):
        remaining = []
    else:
        removals = []
        for event in events:
            if not isinstance(event, dict) or event.get("action") != "REMOVE":
                continue
            targets = event.get("targets") or ([event] if event.get("name") or event.get("icao") else [])
            removals.extend(target for target in targets if isinstance(target, dict))
        if not removals:
            return

        def norm(value):
            return re.sub(r"[^а-яa-z0-9]", "", str(value or "").casefold())

        def same_target(candidate, target):
            if not isinstance(candidate, dict):
                return False
            if target.get("icao") and str(candidate.get("icao") or "").upper() == str(target["icao"]).upper():
                return True
            if target.get("name") and norm(candidate.get("name")) == norm(target.get("name")):
                return True
            return False

        def override_matches(item, target):
            return (
                same_target(item.get("target"), target)
                or same_target(item.get("event"), target)
            )

        remaining = [
            item for item in items
            if not any(override_matches(item, target) for target in removals)
        ]
    if len(remaining) != len(items):
        overrides["items"] = remaining
        overrides["updatedAt"] = now()
        write(path, overrides)


def main():
    if not TOKEN:raise RuntimeError("Не задан TELEGRAM_BOT_TOKEN в GitHub Secrets.")
    chat=api("getChat",{"chat_id":CHANNEL}); chat_id=chat["id"]
    state=read(STATE_FILE,{"lastUpdateId":-1}); offset=int(state.get("lastUpdateId",-1))
    updates,new_offset=fetch_updates(offset); history=read(HISTORY_FILE,[])
    original_history_json=canonical(history)
    index={(r.get("chatId"),r.get("messageId")):i for i,r in enumerate(history) if r.get("messageId") is not None}
    processed=0
    incoming_events=[]
    for m in updates:
        if m.get("chat",{}).get("id")!=chat_id:continue
        mid=m.get("message_id"); stamp=datetime.fromtimestamp(m["date"],timezone.utc).isoformat() if isinstance(m.get("date"),(int,float)) else now()
        text=m.get("text") or m.get("caption") or ""
        entities=m.get("entities") or m.get("caption_entities") or []
        rec={"chatId":chat_id,"messageId":mid,"timestamp":stamp,"text":text,"entities":entities,"sourceUrl":message_url(m),"events":parse_message(text,stamp,message_url(m),entities)}
        incoming_events.extend(rec["events"])
        k=(chat_id,mid)
        if k in index:history[index[k]]=rec
        else:history.append(rec)
        processed+=1
    prune_admin_overrides(incoming_events)
    # Deduplicate message edits already present in the legacy archive.
    # Keep the last archived version for each Telegram message ID; duplicate
    # edited copies otherwise replay stale content as if it were a new event.
    deduped = {}
    for position, rec in enumerate(history):
        if not isinstance(rec, dict):
            continue
        mid = rec.get("messageId")
        chat = rec.get("chatId")
        key_id = (chat, mid) if mid is not None else ("legacy", position)
        deduped[key_id] = rec
    history = list(deduped.values())

    # Re-parse saved messages with the current parser. This migrates old
    # UNKNOWN green-marker posts into explicit REMOVE events without needing
    # to fetch the channel's full historical backlog from Telegram.
    for rec in history:
        if isinstance(rec, dict) and isinstance(rec.get("text"), str):
            rec["events"] = parse_message(
                rec.get("text", ""),
                rec.get("timestamp"),
                rec.get("sourceUrl"),
                rec.get("entities", []),
            )

    history.sort(key=lambda r:dt(r.get("timestamp")) or datetime.min.replace(tzinfo=timezone.utc))
    # Avoid writing files when a poll found no new Telegram update and the
    # migrated archive is already stable. This keeps frequent schedules quiet.
    if canonical(history)!=original_history_json:
        write(HISTORY_FILE,history)
    if new_offset!=offset or processed:
        state.update({"lastUpdateId":new_offset,"lastRunAt":now()})
        write(STATE_FILE,state)
    active,forecasts=build_active(history)
    if public_history_check_due(state):
        history,deleted_ids,deletion_checks,deletion_unknown=check_public_history_deletions(
            history,active,CHANNEL
        )
        state["lastPublicHistoryCheckAt"] = now()
        write(STATE_FILE,state)
        if deleted_ids:
            write(HISTORY_FILE,history)
            active,forecasts=build_active(history)
        print(f"Public history checks: {deletion_checks}; inconclusive: {deletion_unknown}; deleted: {len(deleted_ids)}")
    else:
        print("Public history deletion check skipped: last check is still within the 15-minute interval.")
    cache=read(CACHE_FILE,{})
    public=[]
    for e in active:
        # Polygonal KOVRs already contain their complete geographic geometry;
        # they must not be geocoded as a place name.
        if isinstance(e.get("geometry"),dict) and e["geometry"].get("type")=="Polygon":
            public.append(dict(e))
            continue
        # Active restrictions remain until an explicit removal/clear event.
        # Do not expire them merely because 24 hours have elapsed.
        # Airport markers are published only for airports explicitly listed
        # as affected in the source message; geographic proximity is not enough.
        public.append(resolve_event_coords(e,cache))
    public = apply_admin_overrides(public, cache)
    existing_data=read(DATA_FILE,{})
    payload=build_data_payload(existing_data,public,CHANNEL,now())
    payload["forecasts"]=forecasts
    if canonical(payload)!=canonical(existing_data):
        write(DATA_FILE,payload)
    print(f"Telegram updates processed: {processed}")
    print(f"Messages in history: {len(history)}")
    print(f"Active restrictions published: {len(public)}")
    print(f"Forecasts published: {len(forecasts)}")
if __name__=="__main__":main()
