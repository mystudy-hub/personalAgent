"""Evidence supplied by simulated reviewers in workflow tests."""

from core.worker_protocol import review_contract


def passing_checks(task_or_request):
    if task_or_request.get("candidate_id") == "external-review-synthetic":
        return []
    contract = task_or_request if "requirements" in task_or_request else review_contract(task_or_request)
    return [{"id": item["id"], "status": "pass", "evidence": "Fixture diff and regression verified"}
            for item in contract["requirements"]]
