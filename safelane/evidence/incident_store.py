import logging
from dataclasses import dataclass
from typing import List

logger = logging.getLogger('safelane.incident_memory')

@dataclass
class IncidentRecord:
    id: str
    title: str
    severity: str
    affected_files: List[str]
    timestamp: str
    summary: str

def get_mock_incidents() -> List[IncidentRecord]:
    return [
        IncidentRecord(
            id="INC-101",
            title="Payment processing failure",
            severity="critical",
            affected_files=["src/payment/processor.py"],
            timestamp="2024-01-15T10:00:00Z",
            summary="Payment processing failed due to race condition."
        ),
        IncidentRecord(
            id="INC-102",
            title="Authentication timeout",
            severity="warning",
            affected_files=["src/auth/middleware.py"],
            timestamp="2024-02-20T14:30:00Z",
            summary="Users experienced timeouts during login."
        ),
        IncidentRecord(
            id="INC-103",
            title="Cache invalidation bug",
            severity="warning",
            affected_files=["src/cache/redis_store.py", "utils.py"],
            timestamp="2024-03-05T09:15:00Z",
            summary="Stale data served due to bad invalidation logic."
        )
    ]
