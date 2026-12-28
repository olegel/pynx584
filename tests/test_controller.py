import io
import logging
from pathlib import Path
import unittest
import tempfile
from unittest import mock

from nx584 import api, controller

TESTFRAME = [1, 0x7e, 2, 0x7d, 3]
logging.basicConfig(level=logging.DEBUG)


class TestProtocols(unittest.TestCase):
    def test_write_ascii(self):
        stream = io.BytesIO()
        proto = controller.NXASCII(stream)

        # Write a test frame
        proto.write_frame(TESTFRAME)

        # Make sure that the stream got the actual bytes expected
        length = len(TESTFRAME)
        s1, s2 = controller.fletcher([length] + TESTFRAME)
        self.assertEqual(b'\n%02x017E027D03%02x%02x\r' % (length, s1, s2),
                         stream.getvalue())

        # Reset the stream and read it back
        stream.seek(0)
        data = proto.read_frame()

        # Make sure we got the right length, data, and checksum
        self.assertEqual(data, [length] + TESTFRAME + [s1, s2])

    def test_write_binary(self):
        stream = io.BytesIO()
        proto = controller.NXBinary(stream)

        # Write a test frame
        proto.write_frame(TESTFRAME)

        # Make sure that the stream got the actual bytes expected
        length = len(TESTFRAME)
        s1, s2 = controller.fletcher([length] + TESTFRAME)
        self.assertEqual(b'\x7e' + bytes([length]) +
                         b'\x01\x7d\x5e\x02\x7d\x5d\x03' + bytes([s1, s2]),
                         stream.getvalue())

        # Reset the stream and read it back
        stream.seek(0)
        data = proto.read_frame()

        # Make sure we got the right length, data, and checksum
        self.assertEqual(data, [length] + TESTFRAME + [s1, s2])


class SplitIO(io.BytesIO):
    def __init__(self, r, w):
        self.r = r
        self.w = w

    def read(self, n):
        return self.r.read(n)

    def write(self, b):
        return self.w.write(b)


def get_wrapper(config):
    rio = io.BytesIO()
    wio = io.BytesIO()

    class FakeWrapper(controller.StreamWrapper):
        def _connect(self):
            self._s = SplitIO(rio, wio)
            return True

    return rio, wio, FakeWrapper('fakeport', config)


class TestController(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with mock.patch('stevedore.extension.ExtensionManager'):
            self.ctrl = controller.NXController(
                'fakeport', str(Path(directory.name) / 'config.ini'))

    def _zone_status(self, condition, memory=0, zone=1, interior=False):
        frame = controller.NXFrame()
        frame.data = [zone - 1, 1, 0x40 if interior else 0, 0, 0, condition]
        if memory is not None:
            frame.data.append(memory)
        self.ctrl.process_msg_4(frame)
        return self.ctrl.zones[zone]

    def test_zone_condition_bits(self):
        for mask, flag in ((0x01, 'Faulted'), (0x02, 'Tampered'),
                           (0x04, 'Trouble'), (0x08, 'Bypass'),
                           (0x10, 'Inhibit'), (0x20, 'Low battery'),
                           (0x40, 'Loss of supervision'), (0x80, 'Reserved')):
            with self.subTest(mask=mask):
                zone = self._zone_status(mask)
                self.assertEqual([flag], zone.condition_flags)
                self.assertEqual(mask == 0x01, zone.state)
                self.assertEqual(mask in (0x08, 0x10), zone.bypassed)

    def test_zone_memory_is_not_live_state(self):
        for memory, flags in ((0x01, ['Alarm memory']),
                              (0x02, ['Bypass memory']), (0xfc, [])):
            with self.subTest(memory=memory):
                zone = self._zone_status(0, memory)
                self.assertEqual(flags, zone.condition_flags)
                self.assertFalse(zone.state)
                self.assertFalse(zone.bypassed)

    def test_zone_short_status_clears_previous_flags(self):
        self._zone_status(0x09, 0x03)
        zone = self._zone_status(0, memory=None)
        self.assertEqual([], zone.condition_flags)
        self.assertFalse(zone.state)
        self.assertFalse(zone.bypassed)

    def test_interior_bypassed_requires_actual_bypass(self):
        self._zone_status(0x08, zone=1, interior=True)
        self._zone_status(0x10, zone=2, interior=True)
        self.assertFalse(self.ctrl.interior_bypassed)
        self._zone_status(0x08, zone=2, interior=True)
        self.assertTrue(self.ctrl.interior_bypassed)

    def test_zone_status_api_and_event_snapshots(self):
        with mock.patch.object(api, 'CONTROLLER', self.ctrl):
            http = api.app.test_client()
            self._zone_status(0x05, 0x03)
            zone = http.get('/zones').get_json()['zones'][0]
            flags = ['Faulted', 'Trouble', 'Alarm memory', 'Bypass memory']
            self.assertEqual(flags, zone['condition_flags'])
            self.assertTrue(zone['state'])
            self.assertFalse(zone['bypassed'])

            self._zone_status(0x08)
            zone = http.get('/zones').get_json()['zones'][0]
            self.assertTrue(zone['bypassed'])
            events = http.get('/events?timeout=0').get_json()['events']
            self.assertEqual([flags, ['Bypass']],
                             [e['zone_flags'] for e in events])
            self.assertEqual([True, False], [e['zone_state'] for e in events])

    def test_partition_command_addresses(self):
        masks = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80)
        for number, mask in enumerate(masks, start=1):
            with self.subTest(partition=number):
                self.ctrl._queue.clear()
                self.ctrl.arm_stay(number)
                self.ctrl.arm_exit(number)
                self.ctrl.arm_auto(number)
                self.ctrl.disarm('123456', number)
                self.ctrl.get_partition_status(number)
                self.assertEqual([
                    [0x3E, 0x00, mask],
                    [0x3E, 0x02, mask],
                    [0x3D, 0x05, mask, 0x01],
                    [0x3C, 0x21, 0x43, 0x65, 0x01, mask],
                    [0x26, number - 1],
                ], self.ctrl._queue)

    def test_invalid_partition_never_queued(self):
        for command in (self.ctrl.arm_stay, self.ctrl.arm_exit,
                        self.ctrl.arm_auto, self.ctrl.disarm,
                        self.ctrl.get_partition_status):
            args = ('123456',) if command == self.ctrl.disarm else ()
            for number in (0, -1, 9, 128, True, 1.5, None, '3'):
                with self.subTest(command=command.__name__, partition=number):
                    with self.assertRaises(ValueError):
                        command(*args, number)
        self.assertEqual([], self.ctrl._queue)

    def test_partition_command_api(self):
        with mock.patch.object(api, 'CONTROLLER', self.ctrl):
            http = api.app.test_client()
            for query in ('cmd=arm', 'cmd=arm&type=stay&partition=3',
                          'cmd=arm&type=exit&partition=8',
                          'cmd=disarm&master_pin=123456&partition=5'):
                self.assertEqual(200, http.get('/command?' + query).status_code)
        self.assertEqual([
            [0x3D, 0x05, 0x01, 0x01],
            [0x3E, 0x00, 0x04],
            [0x3E, 0x02, 0x80],
            [0x3C, 0x21, 0x43, 0x65, 0x01, 0x10],
        ], self.ctrl._queue)

    def test_partition_api_rejects_invalid_or_repeated_number(self):
        with mock.patch.object(api, 'CONTROLLER', self.ctrl):
            http = api.app.test_client()
            for cmd in ('arm', 'disarm'):
                for value in ('0', '-1', '9', '', 'abc', '1&partition=2'):
                    with self.subTest(cmd=cmd, partition=value):
                        url = '/command?cmd=%s&partition=%s' % (cmd, value)
                        self.assertEqual(400, http.get(url).status_code)
        self.assertEqual([], self.ctrl._queue)

    def _clock_controller(self, interval):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.ini'
            config.write_text('[config]\ntime_sync_interval_days = %s\n'
                              % interval)
            with mock.patch('stevedore.extension.ExtensionManager'):
                return controller.NXController('fakeport', str(config))

    def test_periodic_time_sync(self):
        ctrl = self._clock_controller(2)
        day = 86400
        with mock.patch.object(controller.time, 'monotonic') as clock, \
                mock.patch.object(ctrl, '_send') as send:
            clock.return_value = 10
            ctrl.set_time()
            ctrl._run_queue()
            clock.return_value = 10 + 2 * day - 1
            ctrl._run_queue()
            self.assertEqual(1, send.call_count)

            clock.return_value += 1
            ctrl.get_system_status()
            ctrl._run_queue()
            send.assert_called_with([0x28])
            ctrl._run_queue()
            ctrl._run_queue()
            self.assertEqual(3, send.call_count)
            self.assertEqual(0x3B, send.call_args[0][0][0])

            clock.return_value += 2 * day
            ctrl._run_queue()
            self.assertEqual(4, send.call_count)

    def test_periodic_time_sync_disabled(self):
        for ctrl in (self.ctrl, self._clock_controller(0)):
            with mock.patch.object(controller.time, 'monotonic') as clock, \
                    mock.patch.object(ctrl, '_send') as send:
                clock.return_value = 0
                ctrl.set_time()
                ctrl._run_queue()
                clock.return_value = 365 * 86400
                ctrl._run_queue()
                send.assert_called_once()

    def test_invalid_time_sync_interval(self):
        for value in ('-1', 'invalid', '1.5'):
            with self.subTest(value=value), self.assertLogs('controller', 'WARNING'):
                ctrl = self._clock_controller(value)
                self.assertEqual(0, ctrl._time_sync_interval)

    def _run_until_idle(self):
        def stop():
            self.ctrl.running = False

        self.ctrl.running = True
        self.ctrl._idle_time_heartbeat_seconds = 0.1
        self.ctrl._config.set('config', 'max_zone', '2')

        with mock.patch.object(self.ctrl, 'generate_heartbeat_activity',
                               side_effect=stop):
            self.ctrl.controller_loop()

    def _test_startup(self, binary):
        fake_config = mock.MagicMock()
        fake_config.getboolean.return_value = binary
        rio, wio, self.ctrl._ser = get_wrapper(fake_config)

        self._run_until_idle()

        expected = [
            '0128292A',   # system status
            '022400264E', # zone 1 status
            '022300254C', # zone 1 name
            '022401274F', # zone 2 status
            '022301264D', # zone 2 name
        ]

        return expected, wio

    @mock.patch.object(controller.mail, 'send_system_email')
    def test_initial_system_status_and_power_changes(self, send):
        frame = mock.Mock(data=[1, 0, 0, 0, 0x04, 0x42, 0, 0, 0, 1])
        with mock.patch.object(self.ctrl, 'get_partition_status') as request:
            self.ctrl.process_msg_8(frame)
            self.ctrl.process_msg_8(frame)
            request.assert_called_once_with(1)
        send.assert_not_called()

        frame.data[2], frame.data[5] = 0x80, 0x40
        self.ctrl.process_msg_8(frame)
        self.ctrl.process_msg_8(frame)
        frame.data[2], frame.data[5] = 0, 0x42
        self.ctrl.process_msg_8(frame)
        self.assertEqual(send.call_args_list, [
            mock.call(self.ctrl._config, {'AC power on'}, {'AC fail'}),
            mock.call(self.ctrl._config, {'AC fail'}, {'AC power on'}),
        ])

    @mock.patch.object(controller.mail, 'send_system_email')
    def test_initial_system_status_reports_only_faults(self, send):
        frame = mock.Mock(data=[1, 0, 0x40, 0x82, 0x04, 0x42, 0, 0, 0, 1])
        self.ctrl.process_msg_8(frame)
        self.ctrl.process_msg_8(frame)
        send.assert_called_once_with(self.ctrl._config, set(),
                                     {'Low battery', 'Expander AC failure'})

    @mock.patch.object(controller.mail, 'send_system_email')
    def test_empty_initial_system_status_is_a_baseline(self, send):
        frame = mock.Mock(data=[1] + [0] * 9)
        self.ctrl.process_msg_8(frame)
        frame.data[5] = 0x02
        self.ctrl.process_msg_8(frame)
        send.assert_called_once_with(self.ctrl._config, set(), {'AC power on'})

    def test_startup_ascii(self):
        expected, wio = self._test_startup(False)

        messages = wio.getvalue().split(b'\r')

        # First message is the time/date, which will vary. Make sure
        # it looks sane
        self.assertTrue(messages[0].startswith(b'\n073B'))

        # Check the rest of the messages to make sure they look like
        # we expect
        self.assertEqual([b'\n%s' % m.encode() for m in expected],
                         messages[1:-1])

    def test_startup_binary(self):
        expected, wio = self._test_startup(True)

        # Use the NXBinary proto adapter to read the stream so we can
        # compare to the same list of expected messages.
        wio.seek(0)
        proto = controller.NXBinary(wio)

        messages = []
        while True:
            try:
                frame = proto.read_frame()
                messages.append(controller.make_ascii(frame))
            except controller.ReadTimeout:
                break

        # First message is the time/date, which will vary. Make sure
        # it looks sane
        self.assertTrue(messages[0].startswith('073B'))

        # Check the rest of the messages to make sure they look like
        # we expect
        self.assertEqual(expected, messages[1:])

    def _test_receive(self, binary):
        fake_config = mock.MagicMock()
        fake_config.getboolean.return_value = binary
        rio, wio, self.ctrl._ser = get_wrapper(fake_config)

        messages = [
            # Partitions status
            [0x87, 0x47, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00],
            # Partitions snapshot
            [0x86, 0x00, 0x68, 0x00, 0xE0, 0x40, 0x62, 0x04, 0x82, 0x02, 0x07],
            # Partitions status
            [0x87, 0x47, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00],
        ]

        if binary:
            proto = controller.NXBinary(rio)
        else:
            proto = controller.NXASCII(rio)

        for message in messages:
            proto.write_frame(message)
        rio.seek(0)

        self.ctrl.process_msg_7 = None
        with mock.patch.object(self.ctrl, 'process_msg_7') as pm:
            with mock.patch.object(self.ctrl, 'send_ack') as sa:
                self._run_until_idle()
                self.assertEqual(2, pm.call_count)
                sa.assert_has_calls([mock.call(), mock.call()])

        return rio.getvalue()

    def test_receive_ascii(self):
        buf = self._test_receive(False)
        print('Test buffer is %r' % buf)

    def test_receive_binary(self):
        buf = self._test_receive(True)
        print('Test buffer is %r' % list(buf))
