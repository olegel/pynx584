from pathlib import Path
import tempfile
import unittest
from unittest import mock

from nx584 import api, controller


class TestPanelStatus(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'config.ini'
        path.write_text('[config]\nstatus_retry_seconds = 5\n')
        clock = mock.patch.object(controller.time, 'monotonic', return_value=0)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        with mock.patch('stevedore.extension.ExtensionManager'):
            self.ctrl = controller.NXController('fakeport', str(path))
        current = mock.patch.object(api, 'CONTROLLER', self.ctrl)
        current.start()
        self.addCleanup(current.stop)
        self.http = api.app.test_client()

    def system(self, valid):
        self.ctrl.process_msg_8(mock.Mock(data=[42] + [0] * 8 + [valid]))

    def partition(self, number, armed=False):
        data = [number - 1, 0x40 if armed else 0] + [0] * 6
        self.ctrl.process_msg_6(mock.Mock(data=data))

    def retry_at(self, now):
        self.clock.return_value = now
        self.ctrl._request_missing_status()

    def test_early_partition_does_not_hide_lost_system_status(self):
        self.partition(2)
        self.retry_at(4)
        self.assertEqual([], self.ctrl._queue)
        self.retry_at(5)
        self.retry_at(10)
        self.assertEqual([[0x28]], self.ctrl._queue)
        self.ctrl._queue.clear()
        self.system(1)
        self.assertEqual([[0x26, 0]], self.ctrl._queue)

    def test_continuous_zone_activity_cannot_starve_status_requests(self):
        frame = controller.NXFrame()
        frame.msgtype = 4
        frame.data = [0, 1, 0, 0, 0, 0, 0]

        def traffic():
            self.clock.return_value += 1
            if self.clock.return_value == 11:
                self.ctrl.running = False
            return frame

        self.ctrl.running = True
        with mock.patch.object(self.ctrl, 'process_next', side_effect=traffic), \
                mock.patch.object(self.ctrl, '_send') as send:
            self.ctrl.controller_loop()
        self.assertEqual([mock.call([0x28]), mock.call([0x28])],
                         send.call_args_list)

    def test_retry_only_missing_valid_partitions_despite_other_traffic(self):
        self.system(0x81)
        self.assertEqual([[0x26, 0], [0x26, 7]], self.ctrl._queue)
        self.ctrl._queue.clear()
        self.partition(8)
        self.partition(2)
        self.retry_at(4)
        self.system(0x81)
        self.retry_at(5)
        self.assertEqual([[0x26, 0]], self.ctrl._queue)
        self.ctrl._queue.clear()
        self.partition(1)
        self.retry_at(15)
        self.assertEqual([], self.ctrl._queue)
        parts = self.http.get('/partitions').get_json()['partitions']
        self.assertEqual([1, 2, 8], [p['number'] for p in parts])

    def test_system_and_partition_status_must_be_fresh_after_reconnect(self):
        self.assertEqual(503, self.http.get('/system').status_code)
        self.system(1)
        self.partition(1)
        self.assertEqual({'panel_id': 42, 'status_flags': ['Valid partition 1']},
                         self.http.get('/system').get_json())
        self.ctrl._refresh_after_reconnect(None)
        self.ctrl._queue.clear()
        self.assertEqual(503, self.http.get('/system').status_code)
        self.system(1)
        self.retry_at(5)
        self.assertEqual([[0x26, 0]], self.ctrl._queue)

    def test_malformed_status_does_not_end_retries(self):
        with self.assertRaises(controller.ReadFailure):
            self.ctrl.process_msg_8(mock.Mock(data=[42]))
        self.assertEqual(503, self.http.get('/system').status_code)
        self.system(1)
        self.ctrl._queue.clear()
        with self.assertRaises(controller.ReadFailure):
            self.ctrl.process_msg_6(mock.Mock(data=[0]))
        self.retry_at(5)
        self.assertEqual([[0x26, 0]], self.ctrl._queue)

    def test_alarm_before_partition_status_preserves_journal_numbering(self):
        self.ctrl._get_zone(3).name = 'Kitchen'
        self.ctrl.process_msg_10(mock.Mock(data=[7, 20, 128, 2, 0, 1, 1, 9, 0]))
        self.assertFalse(self.ctrl.partitions)
        log = self.http.get('/logs/latest').get_json()
        self.assertEqual(0, log['partition_number'])
        event = self.http.get('/events?timeout=0').get_json()['events'][0]
        self.assertEqual((1, 'zone', 3, 'Kitchen', True),
                         (event['partition'], event['target_type'], event['target'],
                          event['zone_name'], event['reportable']))
        self.partition(1, armed=True)
        part = self.http.get('/partitions').get_json()['partitions'][0]
        self.assertEqual({'event': 'Alarm', 'zone': 3, 'timestamp': log['timestamp']},
                         part['last_alarm'])
        self.partition(1)
        self.partition(1, armed=True)
        part = self.http.get('/partitions').get_json()['partitions'][0]
        self.assertIsNone(part['last_alarm'])

    def test_event_targets_and_partition_applicability(self):
        for code in (40, 26, 22, 126):
            self.ctrl.process_msg_10(mock.Mock(data=[7, 20, code, 2, 7, 1, 1, 9, 0]))
        live = self.http.get('/events?timeout=0').get_json()['events']
        self.assertEqual([('user', 3, 8), ('device', 2, None),
                          (None, None, 8), ('user', 3, None)],
                         [(e['target_type'], e['target'], e['partition'])
                          for e in live])
        self.assertEqual('Panic', self.ctrl.last_alarms[8]['event'])
        self.assertIsNone(self.ctrl.last_alarms[8]['zone'])

    def test_event_input_errors_do_not_start_a_long_poll(self):
        for query in ('index=-1', 'index=abc', 'timeout=-1', 'timeout=1.5',
                      'timeout=99999999999999999999', 'index=0&index=1'):
            with self.subTest(query=query):
                response = self.http.get('/events?' + query)
                self.assertEqual(400, response.status_code)

    def test_invalid_commands_do_not_change_panel(self):
        for query in ('', 'cmd=unknown', 'cmd=arm&type=typo', 'cmd=disarm',
                      'cmd=arm&cmd=disarm', 'cmd=disarm&master_pin=bad'):
            with self.subTest(query=query):
                self.assertEqual(400, self.http.get('/command?' + query).status_code)
        self.assertEqual([], self.ctrl._queue)

    def test_disarm_pin_header(self):
        response = self.http.post('/command?cmd=disarm&partition=3',
                                  headers={'Master-Pin': '123456'})
        self.assertEqual(200, response.status_code)
        self.assertEqual([[0x3c, 0x21, 0x43, 0x65, 1, 4]], self.ctrl._queue)
