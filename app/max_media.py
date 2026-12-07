import ipaddress
import re

from aiohttp.resolver import ThreadedResolver
from yarl import URL


# Media endpoints observed in the MAX web protocol. Match individual hosts,
# not whole shared CDN domains such as okcdn.ru and mycdn.me.
_MEDIA_HOSTS = frozenset({
    "i.oneme.ru", "fd.oneme.ru", "iu.oneme.ru", "fu.oneme.ru",
    "st.max.ru", "pimg.mycdn.me", "vu.okcdn.ru",
})
_VIDEO_HOST = re.compile(r"maxvd[0-9]+\.okcdn\.ru")
_IPV6_GLOBAL_UNICAST = ipaddress.ip_network("2000::/3")
_IPV6_TRANSITION = tuple(map(ipaddress.ip_network, ("2001::/32", "2002::/16")))


class MediaDestinationError(ValueError):
    """Media URL is outside our download policy."""


def checked_media_url(url: URL) -> URL:
    host = url.raw_host or ""
    if (
        url.scheme != "https"
        or url.port != 443
        or url.raw_user is not None
        or url.raw_password is not None
        or not (host in _MEDIA_HOSTS or _VIDEO_HOST.fullmatch(host))
    ):
        raise MediaDestinationError("Untrusted MAX media destination")
    return url


def _is_public_address(host: str) -> bool:
    address = ipaddress.ip_address(host)
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        elif (
            address not in _IPV6_GLOBAL_UNICAST
            or any(address in network for network in _IPV6_TRANSITION)
        ):
            return False
    return address.is_global and not address.is_multicast and not address.is_reserved


class PublicMediaResolver(ThreadedResolver):
    async def resolve(self, host, port=0, family=0):
        # The connector uses these checked addresses directly rather than
        # performing a second DNS lookup after validation.
        addresses = await super().resolve(host, port, family)
        if not addresses or any(not _is_public_address(item["host"]) for item in addresses):
            raise OSError("Untrusted MAX media address")
        return addresses
