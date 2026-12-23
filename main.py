"""Online Forever — entry point.

Starts the health HTTP endpoint (for Render / cron-job.org) and runs the
Discord gateway supervisor until stopped or a fatal error occurs.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys

from config import ConfigError, load_config
from gateway import DiscordREST, run_forever
from health import HealthState, serve_health_in_thread, start_health_server
from state import load_state


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("websockets").setLevel(logging.WARNING)


async def app(stop: asyncio.Event, cfg, state, health, rest) -> int:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass  # Windows event loop: KeyboardInterrupt handles it instead
    return await run_forever(cfg, state, health, rest, stop=stop)


def main() -> int:
    setup_logging()
    log = logging.getLogger("online-forever.main")

    try:
        cfg = load_config()
    except ConfigError as exc:
        log.error("%s", exc)
        return 1

    state = load_state(cfg.state_file, cfg.status_mode, cfg.status_text)
    log.info(
        "Starting Online Forever | status=%s | text=%r | state_file=%s",
        state.status,
        state.text,
        cfg.state_file,
    )

    health = HealthState()
    health.set_presence(state.status, state.text)

    try:
        health_server = start_health_server(cfg.port, health)
    except OSError as exc:
        log.error("Could not bind HTTP health server on port %s: %s", cfg.port, exc)
        return 1
    serve_health_in_thread(health_server)
    log.info("Health server listening on 0.0.0.0:%s (/healthz, /status, /)", cfg.port)

    rest = DiscordREST(cfg.token)
    stop = asyncio.Event()

    try:
        exit_code = asyncio.run(app(stop, cfg, state, health, rest))
    except KeyboardInterrupt:
        log.info("Interrupted; shutting down")
        exit_code = 0
    finally:
        rest.close()
        health_server.shutdown()
        health_server.server_close()

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
