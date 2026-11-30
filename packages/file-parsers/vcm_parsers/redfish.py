"""URI handling shared by Redfish capture and offline inventory parsing."""
from urllib.parse import urljoin, urlsplit, urlunsplit

NEXT_LINK = "Members@odata.nextLink"


def resource_uri(uri: str) -> str:
    """Normalize a captured resource key while preserving opaque query values."""
    parts = urlsplit(uri)
    path = parts.path if parts.query else parts.path.rstrip("/")
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def collection_page_uri(current: str, link: object, source: str) -> str | None:
    """Resolve a continuation within the captured Redfish service."""
    if not isinstance(link, str) or not link:
        return None
    try:
        current_url = urljoin(source, current)
        origin = urlsplit(current_url)
        target = urlsplit(urljoin(current_url, link))
    except ValueError:
        return None
    if (target.scheme, target.netloc.lower()) != (origin.scheme, origin.netloc.lower()):
        return None
    if not target.path.startswith("/redfish/v1/"):
        return None
    if not urlsplit(current).netloc:
        target = target._replace(scheme="", netloc="")
    return resource_uri(target.geturl())
