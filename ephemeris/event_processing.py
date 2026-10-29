from datetime import datetime, date, time, timedelta
from collections import defaultdict, deque
import pytz
from dateutil.rrule import rrulestr
from loguru import logger
from icalendar import vRecur

import ephemeris.settings as settings
from ephemeris.utils import fmt_time


def get_user_partstat(comp) -> str | None:
    """
    Extract the current user's participation status from ATTENDEE properties.
    Returns PARTSTAT value (e.g., 'ACCEPTED', 'DECLINED', 'TENTATIVE', 'NEEDS-ACTION')
    or None if user not found or no ATTENDEE properties.
    """
    if not settings.FILTER_DECLINED_EMAILS:
        return None

    attendees = comp.get('ATTENDEE')
    if not attendees:
        return None

    if not isinstance(attendees, list):
        attendees = [attendees]

    for attendee in attendees:
        attendee_str = str(attendee).lower()
        for email in settings.FILTER_DECLINED_EMAILS:
            if email in attendee_str:
                return attendee.params.get('PARTSTAT', 'NEEDS-ACTION')

    return None

def _get_raw_end(comp):
    """
    Return a datetime for the event’s end:
      1) Try DTEND
      2) Else add DURATION to DTSTART
      3) Else warn and use DTSTART itself
    """
    try:
        return comp.decoded('dtend')
    except KeyError:
        dur_prop = comp.get('DURATION')
        if dur_prop:
            try:
                return comp.decoded('dtstart') + comp.decoded('duration')
            except Exception as e:
                title = comp.get('SUMMARY', '<no title>')
                logger.log("EVENTS","Failed to apply DURATION for event '{}': {}", title, e)
        title = comp.get('SUMMARY', '<no title>')
        logger.log("EVENTS",
            "Event '{}' missing DTEND and DURATION, treating as instantaneous",
            title
        )
        return comp.decoded('dtstart')


def assign_stacks(events: list[tuple]) -> list[dict]:
    """
    Compute non-overlapping layers and width fractions for events.
    """
    def overlaps(e1, e2):
        return e1[0] < e2[1] and e2[0] < e1[1]

    # Build overlap graph
    graph = defaultdict(set)
    for i in range(len(events)):
        for j in range(i + 1, len(events)):
            if overlaps(events[i], events[j]):
                graph[i].add(j)
                graph[j].add(i)

    # Find clusters via BFS
    visited = set()
    clusters = []
    for i in range(len(events)):
        if i not in visited:
            queue = deque([i])
            cluster = []
            while queue:
                node = queue.popleft()
                if node not in visited:
                    visited.add(node)
                    cluster.append(node)
                    queue.extend(graph[node])
            clusters.append(cluster)

    result = []
    for cluster in clusters:
        logger.log("VISUAL", "----------------------------------------------------------------------")
        cluster_events = [(i, events[i]) for i in cluster]
        # Sort by duration descending, start ascending
        sorted_events = sorted(
            cluster_events,
            key=lambda x: (-(x[1][1] - x[1][0]).total_seconds(), x[1][0])
        )
        layers = []
        assignments = {}
        for idx, (start, end, *_ ) in sorted_events:
            placed = False
            for li, layer in enumerate(layers):
                if all(end <= s or start >= e for s, e in layer):
                    layer.append((start, end))
                    assignments[idx] = li
                    placed = True
                    break
            if not placed:
                layers.append([(start, end)])
                assignments[idx] = len(layers) - 1

        max_depth = len(layers)

        logger.log("VISUAL", "Event layers for this cluster of events:")
        for idx, (start, end, title, meta) in cluster_events:
            li = assignments[idx]
            ts = lambda dt: dt.astimezone(settings.TZ_LOCAL).strftime("%H:%M")
            clean_title = str(title)
            logger.log("VISUAL","   • Layer {} {} [{} → {}]", li, clean_title, ts(start), ts(end))

        for idx, (start, end, title, meta) in cluster_events:
            li = assignments[idx]
            wf = (max_depth - li) / max_depth
            result.append({
                'start': start,
                'end': end,
                'title': title,
                'meta': meta,
                'layer_index': li,
                'width_frac': wf
            })
    return result


def build_override_map(raw_events: list[tuple]) -> dict:
    """
    Map UID to overridden recurrence datetimes.
    """
    override_map = defaultdict(set)
    for comp, *_ in raw_events:
        rid = comp.get('RECURRENCE-ID')
        if rid:
            dt = comp.decoded('RECURRENCE-ID')
            uid = comp.get('UID')
            override_map[uid].add(dt)
    return override_map


def expand_event_for_day(
    comp,
    color: str,
    fill: str | None,
    text: str | None,
    tz_factory,
    target_date: date,
    tz_local,
    override_map: dict
) -> list[tuple]:
    """
    Expand a VEVENT for one day, handling one-offs, recurrences, and all-day events.
    Returns list of (start_local, end_local, title, meta).
    """
    instances = []
    uid = comp.get('UID')
    partstat = get_user_partstat(comp)

    # Decode raw DTSTART and inline‐fallback DTEND/duration (so normalize() always has something)
    start_raw = comp.decoded('dtstart')
    if comp.get('dtend'):
        end_raw = comp.decoded('dtend')
    elif comp.get('duration'):
        end_raw = start_raw + comp.decoded('duration')
    else:
        end_raw = start_raw

    def normalize(dt_raw, param_name):
        # date-only to midnight
        if isinstance(dt_raw, date) and not isinstance(dt_raw, datetime):
            dt = datetime.combine(dt_raw, time.min)
        else:
            dt = dt_raw
        # attach tzinfo if missing
        if isinstance(dt, datetime) and dt.tzinfo is None:
            tzid = comp[param_name].params.get('TZID') if comp.get(param_name) else None
            if tz_factory and tzid:
                try:
                    tzinfo = tz_factory.get(tzid)
                except Exception:
                    tzinfo = pytz.UTC
            else:
                tzinfo = pytz.UTC
            dt = dt.replace(tzinfo=tzinfo)
        # convert to local
        if isinstance(dt, datetime):
            dt = dt.astimezone(tz_local)
        return dt

    start = normalize(start_raw, 'dtstart')
    end   = normalize(end_raw, 'dtend')

    sod      = datetime.combine(target_date, time.min).replace(tzinfo=tz_local)
    sod_next = sod + timedelta(days=1)

    if isinstance(start_raw, date) and not isinstance(start_raw, datetime):
        # 1) Figure out the “end” date for the single-day span
        dtend_raw  = _get_raw_end(comp)
        dtend_date = dtend_raw if isinstance(dtend_raw, date) else dtend_raw.date()

        raw_rr = comp.get('RRULE')
        if raw_rr:
            # (1) Convert UNTIL from pure date → datetime if needed
            rrule_dict = comp.decoded('RRULE')
            until_list = rrule_dict.get('UNTIL')
            if isinstance(until_list, list) and len(until_list) == 1:
                only = until_list[0]
                if isinstance(only, date) and not isinstance(only, datetime):
                    rrule_dict['UNTIL'] = [
                        datetime.combine(only, time.min, tzinfo=pytz.UTC)
                    ]

            # (2) Build a vRecur + rrulestr, forcing dtstart to be local midnight
            new_rrule = vRecur(rrule_dict)
            rule_text = new_rrule.to_ical().decode()
            dtstart_for_rrule = datetime.combine(start_raw, time.min).replace(tzinfo=tz_local)
            rule = rrulestr(rule_text, dtstart=dtstart_for_rrule)

            # (3) Convert our “start of day” and “end of day” to UTC
            lower = sod.astimezone(pytz.UTC)
            upper = sod_next.astimezone(pytz.UTC)

            instances = []
            for occ in rule.between(lower, upper, inc=True):
                # Skip any occurrence exactly at the “upper” bound (next day’s midnight)
                if isinstance(occ, datetime) and occ == upper:
                    continue
                if occ.tzinfo is None:
                    occ = occ.replace(tzinfo=pytz.UTC)
                # Convert to local‐midnight
                st = occ.astimezone(tz_local).replace(hour=0, minute=0, second=0, microsecond=0)
                en = st + timedelta(days=1)
                meta = {'uid': uid, 'calendar_color': color, 'calendar_fill': fill, 'calendar_text': text, 'all_day': True, 'location': str(comp.get('LOCATION', '')), 'partstat': partstat}
                instances.append((st, en, str(comp.get('SUMMARY','')), meta))
            return instances

        # (4) No RRULE on this date-only VEVENT → single-day all-day check
        if start_raw <= target_date < dtend_date:
            st = sod
            en = sod_next
            meta = {'uid': uid, 'calendar_color': color, 'calendar_fill': fill, 'calendar_text': text, 'all_day': True, 'location': str(comp.get('LOCATION', '')), 'partstat': partstat}
            return [(st, en, str(comp.get('SUMMARY','')), meta)]
        return []

    # Recurring
    title = str(comp.get('SUMMARY', '<no title>'))
    raw_rr = comp.get('RRULE')
    if raw_rr:
        rrule_dict = comp.decoded('RRULE')

        until_list = rrule_dict.get('UNTIL')
        if isinstance(until_list, list) and len(until_list) == 1:
            only = until_list[0]
            # (a) date-only → midnight UTC
            if isinstance(only, date) and not isinstance(only, datetime):
                logger.log("EVENTS","Event '{}' has date-only UNTIL, converting to UTC midnight.", title)
                rrule_dict['UNTIL'] = [
                    datetime.combine(only, time.min, tzinfo=pytz.UTC)
                ]
            # (b) naive datetime → interpret as local, convert to UTC
            elif isinstance(only, datetime) and only.tzinfo is None:
                tz_name = getattr(tz_local, "zone", None) or getattr(tz_local, "key", None) or str(tz_local)
                logger.log("EVENTS","Event '{}' has UNTIL without timezone, interpreting as local timezone.", title)
                local_dt = only.replace(tzinfo=tz_local)
                until_utc = local_dt.astimezone(pytz.UTC)
                rrule_dict['UNTIL'] = [until_utc]

        new_rrule = vRecur(rrule_dict)
        rule_text = new_rrule.to_ical().decode()

        rule = rrulestr(
            rule_text,
            dtstart=start_raw if isinstance(start_raw, datetime) else None
        )
        end_raw = _get_raw_end(comp)
        end0 = normalize(end_raw, 'dtend')

        exdates = set()
        ex_prop = comp.get('EXDATE')
        if ex_prop:
            ex_list = ex_prop if isinstance(ex_prop, list) else [ex_prop]
            for prop in ex_list:
                for exdt in getattr(prop, 'dts', []):
                    dt0 = exdt.dt
                    if isinstance(dt0, datetime) and dt0.tzinfo is None:
                        dt0 = dt0.replace(tzinfo=tz_local)
                    exdates.add(dt0)

        for occ in rule.between(sod, sod_next, inc=True):
            if occ in override_map.get(uid, set()):
                logger.opt(colors=True).log("EVENTS","<yellow>Skipping occurrence (override exists):</yellow> '{}' at {:02d}:{:02d}.", comp.get('SUMMARY','Untitled'), occ.hour, occ.minute)
                continue
            if occ in exdates:
                logger.opt(colors=True).log("EVENTS","<yellow>Skipping occurrence (excluded for this day):</yellow> '{}' at {:02d}:{:02d}.", comp.get('SUMMARY','Untitled'), occ.hour, occ.minute)
                continue
            st = occ.astimezone(tz_local)
            en = (occ + (end0 - start)).astimezone(tz_local)
            meta = {'uid': uid, 'calendar_color': color, 'calendar_fill': fill, 'calendar_text': text, 'all_day': False, 'location': str(comp.get('LOCATION', '')), 'partstat': partstat}
            instances.append((st, en, str(comp.get('SUMMARY','')), meta))

    else:
        # One‑off only for non‑recurring events
        if isinstance(start, datetime):
            end_raw = _get_raw_end(comp)
            end = normalize(end_raw, 'dtend')
            
            # Check if this multi-day event spans the target date
            if start.date() <= target_date <= end.date():
                # Determine if this is the first day, last day, or middle day
                is_first_day = start.date() == target_date
                is_last_day = end.date() == target_date
                is_middle_day = not is_first_day and not is_last_day
                
                if is_first_day:
                    # First day: show actual start time to end of day
                    event_start = start
                    event_end = end if end.date() == target_date else sod_next
                    meta = {'uid': uid, 'calendar_color': color, 'calendar_fill': fill, 'calendar_text': text, 'all_day': False, 'location': str(comp.get('LOCATION', '')), 'partstat': partstat}
                    instances.append((event_start, event_end, str(comp.get('SUMMARY','')), meta))
                elif is_last_day:
                    # Last day: show start of day to actual end time
                    event_start = sod
                    event_end = end
                    meta = {'uid': uid, 'calendar_color': color, 'calendar_fill': fill, 'calendar_text': text, 'all_day': False, 'location': str(comp.get('LOCATION', '')), 'partstat': partstat}
                    instances.append((event_start, event_end, str(comp.get('SUMMARY','')), meta))
                elif is_middle_day:
                    # Middle day: convert to all-day event
                    event_start = sod
                    event_end = sod_next
                    meta = {'uid': uid, 'calendar_color': color, 'calendar_fill': fill, 'calendar_text': text, 'all_day': True, 'location': str(comp.get('LOCATION', '')), 'partstat': partstat}
                    instances.append((event_start, event_end, str(comp.get('SUMMARY','')), meta))

    grid_start = sod.replace(hour=settings.START_HOUR)
    grid_end   = sod.replace(hour=settings.END_HOUR)
    final = []
    for st, en, title, meta in instances:
        # skip if it doesn’t overlap today at all
        if not (en > sod and st < sod_next):
            continue

        off_before = en <= grid_start
        off_after  = st >= grid_end

        if settings.CONVERT_OFFGRID_TO_ALLDAY and (off_before or off_after):
            # clamp inside [sod, sod_next] so it passes date filters
            new_st = max(st, sod)
            new_en = min(en, sod_next)
            m2 = meta.copy()
            m2['all_day']    = True
            m2['time_label'] = f"{fmt_time(st)}–{fmt_time(en)}"
            final.append((new_st, new_en, title, m2))
        else:
            final.append((st, en, title, meta))

    return final


def split_all_day_events(events: list[tuple], target_date: date, tz_local) -> tuple:
    all_day, timed = [], []
    sod = datetime.combine(target_date, time.min).replace(tzinfo=tz_local)
    sod_next = sod + timedelta(days=1)
    for st, en, title, meta in events:
        if meta.get('all_day') or (st <= sod and en >= sod_next):
            all_day.append((st, en, title, meta))
        else:
            timed.append((st, en, title, meta))
    return all_day, timed


def filter_events_for_day(events: list[tuple], target_date: date) -> list[tuple]:
    filter_list = settings.FILTER_BLOCKED_WORDS
    kept = []
    for st, en, title, meta in events:
        local_start = st
        if not meta.get('all_day'):
            # For timed events, check if the event spans the target date
            if not (st.date() <= target_date <= en.date()):
                continue
            # Apply time filters only to events that start on the target date
            if local_start.date() == target_date:
                if local_start.hour < settings.EXCLUDE_BEFORE:
                    logger.opt(colors=True).log("EVENTS","<yellow>Dropped (too early):</yellow> '{}' at {}:{}.",title, local_start.hour, local_start.minute)
                    continue
                if local_start.hour >= settings.END_HOUR:
                    logger.opt(colors=True).log("EVENTS","<yellow>Dropped (too late):</yellow> '{}' at {}:{}.",title, local_start.hour, local_start.minute)
                    continue
        tl = title.lower()
        status = meta.get('status','').lower()
        if any(v in tl for v in filter_list) or status in filter_list:
            logger.opt(colors=True).log("EVENTS","<yellow>Dropped (filter list):</yellow> '{}'.",title)
            continue
        if meta.get('partstat') == 'DECLINED':
            logger.opt(colors=True).log("EVENTS","<yellow>Dropped (declined):</yellow> '{}'.",title)
            continue
        duration = (en - st).total_seconds() / 60
        if duration < 15:
            logger.opt(colors=True).log("EVENTS","<yellow>Dropped (too short):</yellow> '{}', {}min.",title, duration)
            continue
        kept.append((st, en, title, meta))
    return sorted(kept, key=lambda x: x[0])

def compute_events_hash(raw_events: list[tuple]) -> str:
    import copy, hashlib
    items = []
    for comp, color, fill, text, tzf, name in raw_events:
        comp2 = copy.deepcopy(comp)
        for prop in ('DTSTAMP','CREATED','LAST-MODIFIED','SEQUENCE'):
            comp2.pop(prop, None)
        data = comp2.to_ical()
        calendar_style = f"{color}|{fill}|{text}"
        items.append((name, calendar_style, data))
    items.sort(key=lambda x: (x[0], x[1], hashlib.sha256(x[2]).hexdigest()))
    h = hashlib.sha256()
    for name, calendar_style, data in items:
        h.update(name.encode())
        h.update(calendar_style.encode())
        h.update(data)
    return h.hexdigest()
