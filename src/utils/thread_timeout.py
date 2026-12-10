"""Bound blocking driver and renderer calls without holding up the web server."""

import threading


class CallTimeout(TimeoutError):
    def __init__(self, message, worker=None):
        super().__init__(message)
        self.worker = worker


def call_with_timeout(fn, timeout, name="render"):
    """Run fn on a daemon thread, returning its value or propagating its error.

    On timeout the caller receives the worker so it can avoid starting another
    call against a resource that the worker may still own.
    """
    result = {}

    def target():
        try:
            result["value"] = fn()
        except BaseException as e:  # re-raised on the calling thread
            result["error"] = e

    worker = threading.Thread(target=target, name=f"inkypi-{name}", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise CallTimeout(f"{name} did not finish within {int(timeout)} seconds", worker)
    if "error" in result:
        raise result["error"]
    return result.get("value")
