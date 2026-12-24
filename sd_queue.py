"""One polling process owns the queue. Each child handles a single ticket."""
from dataclasses import dataclass
import logging
import sqlite3
import time


POLL_SECONDS = 60
MAX_WORKERS = 3


@dataclass(frozen=True)
class Job:
    ticket: str
    question: str = ""


class WorkQueue:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.active = {}
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, ticket TEXT NOT NULL UNIQUE,
                question TEXT NOT NULL, running INTEGER NOT NULL DEFAULT 0)""")
            # The exclusive coordinator lock is held. Recover only after a fresh scan.
            self.db.execute("UPDATE jobs SET running=0")

    def sync(self, jobs, *, complete=True):
        """Refresh pending work atomically, preserving FIFO across scans and restarts."""
        with self.db:
            if complete:
                seen = {job.ticket for job in jobs}
                old = self.db.execute("SELECT ticket FROM jobs WHERE running=0").fetchall()
                self.db.executemany("DELETE FROM jobs WHERE ticket=?",
                                    [(ticket,) for ticket, in old if ticket not in seen])
            for job in jobs:
                self.db.execute("""INSERT INTO jobs(ticket,question) VALUES (?,?)
                    ON CONFLICT(ticket) DO UPDATE SET question=excluded.question
                    WHERE jobs.question<>excluded.question""", (job.ticket, job.question))

    def waiting(self):
        return self.db.execute("SELECT count(*) FROM jobs WHERE running=0").fetchone()[0]

    def reap(self):
        for ticket, (job, process) in list(self.active.items()):
            if process.is_alive():
                continue
            process.join()
            code = process.exitcode
            process.close()
            del self.active[ticket]
            with self.db:
                # If a newer mention arrived, retain it for the next free slot.
                self.db.execute("DELETE FROM jobs WHERE ticket=? AND question=?",
                                (ticket, job.question))
                self.db.execute("UPDATE jobs SET running=0 WHERE ticket=?", (ticket,))
            logging.info("SD-%s worker finished exit=%s active=%d", ticket, code, len(self.active))

    def dispatch(self, launch, *, stopping=lambda: False):
        self.reap()
        while len(self.active) < MAX_WORKERS and not stopping():
            row = self.db.execute("""SELECT ticket,question FROM jobs WHERE running=0
                ORDER BY (question <> '') DESC, seq LIMIT 1""").fetchone()
            if row is None:
                return
            job = Job(*row)
            with self.db:
                self.db.execute("UPDATE jobs SET running=1 WHERE ticket=?", (job.ticket,))
            try:
                process = launch(job)
            except Exception:
                with self.db:
                    self.db.execute("UPDATE jobs SET running=0 WHERE ticket=?", (job.ticket,))
                raise
            self.active[job.ticket] = (job, process)
            logging.info("SD-%s worker pid=%d kind=%s active=%d", job.ticket, process.pid,
                         "question" if job.question else "primary", len(self.active))

    def close(self):
        self.db.close()


def serve(queue, scan, launch, *, clock=time.monotonic, sleep=time.sleep, stopping=lambda: False):
    """Start scans on minute boundaries relative to startup. Never overlap scans."""
    deadline = clock()
    ready = False
    while not stopping():
        if clock() >= deadline:
            try:
                jobs, complete = scan()
                queue.sync(jobs, complete=complete)
                ready = True
                logging.info("Queue waiting=%d active=%d", queue.waiting(), len(queue.active))
            except Exception as error:
                logging.error("Poll failed: %s", type(error).__name__)
            deadline += POLL_SECONDS
            if deadline <= clock():
                # Skip missed ticks instead of flooding the API after a slow scan or sleep.
                deadline += (1 + int((clock() - deadline) // POLL_SECONDS)) * POLL_SECONDS
        if ready:
            try:
                queue.dispatch(launch, stopping=stopping)
            except Exception as error:
                logging.error("Dispatch failed: %s", type(error).__name__)
                ready = False
        sleep(min(1.0, max(0.0, deadline - clock())))
    logging.info("Scheduled stop, waiting for %d active jobs", len(queue.active))
    while queue.active:
        queue.reap()
        if queue.active:
            sleep(1.0)
    logging.info("Scheduled stop complete")
