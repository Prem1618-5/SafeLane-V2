import pytest
from safelane.contracts import AnalysisRequest, RepoContext
from safelane.evidence.verification_readiness import run


@pytest.fixture
def repo_context():
    return RepoContext(owner="test", repo="testrepo", paths=set())


@pytest.mark.unit
async def test_all_files_have_tests(repo_context):
    req = AnalysisRequest(
        pr_number=1,
        repository="test/testrepo",
        changed_files=["src/app.py"],
        diff="""--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-a\n+b"""
    )
    
    repo_context.paths = {"src/app.py", "tests/test_app.py"}
    result = await run(req, repo_context)
        
    assert result.status == "pass"
    assert result.risk_score_modifier == 0
    assert not result.findings


@pytest.mark.unit
async def test_missing_test_for_changed_file(repo_context):
    req = AnalysisRequest(
        pr_number=1,
        repository="test/testrepo",
        changed_files=["src/app.py"],
        diff="""--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-a\n+b"""
    )
    
    result = await run(req, repo_context)
        
    assert result.status == "warning"
    assert result.risk_score_modifier == 30
    assert "Missing test for src/app.py" in result.findings


@pytest.mark.unit
async def test_multiple_missing_tests(repo_context):
    req = AnalysisRequest(
        pr_number=1,
        repository="test/testrepo",
        changed_files=["src/app.py", "src/utils.py", "src/helpers.py"],
        diff="fake diff"
    )
    
    result = await run(req, repo_context)
        
    assert result.status == "critical"
    assert result.risk_score_modifier == 60
    assert len(result.findings) == 3


@pytest.mark.unit
async def test_deleted_test_file_detected(repo_context):
    req = AnalysisRequest(
        pr_number=1,
        repository="test/testrepo",
        changed_files=["tests/test_app.py"],
        diff="""--- a/tests/test_app.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-def test_x(): pass"""
    )
    
    result = await run(req, repo_context)
        
    assert result.status == "critical"
    assert result.risk_score_modifier == 60
    assert "Deleted test file detected: tests/test_app.py" in result.findings


@pytest.mark.unit
async def test_missing_file_list():
    req = AnalysisRequest(pr_number=1, repository="test/testrepo", changed_files=["src/app.py"])
    context = RepoContext(owner="test", repo="testrepo", paths=None)
    
    result = await run(req, context)
        
    assert result.status == "warning"
    assert result.risk_score_modifier == 25
    assert "file list is missing" in result.findings[0]
    assert result.analysed is False


@pytest.mark.unit
async def test_non_python_files_skipped(repo_context):
    req = AnalysisRequest(
        pr_number=1,
        repository="test/testrepo",
        changed_files=["README.md", "data.json"],
        diff=""
    )
    
    result = await run(req, repo_context)
        
    assert result.status == "pass"
    assert result.risk_score_modifier == 0
    assert not result.findings
