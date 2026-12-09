"""Test sur une vraie PR dask/dask. Exclu par défaut : `pytest -m network`."""

import pytest

from reviewer.fetch import GitHubClient, fetch_pull_request

DASK_PR = "https://github.com/dask/dask/pull/12800"


@pytest.mark.network
async def test_vraie_pr_dask() -> None:
    async with GitHubClient() as client:
        pr = await fetch_pull_request(client, DASK_PR)
    assert pr.info.title
    assert pr.files, "la PR doit contenir au moins un fichier relu"
    assert all(c.patch.startswith("@@") for c in pr.chunks)
