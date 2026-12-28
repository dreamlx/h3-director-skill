"""Video run states shared by admission, quota accounting and CLI waits."""

from collections.abc import Iterable, Mapping
from typing import Any


VIDEO_INFLIGHT_STATUSES = ("submitting", "queued", "running", "downloading")
VIDEO_RECOVERY_STATUSES = ("unknown_submit", "download_failed")
VIDEO_DELETE_BLOCKING_STATUSES = (*VIDEO_INFLIGHT_STATUSES, *VIDEO_RECOVERY_STATUSES)
VIDEO_FINISHED_STATUSES = ("succeeded", "failed", "cancelled", "superseded")
VIDEO_WAIT_STOP_STATUSES = frozenset((*VIDEO_FINISHED_STATUSES, *VIDEO_RECOVERY_STATUSES))


def effective_video_status(run: Mapping[str, Any]) -> str:
    """Recognize historical failed downloads that still have a completed upstream task."""
    status = str(run["status"])
    if status == "failed" and run.get("task_id") and run.get("upstream_url"):
        return "download_failed"
    return status


def compute_shot_video_affordances(
    runs: Iterable[Mapping[str, Any]], *, active_run_id: str | None = None
) -> dict[str, Any]:
    """Project the state permissions for one shot; callers still enforce transaction guards.

    Selecting a run via active_run_id does not affect the eligibility of other runs in the shot.
    """
    ordered_runs = sorted(runs, key=lambda run: (run["created_at"], run["id"]))
    inflight = []
    latest_unknown = None
    unknown_has_task = False
    downloads = []
    succeeded = []
    for run in ordered_runs:
        status = effective_video_status(run)
        if status in VIDEO_INFLIGHT_STATUSES:
            inflight.append(run)
        elif status == "unknown_submit":
            latest_unknown = run
            unknown_has_task = unknown_has_task or bool(run.get("task_id"))
        elif status == "download_failed":
            downloads.append(run)
        elif status == "succeeded":
            succeeded.append(run)

    if downloads:
        blocker = {"code": "video_download_pending", "run_id": downloads[0]["id"]}
    elif inflight:
        blocker = {"code": "shot_run_inflight", "run_id": inflight[0]["id"]}
    elif latest_unknown is not None:
        blocker = {"code": "unknown_submit", "run_id": latest_unknown["id"]}
    else:
        blocker = None

    return {
        "allowed_actions": {
            "generate": blocker is None,
            "force_retry": (
                not inflight and not downloads and latest_unknown is not None
                and (not succeeded or succeeded[-1]["created_at"] < latest_unknown["created_at"])
            ),
            "resume": (
                bool(inflight[0].get("task_id")) if len(inflight) == 1 else
                not inflight and unknown_has_task
            ),
            "retry_download": not inflight and any(run.get("task_id") for run in downloads),
            "delete": blocker is None,
            "abandon_recovery": bool(downloads),
        },
        "blocking_reason": blocker,
    }
