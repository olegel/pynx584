import threading
import unittest
from unittest import mock

from werkzeug.serving import make_server

from nx584 import api, client, main


class TestClient(unittest.TestCase):
    def setUp(self):
        sessions = mock.patch.object(client.requests, 'Session')
        self.session = sessions.start().return_value
        self.addCleanup(sessions.stop)
        self.reader = client.Client('http://panel.invalid', timeout=10)

    def test_long_poll_includes_server_wait(self):
        self.reader.get_events()
        self.assertEqual(70, self.session.get.call_args.kwargs['timeout'])
        self.reader.get_events(timeout=0)
        self.assertEqual(10, self.session.get.call_args.kwargs['timeout'])
        client.Client('http://panel.invalid').get_events()
        self.assertIsNone(self.session.get.call_args.kwargs['timeout'])

    def test_system_status_and_timeouts(self):
        reply = self.session.get.return_value
        for status in (404, 503):
            reply.status_code = status
            self.assertIsNone(self.reader.get_system())
        reply.status_code = 200
        reply.json.return_value = {'panel_id': 42, 'status_flags': ['AC fail']}
        self.assertEqual(reply.json.return_value, self.reader.get_system())
        self.session.get.assert_called_with('http://panel.invalid/system',
                                            timeout=10)
        self.reader.arm('stay', 3)
        self.assertEqual(10, self.session.get.call_args.kwargs['timeout'])
        self.reader.set_bypass(1, True)
        self.assertEqual(10, self.session.put.call_args.kwargs['timeout'])

    @mock.patch.object(client, 'time')
    def test_user_lookup_has_a_deadline(self, clock):
        clock.monotonic.side_effect = [0, 0, 1, 28, 29, 30]
        self.session.get.side_effect = [mock.Mock(status_code=202),
                                        mock.Mock(status_code=404)]
        self.assertIsNone(self.reader.get_user('123456', 3))
        first, retry = self.session.get.call_args_list
        self.assertEqual({}, first.kwargs['params'])
        self.assertEqual({'retry': 'yes'}, retry.kwargs['params'])
        self.assertEqual(2, retry.kwargs['timeout'])

    def test_disarm_does_not_fall_back_to_query_string(self):
        self.session.post.return_value.status_code = 405
        self.assertFalse(self.reader.disarm('123456', 2))
        self.session.post.assert_called_once_with(
            'http://panel.invalid/command', params={'cmd': 'disarm', 'partition': 2},
            headers={'Master-Pin': '123456'}, timeout=10, allow_redirects=False)
        self.session.get.assert_not_called()


class TestCommandTransport(unittest.TestCase):
    @mock.patch.object(api, 'CONTROLLER')
    def test_new_and_legacy_requests_hide_pin_in_server_access_log(self, ctrl):
        server = make_server('127.0.0.1', 0, api.app,
                             request_handler=main.RequestHandler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        url = 'http://127.0.0.1:%i' % server.server_port
        reader = client.Client(url, timeout=2)
        reader._session.trust_env = False
        self.addCleanup(reader._session.close)
        with self.assertLogs('werkzeug', 'INFO') as logs:
            self.assertTrue(reader.disarm('123456', 2))
            legacy = reader._session.get(url + '/command?cmd=disarm&master_pin=654321',
                                         timeout=2)
            self.assertEqual(200, legacy.status_code)
        self.assertEqual([mock.call('123456', 2), mock.call('654321', 1)],
                         ctrl.disarm.call_args_list)
        self.assertIn('GET /command', str(logs.output))
        self.assertIn('POST /command', str(logs.output))
        self.assertNotIn('123456', str(logs.output))
        self.assertNotIn('654321', str(logs.output))
