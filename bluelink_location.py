'''Optional location features for the Bluelink plugin (0.1.6; 0.1.7 named values; 0.1.8 on the vehicle node).

* street address: reverse geocoding with OpenStreetMap Nominatim, OFF by default
* named places: up to three owner-defined places, OFF by default

Both appear as OPTIONAL PROPERTIES at the bottom of the vehicle node (the vehicle's ST stays 'Locked'). When a
switch changes, the vehicle nodedef is published trimmed to the enabled properties (the caller supplies
rt.ensure for that), node.drivers is updated and the node is re-sent with poly.addNode(); eisy-ui then adds or
removes the property rows. This module never imports bluelink_nodes; it works on the plain runtime namespace
`rt` (needs rt.loc from new_state(), rt.nodes {vehicle id: vehicle node} and optionally rt.ensure).

Street address, city and state are NAMED VALUES: eisy-ui 1.4.9 strips the `text` field from plugin status
updates, so each property has an enumerated editor whose names hold the text and the value is the slot.
Address data (c) OpenStreetMap contributors.
'''
import copy
import json
import math
import os
import threading
import time
from types import SimpleNamespace

import requests
import udi_interface

LOGGER = udi_interface.LOGGER

AWAY = 0
NOT_TRACKED = 255
MAX_PLACES = 3
PLACE_DRIVER = 'PLACE'
TEXT_EDITORS = {'ADDRESS': 'bl_address', 'CITY': 'bl_city', 'STATE': 'bl_state'}
ADDRESS_DRIVERS = tuple(TEXT_EDITORS)
EXTRA_ORDER = ('ADDRESS', 'CITY', 'STATE', PLACE_DRIVER)
EXTRA_DRIVERS = {
    'ADDRESS': {'driver': 'ADDRESS', 'value': 0, 'uom': 25, 'name': 'Street Address'},
    'CITY': {'driver': 'CITY', 'value': 0, 'uom': 25, 'name': 'City'},
    'STATE': {'driver': 'STATE', 'value': 0, 'uom': 25, 'name': 'State'},
    PLACE_DRIVER: {'driver': PLACE_DRIVER, 'value': NOT_TRACKED, 'uom': 25, 'name': 'Current Place'},
}
POOL_SIZE = 8                 # slot 0 is always '-'; slots 1..7 hold the recent texts
MAX_TEXT = 60

DEFAULT_RADIUS_M = 150.0
MIN_RADIUS_M = 25.0
MAX_RADIUS_M = 5000.0
FEET_PER_METER = 3.280839895

OSM_URL = 'https://nominatim.openstreetmap.org/reverse'
from version import ud_plugin_version

USER_AGENT = f'UDI-eisy-Bluelink-plugin/{ud_plugin_version} (IoX plugin; vehicle address lookup)'
GEO_TIMEOUT_SECS = 10
GEO_MIN_GAP_SECS = 1.2
GEO_RETRY_SECS = 900
GEO_REFUSED_RETRY_SECS = 3600
GEO_ROUND_DIGITS = 4
CACHE_FILE = 'bluelink_geocode.json'

TEXT_LOOKING = 'Looking up...'
TEXT_UNAVAILABLE = 'Unavailable'
TEXT_NOT_FOUND = 'No address found'
NOT_FOUND = {'address': TEXT_NOT_FOUND, 'city': '-', 'state': '-'}

YES_WORDS = ('yes', 'y', 'true', '1')
NO_WORDS = ('no', 'n', 'false', '0', '')

_geo_lock = threading.Lock()
_geo_last = [0.0]


# --------------------------------------------------------------------------
# settings (pure helpers)
# --------------------------------------------------------------------------
def default_location_params():
    '''The settings the plugin adds to the saved configuration when they are missing (everything off).'''
    out = {'geocode': 'No', 'places': 'No', 'radius_unit': 'Meters', 'place_radius': '150'}
    for i in range(1, MAX_PLACES + 1):
        out['place%d_name' % i] = ''
        out['place%d_lat' % i] = ''
        out['place%d_lon' % i] = ''
    return out


def _yes(value):
    s = str(value if value is not None else '').strip().lower()
    if s in YES_WORDS:
        return True, True
    if s in NO_WORDS:
        return False, True
    return False, False


def _float(value):
    try:
        x = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if math.isnan(x) or math.isinf(x):
        return None
    return x


def _coord(value, limit):
    x = _float(value)
    if x is None or abs(x) > limit:
        return None
    return x


def parse_unit(value):
    '''Radius unit text -> ('m' | 'ft', recognised).'''
    s = str(value if value is not None else '').strip().lower()
    if s in ('feet', 'foot', 'ft', 'f'):
        return 'ft', True
    if s in ('meters', 'meter', 'metres', 'metre', 'm', ''):
        return 'm', True
    return 'm', False


def parse_location_settings(params):
    '''Saved settings -> (cfg dict, [(setting, value, why)] problems). Never raises.'''
    p = params if isinstance(params, dict) else {}
    problems = []
    geocode, ok = _yes(p.get('geocode'))
    if not ok:
        problems.append(('geocode', str(p.get('geocode')), 'not Yes or No, treated as No'))
    places_on, ok = _yes(p.get('places'))
    if not ok:
        problems.append(('places', str(p.get('places')), 'not Yes or No, treated as No'))
    unit, ok = parse_unit(p.get('radius_unit'))
    if not ok:
        problems.append(('radius_unit', str(p.get('radius_unit')), 'not Meters or Feet, using Meters'))
    raw = str(p.get('place_radius') if p.get('place_radius') is not None else '').strip()
    radius_m = DEFAULT_RADIUS_M
    if raw:
        r = _float(raw)
        if r is None or r <= 0:
            problems.append(('place_radius', raw, 'not a positive number, using %d m' % DEFAULT_RADIUS_M))
        else:
            m = r / FEET_PER_METER if unit == 'ft' else r
            radius_m = min(MAX_RADIUS_M, max(MIN_RADIUS_M, m))
            if radius_m != m:
                problems.append(('place_radius', raw, 'outside %d - %d m, limited' % (MIN_RADIUS_M, MAX_RADIUS_M)))
    places = []
    for i in range(1, MAX_PLACES + 1):
        name = str(p.get('place%d_name' % i) or '').strip()[:30]
        lat_s = str(p.get('place%d_lat' % i) or '').strip()
        lon_s = str(p.get('place%d_lon' % i) or '').strip()
        if not (name or lat_s or lon_s):
            continue
        lat, lon = _coord(lat_s, 90), _coord(lon_s, 180)
        if lat is None or lon is None:
            problems.append(('place%d' % i, '%s,%s' % (lat_s, lon_s), 'needs a valid latitude and longitude, skipped'))
            continue
        places.append({'slot': i, 'name': name or 'Place %d' % i, 'lat': lat, 'lon': lon})
    cfg = {'geocode': geocode, 'places_on': places_on, 'unit': unit, 'radius_m': radius_m, 'places': places}
    return cfg, problems


def places_active(cfg):
    '''Places is switched on AND at least one valid place is set up.'''
    return bool(cfg['places_on'] and cfg['places'])


def extra_ids(cfg):
    '''The optional vehicle properties wanted by these settings, in display order.'''
    ids = []
    if cfg['geocode']:
        ids += list(ADDRESS_DRIVERS)
    if cfg['places_on']:
        ids.append(PLACE_DRIVER)
    return [i for i in EXTRA_ORDER if i in ids]


def wanted(cfg):
    '''Is any optional property wanted?'''
    return bool(extra_ids(cfg))


def distance_m(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * 6371008.8 * math.asin(min(1.0, math.sqrt(a)))


def current_place(cfg, lat, lon):
    '''Slot (1-3) of the nearest place whose radius holds the position, else AWAY.'''
    best = None
    for pl in cfg['places']:
        d = distance_m(lat, lon, pl['lat'], pl['lon'])
        if d <= cfg['radius_m'] and (best is None or d < best[0]):
            best = (d, pl['slot'])
    return best[1] if best else AWAY


def place_names(cfg):
    names = {'0': 'Away', '255': 'Not Tracked'}
    for slot in range(1, MAX_PLACES + 1):
        names[str(slot)] = 'Place %d' % slot
    for pl in cfg['places']:
        names[str(pl['slot'])] = pl['name']
    return names


def place_editor(cfg):
    return {'id': 'bl_place', 'ranges': [{'uom': '25', 'subset': '0,1,2,3,255', 'names': place_names(cfg)}]}


def _signature(editor):
    return json.dumps(editor, sort_keys=True)


def default_pool():
    return ['-'] * POOL_SIZE


def text_editor(driver, pool):
    '''The named-value editor for Street Address / City / State: the names ARE the texts.'''
    return {'id': TEXT_EDITORS[driver],
            'ranges': [{'uom': '25', 'subset': ','.join(str(i) for i in range(POOL_SIZE)),
                        'names': {str(i): pool[i] for i in range(POOL_SIZE)}}]}


# --------------------------------------------------------------------------
# OpenStreetMap reverse geocoding
# --------------------------------------------------------------------------
def _first(d, keys):
    for k in keys:
        v = d.get(k)
        if v:
            return str(v).strip()
    return ''


def parse_osm(data):
    '''Nominatim /reverse JSON -> {'address', 'city', 'state'} or None when nothing usable.'''
    addr = (data or {}).get('address') if isinstance(data, dict) else None
    if not isinstance(addr, dict):
        return None
    road = _first(addr, ('road', 'pedestrian', 'footway', 'path', 'cycleway', 'residential'))
    num = str(addr.get('house_number') or '').strip()
    street = ('%s %s' % (num, road)).strip() if road else ''
    city = _first(addr, ('city', 'town', 'village', 'hamlet', 'municipality', 'suburb', 'county'))
    state = _first(addr, ('state', 'region'))
    if not (street or city or state):
        return None
    return {'address': street or '-', 'city': city or '-', 'state': state or '-'}


def geocode_osm(lat, lon):
    '''One reverse lookup against the public Nominatim server. Raises on network/HTTP errors.'''
    with _geo_lock:
        wait = GEO_MIN_GAP_SECS - (time.time() - _geo_last[0])
        if wait > 0:
            time.sleep(wait)
        _geo_last[0] = time.time()
    resp = requests.get(OSM_URL, params={'format': 'jsonv2', 'lat': '%.6f' % lat, 'lon': '%.6f' % lon,
                                         'zoom': 18, 'addressdetails': 1},
                        headers={'User-Agent': USER_AGENT, 'Accept-Language': 'en'}, timeout=GEO_TIMEOUT_SECS)
    resp.raise_for_status()
    return parse_osm(resp.json())


def geo_key(lat, lon):
    return (round(lat, GEO_ROUND_DIGITS), round(lon, GEO_ROUND_DIGITS))


def _cache_file(ctl):
    d = getattr(ctl, 'persist_dir', None)
    return os.path.join(d, CACHE_FILE) if d else None


def load_cache(ctl, st):
    if st.cache_loaded:
        return
    st.cache_loaded = True
    path = _cache_file(ctl)
    if not path or not os.path.exists(path):
        return
    try:
        with open(path) as fh:
            data = json.load(fh)
        for vid, e in data.items():
            if isinstance(e.get('result'), dict):
                st.geo[vid] = {'key': tuple(e['key']), 'result': e['result']}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        LOGGER.warning('Could not read the saved street address: %s', _describe(err))


def save_cache(ctl, st):
    path = _cache_file(ctl)
    if not path:
        return
    try:
        with st.lock:
            data = {vid: {'key': list(e['key']), 'result': e['result']} for vid, e in st.geo.items() if e.get('result')}
        tmp = path + '.tmp'
        with open(tmp, 'w') as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except OSError as err:
        LOGGER.warning('Could not save the street address: %s', _describe(err))


def purge_cache(ctl, st):
    with st.lock:
        st.geo.clear()
        st.next_try.clear()
        st.failed.clear()
    path = _cache_file(ctl)
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


def _describe(err):
    return '%s: %s' % (type(err).__name__, str(err)[:200])


def _clip(text, n):
    s = ' '.join(str(text if text is not None else '').split())
    return s[:n] or '-'


def _background(fn, *args, name='bl-loc'):
    threading.Thread(target=fn, args=args, daemon=True, name=name).start()


# --------------------------------------------------------------------------
# optional properties on the vehicle node
# --------------------------------------------------------------------------
def node_extra_ids(node):
    '''The optional properties the node currently has, in display order.'''
    have = {d['driver'] for d in node.drivers}
    return [i for i in EXTRA_ORDER if i in have]


def set_node_drivers(node, ids):
    '''Make node.drivers = the base properties, then exactly the wanted optional ones (existing values kept).'''
    keep = {d['driver']: d for d in node.drivers if d['driver'] in EXTRA_DRIVERS}
    base = [d for d in node.drivers if d['driver'] not in EXTRA_DRIVERS]
    node.drivers = base + [keep.get(i) or copy.deepcopy(EXTRA_DRIVERS[i]) for i in EXTRA_ORDER if i in ids]


def prepare_node(ctl, node, cfg):
    '''A vehicle node about to be added: give it the optional properties its settings want, restoring saved values.'''
    ids = extra_ids(cfg)
    if not ids:
        return
    set_node_drivers(node, ids)
    if node.address in _db_addresses(ctl):
        node._updateDrivers(ctl.poly, node.address)


def _db_addresses(ctl):
    try:
        return {n.get('address') for n in ctl.poly.getNodesFromDb() if isinstance(n, dict)}
    except Exception:  # noqa
        return set()


def remove_old_location_nodes(ctl, rt):
    '''0.1.6 / 0.1.7 kept these values on a separate <vehicle>lc node. Delete a leftover one, once.'''
    st = rt.loc
    for vnode in list(rt.nodes.values()):
        addr = ctl.poly.getValidAddress(vnode.address + 'lc')
        if addr in st.removed:
            continue
        st.removed.add(addr)
        if addr in _db_addresses(ctl):
            ctl.poly.delNode(addr)
            LOGGER.info('Old Location node %s removed; its values are now on the vehicle node', addr)


def change_properties(ctl, rt, node, want):
    '''Send IoX the new property list FIRST, then update the node and re-send it so eisy-ui adds/removes the rows.'''
    ensure = getattr(rt, 'ensure', None)
    if ensure is not None and not ensure():
        LOGGER.warning('Could not update the property list in IoX; %s keeps its current properties until the next refresh',
                       node.name)
        return False
    set_node_drivers(node, want)
    ctl.poly.addNode(node)
    LOGGER.info('%s: optional location properties are now: %s', node.name, ', '.join(want) or 'none')
    return True


def sync_extras(ctl, rt):
    '''Make every vehicle node show exactly the optional properties the settings want.'''
    st = rt.loc
    with st.lock:
        ids = extra_ids(st.cfg)
        if st.cfg['geocode']:
            load_cache(ctl, st)
        if PLACE_DRIVER in ids:
            publish_place_editor(ctl, rt)
            if not st.cfg['places'] and not st.warned:
                st.warned = True
                LOGGER.warning('Bluelink: places is Yes but no valid place is set up (name, latitude and longitude), '
                               'so Current Place shows Not Tracked')
        remove_old_location_nodes(ctl, rt)
        for node in list(rt.nodes.values()):
            if node_extra_ids(node) != ids:
                change_properties(ctl, rt, node, ids)


# --------------------------------------------------------------------------
# named values: the text lives in the editor names, the value is the slot
# --------------------------------------------------------------------------
def _publish_text_editor(ctl, driver, pool):
    ctl.poly.updateJsonProfile({'editors': [text_editor(driver, pool)]}, {'waitResponse': True})


def _slot_for(ctl, rt, driver, text, vid):
    '''Slot whose name is `text` for this property, publishing the names first when a new slot is needed.

    The editor is shared by every vehicle, so a slot another node (or this one) is showing is not reused while a
    free one exists. Returns None when the names could not be sent (the caller keeps the old value).'''
    if text == '-':
        return 0
    st = rt.loc
    with st.lock:
        pool = st.pool[driver]
        st.tick += 1
        if text in pool[1:]:
            idx = pool.index(text, 1)
        else:
            busy = set(st.used[driver].values())
            free = [i for i in range(1, POOL_SIZE) if i not in busy] or list(range(1, POOL_SIZE))
            free.sort(key=lambda i: (pool[i] != '-', st.last_used[driver].get(i, 0)))
            idx = free[0]
            old = pool[idx]
            pool[idx] = text
            try:
                _publish_text_editor(ctl, driver, pool)
            except Exception as err:  # noqa
                pool[idx] = old
                LOGGER.warning('Could not update the %s names in IoX, keeping the old value: %s', driver, _describe(err))
                return None
        st.used[driver][vid] = idx
        st.last_used[driver][idx] = st.tick
        return idx


def show_text(ctl, rt, node, driver, text):
    slot = _slot_for(ctl, rt, driver, _clip(text, MAX_TEXT), node.vehicle_id)
    if slot is not None:
        node.setDriver(driver, slot)


def show_result(ctl, rt, node, result):
    show_text(ctl, rt, node, 'ADDRESS', result.get('address'))
    show_text(ctl, rt, node, 'CITY', result.get('city'))
    show_text(ctl, rt, node, 'STATE', result.get('state'))


def show_status(ctl, rt, node, text):
    for drv in ADDRESS_DRIVERS:
        show_text(ctl, rt, node, drv, text)


def reset_text_pools(ctl, rt):
    '''Forget every remembered text (street address switched off) and send the empty names.'''
    st = rt.loc
    with st.lock:
        for drv in ADDRESS_DRIVERS:
            if st.pool[drv] == default_pool():
                continue
            st.pool[drv] = default_pool()
            st.used[drv].clear()
            st.last_used[drv].clear()
            try:
                _publish_text_editor(ctl, drv, st.pool[drv])
            except Exception as err:  # noqa
                LOGGER.warning('Could not clear the %s names in IoX: %s', drv, _describe(err))


# --------------------------------------------------------------------------
# runtime state and entry points (called from bluelink_nodes)
# --------------------------------------------------------------------------
def new_state():
    cfg = parse_location_settings({})[0]
    return SimpleNamespace(cfg=cfg, pos={}, geo={}, next_try={}, failed=set(), inflight=set(),
                           removed=set(), lock=threading.RLock(), cache_loaded=False, warned=False,
                           editor_sent=_signature(place_editor(cfg)),
                           pool={d: default_pool() for d in ADDRESS_DRIVERS},
                           used={d: {} for d in ADDRESS_DRIVERS},
                           last_used={d: {} for d in ADDRESS_DRIVERS}, tick=0)


def publish_place_editor(ctl, rt):
    '''Send IoX the Current Place names (your place names). Waits for PG3: call from a worker thread.'''
    st = rt.loc
    sig = _signature(place_editor(st.cfg))
    with st.lock:
        if st.editor_sent == sig:
            return False
        try:
            ctl.poly.updateJsonProfile({'editors': [place_editor(st.cfg)]}, {'waitResponse': True})
        except Exception as err:  # noqa
            LOGGER.warning('Could not update the place names in IoX: %s', _describe(err))
            return False
        st.editor_sent = sig
    LOGGER.info('Place names offered in IoX: %s', ', '.join(place_names(st.cfg)[str(i)] for i in range(1, MAX_PLACES + 1)))
    return True


def apply_settings(ctl, rt):
    '''Worker thread: settings changed. Add/remove the optional properties, then fill in the values.'''
    st = rt.loc
    sync_extras(ctl, rt)
    if not st.cfg['geocode']:
        purge_cache(ctl, st)
        reset_text_pools(ctl, rt)
    for vid in list(rt.nodes):
        refresh_values(ctl, rt, vid)


def update_from_vehicle(ctl, rt, vid, veh):
    '''Called after every refresh with the vehicle the library just read.'''
    lat, lon = _coord(getattr(veh, 'location_latitude', None), 90), _coord(getattr(veh, 'location_longitude', None), 180)
    if lat is None or lon is None or (lat == 0 and lon == 0):
        return
    with rt.loc.lock:
        rt.loc.pos[vid] = (lat, lon)
    refresh_values(ctl, rt, vid)


def refresh_values(ctl, rt, vid):
    '''Fill in the optional properties of one vehicle node (and fix the property list first if it is out of date).'''
    st = rt.loc
    with st.lock:
        node = rt.nodes.get(vid)
        if node is None:
            return
        if node_extra_ids(node) != extra_ids(st.cfg):
            sync_extras(ctl, rt)
        have = node_extra_ids(node)
        cfg, pos, entry = st.cfg, st.pos.get(vid), st.geo.get(vid)
        failed = vid in st.failed
    if not have:
        return
    if PLACE_DRIVER in have:
        if places_active(cfg):
            if pos:
                node.setDriver(PLACE_DRIVER, current_place(cfg, pos[0], pos[1]))
        else:
            node.setDriver(PLACE_DRIVER, NOT_TRACKED)
    if 'ADDRESS' not in have or not cfg['geocode']:
        return
    result = entry.get('result') if entry else None
    if result:
        show_result(ctl, rt, node, result)
    else:
        show_status(ctl, rt, node, TEXT_UNAVAILABLE if failed else TEXT_LOOKING)
    if pos is not None and not (result and entry.get('key') == geo_key(pos[0], pos[1])):
        maybe_lookup(ctl, rt, vid, geo_key(pos[0], pos[1]), pos)


def maybe_lookup(ctl, rt, vid, key, pos):
    st = rt.loc
    with st.lock:
        if vid in st.inflight or time.time() < st.next_try.get(vid, 0.0):
            return False
        st.inflight.add(vid)
    _background(_lookup_worker, ctl, rt, vid, key, pos, name='bl-geocode')
    return True


def _lookup_worker(ctl, rt, vid, key, pos):
    st = rt.loc
    try:
        result = geocode_osm(pos[0], pos[1])
    except Exception as err:  # noqa
        status = getattr(getattr(err, 'response', None), 'status_code', None)
        wait = GEO_REFUSED_RETRY_SECS if status in (403, 429) else GEO_RETRY_SECS
        LOGGER.warning('Street address lookup failed, next try in %d minutes: %s', wait // 60, _describe(err))
        with st.lock:
            st.next_try[vid] = time.time() + wait
            st.failed.add(vid)
            st.inflight.discard(vid)
        refresh_values(ctl, rt, vid)
        return
    with st.lock:
        st.geo[vid] = {'key': key, 'result': result or dict(NOT_FOUND)}
        st.next_try.pop(vid, None)
        st.failed.discard(vid)
        st.inflight.discard(vid)
    save_cache(ctl, st)
    refresh_values(ctl, rt, vid)
