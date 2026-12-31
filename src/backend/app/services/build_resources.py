"""Memory observations and renewable admission slots shared by pipeline workers."""
import os
import threading
from pathlib import Path

MiB = 1024 ** 2


def _number(path):
    try:
        return int(Path(path).read_text().strip())
    except (OSError, ValueError):
        return None


def available():
    """Return (host available, cgroup remaining) in MiB. Never count swap."""
    host = group = None
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemAvailable:'):
                host = int(line.split()[1]) // 1024
                break
    except (OSError, ValueError, IndexError):
        pass
    for base, limit, usage in [('/sys/fs/cgroup/', 'memory.max', 'memory.current'),
                               ('/sys/fs/cgroup/memory/', 'memory.limit_in_bytes', 'memory.usage_in_bytes')]:
        cap, used = _number(base + limit), _number(base + usage)
        if cap is not None and used is not None and cap < 2**60:
            group = max(0, cap - used) // MiB
            break
    return host, group


def rss():
    try:
        return int(Path('/proc/self/statm').read_text().split()[1]) * os.sysconf('SC_PAGE_SIZE') // MiB
    except (OSError, AttributeError, IndexError, ValueError):
        return 0


def headroom():
    host, group = available()
    return min(host - int(os.getenv('BUILD_HOST_RESERVE_MB', '2048')) if host is not None else 2**30,
               group - 256 if group is not None else 2**30)


def batch_budget():
    # Explicit settings remain hard ceilings, including in small test environments.
    cap = max(1, int(os.getenv('AXIOM_MAX_FACTS', '16000')))
    free = headroom()
    if free >= 2**30:
        return min(cap, 12000)
    return min(cap, 24000 if free >= 1400 else 12000 if free >= 640 else 4000)


class BuildResources:
    """No DB connection held while waiting. Leases expire after process death."""
    def __init__(self, stages, client):
        self.stages = stages
        self.client = client
        self.lease = None
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.peak = 0

    def admit(self):
        if headroom() < int(os.getenv('BUILD_START_MB', '768')):
            return False
        for slot in range(max(1, int(os.getenv('BUILD_MAX_ACTIVE', '1')))):
            lock = self.client.lock(f'pipeline:admission:v1:{slot}', timeout=120,
                                    blocking=False, thread_local=False)
            if lock.acquire(blocking=False):
                self.lease = lock
                return True
        return False

    def sample(self):
        value = rss()
        self.peak = max(value, self.peak)
        for st in self.stages:
            if st.get('status') == 'running':
                st['peak_rss_mb'] = max(value, st.get('peak_rss_mb') or 0)

    def start(self):
        self.sample()
        def monitor():
            import time
            last = time.monotonic()
            while not self.stop.wait(1):
                self.sample()
                if self.lease and time.monotonic() - last >= 20:
                    try:
                        self.lease.reacquire()
                        last = time.monotonic()
                    except Exception:
                        if time.monotonic() - last >= 90:
                            self.lost.set()
                            return
        threading.Thread(target=monitor, name='pipeline-memory', daemon=True).start()

    def close(self):
        self.stop.set()
        if self.lease:
            try:
                self.lease.release()
            except Exception:
                # Owner-checked Redis release cannot remove another task's lease.
                import logging
                logging.getLogger(__name__).warning('Build lease expired or Redis unavailable')
