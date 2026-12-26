"""
An upload takes `space` once and as text, and the single upload one `file`.

Otherwise the last value won, or an empty file part counted as no value, and
the memory went into another space than the caller named, or a file was
dropped, without a word.
"""

from __future__ import annotations

import re

import pytest

from memory_vault.api.routers import ingest as ingest_router
from tests.test_refused_input import (
    FILE,
    FILES,
    ROUTES,
    _chunks,
    _clean_answer,
    _space,
    _space_names,
    _upload,
)

WRONG_SPACES = {
    "two names": [_space("default"), _space("new-space-a")],
    "an empty one, then a name": [_space(""), _space("new-space-a")],
    "the same name twice": [_space("new-space-a"), _space("new-space-a")],
    "an empty file part": [("space", "", b"")],
    "a file part with a name": [("space", "space.txt", b"new-space-a")],
    "a name, then a file part": [_space("new-space-a"), ("space", "", b"")],
}


async def _refused_and_nothing_left(client, auth_headers, monkeypatch, tmp_path, path, fields):
    monkeypatch.setattr(ingest_router.tempfile, "tempdir", str(tmp_path))
    spaces, chunks = await _space_names(), await _chunks()

    r = await _upload(client, auth_headers, fields, path)

    _clean_answer(r, 400)
    assert await _space_names() == spaces
    assert await _chunks() == chunks
    assert list(tmp_path.iterdir()) == []
    return r


@pytest.mark.parametrize(("path", "file"), ROUTES)
@pytest.mark.parametrize("fields", WRONG_SPACES.values(), ids=WRONG_SPACES.keys())
async def test_a_space_sent_oddly(client, auth_headers, monkeypatch, tmp_path, path, file, fields):
    await _refused_and_nothing_left(
        client, auth_headers, monkeypatch, tmp_path, path, [file, *fields]
    )


async def test_two_files_on_the_single_upload(client, auth_headers, monkeypatch, tmp_path):
    second = ("file", "second.md", b"Another note.")

    r = await _refused_and_nothing_left(
        client, auth_headers, monkeypatch, tmp_path, "/api/ingest/file", [FILE, second]
    )

    assert "/api/ingest/files" in r.json()["detail"]


async def test_following_the_two_files_message_stores_both(
    client, auth_headers, monkeypatch, tmp_path
):
    contents = {"first.md": b"The first note.", "second.md": b"Another note."}
    two = [("file", name, content) for name, content in contents.items()]
    refused = await _refused_and_nothing_left(
        client, auth_headers, monkeypatch, tmp_path, "/api/ingest/file", two
    )
    told = re.search(r"as `(\w+)` to (/api/[\w/]+)", refused.json()["detail"])
    assert told, refused.json()["detail"]
    field, path = told.groups()

    r = await _upload(client, auth_headers, [(field, n, c) for n, c in contents.items()], path)

    assert r.status_code == 200, r.text
    assert r.json()["files_succeeded"] == 2


async def test_two_file_fields_on_the_batch_upload(client, auth_headers, monkeypatch, tmp_path):
    second = ("file", "second.md", b"Another note.")

    r = await _refused_and_nothing_left(
        client, auth_headers, monkeypatch, tmp_path, "/api/ingest/files", [FILE, second]
    )

    assert "as `files` to /api/ingest/files" in r.json()["detail"]


async def test_the_batch_still_takes_many_files(client, auth_headers):
    second = ("files", "second.md", b"Another note.")

    r = await _upload(client, auth_headers, [FILES, second], "/api/ingest/files")

    assert r.status_code == 200
    assert r.json()["files_succeeded"] == 2
