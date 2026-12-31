"""Home control via the Home Assistant REST API on the owner's local network.

Configuration (environment or ``.env``):

* ``MAX_HOME_URL``     - local/private Home Assistant URL, e.g. ``http://192.168.1.50:8123``.
* ``MAX_HOME_TOKEN``   - Home Assistant Long-Lived Access Token (never logged or sent to models).
* ``MAX_HOME_CONTROL`` - optional ``auto`` to skip approval prompts in verified-local sessions.

Only loopback and RFC 1918 / ULA private addresses are accepted. Only safe
domains (``light``, ``switch``, ``media_player``, ``scene``, ``climate``, ``fan``)
are exposed; security-sensitive domains (``lock``, ``alarm_control_panel``,
``cover``, ``camera``, ``script``, ``automation``, etc.) are always blocked.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from max_core.tools import MAX_RESULT_CHARS, Tool, ToolError, ToolParam, ToolRisk

ALLOWED_DOMAINS: frozenset[str] = frozenset(
    {"light", "switch", "media_player", "scene", "climate", "fan"}
)

MEDIA_ACTIONS: frozenset[str] = frozenset({"play", "pause", "volume", "mute", "on", "off"})

_HOME_TOOLS: frozenset[str] = frozenset(
    {
        "home.list_devices",
        "home.get_state",
        "home.turn_on",
        "home.turn_off",
        "home.set_light",
        "home.media",
        "home.run_scene",
    }
)

_RFC1918: tuple[ipaddress.IPv4Network, ...] = tuple(
    ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
_ULA = ipaddress.IPv6Network("fc00::/7")
_CONTROL_CHARS = re.compile(r"[\r\n\t\x00-\x1f\x7f]+")

HttpFactory = Callable[[], httpx.Client]


def home_auto_approved(name: str, env: Mapping[str, str]) -> bool:
    return env.get("MAX_HOME_CONTROL", "").strip().lower() == "auto" and name in _HOME_TOOLS


def _is_local_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _RFC1918)
    return ip in _ULA and not ip.is_link_local and not ip.is_multicast and not ip.is_unspecified


def _validate_home_url(raw_url: str) -> str:
    url = raw_url.strip()
    if not url:
        raise ToolError("home_invalid_url")
    parts = urlsplit(url)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ToolError("home_invalid_url")
    host = parts.hostname.strip().lower()
    if host != "localhost":
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            raise ToolError("home_url_not_local") from None
        if not _is_local_ip(ip):
            raise ToolError("home_url_not_local")
    path = parts.path.rstrip("/")
    return f"{parts.scheme}://{parts.netloc}{path}"


def _clean_text(value: object, max_len: int = 120) -> str:
    text = _CONTROL_CHARS.sub(" ", str(value or "")).strip()
    return text[:max_len]


def _entity_domain(entity_id: str) -> str:
    return entity_id.split(".", 1)[0].strip().lower() if "." in entity_id else ""


@dataclass(frozen=True, slots=True)
class _Entity:
    entity_id: str
    domain: str
    friendly_name: str
    state: str
    attributes: Mapping[str, Any]

    @property
    def label(self) -> str:
        if self.friendly_name:
            return f"{self.friendly_name} ({self.entity_id})"
        return self.entity_id


def _parse_entity(raw: Mapping[str, Any]) -> _Entity | None:
    entity_id = _clean_text(raw.get("entity_id", ""), 160).lower()
    if "." not in entity_id:
        return None
    domain = _entity_domain(entity_id)
    attrs = raw.get("attributes")
    attr_map: Mapping[str, Any] = attrs if isinstance(attrs, Mapping) else {}
    friendly = _clean_text(attr_map.get("friendly_name", ""), 120)
    state = _clean_text(raw.get("state", "unknown"), 80) or "unknown"
    return _Entity(
        entity_id=entity_id,
        domain=domain,
        friendly_name=friendly,
        state=state,
        attributes=attr_map,
    )


class HomeAssistantClient:
    """Minimal Home Assistant REST API client over private/loopback HTTP(S)."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        http: HttpFactory | None = None,
        timeout: float = 5.0,
    ) -> None:
        self.base_url = _validate_home_url(base_url)
        clean_token = token.strip()
        if not clean_token:
            raise ToolError("home_missing_token")
        self._token = clean_token
        self._timeout = timeout
        self._http: HttpFactory = http or (
            lambda: httpx.Client(timeout=self._timeout, trust_env=False, follow_redirects=False)
        )

    def __repr__(self) -> str:
        return f"HomeAssistantClient(base_url={self.base_url!r})"

    def _request(self, method: str, path: str, json_body: Mapping[str, Any] | None = None) -> Any:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }
        try:
            with self._http() as client:
                response = client.request(
                    method,
                    self.base_url + path,
                    headers=headers,
                    json=json_body,
                    timeout=self._timeout,
                    follow_redirects=False,
                )
        except httpx.TimeoutException:
            raise ToolError("home_timeout") from None
        except httpx.HTTPError:
            raise ToolError("home_unreachable") from None
        if response.status_code in {401, 403}:
            raise ToolError("home_auth_failed")
        if response.status_code == 404:
            raise ToolError("home_not_found")
        if response.status_code >= 400:
            raise ToolError(f"home_http_{response.status_code}")
        try:
            return response.json()
        except ValueError:
            raise ToolError("home_invalid_response") from None

    def _all_states(self) -> list[_Entity]:
        data = self._request("GET", "/api/states")
        if not isinstance(data, list):
            raise ToolError("home_invalid_response")
        entities: list[_Entity] = []
        for item in data:
            if isinstance(item, Mapping):
                parsed = _parse_entity(item)
                if parsed is not None:
                    entities.append(parsed)
        return entities

    def _read_state(self, entity_id: str) -> _Entity | None:
        try:
            data = self._request("GET", f"/api/states/{quote(entity_id, safe='.')}")
        except ToolError:
            return None
        if not isinstance(data, Mapping):
            return None
        return _parse_entity(data)

    def _resolve(
        self, query: str, *, required_domain: str | None = None
    ) -> _Entity | list[_Entity]:
        q = " ".join(query.strip().lower().split())
        if not q:
            raise ToolError("home_empty_device")

        if "." in q and " " not in q:
            domain = _entity_domain(q)
            if domain not in ALLOWED_DOMAINS:
                raise ToolError("home_domain_blocked")
            if required_domain is not None and domain != required_domain:
                raise ToolError(f"home_not_{required_domain}")

        all_entities = self._all_states()
        allowed = [e for e in all_entities if e.domain in ALLOWED_DOMAINS]
        if required_domain is not None:
            pool = [e for e in allowed if e.domain == required_domain]
        else:
            pool = allowed

        matches = _match_entities(q, pool)
        if not matches:
            blocked_matches = _match_entities(
                q, [e for e in all_entities if e.domain not in ALLOWED_DOMAINS]
            )
            if blocked_matches:
                raise ToolError("home_domain_blocked")
            if required_domain is not None and _match_entities(q, allowed):
                raise ToolError(f"home_not_{required_domain}")
            raise ToolError("home_device_not_found")
        if len(matches) == 1:
            return matches[0]
        return matches

    def _call_service(self, domain: str, service: str, payload: Mapping[str, Any]) -> None:
        if domain not in ALLOWED_DOMAINS:
            raise ToolError("home_domain_blocked")
        self._request("POST", f"/api/services/{domain}/{service}", json_body=payload)

    # ------------------------------------------------------------------
    # Tool operations

    def list_devices(self, domain: str | None = None) -> str:
        target_domain = domain.strip().lower() if domain else None
        if target_domain is not None and target_domain not in ALLOWED_DOMAINS:
            raise ToolError("home_domain_blocked")
        entities = [
            e
            for e in self._all_states()
            if e.domain in ALLOWED_DOMAINS and (target_domain is None or e.domain == target_domain)
        ]
        if not entities:
            return "no allowed devices found"
        lines = [f"- {e.label}: {e.state}" for e in entities[:100]]
        return "\n".join(lines)[:MAX_RESULT_CHARS]

    def get_state(self, device: str) -> str:
        resolved = self._resolve(device)
        if isinstance(resolved, list):
            return _ambiguous_message(device, resolved)
        entity = self._read_state(resolved.entity_id) or resolved
        details = [f"{entity.label}: {entity.state}"]
        if entity.domain == "light" and entity.state == "on":
            b = entity.attributes.get("brightness")
            if isinstance(b, (int, float)):
                details.append(f"brightness={round(float(b) * 100 / 255)}%")
            k = entity.attributes.get("color_temp_kelvin")
            if isinstance(k, (int, float)):
                details.append(f"color_temp={int(k)}K")
        elif entity.domain == "media_player":
            vol = entity.attributes.get("volume_level")
            if isinstance(vol, (int, float)):
                details.append(f"volume={round(float(vol) * 100)}%")
            muted = entity.attributes.get("is_volume_muted")
            if isinstance(muted, bool):
                details.append("muted" if muted else "unmuted")
        elif entity.domain == "climate":
            temp = entity.attributes.get("current_temperature")
            if isinstance(temp, (int, float)):
                details.append(f"current={temp}")
        return ", ".join(details)

    def turn_on(self, device: str) -> str:
        resolved = self._resolve(device)
        if isinstance(resolved, list):
            return _ambiguous_message(device, resolved)
        self._call_service(resolved.domain, "turn_on", {"entity_id": resolved.entity_id})
        after = self._read_state(resolved.entity_id)
        if after is None:
            return f"Sent turn_on to {resolved.label}, but could not read state back (unconfirmed)."
        if resolved.domain == "climate":
            confirmed = after.state not in {"off", "unavailable", "unknown"}
        elif resolved.domain == "scene":
            confirmed = after.state not in {"unavailable", "unknown"}
        elif resolved.domain == "media_player":
            confirmed = after.state not in {"off", "unavailable", "unknown"}
        else:
            confirmed = after.state == "on"
        status = "confirmed" if confirmed else "unconfirmed"
        return f"Sent turn_on to {resolved.label}: state is {after.state} ({status})."

    def turn_off(self, device: str) -> str:
        resolved = self._resolve(device)
        if isinstance(resolved, list):
            return _ambiguous_message(device, resolved)
        self._call_service(resolved.domain, "turn_off", {"entity_id": resolved.entity_id})
        after = self._read_state(resolved.entity_id)
        if after is None:
            return (
                f"Sent turn_off to {resolved.label}, but could not read state back (unconfirmed)."
            )
        confirmed = after.state == "off"
        status = "confirmed" if confirmed else "unconfirmed"
        return f"Sent turn_off to {resolved.label}: state is {after.state} ({status})."

    def set_light(
        self,
        device: str,
        *,
        brightness: int | None = None,
        color_temp_kelvin: int | None = None,
    ) -> str:
        if brightness is None and color_temp_kelvin is None:
            raise ToolError("home_missing_light_setting")
        if brightness is not None and not 0 <= brightness <= 100:
            raise ToolError("home_invalid_brightness")
        if color_temp_kelvin is not None and not 1000 <= color_temp_kelvin <= 12000:
            raise ToolError("home_invalid_color_temp")

        resolved = self._resolve(device, required_domain="light")
        if isinstance(resolved, list):
            return _ambiguous_message(device, resolved)

        payload: dict[str, Any] = {"entity_id": resolved.entity_id}
        if brightness is not None:
            payload["brightness_pct"] = brightness
        if color_temp_kelvin is not None:
            payload["color_temp_kelvin"] = color_temp_kelvin

        self._call_service("light", "turn_on", payload)
        after = self._read_state(resolved.entity_id)
        if after is None:
            return (
                f"Sent light update to {resolved.label}, "
                "but could not read state back (unconfirmed)."
            )

        confirmed = True
        if brightness == 0:
            raw_b = after.attributes.get("brightness")
            confirmed = after.state == "off" or raw_b == 0
        else:
            if after.state != "on":
                confirmed = False
            if brightness is not None:
                raw_b = after.attributes.get("brightness")
                if not isinstance(raw_b, (int, float)):
                    confirmed = False
                elif abs(round(float(raw_b) * 100 / 255) - brightness) > 2:
                    confirmed = False
            if color_temp_kelvin is not None:
                raw_k = after.attributes.get("color_temp_kelvin")
                if not isinstance(raw_k, (int, float)) or abs(int(raw_k) - color_temp_kelvin) > 100:
                    confirmed = False

        status = "confirmed" if confirmed else "unconfirmed"
        return f"Updated {resolved.label}: state is {after.state} ({status})."

    def media(
        self,
        device: str,
        action: str,
        *,
        volume: int | None = None,
        muted: bool | None = None,
    ) -> str:
        act = action.strip().lower()
        if act not in MEDIA_ACTIONS:
            raise ToolError("home_unknown_media_action")
        if act == "volume":
            if volume is None or not 0 <= volume <= 100:
                raise ToolError("home_invalid_volume")

        resolved = self._resolve(device, required_domain="media_player")
        if isinstance(resolved, list):
            return _ambiguous_message(device, resolved)

        payload: dict[str, Any] = {"entity_id": resolved.entity_id}
        if act == "play":
            service = "media_play"
        elif act == "pause":
            service = "media_pause"
        elif act == "volume":
            service = "volume_set"
            assert volume is not None
            payload["volume_level"] = round(volume / 100.0, 2)
        elif act == "mute":
            service = "volume_mute"
            payload["is_volume_muted"] = True if muted is None else muted
        elif act == "on":
            service = "turn_on"
        else:
            service = "turn_off"

        self._call_service("media_player", service, payload)
        after = self._read_state(resolved.entity_id)
        if after is None:
            return (
                f"Sent media '{act}' to {resolved.label}, "
                "but could not read state back (unconfirmed)."
            )

        if act == "play":
            confirmed = after.state == "playing"
        elif act == "pause":
            confirmed = after.state == "paused"
        elif act == "volume":
            assert volume is not None
            raw_v = after.attributes.get("volume_level")
            confirmed = (
                isinstance(raw_v, (int, float)) and abs(round(float(raw_v) * 100) - volume) <= 2
            )
        elif act == "mute":
            expected_mute = True if muted is None else muted
            confirmed = after.attributes.get("is_volume_muted") is expected_mute
        elif act == "on":
            confirmed = after.state not in {"off", "unavailable", "unknown"}
        else:
            confirmed = after.state == "off"

        status = "confirmed" if confirmed else "unconfirmed"
        return f"Sent media '{act}' to {resolved.label}: state is {after.state} ({status})."

    def run_scene(self, scene: str) -> str:
        resolved = self._resolve(scene, required_domain="scene")
        if isinstance(resolved, list):
            return _ambiguous_message(scene, resolved)
        self._call_service("scene", "turn_on", {"entity_id": resolved.entity_id})
        after = self._read_state(resolved.entity_id)
        if after is None:
            return f"Activated scene {resolved.label}, but could not read state back (unconfirmed)."
        confirmed = after.state not in {"unavailable", "unknown"}
        status = "confirmed" if confirmed else "unconfirmed"
        return f"Activated scene {resolved.label}: state is {after.state} ({status})."


def _match_entities(query: str, entities: list[_Entity]) -> list[_Entity]:
    exact_id = [e for e in entities if e.entity_id == query]
    if exact_id:
        return exact_id

    exact_name: list[_Entity] = []
    for e in entities:
        obj_name = e.entity_id.split(".", 1)[1].replace("_", " ")
        if e.friendly_name.lower() == query or obj_name == query:
            exact_name.append(e)
    if exact_name:
        return exact_name

    tokens = query.split()
    partial: list[_Entity] = []
    for e in entities:
        obj_name = e.entity_id.split(".", 1)[1].replace("_", " ")
        haystack = f"{e.friendly_name.lower()} {obj_name}"
        if query in haystack or all(tok in haystack for tok in tokens):
            partial.append(e)
    return partial


def _ambiguous_message(query: str, matches: list[_Entity]) -> str:
    names = ", ".join(m.label for m in matches[:8])
    return f"Multiple devices match '{_clean_text(query, 60)}': {names}. Please specify which one."


def make_home(env: Mapping[str, str], **kw: Any) -> HomeAssistantClient | None:
    url = env.get("MAX_HOME_URL", "").strip()
    token = env.get("MAX_HOME_TOKEN", "").strip()
    if not url or not token:
        return None
    return HomeAssistantClient(url, token, http=kw.get("http"))


def home_tools(home: HomeAssistantClient) -> tuple[Tool, ...]:
    domains = ", ".join(sorted(ALLOWED_DOMAINS))
    media_actions = ", ".join(sorted(MEDIA_ACTIONS))
    return (
        Tool(
            "home.list_devices",
            f"List allowed smart-home devices and states (data only). Allowed domains: {domains}.",
            ToolRisk.READ_ONLY,
            (
                ToolParam(
                    "domain",
                    str,
                    f"optional domain filter ({domains})",
                    required=False,
                    max_length=24,
                ),
            ),
            lambda a: home.list_devices(a.get("domain")),
        ),
        Tool(
            "home.get_state",
            "Read the current state of a smart-home device by name or entity_id.",
            ToolRisk.READ_ONLY,
            (ToolParam("device", str, "device name or entity_id", max_length=120),),
            lambda a: home.get_state(a["device"]),
        ),
        Tool(
            "home.turn_on",
            "Turn on an allowed smart-home device (light, switch, media_player, climate, fan).",
            ToolRisk.EFFECTFUL,
            (ToolParam("device", str, "device name or entity_id", max_length=120),),
            lambda a: home.turn_on(a["device"]),
        ),
        Tool(
            "home.turn_off",
            "Turn off an allowed smart-home device (light, switch, media_player, climate, fan).",
            ToolRisk.EFFECTFUL,
            (ToolParam("device", str, "device name or entity_id", max_length=120),),
            lambda a: home.turn_off(a["device"]),
        ),
        Tool(
            "home.set_light",
            "Set brightness (0-100) and/or color temperature in Kelvin on a light.",
            ToolRisk.EFFECTFUL,
            (
                ToolParam("device", str, "light name or entity_id", max_length=120),
                ToolParam("brightness", int, "brightness percent 0-100", required=False),
                ToolParam("color_temp_kelvin", int, "color temperature in Kelvin", required=False),
            ),
            lambda a: home.set_light(
                a["device"],
                brightness=a.get("brightness"),
                color_temp_kelvin=a.get("color_temp_kelvin"),
            ),
        ),
        Tool(
            "home.media",
            f"Control a media_player device. Actions: {media_actions}.",
            ToolRisk.EFFECTFUL,
            (
                ToolParam("device", str, "media player name or entity_id", max_length=120),
                ToolParam("action", str, f"one of: {media_actions}", max_length=16),
                ToolParam(
                    "volume", int, "volume percent 0-100 (for action='volume')", required=False
                ),
                ToolParam("muted", bool, "true/false (for action='mute')", required=False),
            ),
            lambda a: home.media(
                a["device"],
                a["action"],
                volume=a.get("volume"),
                muted=a.get("muted"),
            ),
        ),
        Tool(
            "home.run_scene",
            "Activate a Home Assistant scene by name or entity_id.",
            ToolRisk.EFFECTFUL,
            (ToolParam("scene", str, "scene name or entity_id", max_length=120),),
            lambda a: home.run_scene(a["scene"]),
        ),
    )


__all__ = [
    "ALLOWED_DOMAINS",
    "MEDIA_ACTIONS",
    "HomeAssistantClient",
    "home_auto_approved",
    "home_tools",
    "make_home",
]
