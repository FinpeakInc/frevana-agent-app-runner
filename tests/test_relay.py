import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler

from test_credits import credentials, serve

from frevana_runner.auth import RESOURCE_PATH
from frevana_runner.relay import forwarding


class RelayTests(unittest.TestCase):
    def assert_forwarded(self, base, target, expected):
        request = urllib.request.Request(
            base + target, headers={"Authorization": "Bearer local"}
        )
        with self.subTest(target=target), urllib.request.urlopen(request) as response:
            self.assertEqual(response.read().decode(), expected)

    def test_resource_prefix_matches_only_the_first_complete_path_segment(self):
        class Api(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(self.path.encode())

        query = "?next=/agent-app-external-run/x&key=a%2Fb&key=+&blank="
        with serve(Api) as api:
            creds = credentials(api=api)
            for prefix in (RESOURCE_PATH, "/other-resource", ""):
                creds.business_api = api + prefix
                with forwarding(creds, "grant-a", "local") as base:
                    for path in ("/socialcrawl/tasks", "/openrouter/v1/videos" + query):
                        self.assert_forwarded(base, path, prefix + path)
                        self.assert_forwarded(base, prefix + path, prefix + path)
                    if prefix:
                        self.assert_forwarded(base, prefix, prefix)
                        self.assert_forwarded(base, prefix + query, prefix + query)
                        for path in (prefix + "-extra/jobs", "/jobs" + prefix + "/x"):
                            self.assert_forwarded(base, path, prefix + path)

    def test_local_auth_and_permissions_apply_to_both_path_forms(self):
        creds = credentials(api="http://127.0.0.1:1")
        with forwarding(
            creds, "grant-a", "local", allow_request=lambda _, path: path != "/denied"
        ) as base:
            for prefix in ("", RESOURCE_PATH):
                for path, headers in (
                    ("/allowed", {}),
                    ("/allowed", {"Authorization": "Bearer private-token"}),
                    ("/allowed", {"Authorization": "Bearer local", "Host": "wrong"}),
                    ("/denied", {"Authorization": "Bearer local"}),
                ):
                    request = urllib.request.Request(
                        base + prefix + path, headers=headers
                    )
                    with self.assertRaises(urllib.error.HTTPError) as denied:
                        urllib.request.urlopen(request)
                    self.assertEqual(denied.exception.code, 403)
        creds.token.assert_not_called()
