"""Irrigation config web routes: get/edit form, save."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Path, Request
from fastapi.responses import RedirectResponse, Response

from greenhouse_server.deps import RepoDep, require_cluster
from greenhouse_server.web.forms import parsed_or_400, tri_bool

router = APIRouter(include_in_schema=False)


@router.get("/clusters/{cluster_id}/config")
def config_form(cluster_id: int, repo: RepoDep) -> Response:
    """Redirect the legacy config URL to the detail page's config section (301).

    Config is rendered inline on the unified cluster detail page; the redirect
    drops old bookmarks at the right section anchor.
    """
    require_cluster(repo, cluster_id)
    return RedirectResponse(url=f"/clusters/{cluster_id}#config", status_code=301)


def _parse_optional_hour(raw: str) -> int | None:
    """Form helper: empty string → None (inherit), otherwise int (validated 0..23 by caller)."""
    return parsed_or_400(raw, int, error="Invalid hour value")


def _parse_optional_int(raw: str) -> int | None:
    """Blank → None (inherit); a non-integer is a 400 page, never an unhandled 500."""
    return parsed_or_400(raw, int, error="Invalid numeric value")


def _parse_non_negative_int(raw: str) -> int | None:
    """Form helper: empty string → None (no cap), otherwise a non-negative int."""
    return parsed_or_400(raw, int, error="Invalid numeric value", negative_error="Value must be non-negative")


async def _posted_fields(request: Request) -> frozenset[str]:
    """Names of the form fields the client posted (blank ones included).

    FastAPI hands a blank form field to the handler as its default, so "blank = inherit" and
    "omitted = unchanged" are indistinguishable there; the posted names tell them apart.
    """
    return frozenset((await request.form()).keys())


PostedFields = Annotated[frozenset[str], Depends(_posted_fields)]


@dataclass(frozen=True, slots=True)
class _ClusterConfigForm:
    """``POST /clusters/{cluster_id}/config``: every field raw; blank inherits from the global defaults."""

    cluster_id: Annotated[int, Path()]
    mode: Annotated[str, Form()] = ""
    duration_minutes: Annotated[str, Form()] = ""
    interval_hours: Annotated[str, Form()] = ""
    auto_run: Annotated[str, Form()] = ""
    daily_cap_minutes: Annotated[str, Form()] = ""
    max_events_per_day: Annotated[str, Form()] = ""
    quiet_start_hour: Annotated[str, Form()] = ""
    quiet_end_hour: Annotated[str, Form()] = ""


@dataclass(frozen=True, slots=True)
class _GlobalConfigForm:
    """``POST /config/global``: every field raw; blank falls through to the project-wide constants."""

    mode: Annotated[str, Form()] = ""
    duration_minutes: Annotated[str, Form()] = ""
    interval_hours: Annotated[str, Form()] = ""
    auto_run: Annotated[str, Form()] = ""
    daily_cap_minutes: Annotated[str, Form()] = ""
    max_events_per_day: Annotated[str, Form()] = ""
    quiet_start_hour: Annotated[str, Form()] = ""
    quiet_end_hour: Annotated[str, Form()] = ""


@router.post("/clusters/{cluster_id}/config")
def save_config(repo: RepoDep, form: Annotated[_ClusterConfigForm, Depends()], posted: PostedFields) -> Response:
    """Save the cluster's irrigation config and redirect back to detail#config.

    Empty form fields write null (inherit from global default); the two caps
    are left unchanged when their field is omitted altogether. Quiet hours
    follow the same rule; submitting equal start/end values switches quiet
    hours off at the cluster level.
    """
    require_cluster(repo, form.cluster_id)
    fields: dict[str, Any] = {
        "mode": form.mode or None,
        "duration_minutes": _parse_optional_int(form.duration_minutes),
        "interval_hours": _parse_optional_int(form.interval_hours),
        "auto_run": tri_bool(form.auto_run),
        "quiet_start_hour": _parse_optional_hour(form.quiet_start_hour),
        "quiet_end_hour": _parse_optional_hour(form.quiet_end_hour),
    }
    # Caps: a blank field clears the override (inherit); an omitted one leaves the stored value.
    if "daily_cap_minutes" in posted:
        fields["daily_cap_minutes"] = _parse_non_negative_int(form.daily_cap_minutes)
    if "max_events_per_day" in posted:
        fields["max_events_per_day"] = _parse_non_negative_int(form.max_events_per_day)
    repo.set_irrigation_config(cluster_id=form.cluster_id, **fields)
    repo.commit()
    return RedirectResponse(url=f"/clusters/{form.cluster_id}#config", status_code=303)


@router.post("/config/global")
def save_global_config(repo: RepoDep, form: Annotated[_GlobalConfigForm, Depends()]) -> Response:
    """Save the global irrigation defaults and redirect back to preferences.

    Empty fields write null — the effective resolver then falls through to the
    project-wide constants. Quiet hours follow the same rule; equal start/end
    values disable the global quiet window. Caps (``daily_cap_minutes`` /
    ``max_events_per_day``) write null when blank, which leaves them
    unenforced (no daily ceiling).
    """
    repo.update_global_irrigation_config(
        mode=form.mode or None,
        duration_minutes=_parse_optional_int(form.duration_minutes),
        interval_hours=_parse_optional_int(form.interval_hours),
        auto_run=tri_bool(form.auto_run),
        daily_cap_minutes=_parse_non_negative_int(form.daily_cap_minutes),
        max_events_per_day=_parse_non_negative_int(form.max_events_per_day),
        quiet_start_hour=_parse_optional_hour(form.quiet_start_hour),
        quiet_end_hour=_parse_optional_hour(form.quiet_end_hour),
    )
    repo.commit()
    return RedirectResponse(url="/preferences?saved=global#global-config", status_code=303)
