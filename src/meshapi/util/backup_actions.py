from meshapi.models import DeviceBackup

from .oxidized_backups import backup_identity
from .oxidized_client import ConfigVersion, OxidizedClient, OxidizedNotFound


def history(backup: DeviceBackup) -> list[ConfigVersion]:
    identity = backup_identity(backup)
    with OxidizedClient() as client:
        client.verify_node(identity)
        return client.versions(identity)


def configurations(backup: DeviceBackup, *revisions: str) -> list[str]:
    """Fetch the current configuration or validated revisions from one device."""
    identity = backup_identity(backup)
    with OxidizedClient() as client:
        client.verify_node(identity)
        if not revisions:
            return [client.config(identity)]
        valid = {version.oid for version in client.versions(identity)}
        if not set(revisions) <= valid:
            raise OxidizedNotFound("Unknown configuration revision")
        return [client.config(identity, oid) for oid in revisions]
