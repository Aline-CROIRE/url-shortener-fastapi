"""SSRF guard: allow only public http(s) addresses, and pin the request to the checked IP.

SSRF (Server-Side Request Forgery) = tricking a server into calling an address for
the attacker. Our service fetches any URL a user gives it, so without this guard
a user could make it call http://redis:6379, http://db:5432 or the cloud metadata
service http://169.254.169.254 (which hands out secret keys) from INSIDE our network.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

from preview_service.services.errors import BlockedUrlError, UnresolvableHostError

ALLOWED_SCHEMES = ("http", "https")
DEFAULT_PORTS = {"http": 80, "https": 443}
# NAT64 prefix: 64:ff9b::<IPv4> reaches an IPv4 address through IPv6
NAT64_NETWORK = ipaddress.ip_network("64:ff9b::/96")

# A resolver turns a host name into IP addresses. Tests pass a fake one (no network).
Resolver = Callable[[str, int], Awaitable[list[str]]]

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


async def system_resolver(host: str, port: int) -> list[str]:
    """Ask the operating system's DNS for every address of the host."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """Return the IPv4 address hidden inside an IPv6 one (::ffff:x, 6to4, NAT64), if any."""
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip in NAT64_NETWORK:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)  # the last 32 bits
    return None


def is_public_ip(address: str | IPAddress) -> bool:
    """Return True only for a public internet address.

    is_global is False for loopback, private, link-local (169.254.x.x), shared
    (100.64.x.x), reserved and "this host" (0.0.0.0) addresses. Multicast is refused
    separately. An IPv4 address hidden inside IPv6 is checked as IPv4.
    """
    ip = ipaddress.ip_address(address) if isinstance(address, str) else address
    if isinstance(ip, ipaddress.IPv6Address):
        hidden = embedded_ipv4(ip)
        if hidden is not None:
            return is_public_ip(hidden)
    return ip.is_global and not ip.is_multicast


@dataclass(frozen=True)
class SafeTarget:
    """A URL that passed the guard, and the one IP address we checked for it."""

    url: httpx.URL
    ip: str

    @property
    def pinned_url(self) -> httpx.URL:
        """The same URL, but with the checked IP as host.

        Connecting to this IP (not to the name) stops "DNS rebinding": an attacker's
        DNS cannot answer "public" when we check and "127.0.0.1" when we connect.
        """
        return self.url.copy_with(host=self.ip)

    @property
    def host_header(self) -> str:
        """The Host header: the real name (and a non-default port), for the website's routing."""
        return self.url.netloc.decode("ascii")

    @property
    def sni_hostname(self) -> str:
        """The name TLS sends and checks the certificate against (never the IP)."""
        return self.url.raw_host.decode("ascii")


class UrlGuard:
    """Check a URL before every request, including after each redirect."""

    def __init__(self, resolver: Resolver = system_resolver) -> None:
        """Use the given resolver (the system DNS unless a test passes a fake one)."""
        self._resolve = resolver

    async def check(self, raw_url: str) -> SafeTarget:
        """Return a SafeTarget, or raise if the URL must not be fetched.

        Raises:
            BlockedUrlError: Not http(s), no host, credentials in the URL, or any of
                the host's addresses is not public.
            UnresolvableHostError: The host name has no address.
        """
        try:
            url = httpx.URL(raw_url)
        except httpx.InvalidURL as error:
            raise BlockedUrlError() from error
        if url.scheme not in ALLOWED_SCHEMES or not url.raw_host:
            raise BlockedUrlError()
        if url.userinfo:  # "https://user:pass@host": hides the real host from a quick look
            raise BlockedUrlError()

        host = url.raw_host.decode("ascii")
        port = url.port or DEFAULT_PORTS[url.scheme]
        try:
            addresses = await self._resolve(host, port)
        except OSError as error:  # socket.gaierror is an OSError
            raise UnresolvableHostError() from error
        if not addresses:
            raise UnresolvableHostError()
        # EVERY answer must be public: an attacker's DNS can mix one public and one
        # private address, hoping we check the first and connect to the second
        if not all(is_public_ip(address) for address in addresses):
            raise BlockedUrlError()
        return SafeTarget(url=url, ip=addresses[0].split("%")[0])
