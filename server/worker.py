import logging
import signal
import threading
import time
import traceback

from server import metrics
from server.config import WORKER_THREADS
from server.db import db
from server.workers import queue as jq
from server.workers import tasks

log = logging.getLogger('phantom.worker')


class JobContext:
    def __init__(self, job_id, payload=None):
        self.job_id = job_id
        self.payload = payload or {}

    def progress(self, value, stage=None):
        if self.job_id:
            try:
                jq.progress(self.job_id, value, stage)
            except Exception:
                pass


class Runner:
    def __init__(self, threads=WORKER_THREADS):
        self.threads = max(1, int(threads))
        self.stop = threading.Event()
        self.wid = jq.worker_id()

    def setup(self):
        for name, spec in tasks.SCHEDULE.items():
            jq.ensure_schedule(name, spec['interval'], spec.get('first_delay', 0))
        if db.storage_totals()['dbblob_files']:
            jq.enqueue('media.migrate_blobs', {}, priority=200, dedupe_key='media.migrate_blobs')

    def run_inline(self, name):
        t0 = time.perf_counter()
        ok = True
        try:
            tasks.HANDLERS[name](JobContext(None))
        except Exception:
            ok = False
            log.error('своя задача %s упала\n%s', name, traceback.format_exc())
        finally:
            db.reclaim(name)
        metrics.record_job(name, (time.perf_counter() - t0) * 1000.0, ok)

    def scheduler_loop(self):
        while not self.stop.is_set():
            try:
                for name in jq.due_schedules():
                    spec = tasks.SCHEDULE.get(name)
                    if not spec:
                        continue
                    if spec.get('inline'):
                        self.run_inline(name)
                    else:
                        jq.enqueue(name, {}, priority=spec.get('priority', 100), dedupe_key='sched:' + name, max_attempts=3)
            except Exception:
                log.error('сбой расписания\n%s', traceback.format_exc())
            self.stop.wait(1.0)

    def job_loop(self):
        while not self.stop.is_set():
            try:
                job = jq.claim(self.wid, tasks.LIMITS)
            except Exception:
                log.error('не взял задачу\n%s', traceback.format_exc())
                self.stop.wait(2.0)
                continue
            if not job:
                self.stop.wait(1.0)
                continue
            handler = tasks.HANDLERS.get(job['kind'])
            t0 = time.perf_counter()
            if handler is None:
                jq.fail(job['id'], 'Неизвестный вид', job['max_attempts'], job['max_attempts'])
                continue
            try:
                result = handler(JobContext(job['id'], job.get('payload')))
                jq.complete(job['id'], result)
                metrics.record_job(job['kind'], (time.perf_counter() - t0) * 1000.0, True)
            except Exception as e:
                log.error('задача %s %s упала\n%s', job['id'], job['kind'], traceback.format_exc())
                jq.fail(job['id'], repr(e), job['attempts'], job['max_attempts'])
                metrics.record_job(job['kind'], (time.perf_counter() - t0) * 1000.0, False)
            finally:
                db.reclaim(job['kind'])

    def start(self):
        self.setup()
        threading.Thread(target=self.scheduler_loop, name='worker-scheduler', daemon=True).start()
        for i in range(self.threads):
            threading.Thread(target=self.job_loop, name='worker-job-%d' % i, daemon=True).start()
        return self


_inproc = None


def start_inproc():
    global _inproc
    if _inproc is None:
        _inproc = Runner().start()
    return _inproc


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(name)s %(levelname)s %(message)s')
    runner = Runner().start()
    for s in (getattr(signal, 'SIGTERM', None), getattr(signal, 'SIGINT', None)):
        if s is not None:
            signal.signal(s, lambda *_: runner.stop.set())
    log.info('воркер поднят, потоков=%d', runner.threads)
    while not runner.stop.is_set():
        runner.stop.wait(1.0)
    metrics.aggregator.flush()


if __name__ == '__main__':
    main()
