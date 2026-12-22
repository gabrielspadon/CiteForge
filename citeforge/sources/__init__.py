import pyexpat
import xml.etree.ElementTree as ET

from citeforge.http import ParseError

# Expat 2.6 bounds entity amplification and token size, which makes the stdlib parser safe on untrusted XML.
if pyexpat.version_info < (2, 6, 0):
    raise ImportError(f"expat {pyexpat.version_info} is too old to parse untrusted XML; 2.6.0 or newer is required")


def parse_xml(body: bytes, source: str) -> ET.Element:
    try:
        return ET.fromstring(body)  # noqa: S314
    except ET.ParseError as exc:
        raise ParseError(f"{source}: {exc}") from exc
