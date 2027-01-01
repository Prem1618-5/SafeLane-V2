import pytest
from safelane.contracts import AnalysisRequest, RepoContext, EvidenceResult
from safelane.evidence import incident_memory

@pytest.fixture
def base_request():
    return AnalysisRequest(
        pr_number=1,
        repository="test/repo",
        changed_files=["src/payment/processor.py"],
        diff="test diff",
        received_at="2024-01-01T00:00:00Z",
        head_sha="abcdef",
        skip_autofix=False
    )

@pytest.fixture
def repo_context_mock():
    return RepoContext(
        registration_id="reg1",
        owner="testowner",
        repo="testrepo",
        gh_token="token",
    )

@pytest.fixture(autouse=True)
def demo_incidents(monkeypatch):
    monkeypatch.setenv("INCIDENT_MEMORY_MOCK", "true")

@pytest.mark.unit
async def test_no_history_says_so(base_request, monkeypatch):
    monkeypatch.delenv("INCIDENT_MEMORY_MOCK")
    result = await incident_memory.run(base_request)
    assert result.status == "pass"
    assert "No incident history" in result.findings[0]

@pytest.mark.unit
async def test_with_mock_incidents_critical(base_request, repo_context_mock):
    result = await incident_memory.run(base_request, repo_context_mock)
    assert result.status == "critical"
    assert result.risk_score_modifier in range(50, 71)
    assert len(result.findings) == 1
    assert "INC-101" in result.findings[0]

@pytest.mark.unit
async def test_with_mock_incidents_warning(repo_context_mock):
    request = AnalysisRequest(
        pr_number=2,
        repository="test/repo",
        changed_files=["src/auth/middleware.py"],
        diff="test diff",
        received_at="2024-01-01T00:00:00Z",
        head_sha="abcdef",
        skip_autofix=False
    )
    result = await incident_memory.run(request, repo_context_mock)
    assert result.status == "warning"
    assert result.risk_score_modifier in range(25, 41)
    assert len(result.findings) == 1
    assert "INC-102" in result.findings[0]

@pytest.mark.unit
async def test_unrelated_filename(repo_context_mock):
    request = AnalysisRequest(
        pr_number=3,
        repository="test/repo",
        changed_files=["src/ui/button.tsx"],
        diff="test diff",
        received_at="2024-01-01T00:00:00Z",
        head_sha="abcdef",
        skip_autofix=False
    )
    result = await incident_memory.run(request, repo_context_mock)
    assert result.status == "pass"
    assert result.risk_score_modifier == 0
    assert len(result.findings) == 0
