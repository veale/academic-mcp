"""Pytest configuration and fixtures for academic-mcp tests."""

import pytest
from unittest.mock import AsyncMock, MagicMock

# Import the modules we're testing
import sys
from pathlib import Path

# Add src to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))


@pytest.fixture(autouse=True)
def isolated_research_jobs(monkeypatch):
    """No background outcomes or loop-bound semaphores cross test cases."""
    from academic_mcp.core import fetch_jobs
    monkeypatch.setattr(fetch_jobs, "_jobs", {})
    monkeypatch.setattr(fetch_jobs, "_progress", {})
    monkeypatch.setattr(fetch_jobs, "_semaphore", None)


@pytest.fixture(autouse=True)
def clear_field_ids_cache():
    """Clear the _field_ids cache between tests to ensure isolation."""
    from academic_mcp import zotero_sqlite
    zotero_sqlite._field_ids.clear()
    yield
    zotero_sqlite._field_ids.clear()


@pytest.fixture(autouse=True)
def offline_identity_metadata(monkeypatch):
    """Keep tests offline: no Crossref/S2 lookups for identity verification.

    Tests that exercise verification patch ``_expected_for`` themselves.
    """
    from academic_mcp.core import fetch
    monkeypatch.setattr(fetch, "_expected_for", AsyncMock(return_value={}))


@pytest.fixture(autouse=True)
def proquest_off(monkeypatch):
    """No live ProQuest calls: tests that exercise it switch it back on."""
    from academic_mcp.config import config
    monkeypatch.setattr(config, "proquest_enabled", False)


@pytest.fixture(autouse=True)
def dimensions_off(monkeypatch):
    """No live Dimensions calls: tests that exercise it set a key back."""
    from academic_mcp.config import config
    monkeypatch.setattr(config, "dimensions_api_key", "")


@pytest.fixture(autouse=True)
def offline_volume_isbns(monkeypatch):
    """A failed chapter fetch looks up its book's ISBN on Crossref; keep that
    offline. Tests of the whole-volume fallback patch it themselves."""
    from academic_mcp.core import fetch
    monkeypatch.setattr(fetch, "_volume_isbns", AsyncMock(return_value=([], {})))


@pytest.fixture
def mock_aiosqlite_connection():
    """Create a mock aiosqlite connection with proper row factory."""
    conn = AsyncMock()
    conn.row_factory = MagicMock()
    
    # Create a mock cursor
    cursor = AsyncMock()
    conn.execute = AsyncMock(return_value=cursor)
    cursor.fetchall = AsyncMock(return_value=[])
    cursor.fetchone = AsyncMock(return_value=None)
    
    return conn


@pytest.fixture
def sample_zotero_item():
    """Sample ZoteroItem for testing."""
    from academic_mcp.models import ZoteroItem, Creator
    
    return ZoteroItem(
        itemID=12345,
        key="ABCD1234",
        libraryID=1,
        libraryName="My Library",
        libraryType="user",
        itemType="journalArticle",
        title="Test Paper Title",
        DOI="10.1234/test.doi",
        url="https://example.com/paper",
        date="2024-01-01",
        abstractNote="This is a test abstract.",
        publicationTitle="Test Journal",
        creators=[
            Creator(firstName="John", lastName="Doe", creatorType="author")
        ],
        tags=["test", "sample"],
        extra="",
        dateAdded="2024-01-01T00:00:00+00:00",
        dateModified="2024-01-01T00:00:00+00:00",
    )


@pytest.fixture
def sample_pdf_bytes():
    """Sample PDF bytes for testing."""
    # Minimal valid PDF header + small content
    return b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n"


@pytest.fixture
def sample_pdf_base64():
    """Sample base64-encoded PDF for testing."""
    import base64
    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n"
    return base64.b64encode(pdf_bytes).decode("ascii")


@pytest.fixture(autouse=True)
def inline_pdf_workers(monkeypatch):
    """Keep extractor mocks local; dedicated tests exercise the real pool."""
    from academic_mcp import pdf_work
    async def extract(source,markdown,pages=None):
        return pdf_work._extract(source,markdown,pages)
    monkeypatch.setattr(pdf_work,'extract',extract)


@pytest.fixture(autouse=True)
def isolated_ledger(tmp_path, monkeypatch):
    """Each test gets its own research-ledger database."""
    from academic_mcp import ledger
    monkeypatch.setenv("LEDGER_DB_PATH", str(tmp_path / "ledger.sqlite3"))
    ledger.reset_store_for_tests(None)
    yield
    ledger.reset_store_for_tests(None)
