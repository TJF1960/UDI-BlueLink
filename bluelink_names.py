'''Per-vehicle names (0.1.9) and text refresh (0.1.10, spacing fixed in 0.1.11).

After login the plugin adds one setting per vehicle to the saved plugin configuration, named
name_<model>_<last 6 of the VIN> and seeded with the name Hyundai uses. Saving a different name renames that
vehicle's node in IoX straight away: Node.rename() sends a renamenode command, which eisy-ui applies to its database
and to IoX. The node address never changes, so programs and scenes keep working. A blank setting goes back to the
Hyundai name. Characters IoX rejects in node names (see Interface.getValidName, e.g. apostrophes) are removed and
warned about once.

A small background watcher notices vehicle nodes that appeared (login, Discover Vehicles) and adds their setting.
It never talks to Hyundai. This module only reads bluelink_nodes' runtime namespace (ctl._bl); bluelink_nodes does
not import it.

0.1.10: Street Address / City / State are named values. On every start main.py sends profile.json, which resets the
three text lists to '-', and the node is re-added with its stored slot value before the real texts are published.
IoX records that value with the display text '-' and ignores the later unchanged value, so it never re-formats it
(seen in IoX DevLogEvents). refresh_text() therefore moves each such value to slot 0 and back, once after its text
has been published, which makes IoX format it again. Current Place is deliberately left alone: programs may trigger
on it.

0.1.11: eisy-ui handles plugin 'set' messages concurrently, so two updates for the same value sent a millisecond
apart can be applied in the wrong order (seen: ADDRESS and STATE ended at slot 0). The two updates are therefore
spaced CYCLE_GAP_SECS apart, and so is each value from the next.
'''
import threading
import time
from types import SimpleNamespace

import udi_interface

import bluelink_location as bll
import bluelink_nodes as bn

LOGGER = udi_interface.LOGGER

NAME_KEY_PREFIX = 'name_'
WATCH_SECS = 5
DEFAULT_LABEL = 'Hyundai'
TEXT_DRIVERS = tuple(bll.ADDRESS_DRIVERS)
CYCLE_GAP_SECS = 1.5


# --------------------------------------------------------------------------
# pure helpers
# --------------------------------------------------------------------------
def clean_name(text):
    '''Trim and collapse white space.'''
    return ' '.join(str(text if text is not None else '').split())


def name_token(text, limit):
    '''Letters and digits only; anything else becomes one underscore.'''
    out = ''.join(ch if ch.isalnum() else '_' for ch in str(text if text is not None else ''))
    while '__' in out:
        out = out.replace('__', '_')
    return out.strip('_')[:limit]


def vehicle_ident(vid, veh):
    return str(getattr(veh, 'VIN', None) or vid)


def vehicle_label(veh):
    '''The name Hyundai gives the vehicle (same rule bluelink_nodes uses for the node name).'''
    label = getattr(veh, 'name', None) or ' '.join(
        str(x) for x in (getattr(veh, 'year', None), getattr(veh, 'model', None)) if x)
    return clean_name(label) or DEFAULT_LABEL


def vehicle_name_info(vehicles):
    '''[(vehicle id, vehicle)] -> {vehicle id: {'key': setting name, 'default': Hyundai name}}.

    The key is name_<model>_<last 6 of VIN> in lower case, unique, and does not depend on the order of the list.'''
    info, used = {}, set()
    for vid, veh in sorted(vehicles, key=lambda p: vehicle_ident(p[0], p[1])):
        ident = vehicle_ident(vid, veh)
        model = name_token(getattr(veh, 'model', None), 14) or 'car'
        tail = name_token(ident, 40)[-6:].strip('_') or 'x'
        base = ('%s%s_%s' % (NAME_KEY_PREFIX, model, tail)).lower()
        key, n = base, 1
        while key in used:
            n += 1
            key = '%s_%d' % (base, n)
        used.add(key)
        info[vid] = {'key': key, 'default': vehicle_label(veh)}
    return info


def name_defaults(info):
    return {item['key']: item['default'] for item in info.values()}


def desired_name(params, item, valid=None):
    '''The node name wanted: the saved setting (cleaned with `valid`, normally getValidName), else the Hyundai name.'''
    valid = valid or (lambda s: s)
    custom = clean_name((params or {}).get(item['key']))
    if custom:
        cleaned = clean_name(valid(custom))
        if cleaned:
            return cleaned
    return clean_name(valid(item['default'])) or DEFAULT_LABEL


def _driver_value(node, driver):
    '''The node's current value for a driver as an int, or None when it has no such driver.'''
    for d in node.drivers:
        if d.get('driver') == driver:
            try:
                return int(float(d.get('value')))
            except (TypeError, ValueError):
                return None
    return None


# --------------------------------------------------------------------------
# runtime
# --------------------------------------------------------------------------
def _state(rt):
    st = getattr(rt, 'names', None)
    if st is None:
        st = SimpleNamespace(info={}, seen=None, warned=set(), watcher=False, cycled={})
        rt.names = st
    return st


def refresh_info(rt):
    '''Work out each vehicle node's setting name and Hyundai name. Keeps the old answer while logged out.'''
    st = _state(rt)
    mgr = rt.mgr
    if mgr is None:
        return st.info
    live = [(vid, veh) for vid, veh in list(mgr.vehicles.items())
            if vid in rt.nodes and getattr(veh, 'enabled', True) is not False]
    st.info = vehicle_name_info(live)
    return st.info


def save_missing(ctl, rt, params):
    '''Add the name settings that are missing from the saved configuration (and nothing else is changed).

    Goes through bluelink_nodes.add_missing_defaults, which sends every saved value back unchanged. Returns True when a
    save was sent.'''
    info = _state(rt).info
    if not info:
        return False
    saved = params or {}
    missing = {k: v for k, v in name_defaults(info).items() if k not in saved}
    if not missing:
        return False
    extra = bll.default_location_params()
    extra.update(missing)
    return bn.add_missing_defaults(ctl, params, rt.any_ev, extra)


def apply_names(ctl, rt, params=None):
    '''Rename every vehicle node whose wanted name differs from its current one. Returns how many were renamed.'''
    params = rt.params if params is None else params
    st = _state(rt)
    renamed = 0
    for vid, node in list(rt.nodes.items()):
        item = st.info.get(vid)
        if not item:
            continue
        custom = clean_name((params or {}).get(item['key']))
        want = desired_name(params, item, ctl.poly.getValidName)
        if custom and want != custom and (item['key'], custom) not in st.warned:
            st.warned.add((item['key'], custom))
            LOGGER.warning('Bluelink setting %s: IoX does not allow some characters in node names, using "%s" '
                           'instead of "%s"', item['key'], want, custom)
        if want != node.name:
            old = node.name
            node.rename(want)
            LOGGER.info('Vehicle node %s renamed from "%s" to "%s"', node.address, old, want)
            renamed += 1
    return renamed


def on_params(ctl, params):
    '''Settings were saved (CUSTOMPARAMS): add missing name settings, then apply the names. Never raises.'''
    rt = bn.get_rt(ctl)
    try:
        refresh_info(rt)
        save_missing(ctl, rt, params)
        apply_names(ctl, rt, params)
    except Exception:  # noqa
        LOGGER.exception('Could not apply the vehicle names')


def tick(ctl):
    '''One watcher step: if the set of vehicle nodes changed, add their settings and apply the names.'''
    rt = bn.get_rt(ctl)
    st = _state(rt)
    ids = tuple(sorted(rt.nodes))
    if not ids or ids == st.seen:
        return False
    st.seen = ids
    refresh_info(rt)
    save_missing(ctl, rt, rt.params)
    apply_names(ctl, rt)
    return True


def refresh_text(ctl):
    '''Make IoX format Street Address / City / State again after their texts were published.

    A value is moved to slot 0 and back when its slot holds a published text (the pool entry is only filled after the
    names were sent to IoX) and either it was not seen before in this run, or its slot now holds a different text.
    A slot that simply moved to another number already produced a normal update, so it is left alone.
    The two updates are CYCLE_GAP_SECS apart because eisy-ui can apply messages sent together in the wrong order.
    The location lock is held meanwhile, so no other thread changes the value in between.
    Returns how many values were cycled.'''
    rt = bn.get_rt(ctl)
    st = _state(rt)
    loc = rt.loc
    cycled = 0
    for vid, node in list(rt.nodes.items()):
        for drv in TEXT_DRIVERS:
            with loc.lock:
                slot = _driver_value(node, drv)
                pool = loc.pool.get(drv) or []
                if not slot or slot < 0 or slot >= len(pool):
                    continue
                text = pool[slot]
                if text == '-':
                    continue
                key = (vid, drv)
                prev = st.cycled.get(key)
                st.cycled[key] = (slot, text)
                if prev is not None and not (prev[0] == slot and prev[1] != text):
                    continue
                node.setDriver(drv, 0)
                time.sleep(CYCLE_GAP_SECS)
                node.setDriver(drv, slot)
                time.sleep(CYCLE_GAP_SECS)
                cycled += 1
                LOGGER.info('%s: %s re-sent so IoX shows "%s"', node.name, drv, text)
    return cycled


def _watch(ctl):
    rt = bn.get_rt(ctl)
    while not rt.stopping:
        try:
            tick(ctl)
            refresh_text(ctl)
        except Exception:  # noqa
            LOGGER.exception('Vehicle name watcher failed')
        for _ in range(WATCH_SECS):
            if rt.stopping:
                return
            time.sleep(1)


def start_watcher(ctl):
    '''Start the background watcher once. Returns False when it was already running.'''
    st = _state(bn.get_rt(ctl))
    if st.watcher:
        return False
    st.watcher = True
    threading.Thread(target=_watch, args=(ctl,), daemon=True, name='bl-names').start()
    return True
