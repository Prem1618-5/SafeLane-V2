import logging
import os
from pathlib import Path

from safelane.contracts import AnalysisRequest, RepoContext, EvidenceResult
from safelane.evidence.incident_store import get_mock_incidents

logger = logging.getLogger('safelane.incident_memory')


def _match_incident_to_files(changed_files: list[str], mock_incidents: list) -> list:
    matched = []
    seen = set()
    for incident in mock_incidents:
        for f in changed_files:
            p = Path(f)
            basename = p.name
            stem = p.stem

            for af in incident.affected_files:
                af_p = Path(af)
                if f == af or basename == af_p.name or stem == af_p.stem:
                    if incident.id not in seen:
                        seen.add(incident.id)
                        matched.append(incident)
    matched.sort(key=lambda x: x.timestamp, reverse=True)
    return matched


async def run(request: AnalysisRequest, repo_context: RepoContext | None = None) -> EvidenceResult:
    """Say when a change touches code where this repository already fixed a bug.

    This is a hint for the reviewer. Whether such a bug is back is decided by replaying the tests
    that proved the fixes (safelane/core/memory.py), not here.
    """
    if os.environ.get("INCIDENT_MEMORY_MOCK") != "true":
        changed = set(request.changed_files)
        touched = {}
        for number, title, files in repo_context.fixes if repo_context else []:
            shared = sorted(changed.intersection(files))
            if shared:
                touched[number] = f"Changes {shared[0]}, where PR #{number} fixed: {title}"
        return EvidenceResult(
            module="incident_memory",
            status="warning" if touched else "pass",
            risk_score_modifier=10 if touched else 0,
            findings=[touched[n] for n in sorted(touched, reverse=True)[:5]] or ["No remembered fix in the files this changes."],
            recommended_action="Check that the earlier fixes still hold." if touched else "",
        )
    incidents = _match_incident_to_files(request.changed_files, get_mock_incidents())

    if not incidents:
        return EvidenceResult(
            module="incident_memory",
            status="pass",
            risk_score_modifier=0,
            findings=[],
            recommended_action="",
        )

    findings = []
    has_critical = False

    for inc in incidents:
        if inc.severity == "critical":
            has_critical = True
        findings.append(f"PREVIOUS_INCIDENT_{inc.id} ({inc.severity}): {inc.title} — {inc.summary}")

    if len(incidents) >= 3 or has_critical:
        status = "critical"
        risk_score_modifier = 60
    else:
        status = "warning"
        risk_score_modifier = 30

    return EvidenceResult(
        module="incident_memory",
        status=status,
        risk_score_modifier=risk_score_modifier,
        findings=findings,
        recommended_action="Review related incidents carefully before approving.",
    )
