from __future__ import annotations

import logging
from datetime import datetime
from itertools import zip_longest
from typing import TYPE_CHECKING, Any, Callable, cast

from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.core.exceptions import PermissionDenied
from django.db.models import Case, Count, F, FilteredRelation, Q, QuerySet, When
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotAllowed, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import URLPattern, path, reverse

from meshapi.models import Device, DeviceBackup, OxidizedSnapshot
from meshapi.util import backup_actions
from meshapi.util.oxidized_backups import enabled
from meshapi.util.oxidized_client import OxidizedError, OxidizedNotFound

logger = logging.getLogger(__name__)


class ConfigChangedFilter(admin.DateFieldListFilter):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.title = "Config changed"

    def queryset(self, request: HttpRequest, queryset: QuerySet) -> QuerySet | None:
        if self.used_parameters:
            queryset = queryset.filter(matched_backup__isnull=False)
        return super().queryset(request, queryset)


class BackupStatusFilter(admin.SimpleListFilter):
    title = "Backup status"
    parameter_name = "backup_status"

    def lookups(self, request: HttpRequest, model_admin: admin.ModelAdmin) -> tuple[tuple[str, str], ...]:
        return (("success", "Successful"), ("failed", "Failed"), ("never", "No runs observed"))

    def queryset(self, request: HttpRequest, queryset: QuerySet) -> QuerySet:
        match self.value():
            case "success":
                return queryset.filter(matched_backup__last_status="success")
            case "failed":
                return queryset.filter(matched_backup__last_status__isnull=False).exclude(
                    matched_backup__last_status="success"
                )
            case "never":
                return queryset.filter(matched_backup__isnull=False, matched_backup__last_status__isnull=True)
            case _:
                return queryset


BACKUP_LIST_FILTERS: tuple[tuple[str, type[admin.FieldListFilter]], type[admin.SimpleListFilter]] = (
    ("oxidized_backup__last_changed", ConfigChangedFilter),
    BackupStatusFilter,
)
if TYPE_CHECKING:
    _Base = admin.ModelAdmin[Device]
else:
    _Base = object


def row_backup(device: Device) -> DeviceBackup | None:
    # Django only sets the filtered relation attribute when the underlying join matches.
    return cast(DeviceBackup | None, getattr(device, "matched_backup", None))


def status_label(backup: DeviceBackup) -> str:
    if not backup.last_status:
        return "No runs observed"
    return backup.last_status.replace("_", " ").capitalize()


class DeviceBackupAdminMixin(_Base):
    change_form_template = "admin/meshapi/oxidized/change_form.html"
    change_list_template = "admin/meshapi/oxidized/change_list.html"

    def get_queryset(self, request: HttpRequest) -> QuerySet[Device]:
        queryset = super().get_queryset(request)
        if not enabled():
            return queryset
        unique_ips = (
            Device.objects.exclude(ip_address=None)
            .order_by()
            .values("ip_address")
            .annotate(matches=Count("pk"))
            .filter(matches=1)
            .values("ip_address")
        )
        unique_ip = Case(When(ip_address__in=unique_ips, then=F("ip_address")))
        return queryset.annotate(
            matched_backup=FilteredRelation("oxidized_backup", condition=Q(oxidized_backup__ip_address=unique_ip))
        ).select_related("matched_backup", "node")

    def get_list_filter(self, request: HttpRequest) -> tuple[Any, ...]:
        filters = super().get_list_filter(request)
        return tuple(item for item in filters if enabled() or item not in BACKUP_LIST_FILTERS)

    def get_list_display(self, request: HttpRequest) -> tuple[str | Callable[[Device], str | bool], ...]:
        columns = super().get_list_display(request)
        if enabled():
            return (
                "sortable_device_name",
                "node",
                "backup_model",
                "backup_last_success",
                "backup_last_changed",
                "backup_last_status",
            )
        return tuple(columns)

    @admin.display(description="Name", ordering="name")
    def sortable_device_name(self, obj: Device) -> str:
        return str(obj)

    @admin.display(description="Backup model", ordering="matched_backup__model")
    def backup_model(self, obj: Device) -> str | None:
        backup = row_backup(obj)
        return backup.model if backup else None

    @admin.display(description="Config changed", ordering="matched_backup__last_changed")
    def backup_last_changed(self, obj: Device) -> datetime | None:
        backup = row_backup(obj)
        return backup.last_changed if backup else None

    @admin.display(description="Last backup", ordering="matched_backup__last_success")
    def backup_last_success(self, obj: Device) -> datetime | None:
        backup = row_backup(obj)
        return backup.last_success if backup else None

    @admin.display(description="Backup status", ordering="matched_backup__last_status")
    def backup_last_status(self, obj: Device) -> str | None:
        backup = row_backup(obj)
        return status_label(backup) if backup else None

    def changelist_view(self, request: HttpRequest, extra_context: dict[str, Any] | None = None) -> HttpResponse:
        if enabled() and self.has_view_or_change_permission(request):
            extra_context = {
                **(extra_context or {}),
                "oxidized_enabled": True,
                "oxidized_snapshot": OxidizedSnapshot.objects.filter(pk=1).first(),
            }
        return super().changelist_view(request, extra_context=extra_context)

    def render_change_form(
        self,
        request: HttpRequest,
        context: dict[str, Any],
        add: bool = False,
        change: bool = False,
        form_url: str = "",
        obj: Device | None = None,
    ) -> HttpResponse:
        if enabled() and obj is not None and obj.ip_address and self.has_view_or_change_permission(request, obj):
            backup = row_backup(obj)
            if backup:
                context.update(
                    oxidized_snapshot=OxidizedSnapshot.objects.filter(pk=1).first(),
                    oxidized_backup=backup,
                    oxidized_status=status_label(backup),
                    oxidized_config_url=self.backup_url("backup_config", obj),
                    oxidized_history_url=self.backup_url("backup_history", obj),
                    oxidized_update_url=(
                        self.backup_url("backup_update", obj) if self.has_change_permission(request, obj) else None
                    ),
                )
        return super().render_change_form(request, context, add, change, form_url, obj)

    def backup_url(self, action: str, device: Device) -> str:
        return reverse(
            f"admin:{self.opts.app_label}_{self.opts.model_name}_{action}",
            args=[device.pk],
            current_app=self.admin_site.name,
        )

    def get_urls(self) -> list[URLPattern]:
        prefix = f"{self.opts.app_label}_{self.opts.model_name}"
        return [
            path(
                "<str:object_id>/backup/config/",
                self.admin_site.admin_view(self.backup_config_view),
                name=f"{prefix}_backup_config",
            ),
            path(
                "<str:object_id>/backup/history/",
                self.admin_site.admin_view(self.backup_history_view),
                name=f"{prefix}_backup_history",
            ),
            path(
                "<str:object_id>/backup/diff/",
                self.admin_site.admin_view(self.backup_diff_view),
                name=f"{prefix}_backup_diff",
            ),
            path(
                "<str:object_id>/backup/update/",
                self.admin_site.admin_view(self.backup_update_view),
                name=f"{prefix}_backup_update",
            ),
        ] + super().get_urls()

    def get_backup_device(self, request: HttpRequest, object_id: str, *, edit: bool = False) -> Device:
        if not enabled():
            raise Http404
        device = self.get_object(request, unquote(object_id))
        if device is None:
            raise Http404
        permitted = (
            self.has_change_permission(request, device) if edit else self.has_view_or_change_permission(request, device)
        )
        if not permitted:
            raise PermissionDenied
        return device

    def backup_page(self, request: HttpRequest, device: Device, title: str, **context: Any) -> TemplateResponse:
        request.current_app = self.admin_site.name  # type: ignore[attr-defined]
        response = TemplateResponse(
            request,
            "admin/meshapi/oxidized/backup_page.html",
            {
                **self.admin_site.each_context(request),
                "title": title,
                "device": device,
                "device_url": self.backup_url("change", device),
                "history_url": self.backup_url("backup_history", device),
                "config_url": self.backup_url("backup_config", device),
                "diff_url": self.backup_url("backup_diff", device),
                **context,
            },
        )
        response["Cache-Control"] = "no-store"
        return response

    def get_backup(self, device: Device) -> DeviceBackup:
        backup = row_backup(device)
        if backup is None:
            raise Http404("No backup inventory match for this device")
        return backup

    def read_backup(self, request: HttpRequest, object_id: str, page: str) -> HttpResponse:
        device = self.get_backup_device(request, object_id)
        backup = self.get_backup(device)
        try:
            if page == "history":
                versions = backup_actions.history(backup)
                return self.backup_page(
                    request,
                    device,
                    "Configuration history",
                    versions=versions,
                    history_rows=zip_longest(versions, versions[1:]),
                )
            if page == "config":
                revision = request.GET.get("revision")
                revisions = () if revision is None else (revision,)
                (text,) = backup_actions.configurations(backup, *revisions)
                title = "Saved configuration" if revision is None else f"Configuration at {revision[:12]}"
                return self.backup_page(request, device, title, model=backup.model, text=text)
            older, newer = request.GET.get("older"), request.GET.get("newer")
            if older and newer and older != newer:
                return self.backup_page(
                    request, device, "Configuration diff", diff_lines=backup_actions.compare(backup, older, newer)
                )
        except OxidizedNotFound as error:
            response = self.backup_page(request, device, "Configuration unavailable", error=str(error))
            response.status_code = 404
            return response
        except OxidizedError as error:
            logger.warning("Could not read Oxidized backup for MeshDB device %s: %s", device.pk, error)
            response = self.backup_page(
                request, device, "Configuration unavailable", error="Could not retrieve the backup."
            )
            response.status_code = 503
            return response
        raise Http404("Select saved revisions from this device’s configuration history")

    def backup_config_view(self, request: HttpRequest, object_id: str) -> HttpResponse:
        return self.read_backup(request, object_id, "config")

    def backup_history_view(self, request: HttpRequest, object_id: str) -> HttpResponse:
        return self.read_backup(request, object_id, "history")

    def backup_diff_view(self, request: HttpRequest, object_id: str) -> HttpResponse:
        return self.read_backup(request, object_id, "diff")

    def backup_update_view(self, request: HttpRequest, object_id: str) -> HttpResponse:
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        device = self.get_backup_device(request, object_id, edit=True)
        redirect = HttpResponseRedirect(self.backup_url("change", device))
        try:
            if backup_actions.request_backup(self.get_backup(device), request.user.pk):
                messages.success(request, "The next backup for this device has been prioritized.")
            else:
                messages.info(request, "A backup request is in progress or was made within the past minute.")
        except OxidizedError as error:
            logger.warning("Could not confirm backup request for MeshDB device %s: %s", device.pk, error)
            messages.error(request, "Could not confirm the backup request.")
        return redirect
