import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from src.utils.logger import logger


def write_demand(path: Path, workers: int) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(
                json.dumps(
                    {"workers": workers, "observed_at": int(time.time())}
                ).encode()
            )
            output.flush()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def publish_demand(path, measure):
    stop = threading.Event()

    def publish():
        while not stop.is_set():
            try:
                write_demand(path, measure())
            except Exception:
                logger.warning("Could not publish queue demand", exc_info=True)
            stop.wait(10)

    thread = threading.Thread(target=publish, name="queue-demand", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1)
