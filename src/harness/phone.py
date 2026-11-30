"""The daemon-owned private phone link (SD-133, SD-136)."""

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import select
import shutil
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

import uvicorn

from harness.onboarding import OnboardingError, _atomic_write_config
from harness.phone_front import PhoneFront

_DNS = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9-]+")
_POLL_INTERVAL = 0.85
_REPLY_WINDOW = 2.5
_DAMAGED = object()
_REPAIR = (
    "Phone entry closed. phone-device.json is damaged. "
    "Run nocturne phone off, then nocturne phone on."
)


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
    # The named certificate and a fresh challenge confirm the private route to this front.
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


@contextlib.asynccontextmanager
async def private_mapping(daemon_port, dial):
    tailnet = Tailnet()
    status = await asyncio.to_thread(tailnet.status)
    authority = (status.get("Self") or {}).get("DNSName", "").rstrip(".").lower()
    if not _DNS.fullmatch(authority) or authority not in (status.get("CertDomains") or []):
        raise OnboardingError("In Tailscale DNS settings, enable MagicDNS and HTTPS certificates.")
    configs = await asyncio.to_thread(tailnet.read, "serve", "status")
    for cfg in [configs, *(configs.get("Foreground") or {}).values()]:
        if "443" in (cfg.get("TCP") or {}) or (cfg.get("AllowFunnel") or {}).get(
            authority + ":443"
        ):
            raise OnboardingError(
                "Tailscale port 443 is already in use. Free it on this Mac first."
            )
    front = PhoneFront(authority, daemon_port)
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
        server.capture_signals = contextlib.nullcontext  # The outer daemon owns OS signals.
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        child = None
        try:
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "harness.phone",
                tailnet.cli,
                backend,
                stdin=asyncio.subprocess.PIPE,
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
            yield front, tailnet, child
        except TimeoutError:
            raise OnboardingError(
                "Tailscale could not open HTTPS. Check its DNS settings."
            ) from None
        finally:
            front.revoke()
            if child:
                child.stdin.close()
                await child.wait()
            server.should_exit = True
            await serving


def _read(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def _save(path, value):
    _atomic_write_config(path, json.dumps(value) + "\n")


def _read_choice(path):
    try:
        choice = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except ValueError:
        return _DAMAGED
    if not isinstance(choice, dict) or not choice.get("revision"):
        return _DAMAGED
    if choice.get("id") and not choice.get("name"):
        return _DAMAGED
    return choice


class PhoneService:
    """The packaged daemon watches the Mac owner's private approval file."""

    def __init__(self, home, port, dial=open_https):
        self.home, self.port, self.dial = home, port, dial
        self.choice = home / "phone-device.json"
        self.state = home / "phone-state.json"
        self.origin = home / "private-origin"
        self.verifier = home / "private-device-proof.sha256"
        self.task = self.lock = None

    def clear(self):
        self.verifier.unlink(missing_ok=True)
        self.origin.unlink(missing_ok=True)
        self.state.unlink(missing_ok=True)

    async def start(self):
        if not self.home.is_dir():
            return
        lock = os.open(self.home, os.O_RDONLY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock)
            return
        self.lock = lock
        self.clear()
        self.task = asyncio.create_task(self.watch())

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.clear()
            os.close(self.lock)
            self.task = self.lock = None

    async def watch(self):
        session = previous = None
        try:
            while True:
                choice = _read_choice(self.choice)
                if choice != previous:
                    if session:
                        session.cancel()
                        await asyncio.gather(session, return_exceptions=True)
                    self.clear()
                    session = (
                        asyncio.create_task(self.run(choice))
                        if choice and choice is not _DAMAGED
                        else None
                    )
                    previous = choice
                await asyncio.sleep(0.1)
        finally:
            if session:
                session.cancel()
                await asyncio.gather(session, return_exceptions=True)

    async def run(self, choice):
        while True:
            if not self.state.exists():
                _save(self.state, [choice["revision"], None, "Starting private HTTPS."])
            try:
                async with private_mapping(self.port, self.dial) as (front, tailnet, child):
                    await self.admit(choice, front, tailnet, child)
            except (OnboardingError, OSError, ValueError, subprocess.SubprocessError) as exc:
                self.clear()
                message = (
                    str(exc)
                    if isinstance(exc, OnboardingError)
                    else "Check Tailscale and try again."
                )
                _save(self.state, [choice["revision"], False, "Private entry closed. " + message])
            await asyncio.sleep(3)

    async def admit(self, choice, front, tailnet, child):
        device = choice.get("id")
        address = "https://" + front.authority
        expiry = None

        def expire():
            self.verifier.unlink(missing_ok=True)
            front.revoke()

        try:
            while child.returncode is None:
                sampled = time.monotonic()
                addresses = await asyncio.to_thread(tailnet.addresses, device) if device else set()
                received = time.monotonic()
                next_poll = max(sampled + _POLL_INTERVAL, received)
                if _read_choice(self.choice) != choice:
                    return
                if expiry:
                    expiry.cancel()
                if received - sampled > _REPLY_WINDOW:
                    addresses = set()
                if addresses != front.addresses:
                    expire()
                if addresses:
                    if not front.proof:
                        front.proof = secrets.token_urlsafe(32)
                        _write_private(
                            self.verifier, hashlib.sha256(front.proof.encode()).hexdigest()
                        )
                        if not self.origin.exists():
                            _write_private(self.origin, address)
                    front.addresses = addresses
                    # Allow a full reply window for the next poll. Even if this reply
                    # sampled before withdrawal, two reply windows bound its use.
                    front.valid_until = next_poll + _REPLY_WINDOW
                    expiry = asyncio.get_running_loop().call_later(
                        front.valid_until - time.monotonic(), expire
                    )
                    message = f"On. Approved {choice['name']} ({device}). Open {address}"
                elif device:
                    message = (
                        f"On, entry closed. Connect the phone to Tailscale. Address: {address}"
                    )
                else:
                    message = f"On. No phone approved. Address: {address}"
                state = [choice["revision"], bool(addresses) or not device, message]
                if _read(self.state) != state:
                    _save(self.state, state)
                await asyncio.sleep(max(0, next_poll - time.monotonic()))
            raise OnboardingError("The Tailscale link ended. Check that Tailscale is connected.")
        finally:
            if expiry:
                expiry.cancel()
            expire()


def _running(home):
    lock = os.open(home, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(lock)
    return False


def phone_nocturne(config, stdout, action="status", stdin=None):
    home = config.home
    choice_path = home / "phone-device.json"
    choice = _read_choice(choice_path)
    state_path = home / "phone-state.json"
    running = _running(home)
    if choice is _DAMAGED:
        if action == "on":
            raise OnboardingError(_REPAIR)
        if action == "status":
            print(_REPAIR, file=stdout)
            return
        choice = None
    if action == "status" or (action == "on" and choice and choice.get("id")):
        state = _read(state_path)
        if not choice:
            message = "Phone link off."
        elif running and state and state[0] == choice["revision"]:
            message = state[2]
            if (
                choice.get("id")
                and state[1]
                and not (home / "private-device-proof.sha256").exists()
            ):
                message = "On, private entry closed while device status refreshes."
        else:
            message = (
                "On, private entry closed. Starting the link."
                if running
                else "On, private entry closed. Start Nocturne."
            )
        if choice and choice.get("id") and choice["id"] not in message:
            message += f" Approved {choice['name']} ({choice['id']})."
        if choice and choice.get("address") and choice["address"] not in message:
            message += f" Configured address: {choice['address']}"
        if action == "on":
            message += " To change phones, run nocturne phone revoke, then nocturne phone on."
        print(message, file=stdout)
        return
    if action == "on":
        if not running:
            raise OnboardingError("Start Nocturne on the Mac first.")
        status = Tailnet().status()
        devices = owner_devices(status)
        if not devices:
            raise OnboardingError("Connect the phone to the Mac’s Tailscale account.")
        for number, peer in enumerate(devices, 1):
            print(f"{number}. {peer['DNSName'].rstrip('.')} ({peer['ID']})", file=stdout)
        print("Enter the number of the phone to approve:", file=stdout, flush=True)
        answer = (stdin or sys.stdin).readline().strip()
        if answer not in {str(i) for i in range(1, len(devices) + 1)}:
            raise OnboardingError("No phone approved.")
        peer = devices[int(answer) - 1]
        choice = {"id": peer["ID"], "name": peer["DNSName"].rstrip(".")}
        authority = (status.get("Self") or {}).get("DNSName", "").rstrip(".").lower()
        if _DNS.fullmatch(authority):
            choice["address"] = "https://" + authority
    elif action == "revoke" and choice:
        choice = {"address": choice.get("address")}
    else:
        choice = None
    if choice is None:
        choice_path.unlink(missing_ok=True)
    else:
        choice["revision"] = secrets.token_hex(8)
        _save(choice_path, choice)
    if action in {"off", "revoke"}:
        (home / "private-device-proof.sha256").unlink(missing_ok=True)
    if not running:
        for name in ("private-origin", "private-device-proof.sha256", "phone-state.json"):
            (home / name).unlink(missing_ok=True)
    else:
        deadline = time.monotonic() + 110
        while _running(home) and time.monotonic() < deadline:
            if _read_choice(choice_path) != choice:
                raise OnboardingError("Another phone command changed the switch.")
            state = _read(state_path)
            if not choice and not state and not (home / "private-origin").exists():
                break
            if choice and state and state[0] == choice["revision"]:
                if action == "revoke":
                    break  # The previous session has ended, even if Serve cannot restart.
                if state[1] is not None:
                    if not state[1]:
                        raise OnboardingError(state[2])
                    print(state[2], file=stdout)
                    return
            time.sleep(0.05)
        else:
            raise OnboardingError("Check the phone switch with nocturne phone status.")
    print("Phone shut out." if action == "revoke" else "Phone link off.", file=stdout)


if __name__ == "__main__":
    # A pipe closes even if the daemon is killed. Its foreground Serve child must
    # then exit too, so an abandoned mapping cannot survive on a reused port.
    with subprocess.Popen(
        [sys.argv[1], "serve", "--https=443", sys.argv[2]], stdin=subprocess.DEVNULL
    ) as serve:
        while serve.poll() is None:
            if select.select([sys.stdin], [], [], 0.25)[0]:
                serve.terminate()
                try:
                    serve.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    serve.kill()
                break
