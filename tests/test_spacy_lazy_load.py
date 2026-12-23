"""spaCy loads on first use, once, and never at import."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time

import pytest
import spacy

from memory_vault.extraction import spacy_extractor


@pytest.fixture
def unloaded(monkeypatch):
    """The extractor as it is right after import."""
    monkeypatch.setattr(spacy_extractor, "_nlp", None)
    monkeypatch.setattr(spacy_extractor, "_load_attempted", False)


def test_importing_the_mcp_server_does_not_load_the_pipeline():
    """The stdio server cannot answer `initialize` until its imports finish.

    Runs in a fresh interpreter, because the pipeline is already loaded in
    this one by the time other tests have run.
    """
    code = (
        "import sys\n"
        "import memory_vault.mcp.server\n"
        "from memory_vault.extraction import spacy_extractor as m\n"
        "assert m._nlp is None and not m._load_attempted, 'pipeline loaded at import'\n"
        "assert 'spacy' not in sys.modules, 'spaCy imported at startup'\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=300
    )
    assert result.returncode == 0, result.stderr


def test_empty_text_does_not_load_the_pipeline(unloaded):
    assert spacy_extractor.extract_entities("") == []
    assert not spacy_extractor._load_attempted


def test_concurrent_first_use_loads_one_pipeline(unloaded, monkeypatch):
    loads: list[str] = []
    pipeline = object()

    def slow_load(name):
        loads.append(name)
        time.sleep(0.2)  # Hold the load open so every thread arrives during it.
        return pipeline

    monkeypatch.setattr(spacy, "load", slow_load)

    threads = 6
    start = threading.Barrier(threads)
    got: list[object] = []

    def worker() -> None:
        start.wait(timeout=60)
        got.append(spacy_extractor._get_nlp())

    workers = [threading.Thread(target=worker) for _ in range(threads)]
    for t in workers:
        t.start()
    for t in workers:
        t.join(timeout=60)

    assert loads == [spacy_extractor.SPACY_MODEL]
    assert len(got) == threads
    assert all(p is pipeline for p in got), "a caller got None while the load was running"


@pytest.mark.parametrize(
    "error",
    [OSError("[E050] Can't find model"), ValueError("[E002] Can't find factory")],
    ids=["missing", "damaged"],
)
def test_a_failed_load_is_logged_once_and_not_repeated(unloaded, monkeypatch, caplog, error):
    loads: list[str] = []

    def broken(name):
        loads.append(name)
        raise error

    monkeypatch.setattr(spacy, "load", broken)

    with caplog.at_level(logging.WARNING, logger=spacy_extractor.logger.name):
        assert spacy_extractor.extract_entities("Alice met Bob.") == []
        assert spacy_extractor.extract_entities("Alice met Bob again.") == []

    assert len(loads) == 1
    assert len([r for r in caplog.records if "extraction disabled" in r.getMessage()]) == 1


def test_missing_spacy_disables_extraction(unloaded, monkeypatch):
    monkeypatch.setitem(sys.modules, "spacy", None)  # Makes `import spacy` raise ImportError.
    assert spacy_extractor.extract_entities("Alice met Bob.") == []
