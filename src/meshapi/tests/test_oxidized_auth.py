from unittest.mock import patch
from urllib.parse import parse_qs

import requests_mock
from django.test import SimpleTestCase, override_settings

from meshapi.util import oxidized_client as client

BASE = "https://oxidized.example"


@override_settings(OXIDIZED_BASE_URL=BASE, OXIDIZED_CLIENT_SECRET="fake+&=")
class OxidizedAuthTest(SimpleTestCase):
    def setUp(self):
        self.http = self.enterContext(requests_mock.Mocker())
        self.enterContext(patch.object(client, "_credentials", client.ClientCredentials()))
        self.nodes = self.http.get(BASE + "/nodes.json", json=[])

    def test_exchange_reuse_and_refresh(self):
        endpoint = self.http.post(
            client.TOKEN_URL,
            [{"json": {"access_token": token, "expires_in": 300, "token_type": "Bearer"}} for token in ("one", "two")],
        )
        with patch.object(client, "monotonic", side_effect=[0, 100, 271]):
            for token in ("one", "one", "two"):
                with client.OxidizedClient() as api:
                    self.assertEqual(api.nodes(), [])
                self.assertEqual(self.nodes.last_request.headers["Authorization"], f"Bearer {token}")
        self.assertEqual(endpoint.call_count, 2)
        self.assertNotIn("Authorization", endpoint.last_request.headers)
        self.assertEqual(
            parse_qs(endpoint.last_request.text),
            {"grant_type": ["client_credentials"], "client_id": ["meshdb"], "client_secret": ["fake+&="]},
        )

    def test_failed_exchange_stops_request(self):
        self.http.post(
            client.TOKEN_URL,
            [
                {"status_code": 307, "headers": {"Location": "https://example.org"}},
                {"status_code": 401, "text": "private details"},
                {"json": {"token_type": "Bearer", "access_token": "bad", "expires_in": 0}},
            ],
        )
        with client.OxidizedClient() as api:
            for _ in range(3):
                with self.assertRaises(client.OxidizedError) as error:
                    api.nodes()
                self.assertNotIn("private details", str(error.exception))
        self.assertFalse(self.nodes.called)

    @override_settings(OXIDIZED_CLIENT_SECRET="")
    def test_missing_secret(self):
        with client.OxidizedClient() as api, self.assertRaises(client.OxidizedError):
            api.nodes()
        self.assertFalse(self.http.called)
