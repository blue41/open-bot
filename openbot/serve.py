"""Start the server: `python -m openbot.serve`. run.sh uses this.

This Mac only (default): HTTP on 127.0.0.1:PORT. LAN mode (OPENBOT_HOST=0.0.0.0): the same HTTP
listener on 127.0.0.1, plus HTTPS on HOST:TLS_PORT for the iPhone. Nothing on the network is
ever plain HTTP, so the access token and any password typed on the phone are encrypted.
Both listeners serve one app in one process; only the first runs the lifespan (startup, scheduler).
"""

from __future__ import annotations

import asyncio
import contextlib
import signal

import uvicorn

from . import config, tls


class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self):  # main() handles signals for both servers
        yield


def main() -> None:
    from .server import _lan_addresses, app

    servers = [_Server(uvicorn.Config(app, host="127.0.0.1", port=config.PORT, lifespan="on"))]
    if config.lan_mode():
        cert, key = tls.ensure_cert(_lan_addresses())
        servers.append(_Server(uvicorn.Config(app, host=config.SERVER_HOST, port=config.TLS_PORT, lifespan="off",
                                              ssl_certfile=str(cert), ssl_keyfile=str(key))))

    def stop(*_):
        for s in servers:
            if s.should_exit:
                s.force_exit = True
            s.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)

    async def run():
        await asyncio.gather(*(s.serve() for s in servers))

    asyncio.run(run())


if __name__ == "__main__":
    main()
