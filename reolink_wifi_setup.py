#!/usr/bin/env python3

import argparse
import getpass
import json
import os
import sys
import urllib.parse
import warnings

import requests
from requests.packages.urllib3.exceptions import InsecureRequestWarning

from reolink_env import load_env

warnings.simplefilter("ignore", InsecureRequestWarning)


COMMON_API_PATHS = [
    "/api.cgi",
    "/cgi-bin/api.cgi",
]


class ReolinkAPIError(Exception):
    pass


class ReolinkCamera:
    def __init__(self, ip, username, password, timeout=8, schemes=("https", "http")):
        self.ip = ip
        self.username = username
        self.password = password
        self.timeout = timeout
        # Tried in order. HTTPS first: the camera's certificate is self-signed
        # (so it is not verified), but the password is at least not sent in
        # cleartext. Pass schemes=("https",) to refuse the plain-HTTP fallback.
        self.schemes = tuple(schemes)
        self.base_url = None
        self.token = None

    def _post_raw(self, base_url, cmd, payload, token=None):
        query = {
            "cmd": cmd,
        }

        # Login usually accepts token=null.
        # Normal commands need the session token.
        if token is not None:
            query["token"] = token

        url = f"{base_url}?{urllib.parse.urlencode(query)}"

        response = requests.post(
            url,
            json=payload,
            timeout=self.timeout,
            verify=False,
            headers={"Content-Type": "application/json"},
        )

        text = response.text.strip()

        try:
            data = response.json()
        except Exception:
            raise ReolinkAPIError(f"Non-JSON response from {url}\n" f"HTTP {response.status_code}\n{text[:500]}")

        return response.status_code, data

    def call(self, cmd, param=None, action=0, tolerate_error=False):
        if not self.base_url or not self.token:
            raise ReolinkAPIError("Not logged in")

        payload = [
            {
                "cmd": cmd,
                "action": action,
                "param": param or {},
            }
        ]

        status, data = self._post_raw(
            self.base_url,
            cmd,
            payload,
            token=self.token,
        )

        if status >= 400:
            raise ReolinkAPIError(f"HTTP {status}: {json.dumps(data, indent=2)}")

        if not isinstance(data, list) or not data:
            raise ReolinkAPIError(f"Unexpected response: {data}")

        first = data[0]
        code = first.get("code")

        if code not in (0, None) and not tolerate_error:
            raise ReolinkAPIError(json.dumps(data, indent=2))

        return data

    def _login_candidates(self):
        return [
            f"{scheme}://{self.ip}{path}"
            for scheme in self.schemes
            for path in COMMON_API_PATHS
        ]

    def login(self):
        login_payload = [
            {
                "cmd": "Login",
                "action": 0,
                "param": {
                    "User": {
                        "Version": "0",
                        "userName": self.username,
                        "password": self.password,
                    }
                },
            }
        ]

        candidates = self._login_candidates()

        last_error = None

        for base_url in candidates:
            try:
                status, data = self._post_raw(
                    base_url,
                    "Login",
                    login_payload,
                    token="null",
                )

                if status >= 400:
                    last_error = f"{base_url}: HTTP {status}"
                    continue

                token = self._extract_token(data)

                if token:
                    self.base_url = base_url
                    self.token = token
                    return base_url, token

                last_error = f"{base_url}: login response had no token: {data}"

            except Exception as exc:
                last_error = f"{base_url}: {exc}"

        raise ReolinkAPIError(f"Could not log in. Last error: {last_error}")

    @property
    def encrypted(self):
        """True if the active session runs over HTTPS."""
        return bool(self.base_url) and self.base_url.startswith("https://")

    @staticmethod
    def _extract_token(data):
        if not isinstance(data, list) or not data:
            return None

        value = data[0].get("value", {})
        token_obj = value.get("Token", {})

        if isinstance(token_obj, dict):
            return token_obj.get("name")

        return None

    def logout(self):
        if not self.base_url or not self.token:
            return

        try:
            self.call("Logout", {}, tolerate_error=True)
        except Exception:
            pass

    def scan_wifi(self):
        return self.call("ScanWifi", {})

    def test_wifi(self, ssid, wifi_password):
        return self.call(
            "TestWifi",
            {
                "Wifi": {
                    "ssid": ssid,
                    "password": wifi_password,
                }
            },
            tolerate_error=True,
        )

    def set_wifi(self, ssid, wifi_password):
        return self.call(
            "SetWifi",
            {
                "Wifi": {
                    "ssid": ssid,
                    "password": wifi_password,
                }
            },
        )

    def set_admin_password(self, new_password):
        """
        Set/change the admin password over the HTTP CGI API (ModifyUser).

        Works from the uninitialized state too: log in with the current
        (often empty) password, then ModifyUser the existing admin user.
        The admin user already exists on a fresh camera, so this is a modify,
        not an add.

        IMPORTANT: the change must use the `newPassword`/`oldPassword` fields.
        A `ModifyUser` with a plain `password` field is accepted by the camera
        (it returns rspCode 200) but is silently ignored — the password does
        NOT change. The web UI sends newPassword + oldPassword, so we do too.
        `oldPassword` is the current password (empty string for a fresh camera).
        """
        result = self.call(
            "ModifyUser",
            {
                "User": {
                    "userName": self.username,
                    "newPassword": new_password,
                    "oldPassword": self.password,
                }
            },
        )

        # The camera lies (rspCode 200) on a no-op, so verify the change
        # actually took effect by logging in fresh with the new password.
        if not self._verify_password(new_password):
            raise ReolinkAPIError(
                "Camera reported success but the new password does not work. "
                "The password was NOT changed."
            )
        return result

    def _verify_password(self, password):
        """Return True if a fresh login with `password` succeeds.

        Only the endpoint the session already uses is tried, so the new
        password is never retried over plain HTTP after an HTTPS session.
        """
        candidates = [self.base_url] if self.base_url else self._login_candidates()
        for base_url in candidates:
            try:
                status, data = self._post_raw(
                    base_url,
                    "Login",
                    [
                        {
                            "cmd": "Login",
                            "action": 0,
                            "param": {
                                "User": {
                                    "Version": "0",
                                    "userName": self.username,
                                    "password": password,
                                }
                            },
                        }
                    ],
                    token="null",
                )
                if status < 400 and self._extract_token(data):
                    return True
            except Exception:
                continue
        return False

    def try_disable_uid_p2p(self):
        """
        Best-effort only.

        Some Reolink firmware exposes GetP2p/SetP2p.
        Some does not.
        Even if this succeeds, still block the camera from WAN on the router.
        """

        attempts = [
            {
                "P2p": {
                    "enable": 0,
                }
            },
            {
                "P2p": {
                    "enable": False,
                }
            },
        ]

        results = []

        for param in attempts:
            try:
                result = self.call("SetP2p", param, tolerate_error=True)
                results.append(result)
            except Exception as exc:
                results.append({"error": str(exc), "param": param})

        return results

    def print_rtsp_urls(self, show_password=False):
        # The password is left out unless explicitly requested, so it does not
        # end up in terminal scrollback or logs.
        if show_password:
            password_encoded = urllib.parse.quote(self.password, safe="")
        else:
            password_encoded = "<password>"
        username_encoded = urllib.parse.quote(self.username, safe="")

        print()
        print("Local RTSP URLs:")
        print(f"  Main stream: rtsp://{username_encoded}:{password_encoded}" f"@{self.ip}:554/Preview_01_main")
        print(f"  Sub stream:  rtsp://{username_encoded}:{password_encoded}" f"@{self.ip}:554/Preview_01_sub")
        if not show_password:
            print("  (substitute your URL-encoded password, or add --show-password)")


def pretty_print(title, data):
    print()
    print(f"=== {title} ===")
    print(json.dumps(data, indent=2, ensure_ascii=False))


def main():
    load_env()

    parser = argparse.ArgumentParser(description="Configure Reolink Wi-Fi locally using camera IP.")

    parser.add_argument(
        "ip",
        nargs="?",
        default=os.environ.get("REOLINK_IP"),
        help="Camera IP from router DHCP list, e.g. 192.168.1.60. "
             "Defaults to REOLINK_IP from .env / environment.",
    )

    parser.add_argument(
        "-u",
        "--username",
        default=os.environ.get("REOLINK_USER", "admin"),
        help="Camera username. Default: admin (or REOLINK_USER).",
    )

    parser.add_argument(
        "-p",
        "--password",
        default=os.environ.get("REOLINK_PASSWORD"),
        help="Camera admin password. Defaults to REOLINK_PASSWORD from .env; "
             "if neither is set you will be prompted (preferred: a password "
             "given here is visible in shell history and the process list).",
    )

    parser.add_argument(
        "--ssid",
        help="Wi-Fi SSID to connect the camera to.",
    )

    parser.add_argument(
        "--wifi-password",
        help="Wi-Fi password. If omitted and --ssid is used, you will be prompted "
             "(preferred: keeps it out of shell history and the process list).",
    )

    parser.add_argument(
        "--scan",
        action="store_true",
        help="Scan Wi-Fi networks visible to the camera.",
    )

    parser.add_argument(
        "--test-wifi",
        action="store_true",
        help="Test Wi-Fi credentials before setting them.",
    )

    parser.add_argument(
        "--set-wifi",
        action="store_true",
        help="Set Wi-Fi SSID/password on the camera.",
    )

    parser.add_argument(
        "--set-admin-password",
        action="store_true",
        help="Set/change the admin password (HTTP ModifyUser). Use --new-password or be prompted.",
    )

    parser.add_argument(
        "--new-password",
        help="New admin password for --set-admin-password. If omitted, you will be "
             "prompted (preferred: keeps it out of shell history and the process list).",
    )

    parser.add_argument(
        "--disable-uid",
        action="store_true",
        help="Best-effort attempt to disable Reolink UID/P2P via local API.",
    )

    parser.add_argument(
        "--print-rtsp",
        action="store_true",
        help="Print local RTSP URLs (password shown as a placeholder).",
    )

    parser.add_argument(
        "--show-password",
        action="store_true",
        help="With --print-rtsp, embed the real password in the printed URLs.",
    )

    parser.add_argument(
        "--https-only",
        action="store_true",
        help="Never fall back to plain HTTP (which sends passwords unencrypted). "
             "Requires the HTTPS port: baichuan_init.py enable --ports https",
    )

    parser.add_argument(
        "--timeout",
        type=int,
        default=8,
        help="HTTP timeout in seconds. Default: 8",
    )

    args = parser.parse_args()

    if not args.ip:
        parser.error("camera IP required: pass it as an argument or set REOLINK_IP in .env")

    user_admin = args.username
    camera_password = args.password
    if camera_password is None:
        camera_password = getpass.getpass(f"Camera {user_admin} password: ")

    wifi_password = args.wifi_password
    if args.ssid and wifi_password is None:
        wifi_password = getpass.getpass("Wi-Fi password: ")

    cam = ReolinkCamera(
        ip=args.ip,
        username=args.username,
        password=camera_password,
        timeout=args.timeout,
        schemes=("https",) if args.https_only else ("https", "http"),
    )

    try:
        base_url, _token = cam.login()
        print(f"Logged in successfully via: {base_url}")
        if not cam.encrypted:
            print(
                "WARNING: HTTPS was not available, so this session uses plain HTTP: "
                "passwords are sent unencrypted on the network. Enable HTTPS with "
                "'baichuan_init.py enable --ports https' and pass --https-only.",
                file=sys.stderr,
            )

        if args.set_admin_password:
            new_password = args.new_password
            if new_password is None:
                new_password = getpass.getpass("New admin password: ")
                confirm = getpass.getpass("Confirm new admin password: ")
                if new_password != confirm:
                    raise ReolinkAPIError("Passwords do not match")
            if not new_password:
                raise ReolinkAPIError("New password must not be empty")

            result = cam.set_admin_password(new_password)
            pretty_print("Set admin password result", result)
            print()
            print("Admin password set. Re-run other commands with:")
            print(f"  -p '<new password>'   (or you'll be prompted)")

        if args.scan:
            result = cam.scan_wifi()
            pretty_print("Wi-Fi scan result", result)

        if args.test_wifi:
            if not args.ssid:
                raise ReolinkAPIError("--test-wifi requires --ssid")

            result = cam.test_wifi(args.ssid, wifi_password)
            pretty_print("Wi-Fi test result", result)

        if args.set_wifi:
            if not args.ssid:
                raise ReolinkAPIError("--set-wifi requires --ssid")

            if wifi_password is None:
                raise ReolinkAPIError("--set-wifi requires Wi-Fi password")

            result = cam.set_wifi(args.ssid, wifi_password)
            pretty_print("Set Wi-Fi result", result)

            print()
            print("Next step:")
            print("  1. Wait 10-20 seconds.")
            print("  2. Unplug Ethernet from the camera.")
            print("  3. Check your router DHCP list for the new Wi-Fi IP.")
            print("  4. Block that camera IP from WAN/Internet on your router.")

        if args.disable_uid:
            result = cam.try_disable_uid_p2p()
            pretty_print("Best-effort UID/P2P disable result", result)
            print()
            print(
                "Important: still block the camera from WAN on the router. "
                "Camera-level UID/P2P disable is not enough for a strict local-only setup."
            )

        if args.print_rtsp:
            cam.print_rtsp_urls(show_password=args.show_password)

    except Exception as exc:
        print()
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    finally:
        cam.logout()


if __name__ == "__main__":
    main()
