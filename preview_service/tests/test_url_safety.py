"""SSRF guard: the service may only fetch public web addresses."""

import pytest

from preview_service.services.errors import BlockedUrlError, UnresolvableHostError
from preview_service.services.url_safety import UrlGuard, is_public_ip, system_resolver

from .conftest import PUBLIC_IP, FakeResolver


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",  # loopback (this machine)
        "10.0.0.5",  # private network
        "172.17.0.2",  # private (Docker's default network)
        "192.168.1.1",  # private (home router)
        "169.254.169.254",  # link-local: the cloud metadata service (stolen keys!)
        "100.64.0.1",  # shared address space (carrier NAT)
        "0.0.0.0",  # "this host"
        "224.0.0.1",  # multicast
        "255.255.255.255",  # broadcast
        "::1",  # IPv6 loopback
        "fd00::1",  # IPv6 private
        "fe80::1",  # IPv6 link-local
        "::ffff:127.0.0.1",  # IPv4 loopback hidden inside an IPv6 address
        "64:ff9b::7f00:1",  # 127.0.0.1 through a NAT64 prefix
        "2002:7f00:1::",  # 127.0.0.1 through 6to4
    ],
)
def test_internal_addresses_are_not_public(ip: str) -> None:
    assert is_public_ip(ip) is False


@pytest.mark.parametrize("ip", [PUBLIC_IP, "8.8.8.8", "2606:4700::1111", "::ffff:8.8.8.8"])
def test_public_addresses_are_public(ip: str) -> None:
    assert is_public_ip(ip) is True


@pytest.mark.anyio
async def test_public_url_is_allowed_and_pinned_to_the_checked_ip(resolver: FakeResolver) -> None:
    target = await UrlGuard(resolver).check("https://example.com/page?q=1")

    assert target.ip == PUBLIC_IP
    # The request goes to the IP we checked, never to a second DNS answer
    assert str(target.pinned_url) == f"https://{PUBLIC_IP}/page?q=1"
    assert target.host_header == "example.com"
    assert target.sni_hostname == "example.com"


@pytest.mark.anyio
async def test_explicit_port_stays_in_the_host_header(resolver: FakeResolver) -> None:
    target = await UrlGuard(resolver).check("http://example.com:8080/")

    assert target.host_header == "example.com:8080"
    assert str(target.pinned_url) == f"http://{PUBLIC_IP}:8080/"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",  # local file
        "ftp://example.com/x",  # other protocols
        "gopher://example.com/",  # an old trick to talk to Redis
        "http:///no-host",  # no host
        "http://user:secret@example.com/",  # credentials inside the URL
        "https://evil.test/",  # a domain whose DNS points to 127.0.0.1
        "https://mixed.test/",  # one public and one private DNS answer
    ],
)
async def test_unsafe_urls_are_blocked(resolver: FakeResolver, url: str) -> None:
    with pytest.raises(BlockedUrlError):
        await UrlGuard(resolver).check(url)


@pytest.mark.anyio
async def test_unknown_host_is_reported(resolver: FakeResolver) -> None:
    with pytest.raises(UnresolvableHostError):
        await UrlGuard(resolver).check("https://no-such-domain.test/")


@pytest.mark.anyio
async def test_a_dns_answer_without_addresses_is_unresolvable() -> None:
    with pytest.raises(UnresolvableHostError):
        await UrlGuard(FakeResolver({"empty.test": []})).check("https://empty.test/")


@pytest.mark.anyio
@pytest.mark.parametrize("url", ["https://[::1", "http://\x00/"])
async def test_a_url_that_cannot_be_parsed_is_blocked(resolver: FakeResolver, url: str) -> None:
    # A Location header from a hostile site can contain anything
    with pytest.raises(BlockedUrlError):
        await UrlGuard(resolver).check(url)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/",
        "http://127.0.0.1:6379/",  # Redis
        "http://10.0.0.5/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://0.0.0.0/",
        # Odd spellings of 127.0.0.1: Linux resolves them, Windows refuses them
        "http://2130706433/",
        "http://127.1/",
        "http://0x7f.1/",
    ],
)
async def test_real_resolver_blocks_internal_addresses(url: str) -> None:
    # The system DNS resolves these without any network: nothing is fetched
    with pytest.raises((BlockedUrlError, UnresolvableHostError)):
        await UrlGuard(system_resolver).check(url)
