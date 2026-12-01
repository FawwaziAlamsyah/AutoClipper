"""Candidate clip API and UI endpoints."""

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates  # noqa: F401 (ke AppTemplates)
from app.core.jinja import AppTemplates

from app.core.config.settings import settings
from app.core.exceptions.base import NotFoundException
from app.core.htmx import render
from app.core.di.dependencies import (
    get_candidate_service,
    get_category_service,
    get_clip_editor_service,
    get_preview_service,
)
from app.schemas.candidate_schema import CandidateDetail
from app.services.candidate_service import CandidateService
from app.services.category_service import CategoryService
from app.services.clip_editor_service import ClipEditorService
from app.services.preview_service import PreviewService

router = APIRouter(prefix="/candidates", tags=["candidates"])
templates = AppTemplates(directory="app/templates")


@router.get("", response_class=HTMLResponse)
def candidates_page(
    request: Request,
    service: CandidateService = Depends(get_candidate_service),
) -> HTMLResponse:
    """Render candidates grouped by video — tiap video satu card ringkasan."""
    summaries = service.get_video_summaries()
    archived_count = len(service.video_repo.list_archived())
    return render(
        request,
        templates,
        partial_name="candidates_content.html",
        context={
            "request": request,
            "app_name": settings.APP_NAME,
            "summaries": summaries,
            "archived_count": archived_count,
        },
    )


@router.get("/archived", response_class=HTMLResponse)
def archived_candidates_page(
    request: Request,
    service: CandidateService = Depends(get_candidate_service),
) -> HTMLResponse:
    """Grid candidate khusus video yang sudah diarsipkan."""
    summaries = service.get_archived_video_summaries()
    return render(
        request,
        templates,
        partial_name="candidates_archived_content.html",
        context={
            "request": request,
            "app_name": settings.APP_NAME,
            "summaries": summaries,
        },
    )


@router.get("/video/{video_id}", response_class=HTMLResponse)
def candidates_by_video(
    request: Request,
    video_id: int,
    service: CandidateService = Depends(get_candidate_service),
    category_service: CategoryService = Depends(get_category_service),
) -> HTMLResponse:
    """Render tabel candidates untuk satu video."""
    from app.models.video_model import VideoModel
    video = service.db.query(VideoModel).filter(VideoModel.id == video_id).first()
    if video is None:
        raise NotFoundException(f"Video {video_id} tidak ditemukan")

    candidates = service.list_by_video(video_id)
    clip_by_candidate = service.get_completed_clips([c.id for c in candidates])
    categories = category_service.list_categories()

    # Build plain dicts untuk render — hindari lazy-load issue di Jinja2
    candidate_rows = []
    for c in candidates:
        clip = clip_by_candidate.get(c.id)
        clip_filename = None
        clip_show_path = None
        tiktok_uploaded = False
        instagram_published = False
        if clip and clip.file_path:
            import os
            clip_filename = os.path.basename(clip.file_path)
            clip_show_path = (clip.edited_file_path or clip.file_path).replace("\\", "/")
            tiktok_uploaded = bool(clip.tiktok_uploaded)
            instagram_published = bool(getattr(clip, "instagram_published", False))
        candidate_rows.append({
            "id": c.id,
            "start_time": int(c.start_time),
            "end_time": int(c.end_time),
            "final_score": c.final_score,
            "score_breakdown": c.score_breakdown or {},
            "hook_text": c.hook_text,
            "hook_moment_start": c.hook_moment_start,
            "hook_moment_end": c.hook_moment_end,
            "hook_type": c.hook_type,
            "hook_confidence": c.hook_confidence,
            "hook_caption": c.hook_caption,
            "source": c.source or "scoring",
            "status": c.status,
            "label_source": c.label_source,
            "actual_score": c.actual_score,
            "job_id": c.job_id,
            "clip_filename": clip_filename,
            "clip_show_path": clip_show_path,
            "tiktok_uploaded": tiktok_uploaded,
            "instagram_published": instagram_published,
            "category": c.category.name if c.category else None,
            "category_name": c.category.name if c.category else None,
            "video_is_archived": video.is_archived,
        })

    return render(
        request,
        templates,
        partial_name="candidates_video_content.html",
        context={
            "request": request,
            "app_name": settings.APP_NAME,
            "video": video,
            "candidates": candidate_rows,
            "categories": categories,
        },
    )


@router.get("/{candidate_id}", response_class=HTMLResponse)
def candidate_detail(
    request: Request,
    candidate_id: int,
    service: CandidateService = Depends(get_candidate_service),
    preview_service: PreviewService = Depends(get_preview_service),
    editor_service: ClipEditorService = Depends(get_clip_editor_service),
) -> HTMLResponse:
    """Render detail candidate: breakdown score, preview, subtitle form."""
    try:
        candidate = service.get_candidate(candidate_id)
    except ValueError:
        raise NotFoundException(f"Candidate {candidate_id} tidak ditemukan")

    clip_by_candidate = service.get_completed_clips([candidate_id])
    clip = clip_by_candidate.get(candidate_id)
    history = None
    if clip:
        history = editor_service.get_history(clip.id)

    try:
        preview = preview_service.get_candidate_preview(candidate_id)
    except NotFoundException:
        preview = None

    # Map local video path ke static URL yang di-serve oleh app.
    # Path absolute Windows (C:\...\data\uploads\file.mp4) → /data/uploads/file.mp4
    if preview:
        vp = preview.get("video_path", "")
        norm = vp.replace("\\", "/")
        if "data/uploads" in norm:
            preview["video_url"] = "/data/uploads/" + norm.split("data/uploads/", 1)[1].lstrip("/")
        else:
            preview["video_url"] = None

    return render(
        request,
        templates,
        partial_name="candidate_detail_content.html",
        context={
            "request": request,
            "app_name": settings.APP_NAME,
            "candidate": candidate,
            "breakdown": candidate.score_breakdown or {},
            "clip": clip,
            "history": history,
            "preview": preview,
            "video_id": candidate.video_id,
        },
    )


@router.post("/jobs/{job_id}", response_model=list[CandidateDetail])
def generate_candidates(
    job_id: int,
    num_clips: int = Query(5, ge=1, le=20),
    service: CandidateService = Depends(get_candidate_service),
) -> list[CandidateDetail]:
    """Generate top-N candidate clips for a job."""
    candidates = service.generate_candidates(job_id, num_clips)
    return [_to_detail(c) for c in candidates]


@router.get("/jobs/{job_id}", response_model=list[CandidateDetail])
def list_candidates(
    job_id: int,
    limit: int = Query(10, ge=1, le=50),
    service: CandidateService = Depends(get_candidate_service),
) -> list[CandidateDetail]:
    """List candidates for a job."""
    candidates = service.get_candidates(job_id, limit)
    return [_to_detail(c) for c in candidates]


@router.patch("/{candidate_id}/select")
def select_candidate(
    candidate_id: int,
    service: CandidateService = Depends(get_candidate_service),
) -> CandidateDetail:
    """Select a candidate for clipping."""
    candidate = service.select_candidate(candidate_id)
    return _to_detail(candidate)


@router.patch("/{candidate_id}/reject")
def reject_candidate(
    candidate_id: int,
    service: CandidateService = Depends(get_candidate_service),
) -> CandidateDetail:
    """Reject a candidate."""
    candidate = service.reject_candidate(candidate_id)
    return _to_detail(candidate)


@router.delete("/{candidate_id}", response_class=HTMLResponse)
def delete_candidate(
    request: Request,
    candidate_id: int,
    service: CandidateService = Depends(get_candidate_service),
) -> HTMLResponse:
    """Delete a candidate beserta clip terkait."""
    try:
        service.delete_candidate(candidate_id)
    except ValueError:
        raise NotFoundException(f"Candidate {candidate_id} tidak ditemukan")
    return HTMLResponse("")  # Return empty HTML — htmx swap=outerHTML akan menghapus <tr> dari DOM


@router.post("/{candidate_id}/categorize", response_class=HTMLResponse)
def categorize_candidate(
    request: Request,
    candidate_id: int,
    category_id: int,
    service: CandidateService = Depends(get_candidate_service),
    category_service: CategoryService = Depends(get_category_service),
) -> HTMLResponse:
    """Tandai candidate sebagai contoh positif kategori tertentu."""
    candidate = service.categorize(candidate_id, category_id)
    categories = category_service.list_categories()
    return templates.TemplateResponse(
        request=request,
        name="_rating_control.html",
        context={"request": request, "candidate": candidate, "categories": categories},
    )


@router.post("/{candidate_id}/uncategorize", response_class=HTMLResponse)
def uncategorize_candidate(
    request: Request,
    candidate_id: int,
    service: CandidateService = Depends(get_candidate_service),
    category_service: CategoryService = Depends(get_category_service),
) -> HTMLResponse:
    """Batalkan penandaan kategori candidate."""
    candidate = service.uncategorize(candidate_id)
    categories = category_service.list_categories()
    return templates.TemplateResponse(
        request=request,
        name="_rating_control.html",
        context={"request": request, "candidate": candidate, "categories": categories},
    )


@router.post("/{candidate_id}/dislike", response_class=HTMLResponse)
def dislike_candidate(
    request: Request,
    candidate_id: int,
    category_id: int | None = None,
    service: CandidateService = Depends(get_candidate_service),
    category_service: CategoryService = Depends(get_category_service),
) -> HTMLResponse:
    """Tandai candidate sebagai clip jelek / data training negatif."""
    try:
        candidate = service.mark_as_disliked(candidate_id, category_id=category_id)
    except ValueError as e:
        raise NotFoundException(str(e))
    categories = category_service.list_categories()
    return templates.TemplateResponse(
        request=request,
        name="_rating_control.html",
        context={"request": request, "candidate": candidate, "categories": categories},
    )


@router.post("/{candidate_id}/undislike", response_class=HTMLResponse)
def undislike_candidate(
    request: Request,
    candidate_id: int,
    service: CandidateService = Depends(get_candidate_service),
    category_service: CategoryService = Depends(get_category_service),
) -> HTMLResponse:
    """Batalkan status disliked."""
    try:
        candidate = service.unmark_disliked(candidate_id)
    except ValueError:
        raise NotFoundException(f"Candidate {candidate_id} tidak ditemukan")
    categories = category_service.list_categories()
    return templates.TemplateResponse(
        request=request,
        name="_rating_control.html",
        context={"request": request, "candidate": candidate, "categories": categories},
    )


@router.patch("/{candidate_id}/hook_caption", response_class=JSONResponse)
def update_hook_caption(
    candidate_id: int,
    hook_caption: str = Form(...),
    service: CandidateService = Depends(get_candidate_service),
) -> JSONResponse:
    """Update teks caption overlay hook.

    Setelah disimpan, user klik "Generate Ulang Hook" di UI untuk re-render
    video teaser dengan caption baru — tanpa harus generate clip dari awal.
    """
    try:
        candidate = service.update_hook_caption(candidate_id, hook_caption)
    except ValueError:
        raise NotFoundException(f"Candidate {candidate_id} tidak ditemukan")
    return JSONResponse({"ok": True, "hook_caption": candidate.hook_caption})


@router.patch("/{candidate_id}/window", response_class=JSONResponse)
def update_candidate_window(
    candidate_id: int,
    start_time: float = Form(...),
    end_time: float = Form(...),
    service: CandidateService = Depends(get_candidate_service),
) -> JSONResponse:
    """Update window waktu start_time dan end_time candidate sebelum generate clip."""
    if end_time <= start_time:
        raise NotFoundException("Waktu selesai harus lebih besar dari waktu mulai.")
    try:
        candidate = service.get_candidate(candidate_id)
    except ValueError:
        raise NotFoundException(f"Candidate {candidate_id} tidak ditemukan")

    candidate.start_time = round(start_time, 2)
    candidate.end_time = round(end_time, 2)
    service.db.commit()
    return JSONResponse({
        "ok": True,
        "start_time": candidate.start_time,
        "end_time": candidate.end_time,
        "duration": round(candidate.end_time - candidate.start_time, 2),
    })


def _to_detail(c) -> CandidateDetail:
    """Map ORM candidate to response schema."""
    return CandidateDetail(
        id=c.id,
        video_id=c.video_id,
        job_id=c.job_id,
        start_time=c.start_time,
        end_time=c.end_time,
        final_score=c.final_score,
        score_breakdown=c.score_breakdown or {},
        hook_text=c.hook_text,
        status=c.status,
        source=c.source or "scoring",
        created_at=c.created_at,
    )
