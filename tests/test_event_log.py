import datetime
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from nx584 import api, controller, model


class TestPanelHistory(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / 'nx584.conf'
        self.db = self.root / 'nx584-events.db'
        self.client = api.app.test_client()
        self.addCleanup(setattr, api, 'CONTROLLER', api.CONTROLLER)

    def start(self, options=''):
        self.config.write_text('[config]\n' + options)
        with mock.patch('stevedore.extension.ExtensionManager'):
            self.ctrl = controller.NXController('fakeport', str(self.config))
        api.CONTROLLER = self.ctrl

    def receive(self, code=119, number=45, target=0, day=2):
        frame = controller.NXFrame()
        frame.data = [number, 100, code, target, 1, 1, day, 15, 12]
        self.ctrl.process_msg_10(frame)

    def get(self, url, status=200):
        response = self.client.get(url)
        self.assertEqual(status, response.status_code, response.data)
        self.assertTrue(response.is_json)
        return response.get_json()

    def test_create_and_reopen(self):
        self.start()
        self.assertTrue(self.db.is_file())
        self.assertEqual({'logs': [], 'last_id': None, 'has_more': False},
                         self.get('/logs'))
        self.assertIsNone(self.get('/logs/latest'))
        self.receive()
        record = self.get('/logs/latest')
        received = datetime.datetime.fromisoformat(record['received_at'])
        self.assertIsNotNone(received.utcoffset())
        self.assertEqual(record, {
            'id': 1, 'timestamp': '%d-01-02T15:12:00' % received.year,
            'received_at': received.isoformat(), 'event': 'Time set',
            'event_type': 119, 'number': 45, 'partition_number': 1,
            'zone_user_device': None, 'reportable': False,
        })
        self.start('event_log_db = nx584-events.db')
        self.assertEqual(record, self.get('/logs/latest'))
        self.receive(0x80 | 40, 46, 1)
        latest = self.get('/logs/latest')
        self.assertEqual(2, latest['id'])
        self.assertEqual('User 2 Opening', latest['event'])
        self.assertEqual(40, latest['event_type'])
        self.assertEqual(2, latest['zone_user_device'])
        self.assertIs(latest['reportable'], True)

    def test_repeated_events_and_panel_number_wrap(self):
        self.start()
        for number in [99, 0, 0, 1]:
            self.receive(2, number, 4)
        rows = self.get('/logs?after_id=0')['logs']
        self.assertEqual([99, 0, 0, 1], [r['number'] for r in rows])
        self.assertEqual([1, 2, 3, 4], [r['id'] for r in rows])
        self.assertEqual({'Zone 5 Bypass'}, {r['event'] for r in rows})
        self.assertEqual(1, len({r['timestamp'] for r in rows}))

    def test_pagination_with_new_arrivals(self):
        self.start()
        for number in range(5):
            self.receive(number=number)
        page = self.get('/logs?limit=2')
        self.assertEqual([5, 4], [r['id'] for r in page['logs']])
        self.assertEqual(4, page['last_id'])
        self.assertTrue(page['has_more'])
        older = self.get('/logs?before_id=4&limit=3')
        self.assertEqual([3, 2, 1], [r['id'] for r in older['logs']])
        self.assertFalse(older['has_more'])
        self.assertEqual(1, self.get('/logs?before_id=1')['last_id'])
        first = self.get('/logs?after_id=1&limit=2')
        self.assertEqual([2, 3], [r['id'] for r in first['logs']])
        self.assertTrue(first['has_more'])
        self.receive(number=5)
        rest = self.get('/logs?after_id=%d' % first['last_id'])
        self.assertEqual([4, 5, 6], [r['id'] for r in rest['logs']])
        self.assertFalse(rest['has_more'])
        self.assertEqual({'logs': [], 'last_id': 6, 'has_more': False},
                         self.get('/logs?after_id=6'))

    def test_default_limit_independent_of_live_queue(self):
        self.start()
        for number in range(101):
            self.receive(number=number % 100)
        page = self.get('/logs')
        self.assertEqual(100, len(page['logs']))
        self.assertTrue(page['has_more'])
        self.assertEqual(2, page['last_id'])
        self.assertEqual(101, len(self.get('/logs?limit=101')['logs']))
        self.assertEqual(100, len(self.get('/events?timeout=0')['events']))

    def test_filters(self):
        self.start()
        self.receive(41, target=1, day=1)
        self.receive(41, target=1, day=2)
        self.receive(0, target=4, day=2)
        self.receive(41, target=1, day=3)
        year = datetime.datetime.now().year
        query = 'from=%d-01-02T15:12&to=%d-01-03&event_type=41' % (year, year)
        page = self.get('/logs?after_id=0&limit=1&' + query)
        self.assertEqual([2], [r['id'] for r in page['logs']])
        self.assertFalse(page['has_more'])
        self.assertEqual('User 2 Closing', page['logs'][0]['event'])
        self.assertEqual(page['logs'][0], self.get('/logs/latest?' + query))
        self.assertEqual(3, self.get('/logs/latest?event_type=0')['id'])
        self.assertIsNone(self.get('/logs/latest?event_type=119'))

    def test_invalid_queries(self):
        self.start()
        for query in ('limit=0', 'limit=1001', 'limit=1&limit=2', 'other=2',
                      'before_id=0', 'after_id=-1', 'after_id=1&before_id=2',
                      'after_id=9223372036854775808', 'event_type=128',
                      'event_type=1%20OR%201', 'from=2026-02-29',
                      'from=2026-01-01&to=2025-01-01', 'to=2025-01-01T04:30Z'):
            with self.subTest(query=query):
                result = self.get('/logs?' + query, 400)
                self.assertEqual('invalid_query', result['error'])
        self.get('/logs/latest?limit=2', 400)
        self.assertEqual(405, self.client.delete('/logs').status_code)

    def test_retention_uses_receipt_time_and_never_reuses_ids(self):
        self.start('event_log_retention_days = 0')
        event = model.LogEvent()
        event.timestamp = datetime.datetime(2001, 1, 1)
        event.reportable = False
        now = datetime.datetime.now(datetime.timezone.utc)
        old = now - datetime.timedelta(days=3)
        self.ctrl.event_log.append(event, old)
        self.assertEqual(1, self.get('/logs/latest')['id'])
        self.start('event_log_retention_days = 2')
        self.assertIsNone(self.get('/logs/latest'))
        self.ctrl.event_log.append(event, now)
        self.assertEqual(2, self.get('/logs/latest')['id'])
        self.ctrl.event_log.append(event, old)
        with closing(sqlite3.connect(self.db)) as db:
            ids = db.execute('SELECT id FROM panel_events').fetchall()
            self.assertEqual([(2,)], ids)

    def test_retention_while_idle(self):
        self.start('event_log_retention_days = 1')
        self.receive()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE panel_events SET received_at = ?",
                       ('2001-02-01T09:00:00+02:00',))
            db.commit()
            self.assertIsNone(self.get('/logs/latest'))
            with mock.patch('time.monotonic', return_value=1e12):
                self.ctrl.event_log.maintain()
            self.assertIsNone(db.execute('SELECT id FROM panel_events').fetchone())

    def test_disabled_then_reenabled_preserves_history(self):
        self.start()
        self.receive(number=7)
        self.start('event_log_enabled = false')
        self.receive(number=8)
        self.start('event_log_enabled = true')
        self.receive(number=9)
        rows = self.get('/logs?after_id=0')['logs']
        self.assertEqual([7, 9], [r['number'] for r in rows])

    def test_disabled(self):
        self.start('event_log_enabled = false')
        self.receive()
        self.assertFalse(self.db.exists())
        for url in ('/logs', '/logs/latest'):
            self.assertEqual('event_log_disabled', self.get(url, 503)['error'])
        self.assertEqual('Time set', self.get('/events')['events'][0]['event'])

    def test_unavailable_database_and_recovery(self):
        blocked = self.root / 'unavailable'
        blocked.mkdir()
        with self.assertLogs('event_log', 'ERROR'):
            self.start('event_log_db = %s' % blocked)
        self.receive()
        self.assertEqual('event_log_unavailable', self.get('/logs', 503)['error'])
        self.assertEqual(1, self.get('/events')['index'])
        self.assertEqual('1.3', self.get('/version')['version'])
        blocked.rmdir()
        with mock.patch('time.monotonic', return_value=1e12):
            self.ctrl.event_log.maintain()
        self.assertEqual('Time set', self.get('/logs/latest')['event'])

    def test_locked_writer_retries_in_order(self):
        self.start()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('BEGIN IMMEDIATE')
            with self.assertLogs('event_log', 'ERROR'):
                self.receive(number=10)
            self.receive(number=11)
            self.assertEqual(2, self.get('/events')['index'])
            self.get('/logs/latest', 503)
            db.rollback()
        with mock.patch('time.monotonic', return_value=1e12):
            self.ctrl.event_log.maintain()
        rows = self.get('/logs?after_id=0')['logs']
        self.assertEqual([10, 11], [r['number'] for r in rows])

    def test_read_failure_is_local_to_history(self):
        self.start()
        self.db.unlink()
        with self.assertLogs('api', 'WARNING'):
            self.get('/logs', 503)
        self.assertFalse(self.db.exists())
        self.assertEqual({'zones': []}, self.get('/zones'))

    def test_threaded_readers(self):
        self.start()
        self.receive()

        def latest():
            with api.app.test_client() as client:
                return client.get('/logs/latest').get_json()['id']

        with ThreadPoolExecutor(max_workers=4) as pool:
            readers = [pool.submit(latest) for _ in range(16)]
            self.receive()
            for result in readers:
                self.assertIn(result.result(), (1, 2))
        self.assertEqual(2, latest())

    def test_live_reset_does_not_reset_journal(self):
        self.start()
        self.receive()
        self.assertEqual(1, self.get('/events?timeout=0')['index'])
        self.start()
        self.receive(number=46)
        self.assertEqual({'events': None, 'index': 0},
                         self.get('/events?index=1&timeout=0'))
        self.assertEqual(1, self.get('/events?index=0&timeout=0')['index'])
        logs = self.get('/logs?after_id=1')['logs']
        self.assertEqual([(2, 46)], [(r['id'], r['number']) for r in logs])

    def test_live_api_and_non_journal_messages(self):
        self.start()
        frame = controller.NXFrame()
        frame.data = [0] * 8
        self.ctrl.process_msg_4(frame)
        self.ctrl.process_msg_6(frame)
        self.assertEqual([], self.get('/logs')['logs'])
        self.receive()
        live = self.get('/events?index=0&timeout=0')
        self.assertEqual(3, live['index'])
        self.assertEqual(['zone_status', 'partition', 'log'],
                         [r['type'] for r in live['events']])
        journal = self.get('/logs/latest')
        self.assertEqual({'type': 'log', 'event': 'Time set',
                          'event_name': 'Time set', 'event_code': 119,
                          'log_number': 45, 'reportable': False,
                          'partition': None, 'target': None, 'target_type': None,
                          'timestamp': journal['timestamp']}, live['events'][2])
        self.assertEqual({'events': None, 'index': 3},
                         self.get('/events?index=3&timeout=0'))
        self.assertEqual(1, journal['id'])
        self.assertEqual(1, self.get('/zones')['zones'][0]['number'])
        self.assertEqual(1, self.get('/partitions')['partitions'][0]['number'])
