"""Network setup: trusted certificates for HTTPS, and a quick "are we online?" check."""

from __future__ import annotations

import socket
import ssl
import urllib.request

HOSTS = (("graphql.anilist.co", 443), ("api.github.com", 443))


def use_bundled_certificates() -> bool:
    """Trust certifi's (Mozilla's) certificate authorities as well as the system's for every
    urlopen() call. A fresh Windows install only has a few root certificates and fetches the rest
    when a browser needs them, which Python never triggers: HTTPS to AniList failed with
    "unable to get local issuer certificate". Some Linux systems keep their certificates where
    the AppImage's Python doesn't look. Returns False if certifi isn't available."""
    try:
        import certifi
        context = ssl.create_default_context()  # the system's certificates…
        context.load_verify_locations(certifi.where())  # …plus Mozilla's
    except (ImportError, OSError, ssl.SSLError):
        return False
    urllib.request.install_opener(urllib.request.build_opener(urllib.request.HTTPSHandler(context=context)))
    return True


def online(timeout: float = 3.0) -> bool:
    """True if any of the services Rinne uses can be reached."""
    for host in HOSTS:
        try:
            with socket.create_connection(host, timeout=timeout):
                return True
        except OSError:
            continue
    return False
