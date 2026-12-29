import logging
from collections import Counter
from datetime import datetime, timedelta
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from meshapi.models import Device, DeviceBackup, OxidizedSnapshot

from .django_pglocks import advisory_lock
from .oxidized_client import BackupStats, InventoryNode, NodeIdentity, OxidizedClient, OxidizedError, management_ip

logger = logging.getLogger(__name__)


def enabled() -> bool:
    return bool(settings.OXIDIZED_BASE_URL and settings.OXIDIZED_CLIENT_SECRET)


def backup_identity(backup: DeviceBackup) -> NodeIdentity:
    return NodeIdentity(backup.name, backup.group, management_ip(backup.ip_address))


def latest(*values: datetime | None) -> datetime | None:
    return max((value for value in values if value is not None), default=None)


def merge_backup(device_id: UUID, previous: DeviceBackup | None, node: InventoryNode) -> DeviceBackup:
    identity = node.identity
    if previous is None or backup_identity(previous) != identity:
        previous = DeviceBackup(device_id=device_id, ip_address=identity.ip, name=identity.name, group=identity.group)

    # Oxidized clears last while a new run is queued. Keep the completed run visible.
    if node.last_update and (previous.last_update is None or node.last_update > previous.last_update):
        previous.last_status = node.status
        previous.duration = node.duration
        previous.last_update = node.last_update
        if node.status == "success":
            previous.history_checked = False
            previous.last_success = latest(previous.last_success, node.last_update)
        elif node.status:
            previous.last_failure = latest(previous.last_failure, node.last_update)

    if node.last_changed is not None:
        previous.history_checked = True
    previous.model = node.model
    previous.last_changed = latest(previous.last_changed, node.last_changed)
    return previous


def store_snapshot(nodes: list[InventoryNode], refreshed_at: datetime) -> None:
    ips = Counter(node.identity.ip for node in nodes)
    names = Counter(node.identity.name for node in nodes)
    by_ip = {
        node.identity.ip: node
        for node in nodes
        if ips[node.identity.ip] == 1
        and names[node.identity.name] == 1
        and (node.identity.name == node.identity.ip or node.identity.name not in ips)
    }

    with transaction.atomic():
        matches = [
            (device_id, management_ip(ip))
            for device_id, ip in Device.objects.select_for_update(no_key=True)
            .filter(ip_address__in=by_ip)
            .order_by("pk")
            .values_list("pk", "ip_address")
            if ip
        ]
        mesh_ips = Counter(ip for _, ip in matches)
        previous = {backup.device_id: backup for backup in DeviceBackup.objects.select_for_update()}
        backups = [
            merge_backup(device_id, previous.get(device_id), by_ip[ip])
            for device_id, ip in matches
            if mesh_ips[ip] == 1
        ]
        DeviceBackup.objects.exclude(pk__in=[backup.pk for backup in backups]).delete()
        DeviceBackup.objects.bulk_create(
            backups,
            update_conflicts=True,
            unique_fields=["device"],
            update_fields=[
                "ip_address",
                "name",
                "group",
                "model",
                "last_update",
                "last_changed",
                "last_failure",
                "last_success",
                "last_status",
                "duration",
                "total_runs",
                "failed_runs",
                "history_checked",
                "history_attempt_at",
                "last_requested_at",
            ],
        )
        OxidizedSnapshot.objects.update_or_create(
            pk=1, defaults={"last_attempt_at": refreshed_at, "last_refreshed_at": refreshed_at}
        )
    logger.info("Refreshed Oxidized inventory: %d of %d nodes matched MeshDB devices", len(backups), len(nodes))


def store_statistics(stats: dict[str, BackupStats]) -> None:
    """Enrich the published inventory without overwriting concurrent history or queue updates."""
    changed = []
    fields = ["last_success", "last_failure", "total_runs", "failed_runs"]
    for backup in DeviceBackup.objects.all():
        entry = stats.get(backup.name)
        before = [getattr(backup, field) for field in fields]
        if entry:
            backup.last_success = latest(backup.last_success, entry.last_success)
            backup.last_failure = latest(backup.last_failure, entry.last_failure)
        backup.total_runs = entry.total if entry else None
        backup.failed_runs = entry.failed if entry else None
        if before != [getattr(backup, field) for field in fields]:
            changed.append(backup)
    DeviceBackup.objects.bulk_update(changed, fields, batch_size=250)


def refresh_metadata() -> OxidizedSnapshot | None:
    if not enabled():
        return None
    with advisory_lock("oxidized_metadata_refresh", wait=False) as acquired:
        if not acquired:
            return None
        with OxidizedClient() as client:
            try:
                nodes = client.nodes()
            except OxidizedError as error:
                logger.warning("Could not refresh Oxidized metadata: %s", error)
                snapshot, _ = OxidizedSnapshot.objects.update_or_create(
                    pk=1, defaults={"last_attempt_at": timezone.now()}
                )
                return snapshot
            store_snapshot(nodes, timezone.now())
            try:
                stats = client.stats()
            except OxidizedError as error:
                logger.warning("Could not refresh Oxidized statistics: %s", error)
                stats = {}

        store_statistics(stats)
        return OxidizedSnapshot.objects.get(pk=1)


def backfill_change_dates() -> None:
    """Check a bounded batch, oldest attempts first, without holding row locks during HTTP."""
    if not enabled():
        return
    with advisory_lock("oxidized_change_dates", wait=False) as acquired:
        if not acquired:
            return
        # A collector restart can hide a change even when we already have an older date.
        # Limit repeat lookups for unchanged devices and rotate past failures.
        pending = (
            DeviceBackup.objects.filter(history_checked=False)
            .filter(Q(history_attempt_at__isnull=True) | Q(history_attempt_at__lte=timezone.now() - timedelta(hours=1)))
            .order_by(F("history_attempt_at").asc(nulls_first=True), "pk")[:48]
        )
        with OxidizedClient() as client:
            for backup in pending:
                current = DeviceBackup.objects.filter(
                    pk=backup.pk,
                    name=backup.name,
                    group=backup.group,
                    ip_address=backup.ip_address,
                    last_success=backup.last_success,
                    history_checked=False,
                )
                try:
                    versions = client.versions(backup_identity(backup))
                except OxidizedError as error:
                    logger.warning("Could not read backup history for %s: %s", backup.pk, error)
                    current.update(history_attempt_at=timezone.now())
                    continue
                current.update(
                    last_changed=versions[0].time if versions else backup.last_changed,
                    history_checked=True,
                    history_attempt_at=timezone.now(),
                )
