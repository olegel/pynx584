import logging
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from nx584 import controller, error_mail, event_log, mail


class TestErrorMail(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'config.ini'
        smtp = mock.patch.object(mail.smtplib, 'SMTP')
        self.smtp = smtp.start()
        self.addCleanup(smtp.stop)
        self.send = self.smtp.return_value.__enter__.return_value.sendmail
        self.config = ('[config]\nevent_log_enabled = false\n'
                       '[email]\nfromaddr = panel@example.org\n'
                       'smtphost = smtp.example.org\n')
        self.path.write_text(self.config + 'errors = ops@example.org\n')

    def test_disabled_or_incomplete_config(self):
        for value in ('', self.config, self.config + 'errors = ,  \n',
                      '[email]\nerrors = ops@example.org\n'):
            self.path.write_text(value)
            with error_mail.notifications(self.path):
                controller.LOG.error('Test')
        self.smtp.assert_not_called()

    def test_cooldown_and_private_data(self):
        self.path.write_text(self.config + 'errors = a@example.org, '
                             'b@example.org, a@example.org,\n')
        with error_mail.notifications(self.path), \
                mock.patch.object(error_mail, 'time') as clock:
            clock.monotonic.return_value = 100
            controller.LOG.warning('Ordinary warning')
            logging.getLogger('unrelated').error('Ignore this')
            try:
                raise ValueError('private exception')
            except ValueError:
                controller.LOG.exception('PIN: %s', 'private PIN')
            clock.monotonic.return_value += 899
            controller.LOG.error('Repeated with different arguments')
            event_log.LOG.error('Another component')
            clock.monotonic.return_value += 1
            controller.LOG.error('Repeated after cooldown')
        controller.LOG.error('After shutdown')
        self.assertEqual(3, self.send.call_count)
        self.smtp.assert_called_with('smtp.example.org', timeout=10)
        sender, recipients, message = self.send.call_args_list[0][0]
        self.assertEqual('panel@example.org', sender)
        self.assertEqual(['a@example.org', 'b@example.org'], recipients)
        self.assertIn('Server time:', message)
        self.assertIn('Panel controller error', message)
        self.assertNotIn('private', message)
        self.assertNotIn('PIN', message)

    def test_panel_fault_with_overlapping_recipients(self):
        self.path.write_text(self.config + 'system = shared@example.org\n'
                             'errors = shared@example.org, ops@example.org\n')
        with error_mail.notifications(self.path), \
                mock.patch('stevedore.extension.ExtensionManager'):
            ctrl = controller.NXController('fakeport', str(self.path))
            frame = mock.Mock(data=[1, 0, 0x80] + [0] * 7)
            ctrl.process_msg_8(frame)
            ctrl.process_msg_8(frame)
            frame.data[2] = 0
            ctrl.process_msg_8(frame)
        self.assertEqual(3, self.send.call_count)
        alerts = [args for args, _ in self.send.call_args_list
                  if 'Subject: NX584:' in args[2]]
        self.assertEqual(1, len(alerts))
        self.assertEqual(['ops@example.org'], alerts[0][1])
        self.assertIn('Panel fault: AC fail', alerts[0][2])

    def test_disconnected_panel_and_startup_database_failure(self):
        self.path.write_text(self.config.replace('event_log_enabled = false',
                                                 'event_log_db = missing/db')
                             + 'errors = ops@example.org\n')
        with error_mail.notifications(self.path), \
                mock.patch('stevedore.extension.ExtensionManager'):
            controller.NXController('fakeport', str(self.path))
            stream = controller.StreamWrapper.__new__(controller.StreamWrapper)
            stream.protocol = mock.Mock()
            stream.protocol.read_frame.side_effect = controller.ConnectionLost()
            stream.reconnect = mock.Mock()
            stream.read_frame_raw()
            stream.read_frame_raw()
        self.assertEqual(2, self.send.call_count)
        self.assertIn('Cannot write panel history', self.send.call_args_list[0][0][2])
        self.assertIn('Panel connection lost', self.send.call_args_list[1][0][2])

    def test_smtp_failure_does_not_block_or_stop_worker(self):
        release = threading.Event()
        started = threading.Event()

        def delayed_failure(*args):
            started.set()
            if not release.wait(2):
                return
            raise OSError('SMTP unavailable')

        self.send.side_effect = delayed_failure
        with self.assertLogs(error_mail.LOG, 'WARNING') as logs:
            with error_mail.notifications(self.path):
                controller.LOG.error('Test')
                self.assertTrue(started.wait(1))
                event_log.LOG.error('Second error')
                release.set()
        self.assertEqual(2, self.send.call_count)
        self.assertEqual(2, len(logs.output))

    def test_startup_fault_discovers_partitions_even_if_mail_fails(self):
        self.path.write_text(self.config + 'system = ops@example.org\n')
        with mock.patch('stevedore.extension.ExtensionManager'):
            ctrl = controller.NXController('fakeport', str(self.path))
        frame = mock.Mock(data=[1, 0, 0x80] + [0] * 6 + [5])
        self.smtp.side_effect = OSError('SMTP unavailable')
        with self.assertLogs(mail.LOG, 'WARNING'):
            ctrl.process_msg_8(frame)
            ctrl.process_msg_8(frame)
        self.assertEqual([[0x26, 0], [0x26, 2]], ctrl._queue)
        self.smtp.assert_called_once()

    def test_slow_panel_mail_does_not_block_frames_or_later_mail(self):
        self.path.write_text(self.config + 'system = ops@example.org\n')
        started = threading.Event()
        release = threading.Event()

        def delayed_failure(*args):
            if not started.is_set():
                started.set()
                release.wait(3)
                raise OSError('SMTP unavailable')

        self.send.side_effect = delayed_failure
        with self.assertLogs(mail.LOG, 'WARNING'), \
                mock.patch('stevedore.extension.ExtensionManager'), \
                mail.background_notifications() as notify:
            ctrl = controller.NXController('fakeport', str(self.path), notify)
            try:
                frame = mock.Mock(data=[1, 0, 0x80] + [0] * 6 + [1])
                ctrl.process_msg_8(frame)
                self.assertTrue(started.wait(1))
                ctrl.process_msg_6(mock.Mock(data=[0] * 8))
                self.assertIn(1, ctrl.partitions)
                frame.data[2] = 0
                ctrl.process_msg_8(frame)
                self.assertEqual(1, self.send.call_count)
            finally:
                release.set()
        self.assertEqual(2, self.send.call_count)
