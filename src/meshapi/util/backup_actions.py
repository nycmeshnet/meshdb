import logging
from datetime import timedelta
from difflib import unified_diff

from django.utils import timezone

from meshapi.models import DeviceBackup

from .django_pglocks import advisory_lock
from .oxidized_backups import backup_identity
from .oxidized_client import ConfigVersion, OxidizedClient, OxidizedNotFound

logger = logging.getLogger(__name__)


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


def compare(backup: DeviceBackup, older: str, newer: str) -> list[tuple[str, str]]:
    old, new = configurations(backup, older, newer)
    patch = unified_diff(old.splitlines(), new.splitlines(), older[:12], newer[:12], lineterm="")
    styles = {"+": "added", "-": "removed", "@": "hunk"}
    return [("header" if index < 2 else styles.get(line[:1], "context"), line) for index, line in enumerate(patch)]


def request_backup(backup: DeviceBackup, user_id: object) -> bool:
    """Return False when a request is in progress or was recently submitted."""
    with advisory_lock(f"oxidized_backup_request:{backup.pk}", wait=False) as acquired:
        if not acquired:
            return False
        identity = backup_identity(backup)
        with OxidizedClient() as client:
            current = DeviceBackup.objects.filter(
                pk=backup.pk,
                name=backup.name,
                group=backup.group,
                ip_address=backup.ip_address,
                device__ip_address=backup.ip_address,
            )
            if current.filter(last_requested_at__gt=timezone.now() - timedelta(minutes=1)).exists():
                return False
            client.verify_node(identity)
            # Retain the cooldown if a timeout leaves the queue result uncertain.
            if not current.update(last_requested_at=timezone.now()):
                raise OxidizedNotFound("Backup inventory match changed")
            logger.info("User %s requested a backup for MeshDB device %s", user_id, backup.pk)
            client.queue(identity)
            return True
