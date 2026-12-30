"""Bounded model I/O. All generators and callbacks run on the owning thread."""
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context

from app.core.config import settings


def capacity(params):
    try:
        requested = int((params or {}).get("parallelism", 16))
    except (TypeError, ValueError, OverflowError):
        requested = 16
    return max(1, min(requested, 64, int(settings.LLM_MAX_CONCURRENCY or 16)))


class ModelBatches:
    """A bounded window of requests, with stable reduction and cooperative cancellation.

    The LLM client still owns the cross-process semaphore and RPM quota.
    Only submit plain callables over snapshots, never ORM objects.
    """
    def __init__(self, client, cancel=None, progress=None):
        params = getattr(client, "batch_params", None)
        params = params if isinstance(params, dict) else {}
        self.limit = capacity(params)
        try:
            self.interval = max(0., min(60., float(params.get("request_interval") or 0)))
        except (ValueError, TypeError):
            self.interval = 0.
        self.cancel = cancel
        self.progress = progress
        self.next_start = 0.
        self.peak = 0
        self.completed = 0
        self.seconds = 0.
        self.width = self.limit
        self._healthy = 0

    def feedback(self, overloaded):
        if overloaded:
            self.width = max(1, self.width // 2)
            self._healthy = 0
        else:
            self._healthy += 1
            if self._healthy >= self.width * 2:
                self.width = min(self.limit, self.width + 1)
                self._healthy = 0

    def run(self, jobs, remaining=None):
        jobs = list(jobs)
        if not jobs:
            return []
        results = [None] * len(jobs)
        pending = {}
        cursor = 0
        pool = ThreadPoolExecutor(max_workers=min(self.limit, len(jobs)), thread_name_prefix="build-model")
        try:
            while pending or cursor < len(jobs):
                if self.cancel:
                    self.cancel()
                if remaining and remaining() <= 0:
                    cursor = len(jobs)
                now = time.monotonic()
                if (cursor < len(jobs) and len(pending) < self.width and now >= self.next_start
                        and not any(f.done() for f in pending)):
                    future = pool.submit(copy_context().run, jobs[cursor])
                    pending[future] = cursor, now
                    self.peak = max(self.peak, len(pending))
                    cursor += 1
                    self.next_start = now + self.interval
                    continue
                if self.progress:
                    self.progress(len(pending))
                timeout = .4
                if cursor < len(jobs) and len(pending) < self.width:
                    timeout = min(timeout, max(.001, self.next_start-now))
                if not pending:
                    if cursor < len(jobs):
                        time.sleep(timeout)
                    continue
                done, _ = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
                for future in done:
                    i, started = pending.pop(future)
                    results[i] = future.result()
                    self.completed += 1
                    self.seconds += time.monotonic() - started
                    result = results[i]
                    self.feedback(result is None or isinstance(result, Exception)
                                  or (isinstance(result, tuple) and result and result[-1] is None))
            return results
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def drive(self, generators, remaining=None, *, adaptive=False, on_result=None):
        """Keep slots filled. Only the owner resumes a generator / mutates its state."""
        from collections import deque
        ready = deque()
        source = iter(generators)
        pool = ThreadPoolExecutor(max_workers=self.limit, thread_name_prefix="model-stream")
        pending = {}
        exhausted = False
        if adaptive:
            self.width = min(2, self.limit)
        last = time.monotonic()
        samples = []
        baseline = None
        try:
            while pending or ready or not exhausted:
                if self.cancel:
                    self.cancel()
                now = time.monotonic()
                if remaining and remaining() <= 0:
                    exhausted = True
                    while ready:
                        gen, _ = ready.popleft()
                        try:
                            gen.send(None)
                        except StopIteration:
                            pass
                # A suspended child takes precedence over a new independent job.
                while (ready or not exhausted) and len(pending) < self.width and now >= self.next_start:
                    if ready:
                        gen, job = ready.popleft()
                    else:
                        try:
                            gen = next(source)
                        except StopIteration:
                            exhausted = True
                            break
                        try:
                            job = next(gen)
                        except StopIteration:
                            if on_result:
                                on_result()
                            continue
                    pending[pool.submit(copy_context().run, job)] = gen, now
                    self.next_start = now + self.interval
                    self.peak = max(self.peak, len(pending))
                    now = time.monotonic()
                if self.progress:
                    self.progress(len(pending))
                if not pending:
                    if ready or not exhausted:
                        time.sleep(min(.25, max(0, self.next_start-now)))
                    continue
                timeout = .4
                if not exhausted and len(pending) < self.width:
                    timeout = min(timeout, max(0, self.next_start-now))
                done, _ = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
                for future in sorted(done, key=lambda f: pending[f][1]):
                    gen, submitted = pending.pop(future)
                    result = future.result()
                    now = time.monotonic()
                    self.completed += 1
                    self.seconds += now-submitted
                    if result is None or isinstance(result, Exception):
                        self.feedback(True)
                        samples.clear()
                    elif adaptive:
                        # Increase on useful throughput gains, back off on queue inflation.
                        samples.append(now-submitted)
                        if len(samples) >= max(4, self.width):
                            rate = len(samples)/max(.001, now-last)
                            latency = sum(samples)/len(samples)
                            if baseline and rate < baseline[0]*1.1 and latency > baseline[1]*1.3:
                                self.width = max(min(2,self.limit), self.width-1)
                            elif not baseline or rate > baseline[0]*1.1:
                                baseline = (rate, latency)
                                self.width = min(self.limit, self.width+1)
                            last = now
                            samples.clear()
                    else:
                        self.feedback(False)
                    try:
                        job = gen.send(result)
                    except StopIteration:
                        pass
                    else:
                        # Queue continuation without blocking other completed jobs.
                        ready.append((gen, job))
                    if on_result:
                        on_result()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
