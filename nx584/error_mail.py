"""Optional, asynchronous error reports for the NX584 server."""

import configparser
from contextlib import contextmanager
import datetime
import logging
import queue
import threading
import time

from nx584 import mail


LOG = logging.getLogger(__name__)
COMPONENTS = {'controller': 'Panel controller', 'event_log': 'Panel history',
              'api': 'REST API', 'nx584': 'REST API'}
COOLDOWN = 15 * 60


def _addresses(config, option):
    value = config.get('email', option, raw=True, fallback='')
    return {addr.strip() for addr in value.split(',') if addr.strip()}


class ErrorHandler(logging.Handler):
    def __init__(self, config, recipients):
        super().__init__(logging.WARNING)
        self.config = config
        self.recipients = recipients
        self.fault_recipients = recipients - _addresses(config, 'system')
        self.next_allowed = {}
        # Producers run under the handler lock. Reserve one slot for shutdown
        # even if SMTP is stuck and the notification queue is full.
        self.pending = queue.Queue(maxsize=33)

    def emit(self, record):
        # Never format the record: arguments, frames and exceptions can
        # contain PINs, request parameters or other private information.
        component = COMPONENTS.get(record.name)
        if not component:
            return
        fault = getattr(record, 'panel_fault', None)
        description = getattr(record, 'error_description', None)
        recipients = self.recipients
        if fault:
            recipients = self.fault_recipients
            description = 'Panel fault: ' + fault
        if not recipients or (not description and record.levelno < logging.ERROR):
            return
        description = description or component + ' error'

        # Handler.handle serializes calls from Flask and the panel thread.
        now = time.monotonic()
        if now < self.next_allowed.get(description, 0):
            return
        stamp = datetime.datetime.fromtimestamp(record.created).astimezone()
        body = ('%s\nServer time: %s\nSource: %s:%d\n'
                'Check the NX584 server log for details.' %
                (description, stamp.isoformat(timespec='seconds'),
                 record.name, record.lineno))
        if self.pending.qsize() >= self.pending.maxsize - 1:
            return
        self.pending.put_nowait((description, recipients, body))
        self.next_allowed[description] = now + COOLDOWN

    def deliver(self):
        while True:
            item = self.pending.get()
            if item is None:
                return
            description, recipients, body = item
            try:
                mail._send_system_email(self.config, 'NX584: ' + description,
                                        sorted(recipients), body)
            except Exception:
                # This logger is excluded from COMPONENTS to avoid recursion.
                LOG.warning('Failed to send NX584 error notification')


@contextmanager
def notifications(configfile):
    config = configparser.ConfigParser()
    config.read(configfile)
    recipients = _addresses(config, 'errors')
    if not recipients:
        yield
        return
    if not all(config.get('email', key, raw=True, fallback='').strip()
               for key in ('fromaddr', 'smtphost')):
        LOG.warning('Error notifications require email.fromaddr and email.smtphost')
        yield
        return

    handler = ErrorHandler(config, recipients)
    worker = threading.Thread(target=handler.deliver, daemon=True)
    worker.start()
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield
    finally:
        root.removeHandler(handler)
        handler.close()
        handler.pending.put_nowait(None)
        worker.join(timeout=1)
