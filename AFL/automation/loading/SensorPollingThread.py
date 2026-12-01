import numpy as np
import threading
import time
import datetime
from collections import deque
from itertools import islice

class SensorPollingThread(threading.Thread):
    def __init__(self,sensor,period=0.1,callback=None,hv_pipe=None,window=None,filename=None,daemon=True,data=None):
        threading.Thread.__init__(self, name='SignalPollingThread', daemon=daemon)
        
        self.app = None
        self.data = None

        self.sensor = sensor
        self.callback = callback
        self.window = window
        self.hv_pipe = hv_pipe
        self.period = period
        self.filename = filename
        
        self._terminate_requested = False
        self._lock = threading.Lock()
        
        self._buffer_rolling_start = None
        self._buffer_rolling = []

        self._buffer_load = []
        self._buffer_load_timeout = datetime.timedelta(seconds=180)
        self._buffer_load_start = None
        self._capture_start = None
        self._capture = deque(maxlen=10000)

    def begin_preclose_capture(self):
        with self._lock:
            self._capture.clear()
            self._capture_start = time.monotonic()

    def end_preclose_capture(self):
        with self._lock:
            self._capture_start = None

    def read_preclose_capture(self, n=None):
        with self._lock:
            if n is None:
                return list(self._capture)
            return list(reversed(list(islice(reversed(self._capture), n))))

        
    def read_fresh_preclose_capture(self, after):
        """Return the active capture's monotonic age and unconsumed rows."""
        with self._lock:
            if self._capture_start is None:
                return None, []
            rows = []
            for row in reversed(self._capture):
                if row[0] <= after:
                    break
                rows.append(row)
            return time.monotonic() - self._capture_start, rows[::-1]

    def read(self):
        with self._lock:
            return self._buffer_rolling

    def read_load_buffer(self):
        with self._lock:
            return self._buffer_load

    def reset_load_buffer(self):
        with self._lock:
            self._buffer_load = []
            self._buffer_load_start = datetime.datetime.now()
        
    def terminate(self):
        self._terminate_requested = True

    def alive(self):
        return self._terminate_requested
        
    def run(self):
        i=0
        self._buffer_rolling_start = datetime.datetime.now()
        print(f'Starting runloop for PollingThread:')
        while not self._terminate_requested:
            read_started = time.monotonic()
            value = self.sensor.read()

            
            with self._lock:
                if self._capture_start is not None and read_started >= self._capture_start:
                    self._capture.append((read_started - self._capture_start, value))
                now = datetime.datetime.now()
                self._buffer_rolling.append([now.timestamp(),value])
                if self.window is not None:
                    self._buffer_rolling = self._buffer_rolling[-self.window:]

                if (self._buffer_load_start is not None):
                    buffer_dt = now-self._buffer_load_start
                    if (buffer_dt<self._buffer_load_timeout):
                        self._buffer_load.append([buffer_dt.total_seconds(),value])
            
                
            if self.hv_pipe is not None:
                self.hv_pipe.send(np.array([[i,value]]))

            if self.filename is not None:
                datestr = datetime.datetime.strftime(datetime.datetime.now(),'%y%m%d-%H%M%S-%fus')
                with open(filename,'a') as f:
                    f.write(f'{datestr},{i},{value}\n')
            
            if self.callback is not None:
                self.callback(self._buffer_rolling)
            time.sleep(self.period)
            i+=1
