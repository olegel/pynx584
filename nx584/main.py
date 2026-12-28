import argparse
import logging
import logging.handlers
import os
import threading

from werkzeug.serving import WSGIRequestHandler

from nx584 import api
from nx584 import controller
from nx584 import error_mail
from nx584 import mail

LOG_FORMAT = '%(asctime)-15s %(module)s %(levelname)s %(message)s'


class RequestHandler(WSGIRequestHandler):
    def log_request(self, code='-', size='-'):
        # Older clients include the master PIN in the query string.
        path = getattr(self, 'path', '').partition('?')[0]
        self.log('info', '"%s %s" %s %s', self.command, path, code, size)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='config.ini',
                        metavar='FILE',
                        help='Path to config file')
    parser.add_argument('--debug', default=False, action='store_true',
                        help='Enable debug')
    parser.add_argument('--debug-log', default=None,
                        help='Debug to this log file only')
    parser.add_argument('--log', default=None,
                        metavar='FILE',
                        help='Path to log file')
    parser.add_argument('--connect', default=None,
                        metavar='HOST:PORT',
                        help='Host and port to connect for serial stream')
    parser.add_argument('--serial', default=None,
                        metavar='PORT',
                        help='Serial port to open for stream')
    parser.add_argument('--baudrate', default=38400, type=int,
                        metavar='BAUD',
                        help='Serial baudrate')
    parser.add_argument('--listen', default='127.0.0.1',
                        metavar='ADDR',
                        help='Listen address (defaults to 127.0.0.1)')
    parser.add_argument('--port', default=5007, type=int,
                        help='Listen port (defaults to 5007)')
    args = parser.parse_args()

    LOG = logging.getLogger()
    LOG.setLevel(logging.DEBUG)
    formatter = logging.Formatter(LOG_FORMAT)
    istty = os.isatty(0)

    if (args.debug or args.debug_log) and not istty:
        debug_handler = logging.handlers.RotatingFileHandler(
            args.debug_log or 'debug.log',
            maxBytes=1024*1024*10,
            backupCount=3)
        debug_handler.setFormatter(formatter)
        debug_handler.setLevel(logging.DEBUG)
        LOG.addHandler(debug_handler)

    if istty or not args.log:
        verbose_handler = logging.StreamHandler()
        verbose_handler.setFormatter(formatter)
        verbose_handler.setLevel(
            (args.debug and not args.debug_log) and logging.DEBUG or
            logging.INFO)
        LOG.addHandler(verbose_handler)

    if args.log:
        log_handler = logging.handlers.RotatingFileHandler(
            args.log,
            maxBytes=1024*1024*10,
            backupCount=3)
        log_handler.setFormatter(formatter)
        log_handler.setLevel(logging.INFO)
        LOG.addHandler(log_handler)

    LOG.info('Ready')
    logging.getLogger('connectionpool').setLevel(logging.WARNING)

    if args.connect:
        host, port = args.connect.split(':')
        portspec = (host, int(port))
    elif args.serial:
        portspec = (args.serial, args.baudrate)
    else:
        LOG.error('Either host:port or serial and baudrate are required')
        return

    # Install before the controller opens the journal or connects to the panel.
    with error_mail.notifications(args.config), mail.background_notifications() as notify:
        ctrl = controller.NXController(portspec, args.config, notify=notify)
        api.CONTROLLER = ctrl

        t = threading.Thread(target=ctrl.controller_loop_safe)
        t.daemon = True
        t.start()

        api.app.run(debug=False, host=args.listen, port=args.port, threaded=True,
                    request_handler=RequestHandler)
