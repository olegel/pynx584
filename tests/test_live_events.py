from concurrent.futures import ThreadPoolExecutor
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from werkzeug.serving import make_server

from nx584 import api, client, event_queue


def zone(opened):
    return {'type': 'zone_status', 'zone': 5, 'zone_state': opened,
            'zone_flags': []}


class TestLiveEvents(unittest.TestCase):
    def setUp(self):
        self.ctrl = SimpleNamespace(event_queue=event_queue.EventQueue(100))
        patcher = mock.patch.object(api, 'CONTROLLER', self.ctrl)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_future_index_without_cookie(self):
        for count in (0, 18, 123):
            with self.subTest(count=count):
                queue = self.ctrl.event_queue = event_queue.EventQueue(100)
                for i in range(count):
                    queue.push(i)
                http = api.app.test_client(use_cookies=False)
                with mock.patch.object(queue._condition, 'wait') as wait:
                    reply = http.get('/events?index=1773&timeout=60')
                start = max(0, count - 100)
                self.assertEqual({'index': start, 'events': None}, reply.get_json())
                wait.assert_not_called()
                if not count:
                    queue.push(0)
                reply = http.get('/events?index=%d&timeout=0' % start)
                end = max(count, 1)
                self.assertEqual({'index': end, 'events': list(range(start, end))},
                                 reply.get_json())

    def serve(self):
        # Exercise the actual requests.Session, including its cookie jar.
        server = make_server('127.0.0.1', 0, api.app)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,),
                                  daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return 'http://127.0.0.1:%d' % server.server_port

    def new_client(self, url):
        reader = client.Client(url)
        reader._session.trust_env = False
        self.addCleanup(reader._session.close)
        return reader

    def test_watcher_reconnect(self):
        reader = self.new_client(self.serve())
        self.ctrl.event_queue = event_queue.EventQueue(100, start=1772)
        self.ctrl.event_queue.push(zone(False))
        reader.get_events(timeout=0)
        self.assertEqual(1773, reader._last_event_index)

        self.ctrl.event_queue = event_queue.EventQueue(100)
        for i in range(18):
            self.ctrl.event_queue.push({'type': 'partition', 'number': i})
        # NX584Watcher discards the first successful call on reconnect.
        reader.get_events(timeout=0)
        self.assertEqual(0, reader._last_event_index)
        self.ctrl.event_queue.push(zone(True))
        events = reader.get_events(timeout=0)
        self.assertEqual([zone(True)],
                         [e for e in events if e['type'] == 'zone_status'])
        self.assertEqual(19, reader._last_event_index)
        self.ctrl.event_queue.push(zone(False))
        self.assertEqual([zone(False)], reader.get_events(timeout=0))
        self.assertIsNone(reader.get_events(timeout=0))
        self.assertEqual(20, reader._last_event_index)

    def test_empty_restart_then_long_poll(self):
        reader = self.new_client(self.serve())
        self.ctrl.event_queue.push(zone(False))
        reader.get_events(timeout=0)

        queue = self.ctrl.event_queue = event_queue.EventQueue(100)
        self.assertIsNone(reader.get_events(timeout=0))
        self.assertEqual(0, reader._last_event_index)

        # Coordinate on the actual wait, without sleeping or racing the push.
        waiting = threading.Event()
        original_wait = queue._condition.wait

        def wait(timeout):
            waiting.set()
            return original_wait(timeout)

        with mock.patch.object(queue._condition, 'wait', side_effect=wait), \
                ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(reader.get_events, timeout=3)
            self.assertTrue(waiting.wait(2))
            queue.push(zone(True))
            self.assertEqual([zone(True)], result.result(timeout=3))
        self.assertEqual(1, reader._last_event_index)
        self.assertIsNone(reader.get_events(timeout=0))

    def test_rapid_restarts_and_independent_clients(self):
        url = self.serve()
        first = self.new_client(url)
        second = self.new_client(url)
        self.ctrl.event_queue.push(zone(False))
        for reader in (first, second):
            self.assertEqual([zone(False)], reader.get_events(timeout=0))

        # Only one reader sees the short-lived empty process.
        self.ctrl.event_queue = event_queue.EventQueue(100)
        self.assertIsNone(first.get_events(timeout=0))
        self.assertEqual(0, first._last_event_index)
        self.ctrl.event_queue = event_queue.EventQueue(100)
        self.ctrl.event_queue.push(zone(True))
        # The new maximum has passed the first cursor and equals the second.
        for reader in (first, second):
            self.assertIsNone(reader.get_events(timeout=0))
            self.assertEqual(0, reader._last_event_index)
            self.assertEqual([zone(True)], reader.get_events(timeout=0))
            self.assertIsNone(reader.get_events(timeout=0))
            self.assertEqual(1, reader._last_event_index)

        # Another restart, this time with more events than the old cursor.
        self.ctrl.event_queue = event_queue.EventQueue(100)
        self.ctrl.event_queue.push(zone(False))
        self.ctrl.event_queue.push(zone(True))
        self.assertIsNone(first.get_events(timeout=0))
        self.assertEqual([zone(False), zone(True)], first.get_events(timeout=0))
        self.assertIsNone(first.get_events(timeout=0))
        self.assertEqual(2, first._last_event_index)

    def test_without_cookie_in_range_cursor_is_ordinary(self):
        http = api.app.test_client(use_cookies=False)
        queue = self.ctrl.event_queue
        queue.push(zone(False))
        queue.push(zone(True))
        with mock.patch.object(queue._condition, 'wait') as wait:
            reply = http.get('/events?index=2&timeout=60')
            self.assertEqual({'events': None, 'index': 2}, reply.get_json())
            wait.assert_called_once_with(60)
        reply = http.get('/events?index=1&timeout=0')
        self.assertEqual({'events': [zone(True)], 'index': 2}, reply.get_json())
