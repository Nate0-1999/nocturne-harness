"""The Mac owner's foreground phone switch (SD-133, SD-136)."""

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
from pathlib import Path

import uvicorn

from harness.onboarding import OnboardingError
from harness.phone_front import PhoneFront

_DNS = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9-]+")


class Tailnet:
    def __init__(self):
        self.cli = shutil.which("tailscale")
        if not self.cli:
            app_cli = Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")
            if app_cli.is_file():
                self.cli = str(app_cli)
            else:
                raise OnboardingError("Install the Tailscale Mac app and sign in on this Mac.")

    def read(self, *args):
        try:
            result = subprocess.run(
                [self.cli, *args, "--json"],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=5,
                check=True,
            )
            data = json.loads(result.stdout)
            if data is None and args == ("serve", "status"):
                return {}
            if isinstance(data, dict):
                return data
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        raise OnboardingError("Open Tailscale on this Mac, sign in and connect, then try again.")

    def status(self):
        status = self.read("status")
        if status.get("BackendState") != "Running":
            raise OnboardingError(
                "Open Tailscale on this Mac, sign in and connect, then try again."
            )
        return status

    def addresses(self, device):
        for peer in owner_devices(self.status()):
            if peer["ID"] == device:
                return set(peer.get("TailscaleIPs") or [])
        return set()


def owner_devices(status):
    owner = (status.get("Self") or {}).get("UserID")
    return [
        p
        for p in (status.get("Peer") or {}).values()
        if owner
        and p.get("UserID") == owner
        and p.get("ID")
        and not p.get("Expired")
        and not p.get("Tags")
        and p.get("TailscaleIPs")
        and _DNS.fullmatch((p.get("DNSName") or "").rstrip("."))
    ]


def _write_private(path, text):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
        out.write(text + "\n")


async def open_https(authority):
    return await asyncio.open_connection(authority, 443, ssl=ssl.create_default_context())


async def check_private_https(front, dial):
    # Verify certificate issuance and the actual signed forwarding process before
    # offering a device. The probe receives the same refusal as every unapproved request.
    front.startup_check = secrets.token_hex(16)
    try:
        async with asyncio.timeout(90):
            reader, writer = await dial(front.authority)
            try:
                probe = (
                    f"GET / HTTP/1.1\r\nHost: {front.authority}\r\n"
                    f"X-Nocturne-Phone-Check: {front.startup_check}\r\nConnection: close\r\n\r\n"
                )
                writer.write(probe.encode("ascii"))
                await writer.drain()
                status = (await reader.readline()).split()
                if status[1:2] == [b"403"] and front.startup_check is None:
                    return
            finally:
                writer.close()
    except (OSError, TimeoutError):
        pass
    raise OnboardingError(
        "Nocturne could not verify private HTTPS from the Tailscale Mac app. "
        "Check that the app is connected and HTTPS is enabled, then try again."
    )


async def phone_session(
    home, daemon_port, stdin, stdout, *, front_factory=PhoneFront, dial=open_https
):
    origin = home / "private-origin"
    verifier = home / "private-device-proof.sha256"
    # Lock the existing private directory; a second terminal cannot revoke the first session.
    lock = os.open(home, os.O_RDONLY)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OnboardingError("The phone switch is already open in another terminal.") from None
        origin.unlink(missing_ok=True)
        verifier.unlink(missing_ok=True)
        tailnet = Tailnet()
        status = tailnet.status()
        authority = (status.get("Self") or {}).get("DNSName", "").rstrip(".").lower()
        if not _DNS.fullmatch(authority) or authority not in (status.get("CertDomains") or []):
            raise OnboardingError(
                "In Tailscale DNS settings, enable MagicDNS and HTTPS certificates."
            )
        configs = tailnet.read("serve", "status")
        for cfg in [configs, *(configs.get("Foreground") or {}).values()]:
            if "443" in (cfg.get("TCP") or {}) or (cfg.get("AllowFunnel") or {}).get(
                authority + ":443"
            ):
                raise OnboardingError(
                    "Tailscale port 443 is already in use. Free it on this Mac first."
                )
        devices = owner_devices(status)
        if not devices:
            raise OnboardingError("Open Tailscale on your phone and sign in to this Mac’s account.")
        front = front_factory(authority, daemon_port, tailnet.addresses)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            backend = "http://127.0.0.1:" + str(listener.getsockname()[1])
            server = uvicorn.Server(
                uvicorn.Config(
                    front,
                    proxy_headers=False,
                    lifespan="off",
                    interface="asgi3",
                    access_log=False,
                    log_config=None,
                    timeout_graceful_shutdown=2,
                )
            )
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            child = None
            try:
                child = await asyncio.create_subprocess_exec(
                    tailnet.cli,
                    "serve",
                    "--https=443",
                    backend,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                # Read the configuration. CLI announcements vary between releases.
                async with asyncio.timeout(12):
                    while child.returncode is None:
                        cfg = await asyncio.to_thread(tailnet.read, "serve", "status")
                        owned = [
                            c
                            for c in (cfg.get("Foreground") or {}).values()
                            if (c.get("Web") or {})
                            .get(authority + ":443", {})
                            .get("Handlers", {})
                            .get("/", {})
                            .get("Proxy")
                            == backend
                            and c.get("TCP", {}).get("443", {}).get("HTTPS")
                        ]
                        if len(owned) == 1:
                            break
                        await asyncio.sleep(0.1)
                    else:
                        raise OnboardingError(
                            "Tailscale could not open private HTTPS. Check its DNS settings."
                        )
                if any(
                    (c.get("AllowFunnel") or {}).get(authority + ":443")
                    for c in [cfg, *(cfg.get("Foreground") or {}).values()]
                ):
                    raise OnboardingError("Tailscale did not confirm a private HTTPS address.")
                await check_private_https(front, dial)
                print("Choose the phone to approve on this Mac:", file=stdout)
                for i, p in enumerate(devices, 1):
                    print(f"{i}. {p['DNSName'].rstrip('.')}  ({p['ID']})", file=stdout)
                print("Enter its number, or off to close.", file=stdout, flush=True)
                lines = asyncio.Queue()
                loop = asyncio.get_running_loop()

                def read_line():
                    value = stdin.readline()
                    lines.put_nowait(value.strip() if value else "off")
                    if not value:
                        loop.remove_reader(stdin)

                loop.add_reader(stdin, read_line)
                try:
                    while (
                        child.returncode is None and not serving.done() and not server.should_exit
                    ):
                        try:
                            line = await asyncio.wait_for(lines.get(), 1)
                        except TimeoutError:
                            if front.device and not await asyncio.to_thread(
                                tailnet.addresses, front.device
                            ):
                                line = "revoke"
                            else:
                                continue
                        if line == "off":
                            break
                        if line == "revoke":
                            verifier.unlink(missing_ok=True)
                            front.revoke()
                            print(
                                "Phone shut out. Enter off to close the link.",
                                file=stdout,
                                flush=True,
                            )
                        elif (
                            line.isascii()
                            and line.isdecimal()
                            and len(line) <= len(str(len(devices)))
                            and 1 <= int(line) <= len(devices)
                        ):
                            peer = devices[int(line) - 1]
                            if not await asyncio.to_thread(tailnet.addresses, peer["ID"]):
                                print("That device is unavailable.", file=stdout, flush=True)
                                continue
                            verifier.unlink(missing_ok=True)
                            front.revoke()
                            proof = secrets.token_urlsafe(32)
                            _write_private(
                                verifier, hashlib.sha256(proof.encode("ascii")).hexdigest()
                            )
                            if not origin.exists():
                                _write_private(origin, "https://" + authority)
                            front.device, front.proof = peer["ID"], proof
                            print(
                                f"Approved {peer['DNSName'].rstrip('.')} ({peer['ID']}). Open https://{authority}\n"
                                "Enter revoke to shut out the phone, or off to close the link.",
                                file=stdout,
                                flush=True,
                            )
                        else:
                            print("Enter a listed number, revoke, or off.", file=stdout, flush=True)
                finally:
                    loop.remove_reader(stdin)
            except TimeoutError:
                raise OnboardingError(
                    "Tailscale could not open HTTPS. Enable MagicDNS and HTTPS certificates."
                ) from None
            finally:
                origin.unlink(missing_ok=True)
                verifier.unlink(missing_ok=True)
                front.revoke()
                if child and child.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        child.terminate()
                    try:
                        await asyncio.wait_for(child.wait(), 3)
                    except TimeoutError:
                        child.kill()
                        await child.wait()
                server.should_exit = True
                await serving
                print("Phone link off.", file=stdout, flush=True)
    finally:
        os.close(lock)


def phone_nocturne(config, stdout):
    if sys.platform != "darwin":
        raise OnboardingError("Open the phone switch on the Mac that runs Nocturne.")
    asyncio.run(phone_session(config.home, config.daemon_port, sys.stdin, stdout))
