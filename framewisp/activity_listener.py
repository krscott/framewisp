"""Accept the activity service's connections, each on its own thread (R-ACTIVITY-9).

Nothing uses this yet. Its caller must:

- Open the AF_UNIX SOCK_SEQPACKET socket, let only `listen` accept from it, and
  close it afterwards. `listen` never shuts it down, so a service manager that
  also holds it can keep it open for the next start. Clients that connect
  meanwhile wait in its backlog.
- Pass `SeatClients.serve` as `serve`, wrapped if the reasons it returns are to
  be logged, and keep what it needs working until `listen` returns.
"""

import select
import socket
from collections.abc import Callable
from threading import Lock, Thread

# Connections served at once, including those whose access is still being checked.
# Only one per seat stays; the others last as long as the check.
MAX_CONNECTIONS = 16


def listen(
    listener: socket.socket,
    serve: Callable[[socket.socket], object],
    *,
    stop: int,
) -> None:
    """Serve the connections to `listener` until `stop` is readable.

    `stop` is a descriptor, such as an eventfd or one end of a pipe. `serve` runs
    on its own thread for each connection and must return once it notices that the
    connection was shut down. The connection closes when it returns or raises.
    Beyond MAX_CONNECTIONS, new connections are closed at once.

    Before returning, this ends every connection and waits for its `serve` call.
    That takes as long as any access check in progress, which can be many seconds
    when logind is slow. It does the same before raising when it cannot accept a
    connection or start its thread, as when the service runs out of descriptors.
    """
    connections: dict[socket.socket, Thread] = {}
    lock = Lock()

    def run(connection: socket.socket) -> None:
        try:
            # `serve` may close its socket at any time. A duplicate keeps the
            # descriptor of `connection` ours, so that it is safe to shut down.
            with connection.dup() as own:
                serve(own)
        finally:
            # Free the place before the client can see the connection end and
            # connect again.
            with lock:
                del connections[connection]
                connection.close()

    ready = select.poll()
    ready.register(listener, select.POLLIN)
    ready.register(stop, select.POLLIN)
    try:
        while not any(fd == stop for fd, _ in ready.poll()):
            connection, _ = listener.accept()
            with lock:
                if len(connections) >= MAX_CONNECTIONS:
                    connection.close()
                    continue
                thread = Thread(target=run, args=(connection,))
                connections[connection] = thread
                try:
                    thread.start()
                except RuntimeError:
                    del connections[connection]
                    connection.close()
                    raise
    finally:
        with lock:
            for connection in connections:
                # Unlike closing it, this wakes a `serve` that is waiting for it.
                connection.shutdown(socket.SHUT_RDWR)
            threads = list(connections.values())
        for thread in threads:
            thread.join()
