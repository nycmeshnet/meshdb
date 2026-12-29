from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch

import requests_mock
from django.contrib import admin
from django.contrib.auth.models import Permission, User
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from meshapi.models import AccessPoint, Device, DeviceBackup, Node, OxidizedSnapshot, Sector
from meshapi.tests.sample_data import sample_device, sample_node
from meshapi.util.oxidized_backups import backfill_change_dates, refresh_metadata

BASE = "https://oxidized.example"
OLDER = "1" * 40
NEWER = "2" * 40


def inventory_node(name, ip, *, group=None, changed="2026-11-28 13:00:00 +0000", status="success"):
    return {
        "name": name,
        "full_name": f"{group}/{name}" if group else name,
        "group": group or "default",
        "ip": ip,
        "model": "RouterOS",
        "mtime": changed,
        "last": {"status": status, "end": "2026-11-28 15:00:00 UTC", "time": 2.2} if status else None,
    }


@override_settings(OXIDIZED_BASE_URL=BASE, OXIDIZED_CLIENT_SECRET="test-secret")
class OxidizedBackupsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        node = Node.objects.create(**sample_node)
        cls.devices = {
            "device": Device.objects.create(node=node, name="MeshDB Router", ip_address="192.0.2.1", **sample_device),
            "accesspoint": AccessPoint.objects.create(
                node=node, name="MeshDB Access Point", latitude=0, longitude=0, ip_address="192.0.2.2", **sample_device
            ),
            "sector": Sector.objects.create(
                node=node, name="MeshDB Sector", azimuth=45, width=90, radius=1, ip_address="192.0.2.3", **sample_device
            ),
        }
        cls.unmatched = Device.objects.create(node=node, name="No collector", ip_address="192.0.2.4", **sample_device)
        cls.missing_ip = Device.objects.create(node=node, name="No IP", **sample_device)
        cls.admin_user = User.objects.create_superuser(username="admin", password="password")
        cls.viewer = User.objects.create_user(username="viewer", is_staff=True)
        cls.viewer.user_permissions.add(
            Permission.objects.get(content_type__app_label="meshapi", codename="view_device")
        )

    def setUp(self):
        self.client.force_login(self.admin_user)
        self.upstream = self.enterContext(requests_mock.Mocker())
        self.upstream.post(
            "https://keycloak.nycmesh.net/realms/nycmesh/protocol/openid-connect/token",
            json={"access_token": "test-service-token", "expires_in": 300, "token_type": "Bearer"},
        )
        self.nodes = [
            inventory_node("saved-router", "192.0.2.1"),
            inventory_node("saved-ap", "192.0.2.2", group="backbone"),
            inventory_node("saved-sector", "192.0.2.3", status="no_connection"),
        ]
        self.inventory = self.upstream.get(f"{BASE}/nodes.json", json=self.nodes)
        self.upstream.get(f"{BASE}/nodes/stats.json", json={"saved-router": "#<Oxidized::Node::Stats:0x1>"})
        self.upstream.get(
            f"{BASE}/nodes/stats",
            text="""<table id="statsTable">
                <thead><tr><th>Name</th><th>Total Runs</th><th>Total Failures</th><th>Failure Rate</th>
                    <th>Average Run Time</th><th>Last Status</th><th>Last Update</th><th>Last Failure</th></tr></thead>
                <tbody><tr><td>saved-router</td><td>4</td><td>1</td><td>25.00%</td><td>2.20</td><td>success</td>
                    <td epoch="1795878000">2026-11-28 15:00:00 UTC</td>
                    <td epoch="1795874400">2026-11-28 14:00:00 UTC</td></tr></tbody>
            </table>""",
        )
        self.upstream.get(f"{BASE}/node/show/saved-router.json", json={**self.nodes[0], "group": None})
        self.upstream.get(f"{BASE}/node/fetch/saved-router.json", json=["set value <script>\n"])
        self.upstream.get(f"{BASE}/node/version.json?node_full=saved-router", json=self.versions())

    @staticmethod
    def versions():
        return [
            {"oid": OLDER, "time": "2026-11-26T13:00:00Z", "author": {"name": "Oxidized"}, "message": "First backup"},
            {"oid": NEWER, "time": "2026-11-28T13:00:00Z", "author": {"name": "Oxidized"}, "message": "Update"},
        ]

    def test_list_details_and_shared_cache(self):
        refresh_metadata()
        self.expire_snapshot()
        requests_before = self.upstream.call_count
        for model, device in self.devices.items():
            with self.subTest(model=model):
                listing = self.client.get(f"/admin/meshapi/{model}/")
                self.assertContains(listing, "Backup model")
                self.assertContains(listing, "Config changed")
                self.assertContains(listing, "Backup status")
                self.assertContains(listing, '<td class="field-backup_model">RouterOS</td>', html=True)
                details = self.client.get(f"/admin/meshapi/{model}/{device.pk}/change/")
                self.assertContains(details, "_export-item")
                self.assertContains(details, "Configuration backups")
                self.assertContains(details, "Force update")

        self.assertEqual(self.upstream.call_count, requests_before)
        self.assertEqual(self.inventory.call_count, 1)
        self.assertEqual(self.inventory.last_request.headers["Authorization"], "Bearer test-service-token")
        details = self.client.get(f"/admin/meshapi/device/{self.devices['device'].pk}/change/")
        self.assertContains(details, "Last successful backup")
        self.assertContains(details, "2.20 s")
        self.assertContains(details, "Backup model")
        self.assertContains(details, "25.0%")
        self.assertContains(details, "(1 of 4 runs)")
        self.assertIsNotNone(DeviceBackup.objects.get(device=self.devices["device"]).last_failure)
        for device in (self.unmatched, self.missing_ip):
            self.assertNotContains(
                self.client.get(f"/admin/meshapi/device/{device.pk}/change/"), "Configuration backups"
            )

    def test_sort_and_date_status_filters(self):
        earlier = inventory_node(
            "older", self.unmatched.ip_address, changed="2026-10-12T14:00:00Z", status="no_connection"
        )
        self.upstream.get(f"{BASE}/nodes.json", json=[*self.nodes, earlier])
        url = "/admin/meshapi/device/"
        refresh_metadata()
        first = self.client.get(url)
        ordering = first.context["cl"].list_display.index("backup_last_changed")
        with patch.object(admin.site._registry[Device], "list_per_page", 1):
            sorted_response = self.client.get(
                url, {"o": ordering, "p": 1, "oxidized_backup__last_changed__isnull": "False"}
            )
            self.assertEqual([item.pk for item in sorted_response.context["cl"].result_list], [self.unmatched.pk])
            next_page = self.client.get(url, {"o": ordering, "p": 2, "oxidized_backup__last_changed__isnull": "False"})
            self.assertEqual([item.pk for item in next_page.context["cl"].result_list], [self.devices["device"].pk])
        date_filter = self.client.get(url, {"oxidized_backup__last_changed__gte": "2026-11-01T00:00:00-04:00"})
        self.assertEqual(
            list(date_filter.context["cl"].queryset.values_list("pk", flat=True)), [self.devices["device"].pk]
        )
        failed = self.client.get(url, {"backup_status": "failed"})
        self.assertEqual(list(failed.context["cl"].queryset.values_list("pk", flat=True)), [self.unmatched.pk])

    def test_inventory_is_visible_before_statistics_and_survives_stats_failure(self):
        def stats_unavailable(request, context):
            self.assertEqual(DeviceBackup.objects.count(), 3)
            context.status_code = 503
            return ""

        self.upstream.get(f"{BASE}/nodes/stats", text=stats_unavailable)
        refresh_metadata()
        backup = DeviceBackup.objects.get(device=self.devices["device"])
        self.assertEqual(backup.last_status, "success")
        self.assertIsNone(backup.failure_rate)
        self.assertFalse(OxidizedSnapshot.objects.get().stale)

    def test_outage_cache_recovery_and_inventory_removal(self):
        refresh_metadata()
        original = DeviceBackup.objects.get(device=self.devices["device"])
        self.expire_snapshot()
        url = "/admin/meshapi/device/"
        unavailable = self.upstream.get(f"{BASE}/nodes.json", status_code=503)
        refresh_metadata()
        self.assertContains(self.client.get(url), "Showing backup data from")
        self.client.get(url)
        self.assertEqual(unavailable.call_count, 1)

        self.expire_snapshot()
        self.upstream.get(f"{BASE}/nodes.json", json=[{**self.nodes[0], "last": None, "mtime": "unknown"}])
        refresh_metadata()
        restored = DeviceBackup.objects.get(device=self.devices["device"])
        self.assertEqual(restored.last_update, original.last_update)
        self.assertEqual(restored.last_changed, original.last_changed)
        self.assertFalse(DeviceBackup.objects.filter(device=self.devices["accesspoint"]).exists())

    def test_unique_ips_and_history_backfill(self):
        self.upstream.get(f"{BASE}/nodes.json", json=[{**self.nodes[0], "mtime": "unknown"}, *self.nodes[1:]])
        Device.objects.filter(pk=self.unmatched.pk).update(ip_address=self.devices["sector"].ip_address)
        refresh_metadata()
        self.assertFalse(DeviceBackup.objects.filter(device=self.devices["sector"]).exists())
        self.assertIsNone(DeviceBackup.objects.get(device=self.devices["device"]).last_changed)
        backfill_change_dates()
        backup = DeviceBackup.objects.get(device=self.devices["device"])
        self.assertEqual(backup.last_changed.isoformat(), "2026-11-28T13:00:00+00:00")

    def test_unchanged_backup_advances_attempt_and_success(self):
        refresh_metadata()
        original = DeviceBackup.objects.get(device=self.devices["device"])
        self.expire_snapshot()
        last = {**self.nodes[0]["last"], "end": "2026-11-30T13:00:00Z"}
        self.upstream.get(f"{BASE}/nodes.json", json=[{**self.nodes[0], "last": last}])
        refresh_metadata()
        updated = DeviceBackup.objects.get(device=self.devices["device"])
        self.assertGreater(updated.last_update, original.last_update)
        self.assertGreater(updated.last_success, original.last_success)
        self.assertEqual(updated.last_changed, original.last_changed)
        self.assertEqual(updated.last_failure, original.last_failure)

    def test_config_history_and_diff_are_escaped_and_access_controlled(self):
        refresh_metadata()
        base = f"/admin/meshapi/device/{self.devices['device'].pk}/backup/"
        self.client.force_login(self.viewer)
        response = self.client.get(f"{base}config/")
        self.assertContains(response, "&lt;script&gt;")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertContains(response, 'data-line="1"')
        self.assertContains(response, 'data-model="RouterOS"')
        history = self.client.get(f"{base}history/")
        self.assertContains(history, "Compare revisions")
        self.assertContains(history, "Compare with previous", count=1)
        self.assertContains(history, f"{base}diff/?older={OLDER}&amp;newer={NEWER}")
        for oid, text in ((OLDER, "old\n"), (NEWER, "new <script>\n")):
            self.upstream.get(f"{BASE}/node/version/view.json?oid={oid}", json=[text])
        revision = self.client.get(f"{base}config/", {"revision": NEWER})
        self.assertContains(revision, "new &lt;script&gt;")
        self.assertContains(revision, 'data-model="RouterOS"')
        diff = self.client.get(f"{base}diff/", {"older": OLDER, "newer": NEWER})
        self.assertContains(diff, '<span class="removed">-old</span>')
        self.assertContains(diff, '<span class="added">+new &lt;script&gt;</span>')
        self.assertContains(diff, '<span class="header">', count=2)
        self.upstream.get(f"{BASE}/node/version/view.json?oid={NEWER}", json=["old\n"])
        self.assertContains(self.client.get(f"{base}diff/", {"older": OLDER, "newer": NEWER}), "No differences.")
        self.assertEqual(self.client.get(f"{base}config/", {"revision": "0" * 40}).status_code, 404)
        self.assertEqual(self.client.post(f"{base}update/").status_code, 403)
        self.assertNotContains(self.client.get(base.replace("backup/", "change/")), "Force update")

    def test_force_update_post_csrf_and_repeat_request(self):
        refresh_metadata()
        base = f"/admin/meshapi/device/{self.devices['device'].pk}/"
        backup_request = self.upstream.put(f"{BASE}/node/next/saved-router.json", json=["ok"])
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.admin_user)
        self.assertEqual(csrf_client.get(f"{base}backup/update/").status_code, 405)
        self.assertEqual(csrf_client.post(f"{base}backup/update/").status_code, 403)
        csrf_client.get(f"{base}change/")
        token = csrf_client.cookies["csrftoken"].value
        for _ in range(2):
            self.assertRedirects(
                csrf_client.post(f"{base}backup/update/", HTTP_X_CSRFTOKEN=token),
                f"{base}change/",
                fetch_redirect_response=False,
            )
        self.assertEqual(backup_request.call_count, 1)

    def test_live_identity_change_blocks_config_and_queue(self):
        refresh_metadata()
        base = f"/admin/meshapi/device/{self.devices['device'].pk}/backup/"
        self.client.get("/admin/meshapi/device/")
        self.upstream.get(f"{BASE}/node/show/saved-router.json", json={**self.nodes[0], "ip": "192.0.2.99"})
        fetch = self.upstream.get(f"{BASE}/node/fetch/saved-router.json", json=["wrong device"])
        queue = self.upstream.put(f"{BASE}/node/next/saved-router.json", json=["ok"])
        self.assertEqual(self.client.get(f"{base}config/").status_code, 404)
        self.assertEqual(self.client.post(f"{base}update/").status_code, 302)
        self.assertFalse(fetch.called)
        self.assertFalse(queue.called)

    @override_settings(OXIDIZED_CLIENT_SECRET="")
    def test_disabled_preserves_export(self):
        refresh_metadata()
        for model, device in self.devices.items():
            root = f"/admin/meshapi/{model}/"
            self.assertNotContains(self.client.get(root), "Backup status")
            self.assertContains(self.client.get(f"{root}{device.pk}/change/"), "_export-item")
            self.assertEqual(self.client.get(f"{root}{device.pk}/backup/config/").status_code, 404)
        self.assertFalse(self.upstream.called)

    def test_duplicate_after_refresh(self):
        refresh_metadata()
        device = self.devices["device"]
        Device.objects.filter(pk=self.unmatched.pk).update(ip_address=device.ip_address)
        root = "/admin/meshapi/device/"
        self.assertNotContains(self.client.get(root), "RouterOS")
        self.assertNotContains(self.client.get(f"{root}{device.pk}/change/"), "Configuration backups")
        self.assertEqual(self.client.get(f"{root}{device.pk}/backup/config/").status_code, 404)

    def test_unknown_mtime_after_success_rechecks_old_date(self):
        refresh_metadata()
        node = {
            **self.nodes[0],
            "mtime": "unknown",
            "last": {**self.nodes[0]["last"], "end": "2026-12-25 09:30:00 UTC"},
        }
        self.upstream.get(f"{BASE}/nodes.json", json=[node])
        history = self.upstream.get(
            f"{BASE}/node/version.json?node_full=saved-router",
            json=[{**self.versions()[1], "time": "2026-12-25T09:30:00Z"}],
        )
        refresh_metadata()
        backfill_change_dates()
        self.assertEqual(DeviceBackup.objects.get().last_changed.isoformat(), "2026-12-25T09:30:00+00:00")
        node["last"]["end"] = "2026-12-25 09:40:00 UTC"
        refresh_metadata()
        backfill_change_dates()
        self.assertEqual(history.call_count, 1)
        DeviceBackup.objects.update(history_attempt_at=timezone.now() - timedelta(hours=2))
        backfill_change_dates()
        self.assertEqual(history.call_count, 2)

    def test_staff_without_device_roles_cannot_read_or_queue(self):
        refresh_metadata()
        self.client.force_login(User.objects.create_user(username="staff", is_staff=True))
        requests_before = self.upstream.call_count
        for model, device in self.devices.items():
            base = f"/admin/meshapi/{model}/{device.pk}/backup/"
            for page in ("config", "history", "diff"):
                self.assertEqual(self.client.get(f"{base}{page}/").status_code, 403)
            self.assertEqual(self.client.post(base + "update/").status_code, 403)
        self.assertEqual(self.upstream.call_count, requests_before)

    def test_subtype_permissions(self):
        refresh_metadata()
        for model, device in self.devices.items():
            base = f"/admin/meshapi/{model}/{device.pk}/backup/"
            if model != "device":
                self.client.force_login(self.viewer)
                self.assertEqual(self.client.get(base + "config/").status_code, 403)
                self.assertEqual(
                    self.client.get(
                        f"/admin/meshapi/device/{device.pk}/backup/config/", {"model_name": "link"}
                    ).status_code,
                    404,
                )
            for action in ("view", "change"):
                user = User.objects.create_user(username=f"{action}_{model}", is_staff=True)
                user.user_permissions.add(
                    Permission.objects.get(content_type__app_label="meshapi", codename=f"{action}_{model}")
                )
                self.client.force_login(user)
                with (
                    patch("meshapi.util.backup_actions.configurations", return_value=["test"]) as fetch,
                    patch("meshapi.util.backup_actions.request_backup", return_value=True) as queue,
                ):
                    self.assertEqual(self.client.get(base + "config/").status_code, 200)
                    fetch.assert_called_once()
                    result = self.client.post(base + "update/")
                    self.assertEqual(result.status_code, 302 if action == "change" else 403)
                    self.assertEqual(queue.called, action == "change")

    @staticmethod
    def expire_snapshot():
        then = timezone.now() - timedelta(minutes=5)
        OxidizedSnapshot.objects.update(last_attempt_at=then, last_refreshed_at=then)


@override_settings(OXIDIZED_BASE_URL=BASE, OXIDIZED_CLIENT_SECRET="test")
class OxidizedConcurrentRefreshTest(TransactionTestCase):
    def test_other_connection_shares_refresh_lock_and_snapshot(self):
        started, finish = Event(), Event()

        def fetch_inventory():
            started.set()
            assert finish.wait(timeout=10)
            return []

        def refresh_in_worker():
            try:
                return refresh_metadata()
            finally:
                connection.close()

        with (
            patch("meshapi.util.oxidized_client.OxidizedClient.nodes", side_effect=fetch_inventory) as nodes,
            patch("meshapi.util.oxidized_client.OxidizedClient.stats", return_value={}),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            first = pool.submit(refresh_in_worker)
            try:
                self.assertTrue(started.wait(timeout=5))
                self.assertIsNone(refresh_metadata())
            finally:
                finish.set()
            self.assertEqual(first.result(timeout=5).pk, 1)
        nodes.assert_called_once()
