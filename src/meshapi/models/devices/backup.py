from datetime import timedelta

from django.db import models
from django.utils import timezone

from .device import Device

REFRESH_INTERVAL = timedelta(minutes=2)


class OxidizedSnapshot(models.Model):
    last_attempt_at = models.DateTimeField()
    last_refreshed_at = models.DateTimeField(null=True)

    @property
    def stale(self) -> bool:
        return (
            self.last_refreshed_at is None
            or self.last_attempt_at > self.last_refreshed_at
            or timezone.now() - self.last_refreshed_at >= 2 * REFRESH_INTERVAL
        )


class DeviceBackup(models.Model):
    device = models.OneToOneField(Device, primary_key=True, on_delete=models.CASCADE, related_name="oxidized_backup")
    ip_address = models.GenericIPAddressField()
    name = models.CharField()
    group = models.CharField(blank=True)
    model = models.CharField()
    last_update = models.DateTimeField(null=True)
    last_changed = models.DateTimeField(null=True, db_index=True)
    last_failure = models.DateTimeField(null=True)
    last_success = models.DateTimeField(null=True)
    last_status = models.CharField(null=True)
    duration = models.FloatField(null=True)
    total_runs = models.PositiveBigIntegerField(null=True)
    failed_runs = models.PositiveBigIntegerField(null=True)
    history_checked = models.BooleanField(default=False)
    history_attempt_at = models.DateTimeField(null=True)
    last_requested_at = models.DateTimeField(null=True)

    @property
    def failure_rate(self) -> float | None:
        if self.total_runs and self.failed_runs is not None:
            return 100 * self.failed_runs / self.total_runs
        return None
