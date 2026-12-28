import threading
import uuid


class Event(object):
    def __init__(self, number, payload):
        self.number = number
        self.payload = payload

    def __repr__(self):
        return 'Event<%i>' % self.number


class EventQueue(object):
    def __init__(self, length, start=0):
        self.generation = uuid.uuid4().hex
        self._queue = []
        self._length = length
        self._condition = threading.Condition()
        self._max = start

    def push(self, thing):
        with self._condition:
            self._max += 1
            self._queue.append(Event(self._max, thing))
            self._queue = self._queue[-self._length:]
            self._condition.notify_all()

    @property
    def current(self):
        return self._max

    def get(self, index, timeout=None):
        return self.poll(index, timeout)[1]

    def poll(self, index, timeout=None, generation=None):
        """Return the next cursor and events from one locked snapshot."""
        with self._condition:
            if index > self._max or (generation is not None and
                                     generation != self.generation):
                # NX584Watcher discards its first response on reconnect.
                # Leave every retained event for the following request.
                return self._max - len(self._queue), None

            if index == self._max:
                self._condition.wait(timeout)
            if index == self._max or not self._queue:
                return self._max, None

            # An evicted cursor starts at the oldest remaining event.
            offset = max(0, index + 1 - self._queue[0].number)
            return self._max, self._queue[offset:]
