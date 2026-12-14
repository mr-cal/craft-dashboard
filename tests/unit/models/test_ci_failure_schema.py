"""CI name columns must accept unbounded external values."""

from craft_dashboard.models.ci_failure import CIJobFailure, CIWorkflowRun
from sqlalchemy import Text


def test_workflow_and_job_names_are_unbounded_text() -> None:
    """GitHub workflow and job names are external input without a length cap.

    Dependabot "Graph Update" workflow names embed the full list of touched
    paths and exceed varchar(255). SQLite ignores VARCHAR lengths, so the
    column type declaration is the actual guard.
    """
    for column in (
        CIWorkflowRun.__table__.c.workflow_name,
        CIJobFailure.__table__.c.job_name,
    ):
        assert isinstance(column.type, Text)
        assert column.type.length is None
