"""Video run states shared by admission, quota accounting and CLI waits."""

VIDEO_INFLIGHT_STATUSES = ("submitting", "queued", "running", "downloading")
VIDEO_RECOVERY_STATUSES = ("unknown_submit", "download_failed")
VIDEO_FINISHED_STATUSES = ("succeeded", "failed", "cancelled", "superseded")
VIDEO_WAIT_STOP_STATUSES = frozenset((*VIDEO_FINISHED_STATUSES, *VIDEO_RECOVERY_STATUSES))
