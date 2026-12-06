#!/usr/bin/env python3
"""
baichuan_init.py — initialize a brand-new Reolink camera over the Baichuan
protocol (TCP port 9000), with NO Reolink app or desktop client.

Why this exists
---------------
A factory-fresh Reolink camera (e.g. RLC-510WA on recent firmware) ships
*uninitialized*: no admin password is set and HTTP/HTTPS/RTSP/ONVIF are all
disabled, so only port 9000 (the proprietary "Baichuan" protocol) is open.
The official apps use that port to (a) set the first admin password and
(b) enable the standard ports. This script does the same two things using the
reverse-engineered protocol, after which the plain-HTTP `reolink_wifi_setup.py`
can take over.

How it works
------------
The framing, XOR/AES encryption and the legacy->modern login handshake are all
already implemented (and battle-tested) in the `reolink_aio` library, which we
reuse via `Host(..., bc_only=True).baichuan`. The Baichuan command IDs come from
the neolink Wireshark dissector:

    cmd_id  1   login
    cmd_id  2   logout
    cmd_id 36   <ServerPort> (write)   -> enable HTTP/HTTPS/RTSP/ONVIF
    cmd_id 37   <ServerPort>           -> read port state          (GetNetPort)
    cmd_id 58   <UserList>             -> read users               (GetUser)
    cmd_id 59   <UserList> (write)     -> add/modify user+password  <-- the one
    cmd_id 80   <VersionInfo>          -> device/firmware info       piece not in
                                                                     reolink_aio
    cmd_id 199  <Support>              -> capability flags (rtsp/onvif/rtmp/...)

reolink_aio already implements cmd 1/2/36/37/58/80. The ONLY thing it lacks is
the cmd_id 59 user write, so that XML is the single reverse-engineered payload
in this file. If the camera rejects it, use `probe` to inspect the read-side
`<UserList>` (cmd 58) structure and/or `raw` to replay exact bytes captured
from the official client, then tweak `build_set_password_xml()` below.

Usage
-----
    pip install reolink-aio loguru rich

    # 1. Read-only: confirm the camera is reachable + uninitialized, and that
    #    blank-password login works. Changes nothing.
    python baichuan_init.py 192.168.1.60 probe

    # 2. Set the first admin password (you are prompted for it, twice).
    python baichuan_init.py 192.168.1.60 set-password

    # 3. Turn on the normal service ports (prompts for the current password).
    python baichuan_init.py 192.168.1.60 --ask-password enable \
        --ports http https rtsp onvif

    # Or do 2+3 in one shot:
    python baichuan_init.py 192.168.1.60 init

    # Camera without a web server (80/443 never open): set the password
    # over Baichuan instead.
    python baichuan_init.py 192.168.1.60 init --baichuan-only

    # Escape hatch: send an arbitrary cmd_id with an XML body read from a file
    # (e.g. reconstructed from a packet capture).
    python baichuan_init.py 192.168.1.60 --ask-password raw --cmd-id 59 \
        --body-file mybody.xml

    # Add -v for debug logging (shows the reolink_aio Baichuan wire traffic).

Notes
-----
* A fresh camera accepts admin with an EMPTY password; that is the default for
  `probe`/`set-password`. Pass --username and --ask-password to override.
* Passwords can still be given on the command line (-p, or as the argument to
  set-password/init) for scripting, but they are then visible in shell history
  and the process list. Prefer the prompts or REOLINK_PASSWORD in .env.
* By default the password change goes over the web CGI: HTTPS when the camera
  offers it (self-signed certificate, so unauthenticated but encrypted); plain
  HTTP is only a fallback and can be refused with --https-only.
* With --baichuan-only the password is written with cmd 59 instead, for
  cameras that have no web server.
* Sending a wrong command is safe: the camera replies with an error code, it
  does not brick. This script never writes firmware.
* Do this on an isolated VLAN with the camera blocked from the internet.
"""

import argparse
import asyncio
import getpass
import logging
import os
import sys
from xml.etree import ElementTree as XML
from xml.sax.saxutils import escape as xml_escape

from loguru import logger

from reolink_env import load_env
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from reolink_aio.api import Host
from reolink_aio.baichuan.util import PortType
from reolink_aio.exceptions import (
    ApiError,
    CredentialsInvalidError,
    ReolinkError,
)

console = Console()

# --------------------------------------------------------------------------- #
#  ASCII art banner
# --------------------------------------------------------------------------- #
BANNER = r"""
 ____       _      _ _       _      ___       _ _
|  _ \ ___ | | ___(_) |_ __ | | __ |_ _|_ __ (_) |_
| |_) / _ \| |/ _ \ | | '_ \| |/ /  | || '_ \| | __|
|  _ < (_) | |  __/ | | | | |   <   | || | | | | |_
|_| \_\___/|_|\___|_|_|_| |_|_|\_\ |___|_| |_|_|\__|
   B A I C H U A N   ( port 9000 )   no app required
"""


def show_banner() -> None:
    art = Text(BANNER, style="bold cyan")
    console.print(
        Panel(
            art,
            border_style="cyan",
            subtitle="[dim]reverse-engineered camera init • be on an isolated VLAN[/dim]",
        )
    )


# --------------------------------------------------------------------------- #
#  Logging: route loguru + reolink_aio's stdlib logging through one sink
# --------------------------------------------------------------------------- #
class _InterceptHandler(logging.Handler):
    """Forward stdlib logging records (used by reolink_aio) into loguru."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        frame, depth = logging.currentframe(), 2
        while frame and frame.f_code.co_filename == logging.__file__:
            frame = frame.f_back
            depth += 1
        logger.opt(depth=depth, exception=record.exc_info).log(
            level, record.getMessage()
        )


def setup_logging(verbose: bool) -> None:
    logger.remove()
    logger.add(
        sys.stderr,
        level="DEBUG" if verbose else "INFO",
        format=(
            "<dim>{time:HH:mm:ss}</dim> <level>{level: <7}</level> "
            "<level>{message}</level>"
        ),
        colorize=True,
    )
    # Capture reolink_aio's internal logging too (esp. the Baichuan wire debug).
    logging.basicConfig(handlers=[_InterceptHandler()], level=0, force=True)
    logging.getLogger("reolink_aio").setLevel(
        logging.DEBUG if verbose else logging.WARNING
    )


# --------------------------------------------------------------------------- #
#  Baichuan helpers
# --------------------------------------------------------------------------- #
XML_HEADER = '<?xml version="1.0" encoding="UTF-8" ?>\n'

# cmd_id for the UserList write. From the neolink dissector: 59 = <UserList> (write).
CMD_SET_USER = 59


def build_set_password_xml(username: str, new_password: str, user_level: int = 1,
                           user_id: int = 0) -> str:
    """
    Construct the cmd_id 59 (<UserList> write) body that sets a user's password.

    This is the single reverse-engineered payload in the project. It mirrors the
    <User> element the camera itself returns for cmd 58:
        <userId>, <userName>, <userLevel>, <loginState>, <userSetState>none
    with two changes: a plain `<password>` is added and `<userSetState>` is set
    to `modify`. Verified on a B1200 (firmware v3.1.0.5036): the old password
    stops working and the new one logs in.

    `userSetState` is what makes it take effect. Without it the camera answers
    200 and changes nothing, whether the password is sent as `<password>` or as
    `<oldPassword>`/`<newPassword>` (those are the HTTP `ModifyUser` CGI's field
    names, not Baichuan's). The old password is not sent: the logged-in session
    is the authorization.

    A `modify` write WITHOUT a `<password>` element blanks the password (seen on
    the B1200), so keep the element when experimenting with `raw`.
    """
    username = xml_escape(username)
    new_password = xml_escape(new_password)
    return (
        XML_HEADER
        + "<body>\n"
        + '<UserList version="1.1">\n'
        + "<User>\n"
        + f"<userId>{user_id}</userId>\n"
        + f"<userName>{username}</userName>\n"
        + f"<password>{new_password}</password>\n"
        + f"<userLevel>{user_level}</userLevel>\n"
        + "<loginState>1</loginState>\n"
        + "<userSetState>modify</userSetState>\n"
        + "</User>\n"
        + "</UserList>\n"
        + "</body>"
    )


def make_host(ip: str, username: str, password: str, port: int) -> Host:
    """Create a Baichuan-only reolink_aio Host."""
    return Host(host=ip, username=username, password=password, bc_port=port, bc_only=True)


async def _login(host: Host, username: str, password: str) -> None:
    """Log in over Baichuan, with a clearer message on the common failure modes."""
    blank = "" if password else " [dim](empty password)[/dim]"
    logger.info(f"Connecting to {host._host}:{host.baichuan.port} over Baichuan...")
    try:
        await host.baichuan.login()
    except CredentialsInvalidError:
        logger.error(
            "Login rejected. For a factory-fresh camera leave --password empty "
            "(the default). If you already set a password, pass it with --password. "
            "If the camera is initialized but you forgot the password, factory-reset "
            "it (hold the reset pin)."
        )
        raise
    console.print(f"[green]✓[/green] Login OK as [bold]{username}[/bold]{blank}")


# --------------------------------------------------------------------------- #
#  Commands
# --------------------------------------------------------------------------- #
async def cmd_probe(args) -> None:
    """Read-only: log in and dump version, users and port state. Changes nothing."""
    host = make_host(args.ip, args.username, args.password, args.port)
    try:
        await _login(host, args.username, args.password)

        # cmd 80 -> VersionInfo
        try:
            info = await host.baichuan.get_info()
            table = Table(title="Device info (cmd 80)", title_style="bold cyan",
                          show_header=False, border_style="dim")
            for k, v in info.items():
                table.add_row(f"[cyan]{k}[/cyan]", str(v))
            console.print(table)
        except ReolinkError as err:
            logger.warning(f"get_info failed: {err}")

        # cmd 58 -> UserList (read)
        try:
            await host.baichuan.GetUser()
            table = Table(title="Users (cmd 58)", title_style="bold cyan",
                          border_style="dim")
            table.add_column("userName", style="bold")
            table.add_column("level")
            table.add_column("raw")
            for u in host._users:
                table.add_row(u.get("userName", "?"), u.get("level", "?"), str(u))
            console.print(table)
        except ReolinkError as err:
            logger.warning(f"GetUser failed: {err}")

        # cmd 37 -> ServerPort (read)
        try:
            ports = await host.baichuan.get_ports()
            table = Table(title="Ports (cmd 37)", title_style="bold cyan",
                          border_style="dim")
            table.add_column("protocol", style="bold")
            table.add_column("state")
            for proto, state in ports.items():
                enabled = state.get("enable")
                style = "green" if enabled else "red"
                table.add_row(f"[{style}]{proto}[/{style}]", str(state))
            console.print(table)
        except ReolinkError as err:
            logger.warning(f"get_ports failed: {err}")

        console.print(Panel("[bold green]Probe complete — nothing was changed.[/bold green]",
                            border_style="green"))
    finally:
        await _safe_logout(host)


async def _set_password(host: Host, username: str, new_password: str,
                        user_level: int) -> str:
    xml = build_set_password_xml(username, new_password, user_level)
    # The body holds the password, so only its size is logged.
    logger.debug(f"cmd {CMD_SET_USER} body: {len(xml)} bytes (not logged: contains passwords)")
    return await host.baichuan.send(cmd_id=CMD_SET_USER, body=xml)


# cmd_id for the <Support> capability block.
CMD_SUPPORT = 199
# Streaming capabilities in <Support>. All of them 0 is taken to mean the
# firmware has no web server either. Seen on one camera, an NVR-kit B1200:
# cmd 36 is accepted and cmd 37 reads back "enabled", but 80/443 never listen.
STREAM_FLAGS = ("rtsp", "onvif", "rtmp")

NO_WEB_HINT = (
    "Retry with --baichuan-only to set the password over Baichuan (cmd 59) "
    "instead of the web CGI."
)


async def _get_support(host: Host) -> dict[str, str]:
    """Return the top-level flags of the camera's <Support> block (cmd 199).

    Empty if the camera does not answer or the reply cannot be parsed, so a
    missing capability block never blocks anything.
    """
    try:
        root = XML.fromstring(await host.baichuan.send(cmd_id=CMD_SUPPORT))
    except (ReolinkError, XML.ParseError) as err:
        logger.debug(f"cmd {CMD_SUPPORT} (Support) unavailable: {err}")
        return {}
    support = root if root.tag == "Support" else root.find(".//Support")
    if support is None:
        return {}
    return {el.tag: (el.text or "").strip() for el in support if len(el) == 0}


def _lacks_web_server(support: dict[str, str]) -> bool:
    """True if the camera reports every streaming capability as unsupported."""
    return all(support.get(flag) == "0" for flag in STREAM_FLAGS)


WEB_PORTS = {"https": 443, "http": 80}
WEB_WAIT_SECONDS = 20  # the web daemon takes a few seconds to start listening


async def _wait_for_port(ip: str, port: int, timeout: float = WEB_WAIT_SECONDS) -> bool:
    """Return True once a TCP connect to ip:port succeeds, False after `timeout`."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, port), timeout=2
            )
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            return True
        except (OSError, asyncio.TimeoutError):
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(1)


async def _open_web(host: Host, ip: str, https_only: bool) -> str:
    """
    Open a web port (cmd 36) for the CGI password change; return its scheme.

    HTTPS is preferred so the password is not sent in cleartext. Plain HTTP is
    only enabled if HTTPS does not come up, and never with `https_only`.

    Fails up front, before touching any port, if the camera's capability block
    says it has no web server.
    """
    if _lacks_web_server(await _get_support(host)):
        raise ReolinkError(
            "This camera reports no RTSP/ONVIF/RTMP support (cmd 199), which "
            "means its firmware has no web server: ports 80/443 will not come "
            "up. The password was NOT changed. " + NO_WEB_HINT
        )

    logger.info("Enabling HTTPS (cmd 36) so the password can be set over the CGI...")
    try:
        await host.baichuan.set_port_enabled(PortType.https, True)
        if await _wait_for_port(ip, WEB_PORTS["https"]):
            return "https"
        logger.warning(f"HTTPS port {WEB_PORTS['https']} did not come up.")
    except ReolinkError as err:
        logger.warning(f"Could not enable HTTPS: {err}")

    if https_only:
        raise ReolinkError("HTTPS is unavailable and --https-only was given; "
                           "the password was NOT changed. " + NO_WEB_HINT)

    logger.warning(
        "Falling back to plain HTTP: the password will be sent UNENCRYPTED on "
        "the network. Use --https-only to refuse this."
    )
    await host.baichuan.set_port_enabled(PortType.http, True)
    if not await _wait_for_port(ip, WEB_PORTS["http"]):
        raise ReolinkError(f"HTTP port {WEB_PORTS['http']} did not come up; "
                           "the password was NOT changed. " + NO_WEB_HINT)
    return "http"


def _set_password_via_web(ip: str, username: str, old_password: str,
                          new_password: str, scheme: str) -> None:
    """
    Set the admin password over the documented `ModifyUser` CGI.

    This is the default path. The Baichuan cmd 59 write
    (`build_set_password_xml`, used by --baichuan-only) is the alternative for
    cameras without a web server.
    `ReolinkCamera` sends `newPassword`/`oldPassword` and re-logs-in to confirm
    the change. Only `scheme` is used: there is no silent downgrade to HTTP.
    """
    from reolink_wifi_setup import ReolinkAPIError, ReolinkCamera

    cam = ReolinkCamera(ip=ip, username=username, password=old_password,
                        schemes=(scheme,))
    try:
        cam.login()
        try:
            cam.set_admin_password(new_password)  # raises if the change didn't take
        finally:
            cam.logout()
    except ReolinkAPIError as err:
        raise ReolinkError(f"Password change over {scheme.upper()} failed: {err}") from err


# After a rejected login the camera resets new connections for a few seconds.
LOGIN_RETRIES = 4
LOGIN_RETRY_SECONDS = 5


async def _password_accepted(args, password: str) -> bool:
    """True if a fresh Baichuan login with `password` succeeds, False if rejected."""
    for attempt in range(LOGIN_RETRIES):
        host = make_host(args.ip, args.username, password, args.port)
        try:
            await host.baichuan.login()
            return True
        except CredentialsInvalidError:
            return False
        except ReolinkError as err:  # connection reset: back off and retry
            if attempt == LOGIN_RETRIES - 1:
                raise
            logger.debug(f"Login attempt failed ({err}), retrying...")
            await asyncio.sleep(LOGIN_RETRY_SECONDS)
        finally:
            await _safe_logout(host)
    return False


async def _set_password_via_baichuan(args, new_password: str) -> None:
    """
    Set the password with the Baichuan cmd 59 write, for cameras without a web server.

    The camera answers 200 to cmd 59 even when it ignores it, so the result is
    checked with a fresh login using the new password.
    """
    if new_password == args.password:
        raise ReolinkError("The new password is the same as the current one.")

    host = make_host(args.ip, args.username, args.password, args.port)
    try:
        await _login(host, args.username, args.password)
        logger.info(f"Setting password for '{args.username}' over Baichuan (cmd {CMD_SET_USER})...")
        await _set_password(host, args.username, new_password, args.user_level)
    finally:
        await _safe_logout(host)

    logger.info("Verifying with a fresh login...")
    await asyncio.sleep(2)
    if not await _password_accepted(args, new_password):
        raise ReolinkError(
            f"cmd {CMD_SET_USER} was accepted but the new password is rejected: "
            "the password was NOT changed. This firmware ignores the Baichuan "
            "user write; initialize the camera with a Reolink NVR or the app."
        )


def _prompt_new_password(args) -> str:
    """Return the new password: the CLI argument if given, else prompt twice."""
    new_password = args.new_password
    if new_password is None:
        new_password = getpass.getpass(f"New password for '{args.username}': ")
        if new_password != getpass.getpass("Confirm new password: "):
            logger.error("Passwords do not match.")
            sys.exit(2)
    if not new_password:
        logger.error("The new password must not be empty.")
        sys.exit(2)
    return new_password


async def cmd_set_password(args) -> None:
    new_password = _prompt_new_password(args)
    if args.baichuan_only:
        await _set_password_via_baichuan(args, new_password)
        console.print("[green]✓[/green] Admin password set and verified over Baichuan.")
        return

    # Open a web port over Baichuan, then set the password over the verified CGI.
    host = make_host(args.ip, args.username, args.password, args.port)
    try:
        await _login(host, args.username, args.password)
        scheme = await _open_web(host, args.ip, args.https_only)
    finally:
        await _safe_logout(host)

    logger.info(f"Setting password for '{args.username}' over {scheme.upper()} ModifyUser...")
    _set_password_via_web(args.ip, args.username, args.password, new_password, scheme)
    console.print("[green]✓[/green] Admin password set and verified.")
    console.print(
        "[dim]Next: run [bold]--ask-password enable[/bold] with the NEW password "
        "to open RTSP/ONVIF, then use reolink_wifi_setup.py.[/dim]"
    )


async def _enable_ports(host: Host, ports: list[str],
                        support: dict[str, str] | None = None) -> None:
    """Enable `ports`; skip those `support` (cmd 199 flags) marks as unsupported."""
    name_to_type = {p.value: p for p in PortType}
    for name in ports:
        ptype = name_to_type.get(name)
        if ptype is None:
            logger.warning(f"unknown port '{name}', skipping")
            continue
        if support and name in STREAM_FLAGS and support.get(name) == "0":
            logger.warning(f"{name} is not supported by this camera (cmd 199), skipping")
            continue
        await host.baichuan.set_port_enabled(ptype, True)  # cmd 36
        console.print(f"  [green]✓[/green] enabled [bold]{name}[/bold]")


def _print_port_state(ports: dict) -> None:
    table = Table(title="Port state now", title_style="bold cyan", border_style="dim")
    table.add_column("protocol", style="bold")
    table.add_column("state")
    for proto, state in ports.items():
        enabled = state.get("enable")
        style = "green" if enabled else "red"
        table.add_row(f"[{style}]{proto}[/{style}]", str(state))
    console.print(table)


async def cmd_enable(args) -> None:
    host = make_host(args.ip, args.username, args.password, args.port)
    try:
        await _login(host, args.username, args.password)
        logger.info(f"Enabling ports via cmd 36: {', '.join(args.ports)}")
        await _enable_ports(host, args.ports)
        _print_port_state(await host.baichuan.get_ports())
    finally:
        await _safe_logout(host)


async def cmd_init(args) -> None:
    """All-in-one: open HTTPS, set password over the CGI, then enable the rest."""
    new_password = _prompt_new_password(args)

    if args.baichuan_only:
        # Steps 1+2 without a web port: cmd 59, verified by logging back in.
        await _set_password_via_baichuan(args, new_password)
        console.print("[green]✓[/green] Password set and verified over Baichuan.")
    else:
        # Step 1: open a web port (cmd 36) with the current (probably empty) credentials.
        host = make_host(args.ip, args.username, args.password, args.port)
        try:
            await _login(host, args.username, args.password)
            scheme = await _open_web(host, args.ip, args.https_only)
        finally:
            await _safe_logout(host)

        # Step 2: set the password over the verified ModifyUser CGI.
        logger.info(f"Setting password over {scheme.upper()} ModifyUser...")
        _set_password_via_web(args.ip, args.username, args.password, new_password, scheme)
        console.print("[green]✓[/green] Password set and verified.")

    # The session is invalidated by the password change; reconnect fresh.
    logger.info("Reconnecting over Baichuan with the new password...")
    await asyncio.sleep(2)

    # Step 3: log in with the NEW password and enable the ports.
    host2 = make_host(args.ip, args.username, new_password, args.port)
    try:
        await _login(host2, args.username, new_password)
        support = await _get_support(host2)
        ports = args.ports
        if args.baichuan_only:
            # No web server to serve them: leave the web ports as they are.
            web = [name for name in ports if name in WEB_PORTS]
            if web:
                logger.info(f"--baichuan-only: not enabling {', '.join(web)}")
                ports = [name for name in ports if name not in WEB_PORTS]
        if ports:
            logger.info(f"Enabling ports: {', '.join(ports)}")
            await _enable_ports(host2, ports, support)
        _print_port_state(await host2.baichuan.get_ports())
        if _lacks_web_server(support):
            next_step = ("This camera has no web server, RTSP or ONVIF: it is "
                         "reachable over Baichuan (port 9000) only, e.g. from a "
                         "Reolink NVR, neolink or reolink_aio.")
        else:
            next_step = ("From here use the web API (you will be prompted for the "
                         "password), e.g.:\n"
                         f"  [cyan]python reolink_wifi_setup.py {args.ip} -u {args.username} "
                         "--https-only --scan[/cyan]")
        console.print(Panel(
            "[bold green]Done — the camera is initialized.[/bold green]\n" + next_step,
            border_style="green",
        ))
    finally:
        await _safe_logout(host2)


async def cmd_raw(args) -> None:
    """Send an arbitrary cmd_id with a body read from a file. For experimentation."""
    body = ""
    if args.body_file:
        with open(args.body_file, "r", encoding="utf-8") as fh:
            body = fh.read()
    host = make_host(args.ip, args.username, args.password, args.port)
    try:
        await _login(host, args.username, args.password)
        logger.info(f"Sending cmd_id {args.cmd_id} ({len(body)} byte body)...")
        resp = await host.baichuan.send(cmd_id=args.cmd_id, body=body)
        console.print(Panel(
            resp if resp.strip() else "[dim](empty / status-only OK)[/dim]",
            title=f"cmd {args.cmd_id} response", border_style="dim",
        ))
    finally:
        await _safe_logout(host)


async def _safe_logout(host: Host) -> None:
    try:
        await host.baichuan.logout()
    except ReolinkError:
        pass
    try:
        await host.logout()
    except ReolinkError:
        pass


# --------------------------------------------------------------------------- #
#  CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Initialize a Reolink camera over Baichuan (port 9000), no app required.",
    )
    p.add_argument(
        "ip", nargs="?", default=os.environ.get("REOLINK_IP"),
        help="Camera IP, e.g. 192.168.1.60. Defaults to REOLINK_IP from .env.",
    )
    p.add_argument(
        "-u", "--username", default=os.environ.get("REOLINK_USER", "admin"),
        help="Username (default: admin, or REOLINK_USER).",
    )
    p.add_argument(
        "-p", "--password", default=os.environ.get("REOLINK_PASSWORD", ""),
        help="Current camera password. Defaults to REOLINK_PASSWORD from .env, "
             "else empty for a factory-fresh camera. Visible in shell history and "
             "the process list: prefer --ask-password or .env.",
    )
    p.add_argument(
        "-P", "--ask-password", action="store_true",
        help="Prompt for the current camera password instead of taking it from "
             "-p or .env.",
    )
    p.add_argument("--port", type=int, default=9000, help="Baichuan port (default: 9000)")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="Debug logging, including the reolink_aio Baichuan wire traffic.")

    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("probe", help="Read-only: dump version, users, ports. Changes nothing.")

    new_pw_help = ("The new password. Omit it to be prompted (preferred: an "
                   "argument is visible in shell history and the process list).")
    https_only_help = ("Never fall back to plain HTTP for the password change "
                       "(HTTP sends the password unencrypted).")

    user_level_help = ("userLevel written by --baichuan-only: 1=admin (default), "
                       "0=guest. Ignored on the web path.")
    bc_only_help = ("Set the password over Baichuan (cmd 59) instead of the web "
                    "CGI, for cameras without a web server. The result is "
                    "checked by logging back in.")

    sp = sub.add_parser("set-password", help="Set the admin password (web CGI, or cmd 59 with --baichuan-only).")
    sp.add_argument("new_password", nargs="?", default=None, help=new_pw_help)
    sp.add_argument("--https-only", action="store_true", help=https_only_help)
    sp.add_argument("--baichuan-only", action="store_true", help=bc_only_help)
    sp.add_argument("--user-level", type=int, default=1, help=user_level_help)

    en = sub.add_parser("enable", help="Enable service ports (cmd 36).")
    en.add_argument(
        "--ports", nargs="+", default=["http", "https", "rtsp", "onvif"],
        help="Ports to enable (default: http https rtsp onvif). Choices: http https rtmp rtsp onvif",
    )

    ini = sub.add_parser("init", help="All-in-one: set password then enable ports.")
    ini.add_argument("new_password", nargs="?", default=None, help=new_pw_help)
    ini.add_argument("--https-only", action="store_true", help=https_only_help)
    ini.add_argument("--baichuan-only", action="store_true", help=bc_only_help)
    ini.add_argument("--user-level", type=int, default=1, help=user_level_help)
    ini.add_argument(
        "--ports", nargs="+", default=["http", "https", "rtsp", "onvif"],
        help="Ports to enable after setting the password. http and https "
             "are left alone with --baichuan-only.",
    )

    rw = sub.add_parser("raw", help="Send an arbitrary cmd_id with an XML body file.")
    rw.add_argument("--cmd-id", type=int, required=True)
    rw.add_argument("--body-file", help="File containing the XML body to send.")

    return p


COMMANDS = {"probe", "set-password", "enable", "init", "raw"}
# Global options that consume the following token as their value.
_VALUE_OPTS = {"-u", "--username", "-p", "--password", "--port"}


def _inject_env_ip(argv: list[str]) -> list[str]:
    """Put the IP positional directly before the subcommand.

    * If the IP is omitted (first positional is a subcommand), splice REOLINK_IP
      in so `baichuan_init.py set-password` works from .env.
    * If global options sit between the IP and the subcommand
      (`IP --ask-password enable`), move the IP next to the subcommand: argparse
      on recent Pythons otherwise fails to match the optional IP positional.
    """
    ip_idx = None
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in _VALUE_OPTS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        if tok in COMMANDS:
            if ip_idx is None:  # first positional is a command => IP was omitted
                ip = os.environ.get("REOLINK_IP")
                return argv[:i] + [ip] + argv[i:] if ip else argv
            head = argv[:ip_idx] + argv[ip_idx + 1:i]
            return head + [argv[ip_idx]] + argv[i:]
        if ip_idx is not None:
            break  # two positionals before any command: let argparse report it
        ip_idx = i
        i += 1
    return argv


def main() -> None:
    load_env()
    args = build_parser().parse_args(_inject_env_ip(sys.argv[1:]))
    if not args.ip:
        print("ERROR: camera IP required: pass it as an argument or set REOLINK_IP in .env",
              file=sys.stderr)
        sys.exit(2)
    setup_logging(args.verbose)
    show_banner()
    if args.ask_password:
        args.password = getpass.getpass(f"Current password for '{args.username}': ")

    handlers = {
        "probe": cmd_probe,
        "set-password": cmd_set_password,
        "enable": cmd_enable,
        "init": cmd_init,
        "raw": cmd_raw,
    }
    try:
        asyncio.run(handlers[args.command](args))
    except CredentialsInvalidError:
        sys.exit(2)
    except (ApiError, ReolinkError) as err:
        logger.error(str(err))
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
