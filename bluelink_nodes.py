'''Hyundai Bluelink (USA) runtime helpers and the vehicle node.

Function based on purpose: the only class in this module is the Node. All
runtime state hangs off the controller as a SimpleNamespace (see get_rt).
API behaviour follows the MIT licensed hyundai_kia_connect_api library,
pinned to 4.23.0 (the newest release that supports Python 3.11).
Optional street address and named places live in bluelink_location.py; since 0.1.8 they are optional
properties at the bottom of the vehicle node.
'''
import contextlib
import copy
import datetime as dt
import glob
import hashlib
import importlib
import importlib.util
import json
import math
import os
import sys
import threading
import time
from types import SimpleNamespace

import udi_interface
from udi_interface import Custom, Node

import bluelink_location as bll

LOGGER = udi_interface.LOGGER

REGION_USA = 3
BRAND_HYUNDAI = 2

LOGIN_NONE, LOGIN_OK, LOGIN_FAILED, LOGIN_OTP = 0, 1, 2, 3
CMD_PENDING, CMD_SUCCESS, CMD_FAILED, CMD_TIMEOUT, CMD_UNKNOWN, CMD_DISABLED = 1, 2, 3, 4, 5, 6
CMD_CODES = {'PENDING': 1, 'SUCCESS': 2, 'FAILED': 3, 'TIMEOUT': 4, 'UNKNOWN': 5}
UOM_MILES, UOM_KM = 116, 83
# 0.1.5: latitude/longitude use the degrees unit (14). They used UOM 56 (Raw) before, which the hub kept as
# whole degrees (38 / -121) although the plugin sent 40.000000.
UOM_DEGREES = 14
PLACE_DRIVERS = ('LATITUDE', 'LONGITUDE')

ACTION_POLL_SECS = 3
ACTION_TIMEOUT_SECS = 150
MIN_REFRESH_GAP_SECS = 60
RATE_LIMIT_BACKOFF_SECS = 3600
FORCED_WAIT_SECS = 180
FORCED_READ_TIMEOUT_SECS = 90

# 0.1.4: the plugin's own poll settings are the schedule. shortPoll = cached read (recommended 900 s),
# longPoll = forced refresh from the car (recommended 14400 s). Forced refreshes wake the car and always make
# a location request, which Hyundai rate limits, so a SCHEDULED forced refresh is skipped when one succeeded
# less than this long ago. The value is this plugin's own choice, not a Hyundai rule. The manual Force
# Refresh command ignores it.
MIN_FORCED_GAP_SECS = 1800
# Pause after Hyundai reports its daily request limit. Based on a single observation (limit first seen
# 17:55, last error 01:36, gone by the next check), not a documented Hyundai rule.
DAILY_LIMIT_PAUSE_SECS = 3 * 3600

# 0.1.5: remote commands are optional. (command id, plugin setting name, label), in the order the profile lists them.
# The two charge commands are for electric vehicles only.
ALL_COMMANDS_KEY = 'all_commands'
COMMAND_CATALOG = (
    ('LOCK', 'cmd_lock', 'Lock'),
    ('UNLOCK', 'cmd_unlock', 'Unlock'),
    ('CLIMATE_START', 'cmd_climate_start', 'Start Climate'),
    ('CLIMATE_STOP', 'cmd_climate_stop', 'Stop Climate'),
    ('HAZARD', 'cmd_hazard', 'Hazard Lights'),
    ('HORN', 'cmd_horn', 'Horn and Lights'),
    ('CHARGE_START', 'cmd_charge_start', 'Start Charge'),
    ('CHARGE_STOP', 'cmd_charge_stop', 'Stop Charge'),
)
EV_COMMANDS = ('CHARGE_START', 'CHARGE_STOP')
ALWAYS_COMMANDS = ('QUERY', 'REFRESH', 'FORCE_REFRESH')
COMMAND_LABELS = {cid: label for cid, _key, label in COMMAND_CATALOG}
YES_WORDS = ('yes', 'y', 'true', '1')
NO_WORDS = ('no', 'n', 'false', '0', '')
SEED_PARAM_KEYS = ('otp_code',)

LIB_NAME = 'hyundai_kia_connect_api'
_LIB_READY = False

CONFIG_NOTICE = 'Enter your Bluelink email, password and 4-digit PIN in the plugin configuration, then save.'
FAIL_NOTICE = ('Bluelink login failed (%s). Check your email, password and PIN and save the configuration. '
               'Automatic retries are stopped so the account is not locked; use Discover Vehicles to try again.')
OTP_NOTICE = ('Bluelink asked for a one-time passcode. Run Send OTP Code, type the code into the otp_code '
              'setting, save, then run Verify OTP Code.')
LIMIT_NOTICE = ('Hyundai reported its daily remote request limit. Forced refreshes from the car are paused until '
                'about %s; cached reads continue. Run Force Refresh From Car to try sooner.')


# --------------------------------------------------------------------------
# pure helpers (no network, no udi state) -- unit tested
# --------------------------------------------------------------------------
def ensure_lib():
    '''Make the Bluelink library importable.

    On the hub the service runs on the system python3, which already has udi_interface, so main.py
    never re-execs into the plugin's .venv and a library installed only there would be invisible.
    If the library is not importable, add this plugin's own .venv site-packages folder to the END of
    sys.path (system packages keep priority). Cheap no-op once the library has been found.
    '''
    global _LIB_READY
    if _LIB_READY:
        return
    if importlib.util.find_spec(LIB_NAME) is None:
        here = os.path.dirname(os.path.abspath(__file__))
        for sp in sorted(glob.glob(os.path.join(here, '.venv', 'lib', 'python3*', 'site-packages'))):
            if sp not in sys.path:
                sys.path.append(sp)
                LOGGER.info('Added %s to the import path', sp)
        importlib.invalidate_caches()
    if importlib.util.find_spec(LIB_NAME) is not None:
        _LIB_READY = True


@contextlib.contextmanager
def read_timeout(mgr, secs):
    '''Temporarily raise the library's HTTP read timeout for this manager's session.

    The library's default is 30 s, but a forced refresh makes Hyundai wake the car and wait for its
    answer, which can take about a minute. The value is restored afterwards, also on error. If the
    manager has no such session (a different library version), this quietly does nothing.
    '''
    session = getattr(getattr(mgr, 'api', None), 'session', None)
    if session is None or not hasattr(session, 'HTTP_READ_TIMEOUT'):
        yield
        return
    had_own = 'HTTP_READ_TIMEOUT' in vars(session)
    previous = session.HTTP_READ_TIMEOUT
    session.HTTP_READ_TIMEOUT = secs
    try:
        yield
    finally:
        if had_own:
            session.HTTP_READ_TIMEOUT = previous
        else:
            try:
                del session.HTTP_READ_TIMEOUT
            except AttributeError:
                session.HTTP_READ_TIMEOUT = previous


def to_flag(v):
    '''bool-ish -> 1/0, None when unknown.'''
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ('true', '1', 'on', 'yes', 'y'):
            return 1
        if s in ('false', '0', 'off', 'no', 'n'):
            return 0
        return None
    return 1 if v else 0


def any_flag(values):
    '''1 if any known value is set, 0 if all known values are clear, None if nothing is known.'''
    known = [f for f in (to_flag(v) for v in values) if f is not None]
    if not known:
        return None
    return 1 if any(known) else 0


def to_number(v, digits=0):
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(x) or math.isinf(x):
        return None
    return int(round(x)) if digits == 0 else round(x, digits)


def distance_uom(unit):
    '''Hyundai reports the unit as text (km / mi); default to miles for the USA.'''
    u = str(unit or '').strip().lower()
    if u in ('km', 'kilometer', 'kilometers', 'kilometre', 'kilometres'):
        return UOM_KM
    return UOM_MILES


def minutes_since(ts, now=None):
    if not isinstance(ts, dt.datetime):
        return None
    now = now or dt.datetime.now(dt.timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt.timezone.utc)
    return max(0, min(100000, int((now - ts).total_seconds() // 60)))


def parse_credentials(params):
    p = params if isinstance(params, dict) else {}
    return {k: str(p.get(k) or '').strip() for k in ('email', 'password', 'pin')}


def creds_complete(c):
    return bool(c.get('email')) and bool(c.get('password')) and c.get('pin', '').isdigit()


def is_daily_limit_error(err):
    '''True for Hyundai's 'You have exceeded the daily remote service request limit' error (HTTP 502 / HT_534).'''
    text = str(err).lower()
    return 'daily remote service request limit' in text or 'exceeded the daily' in text


def forced_too_soon(rt, now=None):
    '''True when a forced refresh succeeded less than MIN_FORCED_GAP_SECS ago (the scheduled-refresh floor).'''
    now = time.time() if now is None else now
    return now - rt.last_forced < MIN_FORCED_GAP_SECS


def forced_blocked(rt, now=None):
    '''True while the daily-limit pause is active.'''
    now = time.time() if now is None else now
    return now < rt.forced_block_until


def command_params(command):
    '''Pull parameter values out of an IoX command message.

    Single-parameter commands arrive as command['value'] (key ''); multi-parameter commands
    arrive in command['query'] with keys like 'TEMP.uom17'.
    '''
    out = {}
    if not isinstance(command, dict):
        return out
    query = command.get('query')
    if isinstance(query, dict):
        for k, v in query.items():
            out[str(k).split('.')[0].upper()] = v
    if command.get('value') is not None:
        out.setdefault('', command.get('value'))
    return out


def climate_settings(params):
    '''Validate/clamp Start Climate parameters (62-81 F, 1-10 minutes; library defaults 70 F / 5 min).'''
    temp = to_number(params.get('TEMP'))
    temp = 70 if temp is None else max(62, min(81, temp))
    dur = to_number(params.get('DUR'))
    dur = 5 if dur is None else max(1, min(10, dur))
    return {'set_temp': temp, 'duration': dur,
            'defrost': bool(to_flag(params.get('DEFROST')) or 0),
            'heating': int(to_flag(params.get('HEAT')) or 0)}


def vehicle_driver_values(v, now=None):
    '''Map a hyundai_kia_connect_api Vehicle to {driver: (value, uom-or-None)}; unknown values are omitted.'''
    def g(name):
        return getattr(v, name, None)

    out = {}

    def put(drv, val, uom=None):
        if val is not None:
            out[drv] = (val, uom)

    put('ST', to_flag(g('is_locked')))
    put('ENGINE', to_flag(g('engine_is_running')))
    put('CLIMATE', to_flag(g('air_control_is_on')))
    put('DEFROST', to_flag(g('defrost_is_on')))
    put('FUEL_LVL', to_number(g('fuel_level')))
    put('FUEL_LOW', to_flag(g('fuel_level_is_low')))
    put('FUEL_RANGE', to_number(g('fuel_driving_range')),
        distance_uom(g('fuel_driving_range_unit') or g('odometer_unit')))
    put('ODOMETER', to_number(g('odometer')), distance_uom(g('odometer_unit')))
    put('BATLVL', to_number(g('car_battery_percentage')))
    put('DOOR_FL', to_flag(g('front_left_door_is_open')))
    put('DOOR_FR', to_flag(g('front_right_door_is_open')))
    put('DOOR_RL', to_flag(g('back_left_door_is_open')))
    put('DOOR_RR', to_flag(g('back_right_door_is_open')))
    put('TRUNK', to_flag(g('trunk_is_open')))
    put('HOOD', to_flag(g('hood_is_open')))
    put('WINDOWS', any_flag([g('front_left_window_is_open'), g('front_right_window_is_open'),
                             g('back_left_window_is_open'), g('back_right_window_is_open')]))
    put('TIRE_WARN', any_flag([g('tire_pressure_all_warning_is_on'), g('tire_pressure_front_left_warning_is_on'),
                               g('tire_pressure_front_right_warning_is_on'),
                               g('tire_pressure_rear_left_warning_is_on'),
                               g('tire_pressure_rear_right_warning_is_on')]))
    put('WASHER_WARN', to_flag(g('washer_fluid_warning_is_on')))
    put('BRAKE_WARN', to_flag(g('brake_fluid_warning_is_on')))
    put('KEY_BATT_WARN', to_flag(g('smart_key_battery_warning_is_on')))
    put('DATA_AGE', minutes_since(g('last_updated_at'), now))
    put('LATITUDE', to_number(g('location_latitude'), 6), UOM_DEGREES)
    put('LONGITUDE', to_number(g('location_longitude'), 6), UOM_DEGREES)
    return out


def describe_error(err):
    return '%s: %s' % (type(err).__name__, str(err)[:200])


# --------------------------------------------------------------------------
# optional commands (0.1.5)
# --------------------------------------------------------------------------
def parse_yes_no(value):
    '''A plugin Yes/No setting -> (flag, recognised). yes/y/true/1 = Yes; no/n/false/0/blank = No; anything else is
    treated as No and reported as not recognised so the caller can warn.'''
    s = str(value if value is not None else '').strip().lower()
    if s in YES_WORDS:
        return True, True
    if s in NO_WORDS:
        return False, True
    return False, False


def parse_command_settings(params):
    '''Saved plugin settings -> (set of wanted command ids, [(setting, value)] that were not Yes/No).

    all_commands = Yes wants every command and the individual settings are ignored (and not checked).
    '''
    p = params if isinstance(params, dict) else {}
    bad = []

    def flag(key):
        on, ok = parse_yes_no(p.get(key))
        if not ok:
            bad.append((key, str(p.get(key))))
        return on

    every = flag(ALL_COMMANDS_KEY)
    wanted = set()
    for cid, key, _label in COMMAND_CATALOG:
        if every or flag(key):
            wanted.add(cid)
    return wanted, bad


def is_ev(vehicle):
    '''True when the library reports the vehicle as an electric vehicle (engine_type EV).

    For Hyundai USA the library sets EV only when Hyundai's own flag says so; it never reports plug-in hybrids
    as EV, and its charge calls do nothing for any other type.'''
    et = getattr(vehicle, 'engine_type', None)
    return str(getattr(et, 'value', et) or '').strip().upper() == 'EV'


def enabled_command_ids(wanted, ev):
    '''Command ids to offer in IoX: the always-on ones plus the wanted ones (charge only when an EV is present).'''
    ids = list(ALWAYS_COMMANDS)
    for cid, _key, _label in COMMAND_CATALOG:
        if cid in wanted and (ev or cid not in EV_COMMANDS):
            ids.append(cid)
    return ids


def command_allowed(rt, cmd_id, ev=False):
    '''May this command run? Refresh/query always; the rest only when switched on (charge also needs an EV).'''
    if cmd_id in ALWAYS_COMMANDS:
        return True
    if rt is None:
        return False
    if cmd_id in EV_COMMANDS and not ev:
        return False
    return cmd_id in rt.cmd_wanted


def default_command_params(ev):
    '''The settings the plugin adds to the saved configuration, all No. Charge settings only for an EV.'''
    out = {ALL_COMMANDS_KEY: 'No'}
    for cid, key, _label in COMMAND_CATALOG:
        if ev or cid not in EV_COMMANDS:
            out[key] = 'No'
    return out


def trim_nodedef(nodedef, ids, props=None):
    '''A copy of a nodedef whose cmds.accepts only lists the given command ids (profile order kept).

    When `props` is given, the optional location properties (bluelink_location.EXTRA_ORDER) are kept only if listed
    there; every other property is untouched. props=None leaves the properties as they are.'''
    nd = copy.deepcopy(nodedef)
    keep = set(ids)
    nd.setdefault('cmds', {})['accepts'] = [c for c in nd.get('cmds', {}).get('accepts', []) if c.get('id') in keep]
    if props is not None:
        allowed = set(props)
        nd['properties'] = [p for p in nd.get('properties', [])
                            if p.get('id') not in bll.EXTRA_ORDER or p.get('id') in allowed]
    return nd


def load_vehicle_nodedef():
    '''The full vehicle nodedef from profile.json (every command), or None when it cannot be read.'''
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'profile.json')
    try:
        with open(path) as fh:
            profile = json.load(fh)
    except (OSError, ValueError) as err:
        LOGGER.warning('Could not read profile.json to build the command list: %s', describe_error(err))
        return None
    for nd in profile.get('nodedefs', []):
        if nd.get('id') == 'vehicle':
            return nd
    return None


# --------------------------------------------------------------------------
# the vehicle node
# --------------------------------------------------------------------------
def _cmd_query(node, command):
    node.do_refresh(False)


def _cmd_refresh(node, command):
    node.do_refresh(False)


def _cmd_force_refresh(node, command):
    node.do_refresh(True)


def _cmd_lock(node, command):
    node.start_action('Lock', lambda mgr, vid: mgr.lock(vid), expected={'ST': 1})


def _cmd_unlock(node, command):
    node.start_action('Unlock', lambda mgr, vid: mgr.unlock(vid), expected={'ST': 0})


def _cmd_climate_start(node, command):
    settings = climate_settings(command_params(command))
    LOGGER.info('%s: start climate %s', node.name, settings)

    def run(mgr, vid):
        ensure_lib()
        from hyundai_kia_connect_api import ClimateRequestOptions
        return mgr.start_climate(vid, ClimateRequestOptions(
            set_temp=settings['set_temp'], duration=settings['duration'],
            defrost=settings['defrost'], climate=True, heating=settings['heating']))
    node.start_action('Start Climate', run, expected={'CLIMATE': 1})


def _cmd_climate_stop(node, command):
    node.start_action('Stop Climate', lambda mgr, vid: mgr.stop_climate(vid), expected={'CLIMATE': 0})


def _cmd_hazard(node, command):
    node.start_action('Hazard Lights', lambda mgr, vid: mgr.start_hazard_lights(vid))


def _cmd_horn(node, command):
    node.start_action('Horn and Lights', lambda mgr, vid: mgr.start_hazard_lights_and_horn(vid))


def _cmd_charge_start(node, command):
    node.start_action('Start Charge', lambda mgr, vid: mgr.start_charge(vid))


def _cmd_charge_stop(node, command):
    node.start_action('Stop Charge', lambda mgr, vid: mgr.stop_charge(vid))


def _gated(node, cmd_id, fn, command):
    '''Run a remote command only when it is switched on; otherwise refuse it and show Disabled.'''
    if node.allow(cmd_id):
        fn(node, command)
    else:
        node.refuse(cmd_id)


def _run_lock(node, command):
    _gated(node, 'LOCK', _cmd_lock, command)


def _run_unlock(node, command):
    _gated(node, 'UNLOCK', _cmd_unlock, command)


def _run_climate_start(node, command):
    _gated(node, 'CLIMATE_START', _cmd_climate_start, command)


def _run_climate_stop(node, command):
    _gated(node, 'CLIMATE_STOP', _cmd_climate_stop, command)


def _run_hazard(node, command):
    _gated(node, 'HAZARD', _cmd_hazard, command)


def _run_horn(node, command):
    _gated(node, 'HORN', _cmd_horn, command)


def _run_charge_start(node, command):
    _gated(node, 'CHARGE_START', _cmd_charge_start, command)


def _run_charge_stop(node, command):
    _gated(node, 'CHARGE_STOP', _cmd_charge_stop, command)


class BluelinkVehicle(Node):
    id = 'vehicle'
    # The base properties. Street Address / City / State / Current Place (bluelink_location.EXTRA_DRIVERS) are
    # appended to the instance's own copy of this list while their settings are switched on.
    drivers = [
        {'driver': 'ST', 'value': 0, 'uom': 25, 'name': 'Locked'},
        {'driver': 'ENGINE', 'value': 0, 'uom': 25, 'name': 'Engine'},
        {'driver': 'CLIMATE', 'value': 0, 'uom': 25, 'name': 'Climate Control'},
        {'driver': 'DEFROST', 'value': 0, 'uom': 25, 'name': 'Defrost'},
        {'driver': 'FUEL_LVL', 'value': 0, 'uom': 51, 'name': 'Fuel Level'},
        {'driver': 'FUEL_LOW', 'value': 0, 'uom': 25, 'name': 'Low Fuel'},
        {'driver': 'FUEL_RANGE', 'value': 0, 'uom': 116, 'name': 'Fuel Range'},
        {'driver': 'ODOMETER', 'value': 0, 'uom': 116, 'name': 'Odometer'},
        {'driver': 'BATLVL', 'value': 0, 'uom': 51, 'name': '12V Battery'},
        {'driver': 'DOOR_FL', 'value': 0, 'uom': 25, 'name': 'Front Left Door'},
        {'driver': 'DOOR_FR', 'value': 0, 'uom': 25, 'name': 'Front Right Door'},
        {'driver': 'DOOR_RL', 'value': 0, 'uom': 25, 'name': 'Rear Left Door'},
        {'driver': 'DOOR_RR', 'value': 0, 'uom': 25, 'name': 'Rear Right Door'},
        {'driver': 'TRUNK', 'value': 0, 'uom': 25, 'name': 'Trunk'},
        {'driver': 'HOOD', 'value': 0, 'uom': 25, 'name': 'Hood'},
        {'driver': 'WINDOWS', 'value': 0, 'uom': 25, 'name': 'Any Window Open'},
        {'driver': 'TIRE_WARN', 'value': 0, 'uom': 25, 'name': 'Tire Pressure Warning'},
        {'driver': 'WASHER_WARN', 'value': 0, 'uom': 25, 'name': 'Washer Fluid Warning'},
        {'driver': 'BRAKE_WARN', 'value': 0, 'uom': 25, 'name': 'Brake Fluid Warning'},
        {'driver': 'KEY_BATT_WARN', 'value': 0, 'uom': 25, 'name': 'Smart Key Battery Warning'},
        {'driver': 'DATA_AGE', 'value': 0, 'uom': 45, 'name': 'Data Age'},
        {'driver': 'LATITUDE', 'value': 0, 'uom': 14, 'name': 'Latitude'},
        {'driver': 'LONGITUDE', 'value': 0, 'uom': 14, 'name': 'Longitude'},
        {'driver': 'CMD_RESULT', 'value': 0, 'uom': 25, 'name': 'Last Command Result'},
    ]
    commands = {
        'QUERY': _cmd_query,
        'REFRESH': _cmd_refresh,
        'FORCE_REFRESH': _cmd_force_refresh,
        'LOCK': _run_lock,
        'UNLOCK': _run_unlock,
        'CLIMATE_START': _run_climate_start,
        'CLIMATE_STOP': _run_climate_stop,
        'HAZARD': _run_hazard,
        'HORN': _run_horn,
        'CHARGE_START': _run_charge_start,
        'CHARGE_STOP': _run_charge_stop,
    }

    def __init__(self, polyglot, primary, address, name, ctl=None, vehicle_id=None, ev=False):
        super().__init__(polyglot, primary, address, name)
        self.ctl = ctl
        self.vehicle_id = vehicle_id
        self.ev = bool(ev)

    def apply_vehicle(self, vehicle):
        for drv, (val, uom) in vehicle_driver_values(vehicle).items():
            extra = {}
            if uom is not None:
                extra['uom'] = uom
            if drv in PLACE_DRIVERS:
                # The full value as display text too. eisy-ui 1.4.9 drops it, newer versions may keep it.
                extra['text'] = '%.6f' % val
            self.setDriver(drv, val, **extra)

    def set_cmd_result(self, code):
        self.setDriver('CMD_RESULT', code)

    def allow(self, cmd_id):
        return command_allowed(_rt(self.ctl), cmd_id, self.ev)

    def refuse(self, cmd_id):
        label = COMMAND_LABELS.get(cmd_id, cmd_id)
        if cmd_id in EV_COMMANDS and not self.ev:
            why = 'this vehicle is not an electric vehicle'
        else:
            why = 'it is switched off in the plugin configuration'
        LOGGER.warning('%s: %s refused because %s', self.name, label, why)
        self.set_cmd_result(CMD_DISABLED)

    def do_refresh(self, force):
        rt = _rt(self.ctl)
        if rt is not None:
            # A forced refresh the user asked for by hand may try even during the daily-limit pause.
            _guarded(rt, lambda: refresh(self.ctl, force=force, vehicle_id=self.vehicle_id, override_block=force),
                     wait=force)

    def start_action(self, label, fn, expected=None):
        '''Send a remote command in the background. expected = {driver: value} shown in IoX once Hyundai confirms.'''
        _background(_action_worker, self.ctl, self, label, fn, expected, name='bl-action')


# --------------------------------------------------------------------------
# runtime
# --------------------------------------------------------------------------
def get_rt(ctl):
    rt = getattr(ctl, '_bl', None)
    if rt is None:
        rt = SimpleNamespace(lock=threading.RLock(), boot_lock=threading.Lock(), busy=threading.Lock(),
                             mgr=None, creds={}, otp_code='', login_state=LOGIN_NONE, nodes={},
                             stopping=False, last_refresh=0.0, backoff_until=0.0,
                             last_forced=0.0, forced_block_until=0.0,
                             params={}, cmd_wanted=set(), cmd_warned=set(), any_ev=False,
                             profile_lock=threading.Lock(), profile_sent=None, props_sent=[],
                             loc=bll.new_state(), ensure=None)
        rt.ensure = lambda: ensure_profile(ctl, rt)
        ctl._bl = rt
    return rt


def _rt(ctl):
    return getattr(ctl, '_bl', None) if ctl is not None else None


def _background(fn, *args, name='bl-worker'):
    threading.Thread(target=fn, args=args, daemon=True, name=name).start()


def set_notice(ctl, key, msg):
    try:
        ctl.poly.Notices[key] = msg
    except Exception:  # noqa
        LOGGER.warning('notice %s: %s', key, msg)


def clear_notice(ctl, key):
    try:
        ctl.poly.Notices.delete(key)
    except Exception:  # noqa
        pass


def set_login_state(ctl, rt, state, msg=None):
    rt.login_state = state
    if state == LOGIN_OK:
        clear_notice(ctl, 'login')
        clear_notice(ctl, 'sdk')
    elif msg:
        set_notice(ctl, 'login', msg)


def lib_exceptions():
    ensure_lib()
    from hyundai_kia_connect_api import exceptions
    return exceptions


def is_transient(err):
    import requests
    ex = lib_exceptions()
    return isinstance(err, (requests.exceptions.RequestException, OSError, ex.RequestTimeoutError,
                            ex.ServiceTemporaryUnavailable, ex.RateLimitingError, ex.DuplicateRequestError))


def build_manager(creds):
    ensure_lib()
    from hyundai_kia_connect_api import VehicleManager
    return VehicleManager(region=REGION_USA, brand=BRAND_HYUNDAI, username=creds['email'],
                          password=creds['password'], pin=creds['pin'])


def handle_error(ctl, rt, err, what):
    ex = lib_exceptions()
    LOGGER.error('Bluelink %s failed: %s', what, describe_error(err))
    if is_daily_limit_error(err):
        # Hyundai's per-day cap. Not a login problem. Cached reads still work, so only forced refreshes pause.
        rt.forced_block_until = time.time() + DAILY_LIMIT_PAUSE_SECS
        until = time.strftime('%H:%M', time.localtime(rt.forced_block_until))
        set_notice(ctl, 'limit', LIMIT_NOTICE % until)
        LOGGER.warning('Bluelink daily request limit reached; forced refreshes paused until about %s', until)
    elif isinstance(err, ex.AuthenticationOTPRequired):
        set_login_state(ctl, rt, LOGIN_OTP, OTP_NOTICE)
    elif isinstance(err, ex.AuthenticationError):
        set_login_state(ctl, rt, LOGIN_FAILED, FAIL_NOTICE % describe_error(err))
    elif isinstance(err, ex.RateLimitingError):
        rt.backoff_until = time.time() + RATE_LIMIT_BACKOFF_SECS
        LOGGER.warning('Bluelink rate limit hit; pausing refreshes for %d seconds', RATE_LIMIT_BACKOFF_SECS)


def add_missing_defaults(ctl, params, ev, extra=None):
    '''Write the settings that are missing from the saved plugin configuration, all set to their off/default value.

    The command settings (all No) plus any `extra` defaults (the 0.1.6 location settings). Only ever adds keys: the
    saved values (credentials included) are sent back unchanged. Does nothing when nothing was saved yet (a fresh
    install gets them with the first save), or when nothing is missing. Returns True when a save was sent.
    '''
    if not isinstance(params, dict) or not params:
        return False
    wanted_defaults = default_command_params(ev)
    if extra:
        wanted_defaults.update(extra)
    missing = {k: v for k, v in wanted_defaults.items() if k not in params}
    if not missing:
        return False
    try:
        store = Custom(ctl.poly, 'customparams')
        store.load(dict(params))
        store.update(missing)           # saves the merged settings through PG3
    except Exception as err:  # noqa
        LOGGER.warning('Could not add the new settings to the plugin configuration: %s', describe_error(err))
        return False
    LOGGER.info('Added settings (all off) to the plugin configuration: %s', ', '.join(sorted(missing)))
    return True


def publish_profile(ctl, rt=None):
    '''Send IoX the vehicle nodedef trimmed to the enabled commands and the enabled optional location properties
    (profile.json keeps the full list).

    Waits for PG3's answer, so call it from a worker thread, never from an event handler. Skips the send when
    the command list and the property list are the same as the ones already published. Returns True when it
    sent one.
    '''
    rt = rt or get_rt(ctl)
    ids = enabled_command_ids(rt.cmd_wanted, rt.any_ev)
    props = bll.extra_ids(rt.loc.cfg)
    with rt.profile_lock:
        if rt.profile_sent == ids and rt.props_sent == props:
            return False
        full = load_vehicle_nodedef()
        if full is None:
            return False
        try:
            ctl.poly.updateJsonProfile({'nodedefs': [trim_nodedef(full, ids, props)]}, {'waitResponse': True})
        except Exception as err:  # noqa
            LOGGER.warning('Could not update the command list in IoX: %s', describe_error(err))
            return False
        rt.profile_sent = list(ids)
        rt.props_sent = list(props)
    LOGGER.info('Commands offered in IoX: %s', ', '.join(ids))
    LOGGER.info('Optional location properties offered in IoX: %s', ', '.join(props) or 'none')
    return True


def ensure_profile(ctl, rt=None):
    '''True when IoX has the vehicle nodedef for the current settings (already, or just sent), False when sending failed.'''
    rt = rt or get_rt(ctl)
    publish_profile(ctl, rt)
    return (rt.profile_sent == enabled_command_ids(rt.cmd_wanted, rt.any_ev)
            and rt.props_sent == bll.extra_ids(rt.loc.cfg))


def sync_vehicles(ctl, rt):
    mgr = rt.mgr
    if mgr is None:
        return 0
    live = [(vid, veh) for vid, veh in list(mgr.vehicles.items()) if getattr(veh, 'enabled', True) is not False]
    if any(is_ev(veh) for _vid, veh in live) and not rt.any_ev:
        rt.any_ev = True
        LOGGER.info('Bluelink found an electric vehicle: Start Charge and Stop Charge can now be switched on')
        add_missing_defaults(ctl, rt.params, True, bll.default_location_params())
    # The command list goes out before any vehicle node is added, so IoX never sees commands that are switched off.
    publish_profile(ctl, rt)
    count = 0
    for vid, veh in live:
        ident = str(getattr(veh, 'VIN', None) or vid)
        addr = ctl.poly.getValidAddress('bl' + hashlib.sha1(ident.encode()).hexdigest()[:10])
        label = getattr(veh, 'name', None) or ' '.join(
            str(x) for x in (getattr(veh, 'year', None), getattr(veh, 'model', None)) if x) or 'Hyundai'
        name = ctl.poly.getValidName(str(label))
        if vid not in rt.nodes:
            node = BluelinkVehicle(ctl.poly, ctl.address, addr, name, ctl=ctl, vehicle_id=vid, ev=is_ev(veh))
            try:
                bll.prepare_node(ctl, node, rt.loc.cfg)     # 0.1.8: street address / places properties, if on
            except Exception:  # noqa
                LOGGER.exception('Could not add the location properties to %s', name)
            ctl.poly.addNode(node)
            rt.nodes[vid] = node
        count += 1
    try:
        bll.sync_extras(ctl, rt)        # 0.1.8: keep the optional properties in step with the settings
    except Exception:  # noqa
        LOGGER.exception('Could not set up the location properties')
    return count


def connect(ctl, rt):
    '''Create a VehicleManager and log in. Returns True when logged in. Never retries by itself.'''
    creds = rt.creds
    if not creds_complete(creds):
        set_login_state(ctl, rt, LOGIN_NONE, CONFIG_NOTICE)
        return False
    ex = lib_exceptions()
    with rt.lock:
        mgr = None
        try:
            mgr = build_manager(creds)
            result = mgr.login()
        except ex.AuthenticationOTPRequired:
            rt.mgr = mgr
            set_login_state(ctl, rt, LOGIN_OTP, OTP_NOTICE)
            return False
        except Exception as err:  # noqa
            if is_transient(err):
                LOGGER.warning('Bluelink unreachable during login: %s', describe_error(err))
                set_login_state(ctl, rt, LOGIN_NONE,
                                'Could not reach Bluelink (%s). Will retry at the next poll.' % describe_error(err))
            else:
                LOGGER.error('Bluelink login rejected: %s', describe_error(err))
                set_login_state(ctl, rt, LOGIN_FAILED, FAIL_NOTICE % describe_error(err))
            return False
        if result is True:
            rt.mgr = mgr
        elif result:
            rt.mgr = mgr
            set_login_state(ctl, rt, LOGIN_OTP, OTP_NOTICE)
            return False
        else:
            set_login_state(ctl, rt, LOGIN_FAILED, FAIL_NOTICE % 'no token returned')
            return False
    set_login_state(ctl, rt, LOGIN_OK)
    LOGGER.info('Bluelink login ok, %d vehicle(s)', sync_vehicles(ctl, rt))
    return True


def push_values(ctl, rt):
    mgr = rt.mgr
    if mgr is None:
        return
    for vid, node in list(rt.nodes.items()):
        veh = mgr.vehicles.get(vid)
        if veh is None:
            continue
        try:
            node.apply_vehicle(veh)
        except Exception:  # noqa
            LOGGER.exception('could not publish values for %s', node.name)
        try:
            bll.update_from_vehicle(ctl, rt, vid, veh)      # 0.1.8: place / street address, when switched on
        except Exception:  # noqa
            LOGGER.exception('could not update the location values for %s', node.name)


def refresh(ctl, force=False, vehicle_id=None, override_block=False):
    '''Cached read (cheap) or forced read (wakes the car, always makes a location request).

    Returns True when it ran. A forced read is skipped during the daily-limit pause unless
    override_block is set (a manual Force Refresh From Car).
    '''
    rt = _rt(ctl)
    if rt is None or rt.mgr is None or rt.login_state != LOGIN_OK:
        return False
    if time.time() < rt.backoff_until:
        LOGGER.warning('Bluelink refresh skipped: rate-limit back-off in effect')
        return False
    if force and not override_block and forced_blocked(rt):
        LOGGER.info('Bluelink forced refresh skipped: daily request limit pause in effect')
        return False
    started = time.time()
    try:
        with rt.lock:
            rt.mgr.check_and_refresh_token()
            for vid in ([vehicle_id] if vehicle_id else list(rt.mgr.vehicles)):
                if force:
                    with read_timeout(rt.mgr, FORCED_READ_TIMEOUT_SECS):
                        rt.mgr.force_refresh_vehicle_state(vid)
                else:
                    rt.mgr.update_vehicle_with_cached_state(vid)
            rt.last_refresh = time.time()
    except Exception as err:  # noqa
        handle_error(ctl, rt, err, 'forced refresh' if force else 'cached refresh')
        return False
    if force:
        rt.last_forced = started
        if rt.forced_block_until:
            LOGGER.info('Bluelink forced refresh worked; daily request limit pause lifted')
            rt.forced_block_until = 0.0
        clear_notice(ctl, 'limit')
    push_values(ctl, rt)
    return True


def _guarded(rt, fn, wait=False):
    '''Run fn on a worker thread, one refresh at a time (forced refreshes wait their turn).'''
    def run():
        got = rt.busy.acquire(timeout=FORCED_WAIT_SECS) if wait else rt.busy.acquire(blocking=False)
        if not got:
            LOGGER.info('A Bluelink refresh is already running; skipping')
            return
        try:
            fn()
        except Exception:  # noqa
            LOGGER.exception('Bluelink refresh crashed')
        finally:
            rt.busy.release()
    _background(run, name='bl-refresh')


def wait_for_action(rt, vid, action_id):
    deadline = time.time() + ACTION_TIMEOUT_SECS
    while time.time() < deadline and not rt.stopping:
        time.sleep(ACTION_POLL_SECS)
        try:
            with rt.lock:
                status = rt.mgr.check_action_status(vid, action_id, synchronous=False)
        except Exception as err:  # noqa
            LOGGER.warning('Bluelink action status check failed: %s', describe_error(err))
            continue
        name = str(getattr(status, 'name', status)).upper()
        if name in ('SUCCESS', 'FAILED', 'TIMEOUT'):
            return name
    return 'TIMEOUT'


def _after_success(ctl, rt, node, vid, label, expected):
    '''A command Hyundai confirmed: show its known result, then do ONE cached read (never a forced refresh).

    The expected value stays even when Hyundai's cached copy has not caught up yet; the disagreement is
    logged so the real lag can be measured. The next scheduled cached read replaces it with whatever
    Hyundai holds.
    '''
    for drv, val in expected.items():
        node.setDriver(drv, val)
    ran = refresh(ctl, force=False, vehicle_id=vid)
    if not ran:
        if expected:
            LOGGER.info('%s: %s confirmed; the cached read did not run, keeping the expected values', node.name, label)
        return
    veh = rt.mgr.vehicles.get(vid) if rt.mgr is not None else None
    seen = vehicle_driver_values(veh) if veh is not None else {}
    for drv, val in expected.items():
        got = seen.get(drv)
        if got is not None and got[0] == val:
            LOGGER.info('%s: %s confirmed and the Hyundai cache agrees (%s=%s)', node.name, label, drv, val)
        else:
            LOGGER.warning('%s: %s confirmed but the Hyundai cache shows %s=%s, expected %s; keeping the expected '
                           'value until the next cached read', node.name, label, drv,
                           None if got is None else got[0], val)
            node.setDriver(drv, val)


def _action_worker(ctl, node, label, fn, expected=None):
    rt = _rt(ctl)
    if rt is None or rt.mgr is None or rt.login_state != LOGIN_OK:
        LOGGER.error('%s: %s ignored, not logged in to Bluelink', node.name, label)
        node.set_cmd_result(CMD_FAILED)
        return
    node.set_cmd_result(CMD_PENDING)
    vid = node.vehicle_id
    try:
        with rt.lock:
            rt.mgr.check_and_refresh_token()
            action_id = fn(rt.mgr, vid)
    except Exception as err:  # noqa
        handle_error(ctl, rt, err, label)
        node.set_cmd_result(CMD_FAILED)
        return
    LOGGER.info('%s: %s sent (tracking id %s)', node.name, label, action_id)
    if not action_id:
        node.set_cmd_result(CMD_UNKNOWN)
        return
    final = wait_for_action(rt, vid, action_id)
    node.set_cmd_result(CMD_CODES.get(final, CMD_UNKNOWN))
    LOGGER.info('%s: %s finished: %s', node.name, label, final)
    if final == 'SUCCESS':
        _after_success(ctl, rt, node, vid, label, expected or {})


# --------------------------------------------------------------------------
# entry points used by the Controller overrides
# --------------------------------------------------------------------------
def apply_params(ctl, params):
    rt = get_rt(ctl)
    params = params if isinstance(params, dict) else {}
    rt.otp_code = str(params.get('otp_code') or '').strip()
    rt.params = dict(params)
    # Optional commands (0.1.5): remember which are switched on, warn once about values that are not Yes/No,
    # add any missing settings (all No) to the saved configuration, then tell IoX which commands to show.
    wanted, bad = parse_command_settings(params)
    for key, value in bad:
        if (key, value) not in rt.cmd_warned:
            rt.cmd_warned.add((key, value))
            LOGGER.warning('Bluelink setting %s is "%s", which is not Yes or No; treating it as No', key, value)
    rt.cmd_wanted = wanted
    # Street address / named places: off by default. Parse them BEFORE the profile is published, so the published
    # vehicle nodedef already lists the right optional properties. A changed setting adds or removes them.
    cfg, problems = bll.parse_location_settings(params)
    for key, value, why in problems:
        if (key, value) not in rt.cmd_warned:
            rt.cmd_warned.add((key, value))
            LOGGER.warning('Bluelink setting %s is "%s": %s', key, value, why)
    changed = cfg != rt.loc.cfg
    rt.loc.cfg = cfg
    add_missing_defaults(ctl, params, rt.any_ev, bll.default_location_params())
    _background(publish_profile, ctl, name='bl-profile')
    if changed:
        _background(bll.apply_settings, ctl, rt, name='bl-loc')
    creds = parse_credentials(params)
    if creds == rt.creds:
        return
    rt.creds = creds
    rt.mgr = None
    rt.login_state = LOGIN_NONE
    if creds_complete(creds):
        clear_notice(ctl, 'login')
        bootstrap_async(ctl)
    else:
        set_notice(ctl, 'login', CONFIG_NOTICE)


def bootstrap_async(ctl):
    _background(_bootstrap, ctl, False, name='bl-boot')


def _bootstrap(ctl, force=False):
    rt = get_rt(ctl)
    ok = False
    with rt.boot_lock:
        if rt.stopping:
            return
        if rt.login_state == LOGIN_OK and rt.mgr is not None:
            return
        if not force and rt.login_state in (LOGIN_FAILED, LOGIN_OTP):
            return
        try:
            ok = connect(ctl, rt)
        except Exception as err:  # noqa
            LOGGER.exception('Bluelink start-up failed')
            set_notice(ctl, 'sdk', 'The Bluelink library could not be used: %s' % describe_error(err))
    if ok:
        refresh(ctl, force=False)


def trigger_discovery(ctl):
    _background(_discover, ctl, name='bl-discover')


def _discover(ctl):
    rt = get_rt(ctl)
    ok = False
    with rt.boot_lock:
        if rt.mgr is not None and rt.login_state == LOGIN_OK:
            sync_vehicles(ctl, rt)
            ok = True
        elif rt.login_state == LOGIN_OTP:
            LOGGER.info('Bluelink is waiting for a one-time passcode; use Send OTP Code / Verify OTP Code')
        else:
            try:
                ok = connect(ctl, rt)
            except Exception as err:  # noqa
                LOGGER.exception('Bluelink discovery failed')
                set_notice(ctl, 'sdk', 'The Bluelink library could not be used: %s' % describe_error(err))
    if ok:
        refresh(ctl, force=False)


def _reconnect_if_needed(ctl, rt):
    if rt.login_state == LOGIN_NONE and creds_complete(rt.creds):
        bootstrap_async(ctl)


def poll_cached(ctl):
    '''shortPoll: read Hyundai's cached values (does not wake the car).'''
    rt = _rt(ctl)
    if rt is None or rt.stopping:
        return
    if rt.mgr is None:
        _reconnect_if_needed(ctl, rt)
        return
    if rt.login_state != LOGIN_OK or time.time() - rt.last_refresh < MIN_REFRESH_GAP_SECS:
        return
    _guarded(rt, lambda: refresh(ctl, force=False))


def poll_forced(ctl):
    '''longPoll: ask the car for fresh data. The long poll value IS the schedule; the only guards are the
    daily-limit pause and the 30 minute floor (a scheduled forced refresh is skipped if one succeeded
    less than MIN_FORCED_GAP_SECS ago).'''
    rt = _rt(ctl)
    if rt is None or rt.stopping:
        return
    if rt.mgr is None:
        _reconnect_if_needed(ctl, rt)
        return
    if rt.login_state != LOGIN_OK:
        return
    if forced_blocked(rt):
        LOGGER.info('Bluelink forced refresh skipped: daily request limit pause in effect')
        return
    if forced_too_soon(rt):
        LOGGER.info('Bluelink scheduled forced refresh skipped: the last one succeeded less than %d minutes ago',
                    MIN_FORCED_GAP_SECS // 60)
        return
    _guarded(rt, lambda: refresh(ctl, force=True), wait=True)


def command_refresh(ctl, force):
    rt = _rt(ctl)
    if rt is not None:
        _guarded(rt, lambda: refresh(ctl, force=force, override_block=force), wait=force)


def command_send_otp(ctl, command):
    rt = _rt(ctl)
    if rt is None or rt.mgr is None or rt.login_state != LOGIN_OTP:
        LOGGER.warning('Send OTP ignored: Bluelink has not asked for a one-time passcode')
        return
    method = to_number(command_params(command).get(''))
    _background(_send_otp, ctl, rt, method == 1, name='bl-otp')


def _send_otp(ctl, rt, by_text):
    try:
        ensure_lib()
        from hyundai_kia_connect_api.const import OTP_NOTIFY_TYPE
        kind = OTP_NOTIFY_TYPE.SMS if by_text else OTP_NOTIFY_TYPE.EMAIL
        with rt.lock:
            rt.mgr.send_otp(kind)
        LOGGER.info('Bluelink one-time passcode requested by %s', kind.name)
    except NotImplementedError:
        set_notice(ctl, 'login', 'This Bluelink region does not support one-time passcodes in the installed library.')
    except Exception as err:  # noqa
        handle_error(ctl, rt, err, 'send OTP')


def command_verify_otp(ctl):
    rt = _rt(ctl)
    if rt is None or rt.mgr is None or rt.login_state != LOGIN_OTP:
        LOGGER.warning('Verify OTP ignored: Bluelink has not asked for a one-time passcode')
        return
    if not rt.otp_code:
        set_notice(ctl, 'login', 'Type the one-time passcode into the otp_code setting and save, then run Verify OTP Code.')
        return
    _background(_verify_otp, ctl, rt, name='bl-otp')


def _verify_otp(ctl, rt):
    try:
        with rt.lock:
            rt.mgr.verify_otp_and_complete_login(rt.otp_code)
    except Exception as err:  # noqa
        handle_error(ctl, rt, err, 'verify OTP')
        return
    set_login_state(ctl, rt, LOGIN_OK)
    sync_vehicles(ctl, rt)
    refresh(ctl, force=False)


def stop_runtime(ctl):
    rt = _rt(ctl)
    if rt is not None:
        rt.stopping = True
