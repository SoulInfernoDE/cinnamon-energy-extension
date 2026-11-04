"""Minimal EDID parsing (vendor, product name, serial)."""

EDID_HEADER = bytes([0x00, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x00])


def is_valid(edid):
    return edid is not None and len(edid) >= 128 and edid[:8] == EDID_HEADER


def base_block(edid):
    """The first 128 bytes identify a monitor; extension blocks are ignored."""
    return bytes(edid[:128]) if is_valid(edid) else None


def vendor_id(edid):
    raw = (edid[8] << 8) | edid[9]
    return "".join(chr(((raw >> shift) & 0x1F) + ord("A") - 1) for shift in (10, 5, 0))


def _descriptor_text(edid, tag):
    for offset in (54, 72, 90, 108):
        block = edid[offset:offset + 18]
        if block[0:3] == b"\x00\x00\x00" and block[3] == tag:
            text = block[5:18].split(b"\x0a")[0]
            return text.decode("cp437", errors="replace").strip()
    return None


def product_name(edid):
    return _descriptor_text(edid, 0xFC)


def serial_text(edid):
    return _descriptor_text(edid, 0xFF)


def display_name(edid, fallback):
    """Human readable monitor name, e.g. "DELL U2717D"."""
    if not is_valid(edid):
        return fallback
    name = product_name(edid)
    if name:
        return name
    vendor = vendor_id(edid)
    product_code = edid[10] | (edid[11] << 8)
    return "%s %04X" % (vendor, product_code)
