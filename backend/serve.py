"""Run the FamilyCart backend as one Render web service."""

import http.client
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable


LOOPBACK = "127.0.0.1"
AUTH = ("backend.services.auth_service.app", 8001, "/api/v1/auth/google/config")
SHOPPING = ("backend.services.familycart_service.app", 8002, "/docs")
REFRESH = ("backend.services.refresh_service.app", 8003, "/docs")
MAPS = ("backend.services.maps_service.app", 8004, "/health")
GATEWAY = "backend.api_gateway.app"
STARTUP_TIMEOUT = 90
SHUTDOWN_TIMEOUT = 8


def start(module: str, port: int, host: str = LOOPBACK) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", f"{module}:app", "--host", host,
         "--port", str(port), "--workers", "1", "--timeout-graceful-shutdown", "5", "--no-access-log"],
        start_new_session=os.name == "posix",
    )


def check_processes(processes: dict[str, subprocess.Popen]) -> None:
    for module, process in processes.items():
        status = process.poll()
        if status is not None:
            raise RuntimeError(f"{module} exited with status {status}")


def responds(port: int, path: str) -> bool:
    connection = http.client.HTTPConnection(LOOPBACK, port, timeout=1)
    try:
        connection.request("GET", path)
        return connection.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def wait_for_services(
    services: tuple[tuple[str, int, str], ...],
    processes: dict[str, subprocess.Popen],
    should_stop: Callable[[], bool],
) -> None:
    pending = list(services)
    deadline = time.monotonic() + STARTUP_TIMEOUT
    while pending and not should_stop():
        check_processes(processes)
        pending = [service for service in pending if not responds(service[1], service[2])]
        if pending and time.monotonic() >= deadline:
            names = ", ".join(module for module, _, _ in pending)
            raise RuntimeError(f"Timed out waiting for {names}")
        if pending:
            time.sleep(0.25)


def stop_processes(processes: Iterable[subprocess.Popen]) -> None:
    processes = list(processes)
    for process in processes:
        if process.poll() is None:
            process.terminate()
    deadline = time.monotonic() + SHUTDOWN_TIMEOUT
    for process in processes:
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def main() -> None:
    port = int(os.environ.get("PORT", "10000"))
    if not 1024 <= port <= 65535 or port in range(8001, 8005):
        raise SystemExit("PORT must be between 1024 and 65535 and outside the private range 8001–8004")

    stopping = False

    def request_shutdown(_signum, _frame):
        nonlocal stopping
        stopping = True

    def should_stop():
        return stopping

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)

    processes = {}
    try:
        for module, private_port, _ in (AUTH, SHOPPING, MAPS):
            processes[module] = start(module, private_port)
        wait_for_services((AUTH,), processes, should_stop)
        if stopping:
            return

        processes[REFRESH[0]] = start(REFRESH[0], REFRESH[1])
        wait_for_services((SHOPPING, REFRESH, MAPS), processes, should_stop)
        if stopping:
            return

        processes[GATEWAY] = start(GATEWAY, port, host="0.0.0.0")
        while not stopping:
            check_processes(processes)
            time.sleep(0.25)
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
    finally:
        gateway = processes.pop(GATEWAY, None)
        if gateway is not None:
            stop_processes((gateway,))
        stop_processes(processes.values())


if __name__ == "__main__":
    main()
