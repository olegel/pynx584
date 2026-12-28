NetworX NX584/NX8E Interface Library and Server
===============================================

.. image:: https://github.com/kk7ds/pynx584/actions/workflows/test.yaml/badge.svg

This is a tool to let you interact with your NetworX alarm panel via
the NX584 module (which is built into NX8E panels). You must enable it
in the configuration and enable the operations you want to be able to
do before this will work.

This tool supports both the ASCII or Binary home automation
protocol (and works with the binary only NX590E in addition to the
ASCII or binary NX584/NX8E)

Install Locally
***************

::

 # pip install pynx584

The server must be run on a machine with connectivity to the panel,
which can be a local serial port, or a Serial-over-LAN device (i.e. a
TCP socket). For example::

 # nx584_server --serial /dev/ttyS0 --baud 38400

or::

 # nx584_server --connect 192.168.1.101:23

Once that is running, you should be able to do something like this::

 $ nx584_client summary
 +------+-----------------+--------+--------+
 | Zone |       Name      | Bypass | Status |
 +------+-----------------+--------+--------+
 |  1   |    FRONT DOOR   |   -    | False  |
 |  2   |   GARAGE DOOR   |   -    | False  |
 |  3   |     SLIDING     |   -    | False  |
 |  4   | MOTION DETECTOR |   -    | False  |
 +------+-----------------+--------+--------+
 Partition 1 armed

 # Arm for stay with auto-bypass
 $ nx584_client arm-stay

 # Arm for exit (requires tripping an entry zone)
 $ nx584_client arm-exit

 # Auto-arm (no bypass, no entry zone trip required)
 $ nx584_client arm-auto

 # Disarm
 $ nx584_client disarm --master 1234

Arm and disarm commands target one partition, defaulting to partition 1.
Use a number from 1 through 8 for ``--partition`` or the ``partition`` parameter
of ``/command``. For example, ``nx584_client arm-stay --partition 3`` selects
only partition 3. If an existing automation supplies a bit mask, change it
to the partition number before upgrading.

Install via Docker Compose
**************************
In ``docker-compose.yml``, set ``CONNECT`` for TCP or configure ``SERIAL``,
``BAUD`` and the device mapping for a serial port. Set ``TZ`` to the panel's
local time zone, for example ``Europe/Riga``.

Create a writable ``config.ini`` beside ``docker-compose.yml`` before starting
Compose. An empty file is sufficient for the defaults. To use an existing
file elsewhere, set ``NX584_CONFIG_FILE`` in the shell or in a Compose
``.env`` file, for example ``NX584_CONFIG_FILE=../config.ini``. Compose mounts
that file at ``/config/nx584.conf`` inside the persistent ``nx584-data`` volume.
The database and its SQLite sidecar files live in the volume. Reuse this
volume when recreating the container. Running ``docker compose down -v``
deletes named volumes and their history.

Build the server from the checkout and start it on port 5007::

 $ docker compose up -d --build

The Dockerfile installs the checked-out sources. From the repository root,
the equivalent standalone build is ``docker build -f .docker/Dockerfile .``.
SQLite is part of Python and runs inside the server process.

If your deployment already mounts a persistent local directory at
``/config``, keep that mount and the configuration file inside it. For
example, the following service settings put the database on the host at
``/dockerdata/pynx584/nx584-events.db``::

 volumes:
   - /dockerdata/pynx584:/config
 environment:
   CONFIG: /config/nx584.conf
   LOG: /config/nx584.log
   TZ: Europe/Riga

Config
------

The `config.ini` should be generated once the controller reports the first
zone name. However, here is a full `config.ini` if you want to pre-populate
it with zone names::

 [config]
 # max_zone is the highest numbered zone you have populated
 max_zone = 5

 # Disable zone name updates from NX8 system. If your system doesn't set zone
 # names and you prefer define them through pynx584, set this value to False.
 # Defaults to True
 # zone_name_update = False

 # Set to true if your unit sends DD/MM dates instead of MM/DD
 euro_date_format = False
 
 # Set To true if using binary protocol
 # Defaults to False
 # use_binary_protocol = True

 # Length of idle time before sending heartbeat keep alive
 # (This is useful with the NX590 as it disconnects idle connections in a
 # short period of time)
 # Defaults to 120 seconds
 # idle_time_heartbeat_seconds = 20

 # Retry missing system and partition status after startup or reconnect.
 # Positive integer seconds. Default 15.
 # status_retry_seconds = 15

 # The controller sets the panel clock from local server time on startup.
 # Repeat every N full days (24 hours each). Use a positive integer.
 # Omit this option or set it to 0 to disable periodic updates.
 # Restart the server after changing the interval.
 # time_sync_interval_days = 7

 # Panel journal. Relative paths start at the configuration directory.
 event_log_enabled = true
 event_log_db = nx584-events.db
 event_log_retention_days = 0

 [email]
 fromaddr = security@foo.com
 smtphost = smtp.foo.com
 # Optional comma-separated recipients for error notifications
 # errors = ops@example.org
 
 [zones]
 # Zone names
 1 = Front Door
 2 = Garage Entry
 3 = Garage Side
 4 = Garage Back
 5 = Kitchen


Error notifications
-------------------

To receive error reports, set ``errors`` in the existing ``[email]``
section and restart the server. It uses the same SMTP relay and sender
as the other notifications. Omit ``errors`` or leave it empty to disable it.
For example::

 [email]
 fromaddr = panel@example.org
 smtphost = smtp.example.org
 system = owner@example.org
 errors = owner@example.org, ops@example.org

* On startup, ``system`` reports only active panel and expander faults.
  The first status report establishes the baseline for subsequent
  notifications. After that, ``system`` reports changes, including recovery.
* ``errors`` reports newly asserted faults such as AC failure, low battery and
  tamper. An address in both lists receives only the system message for
  a panel fault.
* ``errors`` also reports panel connection failures, SQLite journal failures,
  controller errors and REST API exceptions. Ordinary warnings and
  HTTP 400 responses do not trigger alerts. Messages include the
  category, local server time with UTC offset and log source. Raw log
  messages, frames and tracebacks are excluded.
* The server queues error mail in memory and attempts delivery at most
  once per category every 15 minutes. Restarting resets this timer.
  SMTP operations have a 10-second socket timeout. Failed error mail is
  logged locally and is not retried. A stopped server or an unavailable
  relay cannot send an alert.


The server delivers system, partition and event notifications in a
separate worker. SMTP delays and failures do not block panel processing.
The in-memory queue holds up to 100 pending notifications. The server
logs a warning and drops new notifications when the queue is full.
Failed deliveries are logged without retry. Pending mail can be lost
when the server stops.

Panel reconnection
------------------

After a TCP or serial connection loss, the server reconnects and requests
the system status, previously reported valid partitions and zones through
``max_zone``. Repeated disconnects before a valid frame arrives do not
start additional full scans. Only successfully decoded frames update
``last_active``.

If a write fails, the server retries a zone name or status request, a
partition status request or a system status request once on the new
connection. Other interrupted writes are logged with an unknown outcome.
The panel may already have acted on them. The server checks the affected
zone or partition instead of replaying a bypass toggle or keypad command.
Check the current state before issuing another command. An HTTP success
response confirms queueing only. Check the subsequent panel status for
the result.

At startup and after reconnection, the server retries missing system and
partition reports every ``status_retry_seconds`` (default 15). It tracks
each valid partition separately. Reports from an unused partition or
regular zone traffic cannot suppress these retries.

Panel diagnostics and API 1.3
-----------------------------

Use ``nx584_client system``, ``Client.get_system()`` or ``GET /system`` to
read the panel identifier and active system flags. An example response
is ``{"panel_id": 42, "status_flags": ["AC fail", "Valid partition 1"]}``.
Until the current connection receives a system report, the endpoint
returns HTTP 503 with ``system_status_pending``. The Python method returns
``None`` when the endpoint is unavailable.

``GET /partitions`` lists partitions in numeric order. Each entry has a
``last_alarm`` field containing the event name, zone (when applicable)
and timestamp, or null. The server keeps this information in memory
until the next observed transition to armed. Restarting clears it.
Use ``/logs`` for persistent history.

Upgrade the server before the command-line client. The new client sends
disarm requests via POST with the PIN in the ``Master-Pin`` header. It
does not retry disarm via GET on older servers. API 1.3 still accepts
legacy GET requests. The built-in server omits query strings from its
access log. Legacy clients and reverse proxies may still log URLs.
The HTTP API requires a trusted network. Sending a header does not
encrypt the connection.

The Python client accepts an optional request timeout in seconds, for
example ``Client(url, timeout=10)``. The CLI uses 10 seconds. Long polls
add the requested server wait to this timeout. User lookups stop retrying
after 30 seconds. Invalid commands, arm modes and malformed event cursors
return HTTP 400.

Live events and server restarts
-------------------------------

``GET /events?index=0&timeout=60`` reads the in-memory queue of up to
100 events of all types. Each reader sends the last returned ``index``,
including when ``events`` is null. The index is local to this queue and
is independent of the persistent ``/logs`` IDs.

Zone events include ``bypassed``. Log events keep the existing ``event``
and ``timestamp`` fields and include ``event_name``, ``event_code``,
``log_number``, ``reportable``, ``partition``, ``target_type`` and ``target``.
Zone events in the panel log also include ``zone_name`` when known.
Live log events use one-based partition, user and zone numbers and
the original device number. Inapplicable values are null. The SQLite
journal and ``/logs`` retain their existing field formats, including
the raw zero-based partition number.

* An index below the current maximum returns the remaining events in
  order, starting with the oldest retained event if older ones expired.
  Reading does not consume events for other clients.
* At the current maximum the server waits for a new event or the timeout
  in seconds. A timeout returns ``events: null`` and the same index.
* An index above the maximum indicates a stale cursor. The server
  immediately returns a single empty response with the index just before
  the oldest retained event (zero for a new empty queue). For example,
  after a restart from index 1773 with 18 events already queued::

    GET /events?index=1773&timeout=60
    {"events": null, "index": 0}

  The next request at zero returns events 1 through 18 plus any newer
  events still retained. If the queue is empty, the next request waits
  normally. This lets Home Assistant's NX584Watcher discard its first
  successful response after a connection error without skipping the first
  available zone update.

The server sets an HTTP-only session cookie named ``nx584_events`` on
``/events``. It identifies the queue, not the reader. The standard
pynx584 client keeps it in its HTTP session. A changed queue triggers
the same reset even if a rapid restart has already brought the index
back to or past its previous value. No HA configuration change is needed.

Without a previous cookie (including the first upgrade from an older
server), a valid index alone cannot distinguish a restart from an ordinary
poll. In that case the server honors the supplied index. A connection
interruption without a queue change is also indistinguishable from normal
polling, so a client discarding a batch can miss updates. Events from the
previous process and events evicted from memory cannot be recovered via
``/events``.


Persistent panel journal
------------------------

The server stores each valid Log Event Message (0x0A) received from the
panel, starting when logging is enabled. Enable these messages on the panel.
Existing panel memory and text log files are not imported. The live
``/events`` queue still contains up to 100 messages of all types and has
its own independent index. Zone and partition updates stay in that queue.

Settings in ``[config]`` take effect at server startup. For Docker::

 [config]
 event_log_enabled = true
 event_log_db = /config/nx584-events.db
 event_log_retention_days = 0

* ``event_log_enabled`` defaults to true, including for old configuration
  files. False closes access to history and leaves an existing database
  on disk. An invalid boolean disables logging with a warning.
* ``event_log_db`` defaults to ``nx584-events.db`` next to the configuration
  file. Absolute paths are used directly. The server creates the database,
  table and indexes. Use a writable directory on a local filesystem.
* ``event_log_retention_days`` defaults to 0 (keep forever). A positive
  integer keeps that many 24-hour periods based on server receipt time,
  accounting for UTC offsets. Invalid values fall back to 0 with a warning.
  Expired rows are filtered on reads and deleted on startup, writes and
  hourly maintenance. Reducing the period can permanently remove old rows.

The ``panel_events`` table uses an ``INTEGER PRIMARY KEY AUTOINCREMENT``
called ``id``. It orders records by insertion and survives retention cleanup.
Each message gets its own ID, even when the panel reuses a record number
or sends identical messages in one minute. IDs may have gaps.

* ``timestamp`` (TEXT) is the panel's local ISO date and time with minute
  precision. The panel omits the year. The server infers the previous year
  when the reported month is later than the current month.
* ``received_at`` (TEXT) is server time in ISO 8601 with its UTC offset.
* ``event`` (TEXT) is the original English description. ``event_type``
  (INTEGER) is the 7-bit event code. ``reportable`` is stored as INTEGER
  0 or 1 and returned as a JSON boolean.
* ``number`` and ``partition_number`` (INTEGER) come from the panel.
  ``zone_user_device`` (INTEGER) is the decoded target number or SQL NULL
  for events without a target. User references are numbers. The journal
  stores no PINs, raw frames or user records.

Indexes cover panel time, event code with ID, and receipt time normalized
to a Julian day. SQLite uses WAL and separate connections for the controller
and each reader. Lock waits are limited to 100 ms for writes and 1 s for
reads. On write failure the controller retries in order every five seconds
while running. Up to 1024 pending records are kept in RAM. A restart during
an outage loses uncommitted records. When full, the buffer rejects new
records and logs an error. Monitor the server log for storage failures.

Journal REST API
~~~~~~~~~~~~~~~~

Both routes are read-only and return JSON. Examples::

 curl 'http://localhost:5007/logs'
 curl 'http://localhost:5007/logs?limit=50'
 curl 'http://localhost:5007/logs?after_id=123&limit=100'
 curl 'http://localhost:5007/logs?before_id=123&limit=100'
 curl 'http://localhost:5007/logs?from=2026-12-28&to=2026-12-29&event_type=119'
 curl 'http://localhost:5007/logs/latest'

``GET /logs`` returns the newest records first. The default ``limit`` is 100
and the valid range is 1 through 1000. Example response::

 {
   "logs": [
     {
       "id": 125,
       "timestamp": "2026-12-28T15:12:00",
       "received_at": "2026-12-28T15:13:24.123000+02:00",
       "event": "Time set",
       "event_type": 119,
       "number": 45,
       "partition_number": 1,
       "zone_user_device": null,
       "reportable": false
     }
   ],
   "last_id": 125,
   "has_more": false
 }

* ``before_id=N`` returns IDs strictly below N in descending order.
  For older records, pass the previous page's ``last_id`` as ``before_id``.
* ``after_id=N`` returns IDs strictly above N in ascending order. Start
  with 0 for all retained history. To consume only future arrivals, start
  with the ID from ``/logs/latest``, or 0 if empty. Persist the cursor after
  processing each record successfully. Use that ID on restart. A consumer
  that can crash between delivery and saving the cursor should use the
  record ID for idempotency. Choose retention longer than expected outages.
* ``last_id`` is the ID of the last row in response order. An empty page
  echoes the supplied cursor or returns ``null`` without one. For example,
  an empty database returns ``{"logs": [], "last_id": null, "has_more": false}``.
  ``has_more`` indicates another matching row in the same direction at
  query time. Continue with the same filters and cursor direction.
* Both routes accept ``event_type`` (0 through 127), inclusive ``from`` and
  exclusive ``to`` on panel time. Use ``YYYY-MM-DD`` (midnight),
  ``YYYY-MM-DDTHH:MM`` or ``YYYY-MM-DDTHH:MM:SS`` without a UTC offset.
  To include a full day, set ``to`` to midnight of the following day.
* ``GET /logs/latest`` returns the matching object with the highest ID
  directly, or JSON ``null`` with HTTP 200. It accepts only the filters.
* HTTP 400 (``invalid_query``) indicates duplicate, unknown or invalid
  parameters, reversed or empty date ranges, or use of both cursors.
  IDs are decimal integers up to 9223372036854775807. Only ``after_id``
  accepts zero. HTTP 503 distinguishes ``{"error":"event_log_disabled"}``
  from ``{"error":"event_log_unavailable"}``. Keep the cursor on errors.

Backup and restore
~~~~~~~~~~~~~~~~~~

Use the SQLite backup API for a consistent snapshot while the server is
running. From the Compose directory, create a new backup file on the host::

 docker compose exec -T pynx584 python - <<'PY'
 import sqlite3
 from contextlib import closing

 uri = 'file:/config/nx584-events.db?mode=ro'
 with closing(sqlite3.connect(uri, uri=True)) as src:
     with closing(sqlite3.connect('/config/history-backup.db')) as dst:
         src.backup(dst)
         print(dst.execute('PRAGMA integrity_check').fetchall())
 PY
 docker compose cp pynx584:/config/history-backup.db ./history-backup.db

Expect ``[('ok',)]``. Keep a copy outside the volume. Back up the configuration
separately. Copying only the active database file can omit committed WAL data.

To restore, stop every server using the database. Move the current database
and any matching ``-wal`` and ``-shm`` files together to a recovery directory.
Copy the verified snapshot to the configured path with write access for the
server. Start the server and check ``/logs/latest``. If restoring an older
snapshot, reconcile consumer cursors with the restored history before
resuming polling. IDs allocated after the snapshot may be reused.


Panel Configuration
-------------------

Your NX panel must be configured properly to allow this software to
work with it. If it was configured by a monitoring company, there is a
very good chance that it will need quite a bit of tweaking first. Here
is a good start to what needs to be set and how:

- Protocol: ASCII
- Speed: 38400 Baud (OR WHICHEVER YOU CHOOSE)
- Enabled Transition Messages:

 * Interface Configuration Message
 * Zone Status Message
 * Partition Status Message
 * System Status Message
 * Log Event Message
 * Keypad Message Received (OPTIONAL)
 * X-10 Message Received (OPTIONAL)

- Enabled Commands:

 * Interface Configuration Request
 * Zone Name Request
 * Zone Status Request
 * Zones Snapshot Request
 * Partition Status Request
 * Partitions Snapshot Request
 * Send X-10 Message (OPTIONAL)
 * Log Event Request
 * Send Keypad Text Message (OPTIONAL)
 * System Status Request
 * Program Data Request (OPTIONAL)
 * Program Data Command (OPTIONAL)
 * Set Clock / Calendar Command
 * Primary Keypad Function with PIN (OPTIONAL)
 * Secondary Keypad Function (OPTIONAL)
 * Zone Bypass Toggle (OPTIONAL)
