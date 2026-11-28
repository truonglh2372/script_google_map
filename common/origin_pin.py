#!/usr/bin/env python3
"""Send the crawler's server calls straight to the origin IP, bypassing Cloudflare (AQD_ORIGIN_IP).

Why: the Viettel -> Cloudflare SG route drops packets, so API calls through Cloudflare are slow; the origin answers
fast. See truonglh2372/an_uong_quanh_day#1058.

How it works, like `curl --resolve anuongquanhday.com:443:<ip>`: only the DNS lookup of the AQD_BASE host is replaced
by the IP. The URL, the TLS SNI, the Host header and the certificate check all keep the host name, so the origin's
normal certificate must match it (it does: kamal-proxy serves a Let's Encrypt cert for anuongquanhday.com). TLS
verification is never turned off, and the Authorization header/token is unchanged.

- AQD_ORIGIN_IP empty or unset -> nothing changes (normal DNS through Cloudflare). This is the default.
- AQD_ORIGIN_IP is one IPv4/IPv6 literal, or a host name (e.g. origin.anuongquanhday.com, a DNS-only record) so moving
  the server only needs a DNS change (script_google_map#33). A host name is resolved with the REAL resolver (never through
  the pin itself), cached, and re-resolved every 5 minutes; a failed lookup keeps the last good IP and logs a warning.
  AQD_BASE must be https. Anything else raises OriginPinError (a ValueError).
- Only that one host name is pinned; Google, Foody, photo CDNs etc. resolve normally.
- Rollback: delete the AQD_ORIGIN_IP line from creds.env (or the environment) and restart the crawler.
"""
import ipaddress, logging, os, re, socket, threading, time
from urllib.parse import urlsplit

ENV = "AQD_ORIGIN_IP"
_REAL_GETADDRINFO = socket.getaddrinfo
_PINS = {}  # lower-case host name -> IP literal
_ORIGINS = {}  # lower-case host name -> {"name": origin host name, "at": time of the last lookup attempt}
_LOCK = threading.Lock()
REFRESH_S = 300
_HOSTNAME = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")
log = logging.getLogger("origin_pin")


def _now():
    return time.monotonic()


class OriginPinError(ValueError):
    pass


def parse(base, ip):
    """(host, ip) to pin, or None when ip is empty. Raises OriginPinError on a bad IP or a non-https base."""
    ip = (ip or "").strip()
    if not ip:
        return None
    try:
        if "%" in ip:  # an IPv6 zone id (fe80::1%en0) is a local-link address, never the origin
            raise ValueError(ip)
        value = str(ipaddress.ip_address(ip))  # rejects CIDR ranges
    except ValueError:
        value = ip.lower().rstrip(".")
        if not _HOSTNAME.match(value) or all(label.isdigit() for label in value.split(".")):
            raise OriginPinError(f"{ENV} must be a single IP address (for example 203.0.113.10), a host name, or empty") from None
    parts = urlsplit((base or "").strip())
    if parts.scheme != "https" or not parts.hostname:
        raise OriginPinError(f"{ENV} only works with an https AQD_BASE, so the certificate is still checked")
    return parts.hostname.lower().rstrip("."), value


def _getaddrinfo(host, *args, **kwargs):
    if isinstance(host, (bytes, bytearray)):
        key = bytes(host).decode("ascii", "ignore")
    else:
        key = host if isinstance(host, str) else ""
    key = key.lower().rstrip(".")
    if key in _ORIGINS:
        _refresh(key)
    ip = _PINS.get(key)
    return _REAL_GETADDRINFO(ip if ip else host, *args, **kwargs)


def _is_ip(value):
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _resolve(name):
    """First IPv4 (else IPv6) address of `name` from the real resolver, or raise OSError."""
    infos = _REAL_GETADDRINFO(name, None, 0, socket.SOCK_STREAM)
    for family in (socket.AF_INET, socket.AF_INET6):
        for info in infos:
            if info[0] == family:
                return info[4][0]
    raise OSError(f"no usable address for {name}")


def _refresh(host, force=False):
    """Re-resolve the origin host name of `host` when the cached answer is older than REFRESH_S. Failure keeps the last IP."""
    with _LOCK:
        origin = _ORIGINS.get(host)
        if origin is None or (not force and origin["at"] is not None and _now() - origin["at"] < REFRESH_S):
            return
        origin["at"] = _now()  # a failed lookup is retried after the next interval, not on every connect
        try:
            _PINS[host] = _resolve(origin["name"])
        except OSError as e:
            log.warning("origin host name %s did not resolve (%s); %s", origin["name"], type(e).__name__,
                        f"keeping {_PINS[host]}" if host in _PINS else "using normal DNS for now")


def install(base, ip=None):
    """Pin the host of `base` to `ip` (default: $AQD_ORIGIN_IP) for this process. Returns (host, ip) or None."""
    pin = parse(base, os.environ.get(ENV) if ip is None else ip)
    if pin is None:
        return None
    with _LOCK:
        _ORIGINS.pop(pin[0], None)
        if _is_ip(pin[1]):
            _PINS[pin[0]] = pin[1]
        else:
            _PINS.pop(pin[0], None)
            _ORIGINS[pin[0]] = {"name": pin[1], "at": None}
        if socket.getaddrinfo is not _getaddrinfo:
            socket.getaddrinfo = _getaddrinfo
    _refresh(pin[0], force=True)
    return pin


def pinned(host):
    """The IP a host name is pinned to, or None."""
    return _PINS.get((host or "").lower().rstrip("."))


def reset():
    """Drop every pin and restore the real resolver (tests)."""
    with _LOCK:
        _PINS.clear()
        _ORIGINS.clear()
        socket.getaddrinfo = _REAL_GETADDRINFO
