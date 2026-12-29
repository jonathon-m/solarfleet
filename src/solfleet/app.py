from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import socket
import tempfile
import zipfile
from contextlib import asynccontextmanager, suppress
from importlib.resources import files
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from solfleet import __version__
from solfleet.client_update import build_update_bundle
from solfleet.config import OrchestratorSettings
from solfleet.wifi import wifi_fingerprint
from solfleet.flash import (
    DEFAULT_ADMIN_USER,
    advertise_url,
    archive_directory,
    build_plan,
    desktop_install_url,
    install_file,
    kernel_command,
    publish_install,
    installs_dir,
    store_plan_zip,
    stored_admin_user,
    stored_payload_version,
    stored_plan_zip,
    stored_wifi_fingerprint,
    store_wifi_fingerprint,
)
from solfleet.service import FleetService
from solfleet.wol import canonical_mac

logger = logging.getLogger("solfleet.http")

UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


class DemoFlagIn(BaseModel):
    allowed: bool


class ThresholdIn(BaseModel):
    shutdown_when_revoked: bool | None = None
    idle_before_shutdown_seconds: float | None = None
    wake_after_seconds: int | None = None


class MachineIn(BaseModel):
    machine_id: str
    name: str | None = None
    mac: str | None = None
    priority: int = 0
    nominal_watts: float = 0
    wake_on_permit: bool = True


class OverrideIn(BaseModel):
    mode: str = Field(pattern="^(follow|allow|deny)$")


class FlashPlanIn(BaseModel):
    machine_id: str
    hostname: str | None = None
    orchestrator_url: str = ""
    admin_user: str = DEFAULT_ADMIN_USER
    ssh_public_key: str = ""
    nominal_watts: float = 200
    mac: str | None = None
    priority: int = 0


class ClientSetupIn(BaseModel):
    wallets: dict[str, str] | None = None
    pools: dict[str, str] | None = None
    reserve_cores: int | None = None
    allow_concurrent_cpu_gpu: bool | None = None
    cpu_enabled: bool | None = None
    gpu_enabled: bool | None = None
    client_poll_seconds: float | None = None
    wifi_ssid: str | None = None
    wifi_password: str | None = None
    amd_opencl_runtime: str | None = None


def _authorized(request: Request, settings: OrchestratorSettings) -> bool:
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer ") or not settings.token:
        return False
    got = header[len("Bearer ") :]
    try:
        return hmac.compare_digest(got.encode(), settings.token.encode())
    except Exception:
        return False


def _require_token(request: Request, settings: OrchestratorSettings) -> None:
    if not _authorized(request, settings):
        raise HTTPException(status_code=401, detail="Token refused.")


def _host_addresses() -> set[str]:
    found = {"127.0.0.1", "::1"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            found.add(info[4][0])
    except OSError:
        pass
    return found


def _from_ingress(request: Request) -> bool:
    """Home Assistant ingress is already behind the user's HA login.

    The header alone is not enough: port 8741 is on the LAN, so the TCP peer
    must be the Supervisor network or this host.
    """
    path = request.headers.get("x-ingress-path", "")
    if not path.startswith("/"):
        return False
    host = request.client.host if request.client else ""
    if host in _host_addresses():
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
        if str(address) in _host_addresses():
            return True
    return address in ipaddress.ip_network("172.30.32.0/23")


def _require_dashboard(request: Request, settings: OrchestratorSettings) -> None:
    if _authorized(request, settings) or _from_ingress(request):
        return
    raise HTTPException(status_code=401, detail="Open the Solfleet panel from Home Assistant.")


def create_app(
    settings: OrchestratorSettings,
    service: FleetService | None = None,
) -> FastAPI:
    fleet = service or FleetService(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = None
        if settings.start_loop:
            task = asyncio.create_task(_tick_loop(fleet))
        yield
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = FastAPI(title="Solfleet", lifespan=lifespan)
    app.state.fleet = fleet
    app.state.settings = settings

    @app.middleware("http")
    async def reject_cross_site(request: Request, call_next):
        if request.method in UNSAFE:
            site = request.headers.get("sec-fetch-site")
            if site is not None and site not in {"same-origin", "none"}:
                return JSONResponse({"detail": "Cross-site request refused."}, status_code=403)
        return await call_next(request)

    @app.get("/api/health")
    async def health():
        return {"ok": True, "service": "solfleet"}

    @app.get("/api/overview")
    async def overview():
        await asyncio.to_thread(fleet.refresh_balances)
        return fleet.overview()

    @app.get("/api/v1/client-update")
    async def client_update(request: Request):
        _require_token(request, settings)
        blob = await asyncio.to_thread(build_update_bundle)
        return Response(
            content=blob,
            media_type="application/gzip",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/v1/permission/{machine_id}")
    async def permission(machine_id: str, request: Request):
        _require_token(request, settings)
        return fleet.permission_document(machine_id)

    @app.post("/api/v1/machines/{machine_id}/status")
    async def status(machine_id: str, request: Request):
        _require_token(request, settings)
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="Status was not valid JSON.") from exc
        try:
            fleet.ingest_status(machine_id, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True}

    @app.post("/api/demo-permission")
    async def demo_permission(body: DemoFlagIn, request: Request):
        _require_dashboard(request, settings)
        try:
            fleet.set_mining_allowed(body.allowed)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        fleet.tick()
        return fleet.overview()

    @app.post("/api/policy")
    async def policy(body: ThresholdIn, request: Request):
        _require_dashboard(request, settings)
        try:
            fleet.update_thresholds(body.model_dump(exclude_none=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        fleet.tick()
        return fleet.overview()

    @app.post("/api/client-setup")
    async def client_setup(body: ClientSetupIn, request: Request):
        _require_dashboard(request, settings)
        try:
            fleet.update_client_setup(body.model_dump(exclude_none=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return fleet.overview()

    def _flash_urls(body: FlashPlanIn) -> tuple[str, str, str]:
        if len(body.ssh_public_key) > 8000:
            raise HTTPException(status_code=400, detail="SSH public key is too long.")
        if body.priority < -1000 or body.priority > 1000:
            raise HTTPException(status_code=400, detail="Priority must be between -1000 and 1000.")
        orchestrator_url = body.orchestrator_url.strip()
        if not orchestrator_url:
            try:
                orchestrator_url = advertise_url(settings.listen_port)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        install_url = orchestrator_url.rstrip("/") + f"/install/{body.machine_id}/"
        return orchestrator_url, install_url, (body.hostname or "").strip() or body.machine_id

    def _can_reuse(body: FlashPlanIn) -> bool:
        return (
            not body.orchestrator_url.strip()
            and not body.ssh_public_key.strip()
            and not (body.mac and body.mac.strip())
            and not (body.hostname or "").strip()
        )

    def _stored_generated_key(machine_id: str) -> tuple[bytes, str] | None:
        stored = stored_plan_zip(settings.state_file, machine_id)
        if stored is None:
            return None
        try:
            with zipfile.ZipFile(stored) as archive:
                names = set(archive.namelist())
                if "id_ed25519" not in names or "id_ed25519.pub" not in names:
                    return None
                private = archive.read("id_ed25519")
                public = archive.read("id_ed25519.pub").decode().strip()
        except (OSError, zipfile.BadZipFile, UnicodeDecodeError):
            return None
        if not private or not public:
            return None
        return private, public

    async def _ensure_plan(body: FlashPlanIn, rewrite: bool = False) -> tuple[bytes, str, str]:
        orchestrator_url, install_url, hostname = _flash_urls(body)
        if body.mac and body.mac.strip():
            try:
                canonical_mac(body.mac)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="MAC address must look like 02:00:00:00:00:10.") from exc
        wanted_user = body.admin_user.strip() or DEFAULT_ADMIN_USER
        stored = stored_plan_zip(settings.state_file, body.machine_id) if _can_reuse(body) else None
        if (
            not rewrite
            and stored is not None
            and install_file(settings.state_file, body.machine_id, "user-data") is not None
            and stored_admin_user(settings.state_file, body.machine_id) == wanted_user
            and stored_payload_version(settings.state_file, body.machine_id) == __version__
            and stored_wifi_fingerprint(settings.state_file, body.machine_id)
            == wifi_fingerprint(settings.wifi_ssid or "", settings.wifi_password or "")
        ):
            fleet.allow_rejoin(body.machine_id)
            return stored.read_bytes(), orchestrator_url, install_url

        kept_key = _stored_generated_key(body.machine_id) if rewrite and _can_reuse(body) and not body.ssh_public_key.strip() else None

        def _build() -> bytes:
            with tempfile.TemporaryDirectory(prefix="solfleet-plan-") as tmp:
                out = Path(tmp) / "plan"
                ssh_key = None
                if kept_key is not None:
                    out.mkdir(parents=True, exist_ok=True)
                    private_path = out / "id_ed25519"
                    public_path = out / "id_ed25519.pub"
                    private_path.write_bytes(kept_key[0])
                    private_path.chmod(0o600)
                    public_path.write_text(kept_key[1] + "\n", encoding="utf-8")
                    public_path.chmod(0o644)
                    ssh_key = public_path
                build_plan(
                    machine_id=body.machine_id,
                    hostname=hostname,
                    orchestrator_url=orchestrator_url,
                    out=out,
                    ssh_key=ssh_key,
                    ssh_public_key=body.ssh_public_key,
                    admin_user=wanted_user,
                    token=settings.token,
                    nominal_watts=float(body.nominal_watts),
                    install_url=install_url,
                    wifi_ssid=settings.wifi_ssid,
                    wifi_password=settings.wifi_password,
                )
                root = installs_dir(settings.state_file)
                root.mkdir(parents=True, exist_ok=True)
                root.chmod(0o700)
                dest = root / body.machine_id
                publish_install(out, dest)
                store_wifi_fingerprint(dest, settings.wifi_ssid, settings.wifi_password)
                blob = archive_directory(out)
                store_plan_zip(dest, blob)
                return blob

        try:
            blob = await asyncio.to_thread(_build)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        fleet.allow_rejoin(body.machine_id)
        fleet.log(f"Install files for {hostname} are ready. The PC joins the list when it first checks in.")
        return blob, orchestrator_url, install_url

    @app.post("/api/flash-prepare")
    async def flash_prepare(body: FlashPlanIn, request: Request):
        _require_dashboard(request, settings)
        _blob, orchestrator_url, install_url = await _ensure_plan(body, rewrite=True)
        return {
            "orchestrator_url": orchestrator_url,
            "install_url": desktop_install_url(install_url),
            "install_cmd": kernel_command(install_url),
        }

    @app.post("/api/flash-plan")
    async def flash_plan(body: FlashPlanIn, request: Request):
        _require_dashboard(request, settings)
        blob, orchestrator_url, install_url = await _ensure_plan(body)
        filename = f"solfleet-{body.machine_id}.zip"
        return Response(
            content=blob,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
                "X-Solfleet-Orchestrator-Url": orchestrator_url,
                "X-Solfleet-Install-Cmd": kernel_command(install_url),
                "X-Solfleet-Install-Url": desktop_install_url(install_url),
            },
        )

    def _install_response(install_id: str, name: str):
        path = install_file(settings.state_file, install_id, name)
        if path is None:
            raise HTTPException(status_code=404, detail="Unknown install.")
        if name.endswith(".gz"):
            media = "application/gzip"
        elif name in {"user-data", "autoinstall.yaml"}:
            media = "text/yaml"
        else:
            media = "text/plain"
        return FileResponse(path, media_type=media, headers={"Cache-Control": "no-store"})

    @app.get("/install/{install_id}")
    @app.get("/install/{install_id}/")
    async def install_document(install_id: str):
        # The desktop installer fetches the URL as a file. A directory URL used to
        # return JSON 404, which that installer then treated as the autoinstall file.
        return _install_response(install_id, "autoinstall.yaml")

    @app.get("/install/{install_id}/{name}")
    async def install_asset(install_id: str, name: str):
        return _install_response(install_id, name)

    @app.post("/api/machines")
    async def add_machine(body: MachineIn, request: Request):
        _require_dashboard(request, settings)
        try:
            fleet.register(
                body.machine_id,
                name=body.name,
                mac=body.mac,
                priority=body.priority,
                nominal_watts=body.nominal_watts,
                wake_on_permit=body.wake_on_permit,
                origin="client",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return fleet.overview()

    @app.post("/api/machines/{machine_id}/remove")
    async def remove_machine(machine_id: str, request: Request):
        _require_dashboard(request, settings)
        try:
            fleet.remove(machine_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown machine.") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        fleet.tick()
        return fleet.overview()

    @app.post("/api/machines/{machine_id}/override")
    async def override(machine_id: str, body: OverrideIn, request: Request):
        _require_dashboard(request, settings)
        try:
            fleet.set_override(machine_id, body.mode)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown machine.") from exc
        fleet.tick()
        return fleet.overview()

    @app.post("/api/machines/{machine_id}/wake")
    async def wake(machine_id: str, request: Request):
        _require_dashboard(request, settings)
        try:
            fleet.wake(machine_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown machine.") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        fleet.tick()
        return fleet.overview()

    @app.post("/api/machines/{machine_id}/update")
    async def update_machine(machine_id: str, request: Request):
        _require_dashboard(request, settings)
        try:
            fleet.request_update(machine_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown machine.") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        fleet.tick()
        return fleet.overview()

    @app.post("/api/machines/{machine_id}/reboot")
    async def reboot(machine_id: str, request: Request):
        _require_dashboard(request, settings)
        try:
            fleet.request_reboot(machine_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown machine.") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        fleet.tick()
        return fleet.overview()

    @app.post("/api/machines/{machine_id}/shutdown")
    async def shutdown(machine_id: str, request: Request):
        _require_dashboard(request, settings)
        try:
            fleet.request_shutdown(machine_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown machine.") from exc
        fleet.tick()
        return fleet.overview()

    @app.get("/", response_class=HTMLResponse)
    async def index():
        html = files("solfleet").joinpath("web/index.html").read_text(encoding="utf-8")
        token = settings.token if settings.expose_demo_token else ""
        boot = json.dumps({"demoToken": token, "demo": settings.demo_mode})
        html = html.replace("/*__BOOT__*/", f"window.SOLFLEET_BOOT = {boot};")
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    web = Path(str(files("solfleet").joinpath("web")))
    app.mount("/static", StaticFiles(directory=web), name="static")
    return app


async def _tick_loop(fleet: FleetService) -> None:
    while True:
        try:
            fleet.tick()
        except Exception:
            logger.exception("orchestrator tick failed")
        await asyncio.sleep(1)
