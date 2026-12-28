import datetime
import flask
import json
import logging
import re
import sqlite3
import threading


LOG = logging.getLogger('api')
CONTROLLER = None
app = flask.Flask('nx584')


def show_zone(zone):
    return {
        'number': zone.number,
        'name': zone.name,
        'state': zone.state,
        'bypassed': zone.bypassed,
        'condition_flags': zone.condition_flags,
        'type_flags': zone.type_flags,
    }


def show_partition(partition, last_alarm=None):
    return {
        'number': partition.number,
        'condition_flags': partition.condition_flags,
        'armed': 'Armed' in partition.condition_flags,
        'last_user': partition.last_user,
        'last_alarm': last_alarm,
    }


def show_user(user):
    if all([x > 9 for x in user.pin]):
        pin = None
    else:
        pin = ''.join([str(c) if c < 10 else '' for c in user.pin])
    return {
        'number': user.number,
        'pin': pin,
        'authority_flags': user.authority_flags,
        'authorized_partitions': user.authorized_partitions,
    }


@app.route('/zones')
def index_zones():
    try:
        result = json.dumps({
            'zones': [show_zone(zone) for zone in CONTROLLER.zones.values()]})
        return flask.Response(result,
                              mimetype='application/json')
    except Exception as e:
        LOG.exception('Failed to index zones')


@app.route('/partitions')
def index_partitions():
    return flask.jsonify(partitions=[
        show_partition(CONTROLLER.partitions[n], CONTROLLER.last_alarms.get(n))
        for n in sorted(CONTROLLER.partitions)])


@app.route('/system')
def index_system():
    if not CONTROLLER.system_current:
        return flask.jsonify(error='system_status_pending'), 503
    system = CONTROLLER.system
    return flask.jsonify(panel_id=system.panel_id, status_flags=system.status_flags)


@app.route('/command', methods=['GET', 'POST'])
def command():
    args = flask.request.args
    if any(len(args.getlist(k)) != 1 for k in args):
        return flask.jsonify(error='Repeated command parameter'), 400
    number = args.get('partition', '1')
    if not re.fullmatch('[1-8]', number):
        return flask.jsonify(error='Expected a single partition from 1 to 8'), 400
    partition = int(number)
    if args.get('cmd') == 'arm':
        if args.get('type') == 'stay':
            CONTROLLER.arm_stay(partition)
        elif args.get('type') == 'exit':
            CONTROLLER.arm_exit(partition)
        elif args.get('type', 'auto') == 'auto':
            CONTROLLER.arm_auto(partition)
        else:
            return flask.jsonify(error='Invalid arm type'), 400
    elif args.get('cmd') == 'disarm':
        pin = flask.request.headers.get('Master-Pin')
        if 'master_pin' in args:
            if pin is not None or flask.request.method != 'GET':
                return flask.jsonify(error='Invalid PIN source'), 400
            pin = args['master_pin']
        if not re.fullmatch('[0-9]{4}([0-9]{2})?', pin or ''):
            return flask.jsonify(error='Invalid PIN format'), 400
        CONTROLLER.disarm(pin, partition)
    else:
        return flask.jsonify(error='Unknown command'), 400
    return flask.Response()


@app.route('/zones/<int:zone>', methods=['PUT'])
def put_zone(zone):
    zone = CONTROLLER.zones.get(zone)
    if not zone:
        flask.abort(404)
    zonedata = flask.request.json
    if 'bypassed' in zonedata:
        want_bypass = zonedata['bypassed']
        if want_bypass == zone.bypassed:
            flask.abort(409)
        CONTROLLER.zone_bypass_toggle(zone.number)
    result = json.dumps(show_zone(zone))
    return flask.Response(result,
                          mimetype='application/json')


@app.route('/users/<int:user>')
def get_user(user):
    args = flask.request.args
    master_pin = flask.request.headers.get('Master-Pin')
    if not master_pin:
        return 'Master PIN required', 403
    if user not in CONTROLLER.users:
        if 'retry' not in args:
            CONTROLLER.get_user_info(master_pin, user)
            return '', 202
        else:
            return 'Not Found', 404

    user = CONTROLLER.users[user]
    result = json.dumps(show_user(user))
    return flask.Response(result,
                          mimetype='application/json')


@app.route('/users/<int:user>', methods=['PUT'])
def put_user(user):
    if user == 1:
        return 'I refuse to let you break your master user', 403
    master_pin = flask.request.headers.get('Master-Pin')
    if not master_pin:
        return 'Master PIN required', 403
    if user not in CONTROLLER.users:
        CONTROLLER.get_user_info(master_pin, user)
        return '', 204

    user = CONTROLLER.users[user]
    if 'master' in ''.join(user.authority_flags).lower():
        return 'I refuse to let you break a master user', 403

    userdata = flask.request.json
    changed = []
    if 'pin' in userdata:
        pin = userdata['pin']
        changed.append('pin')
        if pin is None:
            user.pin = [15] * 6
        elif len(pin) == 4:
            user.pin = [int(i) for i in pin] + [15, 15]
        elif len(pin) == 6:
            user.pin = [int(i) for i in pin]
        else:
            return 'Invalid PIN format', 400

    if changed:
        CONTROLLER.set_user_info(master_pin, user, changed)

    return flask.Response(json.dumps(show_user(user)),
                          mimetype='application/json')


@app.route('/events')
def get_events():
    args = flask.request.args
    index = args.get('index', '0')
    timeout = args.get('timeout', '10')
    if (any(k not in ('index', 'timeout') or len(args.getlist(k)) != 1
            for k in args) or not re.fullmatch('[0-9]{1,19}', index)
            or not re.fullmatch('[0-9]{1,19}', timeout)
            or int(timeout) > threading.TIMEOUT_MAX):
        return flask.jsonify(error='Invalid event cursor or timeout'), 400
    index, timeout = int(index), int(timeout)
    queue = CONTROLLER.event_queue
    generation = flask.request.cookies.get('nx584_events')
    index, events = queue.poll(index, timeout, generation)
    if events:
        events = [event.payload for event in events]
    response = flask.jsonify(events=events, index=index)
    response.cache_control.no_store = True
    # A requests.Session keeps this across reconnects, even if the new
    # queue has already reached the old index. No per-client server state.
    if generation != queue.generation:
        response.set_cookie('nx584_events', queue.generation,
                            path='/events', httponly=True)
    return response


def _log_parameters(args, latest):
    allowed = {'from', 'to', 'event_type'}
    if not latest:
        allowed.update(('limit', 'after_id', 'before_id'))
    for key in args:
        if key not in allowed or len(args.getlist(key)) != 1:
            raise ValueError('Unknown or repeated query parameter')
    if 'after_id' in args and 'before_id' in args:
        raise ValueError('Use only one of after_id and before_id')

    params = {'limit': 1 if latest else 100}
    for key, minimum, maximum in (
            ('limit', 1, 1000), ('after_id', 0, 2**63 - 1),
            ('before_id', 1, 2**63 - 1), ('event_type', 0, 127)):
        if key in args:
            value = args[key]
            if (not re.fullmatch('[0-9]{1,19}', value) or
                    not minimum <= int(value) <= maximum):
                raise ValueError('%s must be an integer from %d to %d' %
                                 (key, minimum, maximum))
            params[key] = int(value)

    for key, name in (('from', 'start'), ('to', 'end')):
        if key in args:
            value = args[key]
            try:
                if not re.fullmatch(
                        r'[0-9]{4}-[0-9]{2}-[0-9]{2}(T[0-9]{2}:[0-9]{2}(:[0-9]{2})?)?',
                        value):
                    raise ValueError
                params[name] = datetime.datetime.fromisoformat(value).isoformat()
            except ValueError:
                raise ValueError('%s must be a local panel date or datetime' % key)
    if 'start' in params and 'end' in params and params['start'] >= params['end']:
        raise ValueError('from must be earlier than to')
    return params


@app.route('/logs', defaults={'latest': False})
@app.route('/logs/latest', defaults={'latest': True})
def get_logs(latest):
    try:
        params = _log_parameters(flask.request.args, latest)
    except ValueError as exc:
        return flask.jsonify(error='invalid_query', message=str(exc)), 400
    store = CONTROLLER.event_log
    if store is None:
        return flask.jsonify(error='event_log_disabled'), 503
    try:
        records, has_more = store.read(**params)
    except (sqlite3.Error, OSError, ValueError, OverflowError) as exc:
        LOG.warning('Cannot read panel history: %s', exc,
                    extra={'error_description': 'Cannot read panel history'})
        return flask.jsonify(error='event_log_unavailable'), 503
    if latest:
        return flask.jsonify(records[0] if records else None)
    last_id = params.get('after_id', params.get('before_id'))
    if records:
        last_id = records[-1]['id']
    return flask.jsonify(logs=records, last_id=last_id, has_more=has_more)


@app.route('/version')
def get_version():
    return flask.Response(json.dumps(
        {'version': '1.3',
         'last_active': int(CONTROLLER.last_active)}),
                          mimetype='application/json')
