"""Hardened HTTP client for ai4all-studio (no plaintext CLI key, origin-pinned auth, verified downloads)."""
from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import httpx

from .media_tools import probe_media

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ALLOWED_MEDIA_PREFIXES = ("/api/media/", "/api/exports/")
_ALLOWED_INTENT_RATIOS = ("9:16", "16:9", "21:9", "1:1")
_CTRL_KEEP_NL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]")


def compute_brief_source_digest(raw_story: str) -> str:
    """Match backend compute_brief_source_digest: SHA-256 hex[:16] of sanitize_text(raw_story).strip()."""
    normalized = (raw_story or "").replace("\r\n", "\n").replace("\r", "\n")
    normalized = _CTRL_KEEP_NL_RE.sub("", normalized).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def redact_secret(text: str, secret: str | None) -> str:
    if not secret or not text:
        return text
    return text.replace(secret, "[REDACTED]")


class StudioClientError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        uncertain_submit: bool = False,
        code: str | None = None,
        context: dict[str, Any] | None = None,
        transport_status: int | None = None,
        error_status: int | None = None,
    ) -> None:
        super().__init__(message)
        # Keep the legacy effective status while exposing which layer produced it.
        self.status_code = status_code
        self.transport_status = transport_status if transport_status is not None else status_code
        self.error_status = error_status
        self.uncertain_submit = uncertain_submit
        self.code = code
        self.context = dict(context) if context is not None else {}

    @property
    def is_transient_read_failure(self) -> bool:
        if self.transport_status is not None:
            return self.transport_status in (502, 503, 504)
        cause = self.__cause__
        return isinstance(cause, httpx.TransportError) and not isinstance(
            cause, (httpx.LocalProtocolError, httpx.UnsupportedProtocol)
        )


def _parse_error_envelope(
    resp: httpx.Response,
    api_key: str | None,
) -> tuple[str, str | None, dict[str, Any]]:
    code: str | None = None
    context: dict[str, Any] = {}
    try:
        data = resp.json()
    except ValueError:
        return redact_secret(resp.text[:300], api_key), code, context

    raw_detail = data.get("detail") if isinstance(data, dict) else data
    if isinstance(raw_detail, dict) and ("code" in raw_detail or "message" in raw_detail):
        raw_code = raw_detail.get("code")
        code = (raw_code.strip() or None) if isinstance(raw_code, str) else None
        raw_ctx = raw_detail.get("context")
        if isinstance(raw_ctx, dict):
            context = raw_ctx
        message = raw_detail.get("message")
        parts = [f"[{code}]"] if code else []
        if isinstance(message, str) and message.strip():
            parts.append(message)
        detail_text = " ".join(parts) or "Unknown API error"
    else:
        detail_text = str(raw_detail or data)
    return redact_secret(detail_text, api_key), code, context


class StudioClient:
    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        *,
        allow_insecure_http: bool = False,
        timeout: float = 60.0,
    ) -> None:
        cleaned = (base_url or "").strip().rstrip("/")
        parsed = urlsplit(cleaned)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise StudioClientError(f"Invalid STUDIO_BASE_URL: {cleaned!r}")
        host = (parsed.hostname or "").lower()
        if parsed.scheme == "http" and host not in _LOCAL_HOSTS and not allow_insecure_http:
            raise StudioClientError(
                f"Refusing plain HTTP for non-localhost URL ({cleaned}). Use https:// or pass --allow-insecure-http."
            )
        self.base_url = cleaned
        self._origin = (parsed.scheme, parsed.netloc.lower())
        self._api_key = (api_key or "").strip() or None
        self._timeout = timeout
        self._client = httpx.Client(follow_redirects=False, timeout=timeout)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "StudioClient":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _headers(self, *, require_auth: bool = False) -> dict[str, str]:
        if require_auth and not self._api_key:
            raise StudioClientError(
                "STUDIO_API_KEY environment variable is required for authenticated commands."
            )
        if self._api_key:
            return {"X-API-Key": self._api_key}
        return {}

    def _check_same_origin(self, url: str) -> None:
        parsed = urlsplit(url)
        if (parsed.scheme, parsed.netloc.lower()) != self._origin:
            raise StudioClientError("Refusing to send credentials to a different origin.")

    @staticmethod
    def _seg(raw: str, label: str = "id") -> str:
        val = str(raw or "").strip()
        if not val or val in (".", "..") or "/" in val or "\\" in val or "?" in val or "#" in val:
            raise StudioClientError(f"Invalid {label} path segment: {raw!r}")
        return quote(val, safe="")

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        require_auth: bool = True,
        timeout: float | None = None,
        mark_submit_uncertain: bool = False,
    ) -> Any:
        url = urljoin(self.base_url + "/", path.lstrip("/"))
        self._check_same_origin(url)
        headers = self._headers(require_auth=require_auth)
        try:
            resp = self._client.request(
                method,
                url,
                headers=headers,
                json=json_body,
                timeout=timeout or self._timeout,
            )
        except httpx.TimeoutException as exc:
            msg = redact_secret(f"Request timed out ({method} {path}): {exc}", self._api_key)
            raise StudioClientError(msg, uncertain_submit=mark_submit_uncertain) from exc
        except httpx.HTTPError as exc:
            hint = ""
            if isinstance(exc, httpx.ConnectError) and self._origin[1].startswith(("127.0.0.1", "localhost", "[::1]")):
                hint = (
                    " Hint: local Studio server is not running; "
                    "pass --base-url https://studio.ai4all.me or export STUDIO_BASE_URL=https://studio.ai4all.me."
                )
            msg = redact_secret(f"Network error ({method} {path}): {exc}{hint}", self._api_key)
            raise StudioClientError(msg, uncertain_submit=mark_submit_uncertain) from exc

        if 300 <= resp.status_code < 400:
            raise StudioClientError(
                f"Unexpected redirect (HTTP {resp.status_code}) on {path}; redirects are disabled to protect credentials.",
                status_code=resp.status_code,
                uncertain_submit=mark_submit_uncertain,
            )

        if resp.status_code >= 400:
            detail, err_code, err_ctx = _parse_error_envelope(resp, self._api_key)
            uncertain = mark_submit_uncertain and resp.status_code in (502, 503, 504, 520, 521, 522, 523, 524)
            raise StudioClientError(
                f"HTTP {resp.status_code} on {method} {path}: {detail}",
                status_code=resp.status_code,
                uncertain_submit=uncertain,
                code=err_code,
                context=err_ctx,
            )

        try:
            return resp.json()
        except ValueError as exc:
            raise StudioClientError(
                f"Invalid JSON response from {method} {path}",
                uncertain_submit=mark_submit_uncertain,
                transport_status=resp.status_code,
            ) from exc

    def download_studio_media(
        self,
        media_url: str,
        dest_path: Path,
        *,
        verify_video: bool = True,
    ) -> Path:
        """Download strictly from /api/media/* or /api/exports/* on the configured origin; atomic publish."""
        if not media_url:
            raise StudioClientError("Empty media URL.")
        if media_url.startswith("/"):
            if not media_url.startswith(_ALLOWED_MEDIA_PREFIXES):
                raise StudioClientError(f"Disallowed media path prefix: {media_url}")
            url = urljoin(self.base_url + "/", media_url.lstrip("/"))
        else:
            parsed = urlsplit(media_url)
            if (parsed.scheme, parsed.netloc.lower()) != self._origin:
                raise StudioClientError("Refusing to download media from a different origin.")
            if not parsed.path.startswith(_ALLOWED_MEDIA_PREFIXES):
                raise StudioClientError(f"Disallowed media path prefix: {parsed.path}")
            url = media_url

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.parent / f".{dest_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.part"
        try:
            with self._client.stream(
                "GET", url, headers=self._headers(require_auth=True), timeout=max(self._timeout, 120.0)
            ) as resp:
                if resp.status_code >= 300:
                    raise StudioClientError(
                        f"Failed to download media (HTTP {resp.status_code}) from {media_url}",
                        status_code=resp.status_code,
                    )
                with tmp_path.open("wb") as f:
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        f.write(chunk)
            if tmp_path.stat().st_size == 0:
                raise StudioClientError(f"Downloaded empty media file from {media_url}")
            if verify_video:
                probe_media(tmp_path)
            os.replace(tmp_path, dest_path)
            return dest_path
        except StudioClientError:
            tmp_path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            raise StudioClientError(
                redact_secret(f"Media download/verification failed: {exc}", self._api_key)
            ) from exc

    def health(self) -> dict[str, Any]:
        return self._request_json("GET", "/api/health", require_auth=False)

    def config(self) -> dict[str, Any]:
        return self._request_json("GET", "/api/config", require_auth=False)

    def list_builtin_bgm(self) -> dict[str, Any]:
        return self._request_json("GET", "/api/builtin-bgm", require_auth=False)

    def list_projects(self) -> list[dict[str, Any]]:
        return self._request_json("GET", "/api/projects", require_auth=True)

    def list_style_presets(self) -> list[dict[str, Any]]:
        return self._request_json("GET", "/api/style-presets", require_auth=True)

    def create_project(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json("POST", "/api/projects", json_body=payload, require_auth=True)

    def get_project(self, project_id: str) -> dict[str, Any]:
        return self._request_json(
            "GET", f"/api/projects/{self._seg(project_id, 'project_id')}", require_auth=True
        )

    def get_project_rewrite_context(self, project_id: str) -> dict[str, Any]:
        """Compose $0 rewrite context from a single project read + config + tenant style presets."""
        proj = self.get_project(project_id)
        cfg = self.config()
        custom_presets = self.list_style_presets()
        builtins = list(cfg.get("style_presets") or [])
        style_presets = [
            {
                "id": p.get("id"),
                "name": p.get("name"),
                "recommended_ratio": p.get("recommended_ratio"),
            }
            for p in [*builtins, *custom_presets]
        ]
        raw_story = str(proj.get("raw_story") or "")
        return {
            "project_id": proj.get("id"),
            "updated_at": proj.get("updated_at"),
            "raw_story": raw_story,
            "director_notes": str(proj.get("director_notes") or ""),
            "current_raw_story_digest": compute_brief_source_digest(raw_story),
            "brief_source_digest": proj.get("brief_source_digest"),
            "brief_is_stale": bool(proj.get("brief_is_stale")),
            "director_brief": proj.get("director_brief"),
            "plan_source": proj.get("plan_source") or "raw",
            "style_presets": style_presets,
            "allowed_ratios": list(_ALLOWED_INTENT_RATIOS),
        }

    def update_project(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "PATCH",
            f"/api/projects/{self._seg(project_id, 'project_id')}",
            json_body=payload,
            require_auth=True,
        )

    def duplicate_project(self, project_id: str) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/projects/{self._seg(project_id, 'project_id')}/duplicate",
            require_auth=True,
        )

    def create_sequel(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/projects/{self._seg(project_id, 'project_id')}/create-sequel",
            json_body=payload,
            require_auth=True,
        )

    def delete_project(self, project_id: str) -> dict[str, Any]:
        return self._request_json(
            "DELETE", f"/api/projects/{self._seg(project_id, 'project_id')}", require_auth=True
        )

    def import_plan(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST", f"/api/projects/{project_id}/import-plan", json_body=payload, require_auth=True
        )

    def update_asset(self, asset_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "PATCH",
            f"/api/assets/{self._seg(asset_id, 'asset_id')}",
            json_body=payload,
            require_auth=True,
        )

    def delete_asset(
        self, asset_id: str, *, expected_shot_ids: list[str] | None = None
    ) -> dict[str, Any]:
        path = f"/api/assets/{self._seg(asset_id, 'asset_id')}"
        if expected_shot_ids is not None:
            qs = quote(",".join(expected_shot_ids), safe=",")
            path = f"{path}?expected_shot_ids={qs}"
        return self._request_json("DELETE", path, require_auth=True)

    def upload_image_asset(
        self,
        project_id: str,
        file_path: Path,
        *,
        kind: str = "user_ref",
        name: str = "User Reference Image",
        role_note: str = "",
    ) -> dict[str, Any]:
        if not file_path.is_file():
            raise StudioClientError(f"Image file not found: {file_path}")
        url = urljoin(
            self.base_url + "/",
            f"api/projects/{self._seg(project_id, 'project_id')}/assets/upload",
        )
        self._check_same_origin(url)
        headers = self._headers(require_auth=True)
        try:
            with file_path.open("rb") as fh:
                resp = self._client.post(
                    url,
                    headers=headers,
                    data={"name": name, "kind": kind, "role_note": role_note},
                    files={"file": (file_path.name, fh)},
                    timeout=120.0,
                )
        except httpx.HTTPError as exc:
            raise StudioClientError(
                redact_secret(f"Image upload failed: {exc}", self._api_key)
            ) from exc
        if 300 <= resp.status_code < 400:
            raise StudioClientError(
                f"Unexpected redirect (HTTP {resp.status_code}) on image upload.",
                status_code=resp.status_code,
            )
        if resp.status_code >= 400:
            detail, err_code, err_ctx = _parse_error_envelope(resp, self._api_key)
            raise StudioClientError(
                f"HTTP {resp.status_code} on image upload: {detail}",
                status_code=resp.status_code,
                code=err_code,
                context=err_ctx,
            )
        return resp.json()

    def replace_asset_image(self, asset_id: str, file_path: Path) -> dict[str, Any]:
        if not file_path.is_file():
            raise StudioClientError(f"Image file not found: {file_path}")
        url = urljoin(
            self.base_url + "/",
            f"api/assets/{self._seg(asset_id, 'asset_id')}/upload",
        )
        self._check_same_origin(url)
        headers = self._headers(require_auth=True)
        try:
            with file_path.open("rb") as fh:
                resp = self._client.post(
                    url,
                    headers=headers,
                    files={"file": (file_path.name, fh)},
                    timeout=120.0,
                )
        except httpx.HTTPError as exc:
            raise StudioClientError(
                redact_secret(f"Image replace failed: {exc}", self._api_key)
            ) from exc
        if 300 <= resp.status_code < 400:
            raise StudioClientError(
                f"Unexpected redirect (HTTP {resp.status_code}) on image replace.",
                status_code=resp.status_code,
            )
        if resp.status_code >= 400:
            detail, err_code, err_ctx = _parse_error_envelope(resp, self._api_key)
            raise StudioClientError(
                f"HTTP {resp.status_code} on image replace: {detail}",
                status_code=resp.status_code,
                code=err_code,
                context=err_ctx,
            )
        return resp.json()

    def update_run_tags(
        self,
        run_id: str,
        failure_tags: list[str],
        *,
        qa_verdict: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"failure_tags": list(failure_tags)}
        if qa_verdict is not None:
            payload["qa_verdict"] = str(qa_verdict)
        return self._request_json(
            "PATCH",
            f"/api/runs/{self._seg(run_id, 'run_id')}/tags",
            json_body=payload,
            require_auth=True,
        )

    def create_style_preset(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST", "/api/style-presets", json_body=payload, require_auth=True
        )

    def update_style_preset(self, preset_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "PATCH",
            f"/api/style-presets/{self._seg(preset_id, 'preset_id')}",
            json_body=payload,
            require_auth=True,
        )

    def delete_style_preset(self, preset_id: str) -> dict[str, Any]:
        return self._request_json(
            "DELETE",
            f"/api/style-presets/{self._seg(preset_id, 'preset_id')}",
            require_auth=True,
        )

    def generate_asset(self, asset_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/assets/{asset_id}/generate",
            json_body=payload,
            require_auth=True,
            timeout=180.0,
        )

    def compile_preview_asset(self, asset_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/assets/{asset_id}/compile-preview",
            json_body=payload or {},
            require_auth=True,
        )

    def preflight_shot(self, shot_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST", f"/api/shots/{shot_id}/preflight", json_body=payload, require_auth=True
        )

    def generate_shot(
        self,
        shot_id: str,
        payload: dict[str, Any],
        *,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/shots/{shot_id}/generate",
            json_body=payload,
            require_auth=True,
            timeout=timeout,
            mark_submit_uncertain=True,
        )

    def resume_run(self, run_id: str) -> dict[str, Any]:
        return self._request_json("POST", f"/api/runs/{run_id}/resume", require_auth=True)

    def update_shot(self, shot_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json("PATCH", f"/api/shots/{shot_id}", json_body=payload, require_auth=True)

    def use_prev_last_frame(
        self, shot_id: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/shots/{shot_id}/use-prev-last-frame",
            json_body=payload or None,
            require_auth=True,
        )

    def extract_voice_ref(self, shot_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST", f"/api/shots/{shot_id}/extract-voice-ref", json_body=payload, require_auth=True
        )

    def extract_run_frame(
        self,
        run_id: str,
        timestamp_sec: float,
        *,
        name: str | None = None,
        role_note: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"timestamp_sec": float(timestamp_sec)}
        if name is not None:
            payload["name"] = name
        if role_note is not None:
            payload["role_note"] = role_note
        return self._request_json(
            "POST", f"/api/runs/{run_id}/extract-frame", json_body=payload, require_auth=True
        )

    def upload_audio_asset(
        self,
        project_id: str,
        file_path: Path,
        *,
        name: str = "Project BGM",
        role_note: str = "",
    ) -> dict[str, Any]:
        if not file_path.is_file():
            raise StudioClientError(f"Audio file not found: {file_path}")
        url = urljoin(self.base_url + "/", f"api/projects/{project_id}/assets/upload-audio")
        self._check_same_origin(url)
        headers = self._headers(require_auth=True)
        try:
            with file_path.open("rb") as fh:
                resp = self._client.post(
                    url,
                    headers=headers,
                    data={"name": name, "role_note": role_note},
                    files={"file": (file_path.name, fh)},
                    timeout=120.0,
                )
        except httpx.HTTPError as exc:
            raise StudioClientError(
                redact_secret(f"Audio upload failed: {exc}", self._api_key)
            ) from exc
        if 300 <= resp.status_code < 400:
            raise StudioClientError(
                f"Unexpected redirect (HTTP {resp.status_code}) on audio upload.",
                status_code=resp.status_code,
            )
        if resp.status_code >= 400:
            detail = ""
            try:
                data = resp.json()
                detail = str(data.get("detail") or data)
            except Exception:
                detail = resp.text[:300]
            raise StudioClientError(
                f"HTTP {resp.status_code} on audio upload: {redact_secret(detail, self._api_key)}",
                status_code=resp.status_code,
            )
        return resp.json()

    def upload_video_asset(
        self,
        project_id: str,
        file_path: Path,
        *,
        name: str = "Motion Reference Video",
        role_note: str = "",
    ) -> dict[str, Any]:
        if not file_path.is_file():
            raise StudioClientError(f"Video file not found: {file_path}")
        url = urljoin(self.base_url + "/", f"api/projects/{project_id}/assets/upload-video")
        self._check_same_origin(url)
        headers = self._headers(require_auth=True)
        try:
            with file_path.open("rb") as fh:
                resp = self._client.post(
                    url,
                    headers=headers,
                    data={"name": name, "role_note": role_note},
                    files={"file": (file_path.name, fh)},
                    timeout=180.0,
                )
        except httpx.HTTPError as exc:
            raise StudioClientError(
                redact_secret(f"Video upload failed: {exc}", self._api_key)
            ) from exc
        if 300 <= resp.status_code < 400:
            raise StudioClientError(
                f"Unexpected redirect (HTTP {resp.status_code}) on video upload.",
                status_code=resp.status_code,
            )
        if resp.status_code >= 400:
            detail = ""
            try:
                data = resp.json()
                detail = str(data.get("detail") or data)
            except Exception:
                detail = resp.text[:300]
            raise StudioClientError(
                f"HTTP {resp.status_code} on video upload: {redact_secret(detail, self._api_key)}",
                status_code=resp.status_code,
            )
        return resp.json()

    def get_storyboard_audit(self, project_id: str) -> dict[str, Any]:
        return self._request_json(
            "GET", f"/api/projects/{project_id}/storyboard-audit", require_auth=True
        )

    def get_critic_context(self, project_id: str) -> dict[str, Any]:
        return self._request_json(
            "GET", f"/api/projects/{project_id}/critic-context", require_auth=True
        )

    def start_critic_job(self, project_id: str) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/projects/{project_id}/critic-jobs",
            require_auth=True,
        )

    def get_critic_job(self, job_id: str) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/critic-jobs/{job_id}",
            require_auth=True,
        )

    def run_project_critic(
        self,
        project_id: str,
        *,
        poll_sec: float = 2.0,
        timeout_sec: float = 240.0,
    ) -> dict[str, Any]:
        started = self.start_critic_job(project_id)
        job_id = str(started.get("job_id") or "")
        if not job_id:
            raise StudioClientError("Critic job did not return a job_id.")
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            job = self.get_critic_job(job_id)
            status = job.get("status")
            if status == "succeeded":
                return {
                    "static_audit": job.get("static_audit"),
                    "critic_report": job.get("critic_report"),
                    "critic_stale": bool(job.get("critic_stale")),
                }
            if status == "failed":
                raise StudioClientError(str(job.get("error_message") or "AI storyboard critic failed"))
            time.sleep(poll_sec)
        raise StudioClientError(
            f"AI storyboard critic job ({job_id}) is still running; poll GET /api/critic-jobs/{job_id} later."
        )

    def revise_shot(self, shot_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/shots/{shot_id}/revise",
            json_body=payload,
            require_auth=True,
            timeout=120.0,
        )

    def start_plan_job(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/projects/{project_id}/plan-jobs",
            json_body=payload,
            require_auth=True,
            mark_submit_uncertain=True,
        )

    def create_shot(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/projects/{self._seg(project_id, 'project_id')}/shots",
            json_body=payload,
            require_auth=True,
        )

    def delete_shot(
        self,
        shot_id: str,
        *,
        force: bool = False,
        expected_plan_version: int | None = None,
    ) -> dict[str, Any]:
        qs: list[str] = []
        if force:
            qs.append("force=true")
        if expected_plan_version is not None:
            qs.append(f"expected_plan_version={int(expected_plan_version)}")
        suffix = f"?{'&'.join(qs)}" if qs else ""
        return self._request_json(
            "DELETE",
            f"/api/shots/{self._seg(shot_id, 'shot_id')}{suffix}",
            require_auth=True,
        )

    def reorder_shots(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/projects/{self._seg(project_id, 'project_id')}/shots/reorder",
            json_body=payload,
            require_auth=True,
        )

    def get_plan_job(self, job_id: str) -> dict[str, Any]:
        return self._request_json("GET", f"/api/plan-jobs/{job_id}", require_auth=True)

    def retry_plan_pass2(self, job_id: str) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/plan-jobs/{job_id}/retry-pass2",
            require_auth=True,
        )

    def get_framing_catalog(self) -> dict[str, Any]:
        return self._request_json("GET", "/api/framing-catalog", require_auth=False)

    def get_tenant_quota(self) -> dict[str, Any]:
        return self._request_json("GET", "/api/tenant/quota", require_auth=True)

    def start_export_job(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/projects/{self._seg(project_id, 'project_id')}/export-jobs",
            json_body=payload,
            require_auth=True,
        )

    def get_export_job(self, job_id: str) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/export-jobs/{self._seg(job_id, 'job_id')}",
            require_auth=True,
        )

    def export_reel(
        self,
        project_id: str,
        payload: dict[str, Any],
        *,
        sync: bool = False,
        poll_sec: float = 1.0,
        timeout_sec: float = 360.0,
    ) -> dict[str, Any]:
        if sync:
            return self._request_json(
                "POST",
                f"/api/projects/{project_id}/export",
                json_body=payload,
                require_auth=True,
                timeout=300.0,
            )
        try:
            started = self.start_export_job(project_id, payload)
        except StudioClientError as exc:
            # Backward-compatibility fallback for older servers without /export-jobs.
            if exc.transport_status == 404:
                return self._request_json(
                    "POST",
                    f"/api/projects/{project_id}/export",
                    json_body=payload,
                    require_auth=True,
                    timeout=300.0,
                )
            raise
        job_id = str(started.get("job_id") or "")
        if not job_id:
            raise StudioClientError("Export job did not return a job_id.")
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            job = self.get_export_job(job_id)
            status = job.get("status")
            if status == "succeeded" and isinstance(job.get("result"), dict):
                return job["result"]
            if status == "failed":
                # The poll itself succeeded. This metadata describes the failed export.
                error_status = job.get("error_status")
                if type(error_status) is not int or not 400 <= error_status < 600:
                    error_status = None
                error_code = job.get("error_code")
                error_code = (error_code.strip() or None) if isinstance(error_code, str) else None
                raw_context = job.get("error_context")
                context = dict(raw_context) if isinstance(raw_context, dict) else {}
                if error_status is not None:
                    context["error_status"] = error_status
                if error_code is not None or context:
                    context["job_id"] = job_id
                raw_message = job.get("error_message")
                message = raw_message if isinstance(raw_message, str) and raw_message.strip() else "Export job failed."
                raise StudioClientError(
                    message,
                    status_code=error_status,
                    transport_status=200,
                    error_status=error_status,
                    code=error_code,
                    context=context,
                )
            time.sleep(poll_sec)
        raise StudioClientError(f"Export job {job_id} timed out after {timeout_sec}s.")

    # --- v0.6.0 Image-First & Intent Rewrite API methods ---

    def rewrite_project_intent(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/projects/{self._seg(project_id, 'project_id')}/rewrite-intent",
            json_body=payload,
            require_auth=True,
            timeout=120.0,
        )

    def get_image_job(self, job_id: str, *, timeout: float | None = None) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/image-jobs/{self._seg(job_id, 'job_id')}",
            require_auth=True,
            timeout=min(timeout, self._timeout) if timeout is not None else None,
        )

    def get_image_job_by_key(self, idempotency_key: str) -> dict[str, Any]:
        from urllib.parse import urlencode

        query = urlencode({"key": idempotency_key})
        return self._request_json("GET", f"/api/image-jobs/by-key?{query}", require_auth=True)

    def resume_image_job(self, job_id: str) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/image-jobs/{self._seg(job_id, 'job_id')}/resume",
            require_auth=True,
        )

    def abandon_image_job(self, job_id: str) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/image-jobs/{self._seg(job_id, 'job_id')}/abandon",
            json_body={"confirm_billing_checked": True},
            require_auth=True,
        )

    def submit_asset_generate_job(self, asset_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/assets/{self._seg(asset_id, 'asset_id')}/generate-jobs",
            json_body=payload,
            require_auth=True,
            timeout=60.0,
            mark_submit_uncertain=True,
        )

    def submit_asset_edit_image(self, asset_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/assets/{self._seg(asset_id, 'asset_id')}/edit-image",
            json_body=payload,
            require_auth=True,
            timeout=60.0,
            mark_submit_uncertain=True,
        )

    def derive_portrait(self, asset_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/assets/{self._seg(asset_id, 'asset_id')}/derive-portrait",
            json_body=payload,
            require_auth=True,
            timeout=60.0,
            mark_submit_uncertain=True,
        )

    def select_asset_image_run(self, asset_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/assets/{self._seg(asset_id, 'asset_id')}/select-image-run",
            json_body=payload,
            require_auth=True,
        )

    def promote_asset_image_run(
        self,
        asset_id: str,
        image_run_id: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/assets/{self._seg(asset_id, 'asset_id')}/image-runs/{self._seg(image_run_id, 'image_run_id')}/promote",
            json_body=payload or {},
            require_auth=True,
        )

    def submit_asset_inspect_vision(self, asset_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/assets/{self._seg(asset_id, 'asset_id')}/inspect-vision",
            json_body=payload,
            require_auth=True,
            timeout=60.0,
            mark_submit_uncertain=True,
        )

    def confirm_asset_vision(self, asset_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/assets/{self._seg(asset_id, 'asset_id')}/confirm-vision",
            json_body=payload,
            require_auth=True,
        )

    def crop_asset(self, asset_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/assets/{self._seg(asset_id, 'asset_id')}/crop",
            json_body=payload,
            require_auth=True,
            timeout=120.0,
        )

    def list_asset_image_runs(
        self, asset_id: str, *, limit: int = 20, offset: int = 0
    ) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/assets/{self._seg(asset_id, 'asset_id')}/image-runs?limit={int(limit)}&offset={int(offset)}",
            require_auth=True,
        )

    def compose_shot_keyframe(self, shot_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/shots/{self._seg(shot_id, 'shot_id')}/compose-keyframe",
            json_body=payload,
            require_auth=True,
            timeout=60.0,
            mark_submit_uncertain=True,
        )

    def fetch_gateway_billing_logs(
        self,
        gateway_url: str,
        *,
        since_ts: float | None = None,
        only_consumption: bool = True,
        limit: int = 100,
        include_raw: bool = False,
        allow_insecure_http: bool = False,
    ) -> dict[str, Any]:
        """Reconcile consumption less refunds from gateway logs (500,000 quota = $1)."""
        if not self._api_key:
            raise StudioClientError(
                "STUDIO_API_KEY environment variable is required for billing queries."
            )
        cleaned = (gateway_url or "").strip().rstrip("/")
        parsed = urlsplit(cleaned)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise StudioClientError(f"Invalid gateway URL: {cleaned!r}")
        host = (parsed.hostname or "").lower()
        if parsed.scheme == "http" and host not in _LOCAL_HOSTS and not allow_insecure_http:
            raise StudioClientError(
                f"Refusing plain HTTP for non-localhost gateway URL ({cleaned}). Use https:// or pass --allow-insecure-http."
            )
        url = f"{cleaned}/api/log/token"
        try:
            resp = self._client.get(
                url,
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=30.0,
            )
        except httpx.HTTPError as exc:
            raise StudioClientError(
                redact_secret(f"Gateway billing request failed: {exc}", self._api_key)
            ) from exc

        if resp.status_code >= 300:
            detail_text, code, ctx = _parse_error_envelope(resp, self._api_key)
            raise StudioClientError(
                f"GET /api/log/token failed (HTTP {resp.status_code}): {detail_text}",
                status_code=resp.status_code,
                code=code,
                context=ctx,
            )

        try:
            payload = resp.json()
        except Exception as exc:
            raise StudioClientError("Invalid JSON response from gateway /api/log/token.") from exc

        raw_rows: Any = []
        if isinstance(payload, list):
            raw_rows = payload
        elif isinstance(payload, dict):
            inner = payload.get("data")
            if isinstance(inner, list):
                raw_rows = inner
            elif isinstance(inner, dict) and isinstance(inner.get("items"), list):
                raw_rows = inner["items"]
            elif isinstance(payload.get("items"), list):
                raw_rows = payload["items"]

        filtered: list[dict[str, Any]] = []
        latest_ts: float | None = None
        by_model: dict[str, dict[str, Any]] = {}
        eff_limit = max(1, min(1000, int(limit)))

        for row in raw_rows:
            if not isinstance(row, dict):
                continue
            row_type = row.get("type")
            if only_consumption and row_type not in (2, 6):
                continue
            raw_ts = row.get("created_at")
            ts_val: float | None = None
            if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
                ts_val = float(raw_ts)
            if since_ts is not None and (ts_val is None or ts_val <= since_ts):
                continue
            quota = int(row.get("quota") or 0)
            usd = round(quota / 500_000.0, 6)
            model_name = str(row.get("model_name") or "unknown")
            if ts_val is not None and (latest_ts is None or ts_val > latest_ts):
                latest_ts = ts_val
            bucket = by_model.setdefault(
                model_name, {"count": 0, "gross_quota": 0, "refunded_quota": 0, "refund_count": 0},
            )
            bucket["count"] += 1
            if row_type == 2:
                bucket["gross_quota"] += quota
            elif row_type == 6:
                bucket["refunded_quota"] += abs(quota)
                bucket["refund_count"] += 1

            if len(filtered) < eff_limit:
                item: dict[str, Any] = {
                    "created_at": raw_ts,
                    "type": row_type,
                    "model_name": model_name,
                    "quota": quota,
                    "usd": usd,
                    "content": redact_secret(str(row.get("content") or ""), self._api_key),
                    "request_id": row.get("request_id"),
                }
                if include_raw:
                    item["raw"] = {
                        k: redact_secret(v, self._api_key) if isinstance(v, str) else v
                        for k, v in row.items()
                    }
                filtered.append(item)

        def billing_amounts(gross_quota: int, refunded_quota: int) -> dict[str, int | float]:
            net_quota = gross_quota - refunded_quota
            return {
                "gross_quota": gross_quota,
                "gross_usd": round(gross_quota / 500_000.0, 6),
                "refunded_quota": refunded_quota,
                "refunded_usd": round(refunded_quota / 500_000.0, 6),
                "net_quota": net_quota,
                "net_usd": round(net_quota / 500_000.0, 6),
            }

        totals = billing_amounts(
            sum(bucket["gross_quota"] for bucket in by_model.values()),
            sum(bucket["refunded_quota"] for bucket in by_model.values()),
        )
        for bucket in by_model.values():
            bucket.update(billing_amounts(bucket["gross_quota"], bucket["refunded_quota"]))
            bucket["quota"] = bucket["net_quota"]
            bucket["usd"] = bucket["net_usd"]

        return {
            "gateway_url": cleaned,
            "only_consumption": bool(only_consumption),
            "since_ts": since_ts,
            "row_count": sum(b["count"] for b in by_model.values()),
            "returned_count": len(filtered),
            **totals,
            "refund_count": sum(bucket["refund_count"] for bucket in by_model.values()),
            "total_quota": totals["net_quota"],
            "total_usd": totals["net_usd"],
            "latest_created_at": latest_ts,
            "by_model": by_model,
            "items": filtered,
        }

    # --- Phase 1B Director Co-Pilot Platform Seams ---

    def get_director_state(self, project_id: str) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/projects/{self._seg(project_id, 'project_id')}/director-state",
        )

    def apply_director_event(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/projects/{self._seg(project_id, 'project_id')}/director-events",
            json_body=payload,
        )

    def get_director_decisions(
        self,
        project_id: str,
        *,
        shot_id: str | None = None,
        include_revoked: bool = False,
    ) -> dict[str, Any]:
        from urllib.parse import urlencode

        params: dict[str, str] = {}
        if shot_id:
            params["shot_id"] = str(shot_id)
        if include_revoked:
            params["include_revoked"] = "true"
        suffix = f"?{urlencode(params)}" if params else ""
        return self._request_json(
            "GET",
            f"/api/projects/{self._seg(project_id, 'project_id')}/director-decisions{suffix}",
        )

    def list_director_proposals(
        self,
        project_id: str,
        *,
        shot_id: str | None = None,
    ) -> dict[str, Any]:
        from urllib.parse import urlencode

        suffix = f"?{urlencode({'shot_id': str(shot_id)})}" if shot_id else ""
        return self._request_json(
            "GET",
            f"/api/projects/{self._seg(project_id, 'project_id')}/director-proposals{suffix}",
        )
