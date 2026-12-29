import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from ipaddress import ip_address
from math import isfinite
from threading import Lock
from time import monotonic
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote

import requests
from django.conf import settings


class OxidizedError(Exception):
    pass


class OxidizedNotFound(OxidizedError):
    pass


def management_ip(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("IP address is not a string")
    address = ip_address(value)
    if getattr(address, "scope_id", None):
        raise ValueError("Scoped address")
    return str(address)


def timestamp(value: Any) -> datetime | None:
    if value in (None, "", "never", "unknown"):
        return None
    if isinstance(value, str):
        # Ruby Time#to_s ends in either " UTC" or a numeric offset.
        if value.endswith(" UTC"):
            value = value.removesuffix(" UTC") + "Z"
        value = re.sub(r" ([+-]\d{4})$", r"\1", value)
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            pass
        else:
            if parsed.tzinfo is not None:
                return parsed.astimezone(timezone.utc)
    raise OxidizedError("Invalid Oxidized timestamp")


@dataclass(frozen=True)
class NodeIdentity:
    name: str
    group: str
    ip: str

    @property
    def full_name(self) -> str:
        return f"{self.group}/{self.name}" if self.group else self.name

    @property
    def config_path(self) -> str:
        return "/".join(quote(part, safe="") for part in self.full_name.split("/"))


@dataclass(frozen=True)
class InventoryNode:
    identity: NodeIdentity
    model: str
    last_changed: datetime | None
    last_update: datetime | None
    status: str | None
    duration: float | None


@dataclass(frozen=True)
class ConfigVersion:
    oid: str
    time: datetime
    author: str
    message: str


def node_identity(data: dict[str, Any]) -> NodeIdentity:
    name = data.get("name")
    group = data.get("group") or ""
    # The list displays a synthetic default group. The full name still reflects the real path.
    if data.get("full_name") == name:
        group = ""
    if not isinstance(name, str) or "/" in name or not isinstance(group, str):
        raise OxidizedError("Invalid Oxidized node name or group")
    if any(part in ("", ".", "..") or "\\" in part for part in [name, *(group.split("/") if group else [])]):
        raise OxidizedError("Invalid Oxidized node path")
    try:
        ip = management_ip(data["ip"])
    except (KeyError, TypeError, ValueError):
        raise OxidizedError("Invalid Oxidized node IP") from None
    return NodeIdentity(name, group, ip)


def parse_inventory(data: Any) -> list[InventoryNode]:
    if not isinstance(data, list):
        raise OxidizedError("Invalid Oxidized inventory")
    nodes = []
    for row in data:
        if not isinstance(row, dict) or not isinstance(row.get("model"), str):
            raise OxidizedError("Invalid Oxidized inventory entry")
        try:
            identity = node_identity(row)
        except OxidizedError:
            # Nodes whose addresses are not usable IPs cannot match MeshDB devices.
            continue
        last = row.get("last")
        if last is None:
            nodes.append(InventoryNode(identity, row["model"], timestamp(row.get("mtime")), None, None, None))
            continue
        if not isinstance(last, dict) or not isinstance(last.get("status"), str):
            raise OxidizedError("Invalid Oxidized collection status")
        duration = last.get("time")
        if not isinstance(duration, (int, float)) or not isfinite(duration) or duration < 0:
            duration = None
        nodes.append(
            InventoryNode(
                identity,
                row["model"],
                timestamp(row.get("mtime")),
                timestamp(last.get("end")),
                last["status"],
                duration,
            )
        )
    return nodes


TOKEN_URL = "https://keycloak.nycmesh.net/realms/nycmesh/protocol/openid-connect/token"


class ClientCredentials:
    def __init__(self) -> None:
        self.lock = Lock()
        self.token = ""
        self.refresh_at = 0.0

    def access_token(self) -> str:
        secret = settings.OXIDIZED_CLIENT_SECRET
        if not secret:
            raise OxidizedError("Missing Oxidized client secret")
        with self.lock:
            now = monotonic()
            if now < self.refresh_at:
                return self.token

            try:
                with requests.post(
                    TOKEN_URL,
                    data={"grant_type": "client_credentials", "client_id": "meshdb", "client_secret": secret},
                    allow_redirects=False,
                    timeout=(2, 3),
                ) as response:
                    if response.status_code != 200:
                        raise OxidizedError(f"Keycloak returned HTTP {response.status_code}")
                    data = response.json()
            except (requests.RequestException, ValueError):
                raise OxidizedError("Could not obtain Oxidized access token") from None

            if not isinstance(data, dict) or str(data.get("token_type")).lower() != "bearer":
                raise OxidizedError("Invalid Keycloak token type")
            token, lifetime = data.get("access_token"), data.get("expires_in")
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
                raise OxidizedError("Invalid Keycloak access token")
            if type(lifetime) is not int or lifetime <= 0:
                raise OxidizedError("Invalid Keycloak token lifetime")
            self.token = token
            self.refresh_at = now + lifetime - min(30, lifetime / 10)
            return token


_credentials = ClientCredentials()


class OxidizedClient:
    def __init__(self) -> None:
        self.base_url = settings.OXIDIZED_BASE_URL.rstrip("/")
        self.session = requests.Session()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: type[BaseException] | BaseException | TracebackType | None) -> None:
        self.session.close()

    def _request(self, path: str, *, method: str = "GET", **kwargs: Any) -> bytes:
        if not self.base_url.startswith("https://"):
            raise OxidizedError("Oxidized requires HTTPS")
        self.session.headers["Authorization"] = f"Bearer {_credentials.access_token()}"
        try:
            with self.session.request(
                method, f"{self.base_url}{path}", allow_redirects=False, timeout=(2, 3), stream=True, **kwargs
            ) as response:
                if response.status_code == 404:
                    raise OxidizedNotFound("Oxidized item not found")
                if response.status_code != 200:
                    raise OxidizedError(f"Oxidized returned HTTP {response.status_code}")
                content = bytearray()
                for chunk in response.iter_content(chunk_size=65536):
                    content.extend(chunk)
                    if len(content) > 16 * 1024 * 1024:
                        raise OxidizedError("Oxidized response is too large")
                return bytes(content)
        except requests.RequestException:
            raise OxidizedError("Could not reach Oxidized") from None

    def _json(self, path: str, **kwargs: Any) -> Any:
        try:
            return json.loads(self._request(path, headers={"Accept": "application/json"}, **kwargs))
        except (ValueError, RecursionError):
            raise OxidizedError("Invalid Oxidized JSON response") from None

    def nodes(self) -> list[InventoryNode]:
        return parse_inventory(self._json("/nodes.json"))

    def verify_node(self, identity: NodeIdentity) -> None:
        data = self._json(f"/node/show/{quote(identity.name, safe='')}.json")
        if not isinstance(data, dict) or node_identity(data) != identity:
            raise OxidizedNotFound("Oxidized inventory match has changed")

    def versions(self, identity: NodeIdentity) -> list[ConfigVersion]:
        data = self._json("/node/version.json", params={"node_full": identity.full_name})
        if data == ["node not found"]:
            # Older releases return this when the Git repository has not been created yet.
            return []
        if not isinstance(data, list):
            raise OxidizedError("Invalid Oxidized version list")
        versions = []
        for row in data:
            if not isinstance(row, dict):
                raise OxidizedError("Invalid Oxidized version")
            oid = row.get("oid")
            time = timestamp(row.get("time"))
            if not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40}", oid) or time is None:
                raise OxidizedError("Invalid Oxidized version ID or time")
            author = row.get("author")
            name = author.get("name", "") if isinstance(author, dict) else ""
            versions.append(ConfigVersion(oid, time, str(name), str(row.get("message", ""))))
        return sorted(versions, key=lambda version: version.time, reverse=True)

    def config(self, identity: NodeIdentity, oid: str | None = None) -> str:
        if oid is None:
            data = self._json(f"/node/fetch/{identity.config_path}.json")
        else:
            data = self._json(
                "/node/version/view.json", params={"node": f"{identity.name}.json", "group": identity.group, "oid": oid}
            )
        if isinstance(data, list) and all(isinstance(line, str) for line in data):
            config = "".join(data)
            if (
                config
                and config not in ("node not found", "version not found")
                and not config.startswith("unable to find '")
            ):
                return config
            raise OxidizedNotFound("No configuration is stored for this device or revision")
        raise OxidizedError("Invalid Oxidized configuration response")

    def queue(self, identity: NodeIdentity) -> None:
        data = self._json(f"/node/next/{quote(identity.name, safe='')}.json", method="PUT", json={})
        if data != ["ok"]:
            raise OxidizedError("Oxidized did not acknowledge the backup request")
