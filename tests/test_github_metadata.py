import unittest

import httpx

from core.github_metadata import GitHubMetadata, MetadataUnavailable


class GitHubMetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_registered_repository_requested_and_redirect_refused(self):
        requests = []
        metadata = {"id": 42, "full_name": "Example/Repo", "private": True,
                    "archived": False, "default_branch": "main"}

        def handle(request):
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(200, json=metadata | {"permissions": {"push": True}})
            return httpx.Response(302, headers={"Location": "https://elsewhere.invalid"})

        gateway = GitHubMetadata({"project": "example/repo"}, "fixture",
                                 transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(gateway.close)
        with self.assertRaises(KeyError):
            await gateway.metadata("unknown")
        self.assertEqual(await gateway.metadata("project"), metadata)
        with self.assertRaises(MetadataUnavailable):
            await gateway.metadata("project")
        self.assertEqual(len(requests), 2)
        for request in requests:
            self.assertEqual(str(request.url), "https://api.github.com/repos/example/repo")
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.headers["Authorization"], "Bearer fixture")
