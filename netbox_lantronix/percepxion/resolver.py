# Shared code: this file is the same in netbox-lantronix and nautobot-app-ssot-lantronix.
# scripts/check_shared.py fails CI when the copies differ, so change both.
"""Map Percepxion device data to Lantronix device-type slugs.

Pure functions: no NetBox, Django or network access.

SLC 9000 signature table
------------------------
The table below was derived from the 20 SLC 9000 device-type YAML files in the
Lantronix device-type library (manufacturer "Lantronix", slugs
``lantronix-<model lower>``). For each file the console-server ports were
counted by ``type``: ``rj-45`` ports give the RJ45 count and ``usb-a`` ports
give the USB count. The counts agree with the I/O module convention in the SKU
name: the SLC90NN stem is the RJ45 count, ``-NNU`` adds NN USB ports, ``-NNE``
is an Ethernet switch module (no serial ports). Each stem also ships as a
``-DC`` variant with identical ports.

Percepxion reports ``model`` as ``SLC90NN`` where NN is the total serial port
count (RJ45 + USB), so an SLC9016-16U-16E reports SLC9032. Neither the switch
module nor the power supply type is reported, so one signature matches 2 to 6
types (research R7).

SLC 8000 order codes
--------------------
``SLC8 L NN P S E 1 V``: layout L (0 RJ45, 1 USB, 2 half RJ45 and half USB), NN serial ports,
P power supplies (1 or 2), S supply type (2 AC, 4 DC), E network ports (0 copper, 1 SFP) and
V version (S standard, G TAA). Percepxion reports ``SLC80NN`` and counts the RJ45 connectors of
an Ethernet switch module as RJ45 ports, so the two counts together can exceed NN. That module
is an add-on without an order code of its own and doesn't change the device type.

``show sysconfig`` has the supplies and the network ports. TAA isn't reported anywhere: the
hardware is the same, so the caller says which version to use.

EMG model numbers
-----------------
``EMG85 AB XY``: A and B are the I/O bays (0 empty, 1 RJ45, 2 USB, 3 Ethernet switch), X and Y
the connectivity bays (0 empty, 1 LTE, 2 Wi-Fi, 3 dial-up modem). EMG 7500 is the same with
Wi-Fi in X and LTE in Y. The unit builds the number from the modules it finds, so ``show
sysconfig`` adds nothing. In an EMG 8500 *order code* the connectivity digits mean something
else: 10 is LTE and 20 is LTE for APAC, which the unit reports like any other LTE module.
Cellular is optional on an EMG 8500 and built into every EMG 7500, whose model number still ends
in 0 when the unit doesn't detect its modem.
"""

from __future__ import annotations

import re

SLUG_PREFIX = "lantronix-"

# SKU stem (AC power) -> (RJ45 serial ports, USB serial ports).
SLC9000_STEMS: dict[str, tuple[int, int]] = {
    "SLC9016": (16, 0),
    "SLC9016-16E": (16, 0),
    "SLC9016-32E": (16, 0),
    "SLC9016-16U": (16, 16),
    "SLC9016-16U-16E": (16, 16),
    "SLC9016-32U": (16, 32),
    "SLC9032": (32, 0),
    "SLC9032-16E": (32, 0),
    "SLC9032-16U": (32, 16),
    "SLC9048": (48, 0),
}

# Every SLC 9000 device type: SKU -> (RJ45, USB). 20 entries.
SLC9000_TYPES: dict[str, tuple[int, int]] = {}
for _stem, _counts in SLC9000_STEMS.items():
    SLC9000_TYPES[_stem] = _counts
    SLC9000_TYPES[f"{_stem}-DC"] = _counts

SLC9000_SLUGS: frozenset[str] = frozenset(SLUG_PREFIX + sku.lower() for sku in SLC9000_TYPES)

# SLC 8000 order codes without the S or G, and the ones that also come as G (TAA).
SLC8000_STEMS: tuple[str, ...] = (
    *("SLC80081201", "SLC80082201", "SLC80082211"),
    *("SLC80161201", "SLC80161211", "SLC80162201", "SLC80162211", "SLC80162401", "SLC80162411"),
    *("SLC80321201", "SLC80322201", "SLC80322211", "SLC80322401"),
    *("SLC80481201", "SLC80482201", "SLC80482211", "SLC80482401", "SLC80482411"),
    *("SLC81161201", "SLC81161211", "SLC81162201", "SLC81162211", "SLC81162401", "SLC81162411"),
    *("SLC81322201", "SLC81482201", "SLC82321201", "SLC82322201"),
)
SLC8000_TAA: frozenset[str] = frozenset(
    (
        *("SLC80081201", "SLC80082201"),
        *("SLC80161201", "SLC80162201", "SLC80162211", "SLC80162401"),
        *("SLC80321201", "SLC80322201", "SLC80322211", "SLC80322401"),
        *("SLC80481201", "SLC80482201", "SLC80482211", "SLC80482401"),
    )
)
SLC8000_SLUGS: frozenset[str] = frozenset(
    SLUG_PREFIX + f"{stem}{version}".lower()
    for stem in SLC8000_STEMS
    for version in ("S", "G")
    if version == "S" or stem in SLC8000_TAA
)
# The device types a model rule may name.
RULE_SLUGS: frozenset[str] = SLC9000_SLUGS | SLC8000_SLUGS

_SLC9000_MODEL = re.compile(r"^SLC90(\d{2})$")
_SLC8000_MODEL = re.compile(r"^SLC80(\d{2})$")
_EMG_MODEL = re.compile(r"^EMG(75|85)([0-3]{2})([0-3]{2})$")
_PORT_NAME = re.compile(r"^Port-(\d{1,2})$", re.IGNORECASE)
_SAFE_MODEL = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def slug_for(sku: str) -> str:
    """Return the device-type slug for an orderable SKU."""
    return SLUG_PREFIX + sku.lower()


def _count(value: object) -> int | None:
    """Percepxion reports port counts as strings; accept str or int."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _slc8000_ports(stem: str) -> tuple[int, int]:
    """(RJ45, USB) serial ports of an SLC 8000 order code."""
    layout, total = stem[4], int(stem[5:7])
    return {"0": (total, 0), "1": (0, total), "2": (total // 2, total // 2)}[layout]


def resolve_sku(model: object, rj45: object, usb: object) -> list[str]:
    """Return the sorted candidate SLC slugs for a Percepxion signature.

    ``model`` is the Percepxion ``model`` attribute (SLC90NN or SLC80NN, NN = total
    serial ports); ``rj45`` and ``usb`` are ``num_rj45_ports`` and ``num_usb_ports``.
    Returns ``[]`` when nothing matches, including EMG models (see ``emg_sku``).
    """
    if not isinstance(model, str):
        return []
    model = model.strip().upper()
    rj45_n = _count(rj45)
    usb_n = _count(usb) if usb not in (None, "") else 0
    if rj45_n is None or usb_n is None:
        return []
    match = _SLC8000_MODEL.match(model)
    if match:
        total = int(match.group(1))
        if rj45_n + usb_n not in (total, total + 16):  # + 16: an Ethernet switch module
            return []
        return sorted(
            slug
            for slug in SLC8000_SLUGS
            if _slc8000_ports(slug.removeprefix(SLUG_PREFIX)) == (total - usb_n, usb_n)
        )
    match = _SLC9000_MODEL.match(model)
    if match is None:
        return []
    if int(match.group(1)) != rj45_n + usb_n:
        return []
    return sorted(
        slug_for(sku) for sku, counts in SLC9000_TYPES.items() if counts == (rj45_n, usb_n)
    )


def emg_sku(model: object) -> str | None:
    """Return the orderable EMG SKU for a Percepxion hardware model.

    The model says which bay holds each module; the order code only says what's installed, with
    RJ45 before USB. Modules sold only as add-ons (Ethernet switch, dial-up modem and, on an
    EMG 8500, Wi-Fi) don't change it.
    EMG 8500: EMG851101 and EMG851121 -> EMG851110S. EMG 7500, always a cellular model:
    EMG751001 and EMG751000 -> EMG751001S, and with Wi-Fi EMG751021 -> EMG751011S. Anything
    else returns None.
    """
    if not isinstance(model, str):
        return None
    match = _EMG_MODEL.match(model.strip().upper())
    if match is None:
        return None
    family, io_digits, conn = match.groups()
    io = "".join(sorted(d for d in io_digits if d in "12")).ljust(2, "0")
    if io == "00":
        return None
    if family == "85":
        return f"EMG85{io}{'10' if '1' in conn else '00'}S"
    # An order code's 1 in the first place is Wi-Fi, which the unit reports as 2.
    return f"EMG75{io}{'1' if conn[0] in '12' else '0'}1S"


def is_default_port_name(name: object, number: object) -> bool:
    """True when ``name`` is the default ``Port-N`` or ``Port-0N`` for ``number``."""
    if not isinstance(name, str):
        return False
    port_number = _count(number)
    match = _PORT_NAME.match(name.strip())
    if match is None or port_number is None:
        return False
    digits = match.group(1)
    return digits in (str(port_number), f"{port_number:02d}")


# ``show sysconfig`` parsing. Fields are laid out two columns per line; a value
# ends at a run of two or more spaces (the next column) or the end of the line.
_FIELD_END = r"(?=[ \t]{2,}|[ \t]*$)"
# No overlapping quantifiers before "Model:": long whitespace runs stay linear.
_SYS_MODEL = re.compile(r"(?m)(?:^[ \t]*|[ \t]{2})Model:[ \t]+(\S+)")
_SYS_POWER = re.compile(r"(?m)Power Supply:[ \t]+(.+?)" + _FIELD_END)
_SYS_SWITCH = re.compile(r"(?m)Ethernet Switch:[ \t]+(.+?)" + _FIELD_END)
_SYS_MODULES = re.compile(r"(?m)I/O Module Type\(s\):[ \t]+(.+?)" + _FIELD_END)
_SYS_NIC = re.compile(r"(?m)NIC Board Type:[ \t]+(.+?)" + _FIELD_END)
_SYS_SUPPLIES = re.compile(r"\b([12]) power suppl")
_MAX_SYSCONFIG = 65536


def parse_sysconfig(text: object) -> dict | None:
    """Parse stored ``show sysconfig`` output.

    Handles the literal ``\\n`` sequences Percepxion stores in place of
    newlines. Returns ``{model, power, supplies, switch, io_modules, nic}`` or None
    when there is no usable ``Model:`` line. ``power`` is "AC", "DC" or None;
    ``supplies`` is how many are fitted, or None; ``switch`` is the reported value
    (e.g. "Installed/16 port") or None when not installed; ``nic`` is the SLC 8000
    network board ("SFP", "RJ45", or "N/A" for a board without an ID), or None.
    """
    if not isinstance(text, str) or not text:
        return None
    text = text[:_MAX_SYSCONFIG].replace("\\r\\n", "\n").replace("\\n", "\n").replace("\r", "")

    model_match = _SYS_MODEL.search(text)
    if model_match is None or not _SAFE_MODEL.match(model_match.group(1)):
        return None

    power = supplies = None
    power_match = _SYS_POWER.search(text)
    if power_match:
        supplies_match = _SYS_SUPPLIES.search(power_match.group(1))
        supplies = int(supplies_match.group(1)) if supplies_match else None
        first = re.split(r"[\s,]", power_match.group(1).strip(), maxsplit=1)[0].upper()
        if first in ("AC", "DC"):
            power = first

    switch = None
    switch_match = _SYS_SWITCH.search(text)
    if switch_match:
        value = switch_match.group(1).strip()
        if value and not value.lower().startswith("not installed"):
            switch = value

    io_modules: list[str] = []
    modules_match = _SYS_MODULES.search(text)
    if modules_match:
        io_modules = [
            part.strip()
            for part in modules_match.group(1).split(",")
            if part.strip() and part.strip().lower() not in ("none", "not installed", "n/a")
        ]

    nic_match = _SYS_NIC.search(text)

    return {
        "model": model_match.group(1),
        "power": power,
        "supplies": supplies,
        "switch": switch,
        "io_modules": io_modules,
        "nic": nic_match.group(1).strip().upper() if nic_match else None,
    }


def _slc8000_slug(total: int, info: dict, taa: bool) -> str | None:
    """The SLC 8000 slug for parsed sysconfig. Anything unreadable settles nothing."""
    ports = {"RJ45": 0, "USB": 0, "ETH": 0}
    for module in info.get("io_modules") or []:
        kind, _, count = module.upper().partition("-")
        if kind not in ports or not count.isdigit():
            return None
        ports[kind] += int(count)
    supply = {"AC": "2", "DC": "4"}.get(info.get("power"))
    supplies = info.get("supplies")
    # A network board with SFP ports has to say so to work. One without an ID is copper.
    network = {"SFP": "1", "RJ45": "0", "N/A": "0", "NONE": "0"}.get(info.get("nic"))
    if ports["RJ45"] + ports["USB"] != total or not (supply and supplies and network):
        return None
    for stem in SLC8000_STEMS:
        if (
            _slc8000_ports(stem) == (ports["RJ45"], ports["USB"])
            and stem[7:10] == f"{supplies}{supply}{network}"
        ):
            return slug_for(stem + ("G" if taa and stem in SLC8000_TAA else "S"))
    return None


def sku_from_sysconfig(info: object, taa: bool = False) -> str | None:
    """Return the SLC slug for parsed sysconfig, or None if not a library type.

    ``taa`` picks the TAA version of an SLC 8000 that comes in both.
    """
    if not isinstance(info, dict):
        return None
    model = info.get("model")
    if not isinstance(model, str) or not _SAFE_MODEL.match(model):
        return None
    power = info.get("power")
    if power not in ("AC", "DC"):
        # Unknown power: don't guess. A wrong type is permanent, so fall back to rules.
        return None
    sku = model.upper()
    slc8000 = _SLC8000_MODEL.match(sku)
    if slc8000:
        return _slc8000_slug(int(slc8000.group(1)), info, taa)
    if power == "DC" and not sku.endswith("-DC"):
        sku += "-DC"
    slug = slug_for(sku)
    return slug if slug in SLC9000_SLUGS else None
