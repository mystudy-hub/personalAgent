"""Read metadata for administrator-registered repositories on github.com."""

import asyncio
import re

import httpx


class MetadataUnavailable(Exception):
    pass


class GitHubMetadata:
    def __init__(self, repositories, token="", *, transport=None):
        if not isinstance(repositories, dict):
            raise ValueError("PA_GITHUB_REPOSITORIES must map project IDs to owner/repo")
        for slug in repositories.values():
            if (not isinstance(slug, str) or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", slug)
                    or slug.split("/")[1] in {".", ".."}):
                raise ValueError("Invalid registered GitHub repository")
        self.repositories = dict(repositories)
        headers = {"Accept": "application/vnd.github+json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.client = httpx.AsyncClient(base_url="https://api.github.com", headers=headers,
                                       follow_redirects=False, transport=transport)

    async def close(self):
        await self.client.aclose()

    async def metadata(self, project_id):
        slug = self.repositories[project_id]
        try:
            async with asyncio.timeout(10):
                response = await self.client.get(f"/repos/{slug}")
                response.raise_for_status()
                data = response.json()
                if data["full_name"].casefold() != slug.casefold():
                    raise MetadataUnavailable("GitHub returned a different repository")
                return {key: data[key] for key in ("id", "full_name", "private", "default_branch", "archived")}
        except (TimeoutError, httpx.HTTPError, KeyError, TypeError, AttributeError, ValueError):
            raise MetadataUnavailable("GitHub repository metadata unavailable") from None
