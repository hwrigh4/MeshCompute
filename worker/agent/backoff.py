"""Independent, capped retry delays for continuous worker operations."""

from random import uniform

from worker.config import WorkerSettings


class RetryDelay:
    def __init__(self, settings: WorkerSettings):
        self.initial = settings.poll_interval_seconds
        self.maximum = settings.max_poll_backoff_seconds
        self.reset()

    def reset(self):
        self.ceiling = self.initial

    def next_delay(self) -> float:
        delay = uniform(self.ceiling / 2, self.ceiling)
        self.ceiling = min(self.maximum, self.ceiling * 2)
        return delay
