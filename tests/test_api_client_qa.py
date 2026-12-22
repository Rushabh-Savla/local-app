"""Isolated HTTP contract checks; no workstation server is contacted."""
import unittest
import json

import httpx

from annotator_agent.api_client import AnnotationServerClient


class ApiClientQATests(unittest.TestCase):
    def make_client(self, handler):
        client = AnnotationServerClient("http://fixture.invalid")
        client._client.close()
        client._client = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(client._client.close)
        return client

    def test_valid_login_stores_returned_token(self):
        def respond(request):
            self.assertEqual(request.url.path, "/api/v1/auth/login")
            self.assertEqual(request.method, "POST")
            self.assertEqual(json.loads(request.read()), {"username": "annotator", "password": "test-password"})
            return httpx.Response(200, json={"access_token": "fixture-token"})

        client = self.make_client(respond)
        self.assertEqual(client.login("annotator", "test-password"), "fixture-token")
        self.assertEqual(client.token, "fixture-token")

    def test_invalid_login_does_not_replace_existing_token(self):
        client = self.make_client(lambda request: httpx.Response(401, json={"detail": "invalid"}))
        client.token = "prior-token"
        with self.assertRaisesRegex(RuntimeError, "Login failed"):
            client.login("annotator", "wrong-password")
        self.assertEqual(client.token, "prior-token")

    def test_dataset_http_failure_returns_empty_list(self):
        client = self.make_client(lambda request: httpx.Response(503))
        self.assertEqual(client.get_datasets(), [])

    def test_nas_http_failure_returns_disconnected(self):
        client = self.make_client(lambda request: httpx.Response(503))
        status = client.get_nas_status()
        self.assertFalse(status["connected"])
        self.assertEqual(status["error"], "HTTP 503")
