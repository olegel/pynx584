import configparser
import io
from pathlib import Path
import socket
import tempfile
import unittest
from unittest import mock

import serial

from nx584 import controller


def fake_socket():
    return mock.Mock(spec=['connect', 'recv', 'send', 'sendall', 'close',
                           'settimeout'])


class TestReconnect(unittest.TestCase):
    def setUp(self):
        self.config = configparser.ConfigParser()
        self.config.add_section('config')
        self.port = ('panel.invalid', 5000)
        sleep = mock.patch.object(controller.time, 'sleep')
        sleep.start()
        self.addCleanup(sleep.stop)
        sockets = mock.patch.object(controller.socket, 'socket')
        self.sockets = sockets.start()
        self.addCleanup(sockets.stop)

    def test_retry_reencodes_complete_frame_on_new_socket(self):
        for binary, protocol in ((False, controller.NXASCII),
                                 (True, controller.NXBinary)):
            for request in ([0x23, 0x7d], [0x24, 0x7e], [0x26, 7], [0x28]):
                with self.subTest(binary=binary, request=request):
                    self.config.set('config', 'use_binary_protocol', str(binary))
                    first, second = fake_socket(), fake_socket()
                    first.sendall.side_effect = OSError('link down')
                    self.sockets.side_effect = [first, second]
                    stream = controller.SocketWrapper(self.port, self.config)
                    stream.write_frame_raw(request)
                    expected = io.BytesIO()
                    protocol(expected).write_frame(request)
                    first.sendall.assert_called_once_with(expected.getvalue())
                    first.close.assert_called_once()
                    second.sendall.assert_called_once_with(expected.getvalue())

    def test_no_replay_of_actions_or_acknowledgements(self):
        for opcode in (0x1d, 0x1e, 0x32, 0x34, 0x3b, 0x3c, 0x3d, 0x3e, 0x3f):
            with self.subTest(opcode=opcode):
                first, second = fake_socket(), fake_socket()
                first.sendall.side_effect = socket.timeout()
                self.sockets.side_effect = [first, second]
                stream = controller.SocketWrapper(self.port, self.config)
                with self.assertRaises(controller.ConnectionLost):
                    stream.write_frame_raw([opcode, 1])
                first.sendall.assert_called_once()
                second.connect.assert_called_once_with(self.port)
                second.sendall.assert_not_called()

    def test_retry_failure_recovers_for_the_next_request(self):
        first, second, third = fake_socket(), fake_socket(), fake_socket()
        first.sendall.side_effect = second.sendall.side_effect = OSError()
        self.sockets.side_effect = [first, second, third]
        stream = controller.SocketWrapper(self.port, self.config)
        with self.assertRaises(controller.ConnectionLost):
            stream.write_frame_raw([0x28])
        first.sendall.assert_called_once()
        second.sendall.assert_called_once()
        third.sendall.assert_not_called()
        stream.write_frame_raw([0x26, 0])
        third.sendall.assert_called_once_with(b'\n0226002852\r')

    def test_read_timeout_then_eof_and_unavailable_socket(self):
        first, failed, second = fake_socket(), fake_socket(), fake_socket()
        first.recv.side_effect = [socket.timeout(), b'']
        failed.connect.side_effect = OSError('unavailable')
        second.recv.side_effect = io.BytesIO(b'\n011D1E1F\r').read
        self.sockets.side_effect = [first, failed, second]
        stream = controller.SocketWrapper(self.port, self.config)
        self.assertIsNone(stream.read_frame_raw())
        first.close.assert_not_called()
        self.assertIsNone(stream.read_frame_raw())
        first.close.assert_called_once()
        failed.close.assert_called_once()
        self.assertEqual([1, 0x1d, 0x1e, 0x1f], stream.read_frame_raw())

    @mock.patch.object(serial, 'Serial')
    def test_serial_read_error_and_reopen(self, open_serial):
        first, second = mock.Mock(), mock.Mock()
        first.read.side_effect = serial.SerialException('device removed')
        second.write.side_effect = len
        open_serial.side_effect = [first, serial.SerialException('busy'), second]
        stream = controller.SerialWrapper(('COM1', 38400), self.config)
        self.assertIsNone(stream.read_frame_raw())
        first.close.assert_called_once()
        stream.write_frame_raw([0x28])
        second.write.assert_called_once_with(b'\n0128292A\r')

    @mock.patch.object(serial, 'Serial')
    def test_short_serial_write_and_serial_exception(self, open_serial):
        for result in (2, serial.SerialException('disconnected')):
            with self.subTest(result=result):
                first, second = mock.Mock(), mock.Mock()
                first.write.side_effect = [result]
                second.write.side_effect = len
                open_serial.side_effect = [first, second]
                stream = controller.SerialWrapper(('COM1', 38400), self.config)
                stream.write_frame_raw([0x28])
                second.write.assert_called_once_with(b'\n0128292A\r')

    def make_controller(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'config.ini'
        path.write_text('[config]\nmax_zone = 2\nevent_log_enabled = false\n')
        with mock.patch('stevedore.extension.ExtensionManager'):
            ctrl = controller.NXController(self.port, str(path))
        ctrl.connect()
        return ctrl

    def test_reconnect_refreshes_status_without_replaying_zone_toggle(self):
        first, second = fake_socket(), fake_socket()
        first.sendall.side_effect = OSError()
        self.sockets.side_effect = [first, second]
        ctrl = self.make_controller()
        ctrl.system.status_flags = ['Valid partition 3']
        ctrl.zone_bypass_toggle(2)
        ctrl.get_zone_status(1)
        ctrl._run_queue()
        self.assertCountEqual([[0x28], [0x26, 2], [0x24, 0], [0x24, 1]],
                              ctrl._queue)
        second.sendall.assert_not_called()

    def test_reconnect_does_not_queue_an_already_retried_request(self):
        first, second = fake_socket(), fake_socket()
        first.sendall.side_effect = OSError()
        self.sockets.side_effect = [first, second]
        ctrl = self.make_controller()
        ctrl.get_zone_status(1)
        ctrl._run_queue()
        second.sendall.assert_called_once_with(b'\n022400264E\r')
        self.assertCountEqual([[0x28], [0x24, 1]], ctrl._queue)

    def test_interrupted_keypad_command_refreshes_its_partition(self):
        for action in ('arm_stay', 'arm_exit', 'arm_auto', 'disarm'):
            with self.subTest(action=action):
                first, second = fake_socket(), fake_socket()
                first.sendall.side_effect = OSError()
                self.sockets.side_effect = [first, second]
                ctrl = self.make_controller()
                if action == 'disarm':
                    ctrl.disarm('123456', 8)
                else:
                    getattr(ctrl, action)(8)
                ctrl._run_queue()
                self.assertEqual([[0x26, 7], [0x28], [0x24, 0], [0x24, 1]],
                                 ctrl._queue)
                second.sendall.assert_not_called()

    def test_only_a_valid_frame_ends_an_outage(self):
        first, second, third, fourth = [fake_socket() for _ in range(4)]
        first.recv.return_value = b''
        second.recv.side_effect = io.BytesIO(b'\n011D0000\r').read
        third.recv.side_effect = io.BytesIO(b'\n011D1E1F\r').read
        self.sockets.side_effect = [first, second, third, fourth]
        ctrl = self.make_controller()
        ctrl.system.status_flags = ['Valid partition 2']
        expected = [[0x28], [0x26, 1], [0x24, 0], [0x24, 1]]
        self.assertIsNone(ctrl.process_next())  # EOF
        self.assertEqual(expected, ctrl._queue)
        ctrl._run_queue()
        self.assertIsNone(ctrl.process_next())  # bad checksum
        self.assertEqual(0, ctrl.last_active)
        self.assertIsNone(ctrl.process_next())  # EOF again
        self.assertEqual(expected[1:], ctrl._queue)
        self.assertEqual(0x1d, ctrl.process_next().msgtype)
        self.assertGreater(ctrl.last_active, 0)
        ctrl._queue.clear()
        self.assertIsNone(ctrl.process_next())  # new outage
        self.assertEqual(expected, ctrl._queue)
