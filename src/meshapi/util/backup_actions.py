from meshapi.models import DeviceBackup

from .oxidized_backups import backup_identity
from .oxidized_client import OxidizedClient


def configurations(backup: DeviceBackup) -> list[str]:
    """Fetch the current configuration from one device."""
    identity = backup_identity(backup)
    with OxidizedClient() as client:
        client.verify_node(identity)
        return [client.config(identity)]
