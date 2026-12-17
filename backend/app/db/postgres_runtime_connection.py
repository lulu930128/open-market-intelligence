"""Bound a lost Windows Docker forwarding socket, even during pool ping."""
import psycopg


class RuntimeConnection(psycopg.Connection):
    # A local TCP forwarder may acknowledge packets after its PostgreSQL peer
    # has disappeared. Neither a server statement_timeout nor TCP keepalives
    # can end that wait. Allow the existing 180s historical reads to complete.
    max_wait_seconds = 240.0
    _driver_closed = None

    def close(self):
        super().close()
        if self.closed and self._driver_closed is not None:
            self._driver_closed()

    def wait(self, gen, interval=0.1, timeout=None):
        limit = self.max_wait_seconds if timeout is None else min(timeout, self.max_wait_seconds)
        try:
            return super().wait(gen, interval=interval, timeout=limit)
        except psycopg.errors._WaitTimeout:
            # A COMMIT might already have been accepted. Invalidate only this
            # connection and propagate the error. Never replay the operation.
            self.close()
            raise
