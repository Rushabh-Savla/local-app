import unittest

import httpx

from annotator_agent.api_client import AnnotationServerClient, SessionAuthenticationError


class SessionAuthenticationTests(unittest.TestCase):
    def make_client(self, respond):
        client = AnnotationServerClient("http://annotation.test", token="expired")
        client._client.close()
        client._client = httpx.Client(transport=httpx.MockTransport(respond))
        self.addCleanup(client._client.close)
        return client

    def test_manifest_401_pauses_sync_until_sign_in(self):
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.path.endswith("/nas/status"):
                return httpx.Response(200, json={"connected": True})
            if request.url.path.endswith("/auth/login"):
                return httpx.Response(200, json={"access_token": "renewed"})
            if request.headers.get("Authorization") == "Bearer renewed":
                if request.url.path.endswith("/annotation-activity/sync"):
                    return httpx.Response(200, json={"accepted": ["pending-event"]})
                return httpx.Response(200, json={"assignment_id": 54})
            return httpx.Response(401)

        client = self.make_client(respond)
        with self.assertRaises(SessionAuthenticationError):
            client.get_assignment_manifest(54)
        self.assertTrue(client.requires_login)
        self.assertEqual(client.token, "expired")

        with self.assertRaises(SessionAuthenticationError):
            client.get_assignment_manifest(54)
        with self.assertRaises(SessionAuthenticationError):
            client.get_my_assignments()
        with self.assertRaises(SessionAuthenticationError):
            client.sync_annotation_activity([], base_url=client.base_url, token=client.token)
        self.assertEqual(len(requests), 1)

        self.assertEqual(client.get_nas_status(), {"connected": True})
        self.assertTrue(client.requires_login)
        client.login("annotator", "password")
        self.assertFalse(client.requires_login)
        self.assertEqual(client.get_assignment_manifest(54), {"assignment_id": 54})
        receipt = client.sync_annotation_activity(
            [{"event_id": "pending-event"}], base_url=client.base_url, token=client.token,
        )
        self.assertEqual(receipt, {"accepted": ["pending-event"]})

    def test_only_401_pauses_current_session(self):
        responses = iter([403, 503, 401, 200])
        client = self.make_client(lambda request: httpx.Response(next(responses), json={}))
        for status in (403, 503):
            with self.subTest(status=status):
                with self.assertRaises(RuntimeError) as error:
                    client.get_assignment_manifest(54)
                self.assertNotIsInstance(error.exception, SessionAuthenticationError)
                self.assertFalse(client.requires_login)

        with self.assertRaises(SessionAuthenticationError):
            client.sync_annotation_activity([], base_url=client.base_url, token="previous-session")
        self.assertFalse(client.requires_login)
        self.assertEqual(client.get_assignment_manifest(54), {})
