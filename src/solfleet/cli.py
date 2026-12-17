from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from solfleet.client import Controller
from solfleet.config import ClientSettings, OrchestratorSettings


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "flash":
        from solfleet.flash import main as flash_main

        return flash_main(argv[1:])

    parser = argparse.ArgumentParser(prog="solfleet")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="Run the fleet orchestrator and dashboard")
    serve.add_argument("--config", required=True)
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)

    client = sub.add_parser("client", help="Run the per-machine mining controller")
    client.add_argument("--config", required=True)

    doctor = sub.add_parser("doctor", help="Show hardware, the chosen workload, and permission")
    doctor.add_argument("--config", required=True)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.command == "serve":
        import uvicorn

        from solfleet.app import create_app

        settings = OrchestratorSettings.from_file(Path(args.config))
        if args.host:
            settings.listen_host = args.host
        if args.port:
            settings.listen_port = args.port
        uvicorn.run(create_app(settings), host=settings.listen_host, port=settings.listen_port)
        return 0

    settings = ClientSettings.from_file(Path(args.config))
    if args.command == "doctor":
        return _doctor(settings)
    controller = Controller(settings)
    controller.run()
    return 0


def _doctor(settings: ClientSettings) -> int:
    controller = Controller(settings)
    if controller.inventory is None:
        print(controller.inventory_error or "Hardware could not be read.")
        return 1
    print(controller.inventory.summary())
    print(f"memory: {controller.inventory.memory_mb} MiB")
    for gpu in controller.inventory.gpus:
        runtime = "runtime ok" if gpu.runtime_ok else "no runtime"
        print(f"gpu {gpu.index}: {gpu.vendor} {gpu.model} ({runtime})")
    print("miners:", ", ".join(sorted(controller.installed)) or "none installed")
    selection = controller._select(None)
    print(selection.summary)
    for note in selection.notes:
        print(f"  {note}")
    ok, payload = controller.transport.fetch()
    if not ok:
        print(f"permission: no contact ({payload}). Mining would stay stopped.")
        return 0
    from datetime import datetime, timezone

    from solfleet.permission import evaluate_permission

    verdict = evaluate_permission(payload, machine_id=settings.machine_id, now=datetime.now(timezone.utc))
    print(f"permission: {'allow' if verdict.allowed else 'deny'} — {verdict.reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
