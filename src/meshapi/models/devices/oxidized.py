# Add new Oxidized device types here.
DEVICE_TYPES = (
    "airfiber",
    "airos",
    "airos10",
    "apcaos",
    "cambiumepmp",
    "edgeos",
    "edgeswitch",
    "fastiron",
    "fsos",
    "ios",
    "iosxr",
    "junos",
    "nxos",
    "openwrt",
    "routeros",
    "siklu",
    "swos",
    "unifiap",
    "other",
)

DEVICE_TYPE_CHOICES = tuple(
    (device_type, "Other" if device_type == "other" else device_type) for device_type in DEVICE_TYPES
)
