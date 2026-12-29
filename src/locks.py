"""File locks for code that runs in the manager."""
import fcntl
import time


def wait_for_lock(file) -> None:
    """Take an exclusive flock, asking again and again instead of blocking in
    it. The manager's threads are gevent greenlets in one OS thread, so a
    blocking flock would also stop the greenlet that has to release the lock."""
    while True:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            time.sleep(0.1)
