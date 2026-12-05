from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import cloud
from app import master as masters
from app.config import settings
from app import llm
from app.llm import LLMError
from app.pagefill import add_page_fill
from app.pdf import PDFError, compile_resume_pdf
from app.store import (
    delete_application,
    list_applications,
    MasterError,
    load_master,
    load_profile,
    profile_summary,
    save_application,
    save_master,
    save_profile,
    valid_app_id,
)
from app.tailor import _strip_fences, generate_cover_letter, generate_resume, load_sources, save_outputs


def _safe_output_file(filename: str) -> Path:
    safe = Path(filename).name
    if safe != filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")
    path = settings.output_dir / safe
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return path

APP_DIR = Path(__file__).resolve().parent

@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Copy data to/from Supabase when the app starts (only if keys are set).
    cloud.sync_in_background(settings)
    yield


app = FastAPI(title="Resume Tailorer", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
templates.env.globals["cloud_status"] = lambda: cloud.status(settings)


@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "ai": llm.status(settings),
            "asset_version": _asset_version(),
            "master": load_master(settings),
            "profile": profile_summary(load_profile(settings)),
            "versions": masters.version_summaries(settings),
            "has_draft": masters.load_draft(settings) is not None,
        },
    )


@app.get("/api/ai/status")
async def api_ai_status() -> JSONResponse:
    """Which AI the app will use (no network call)."""
    return JSONResponse(llm.status(settings))


@app.post("/api/ai/test")
async def api_ai_test() -> JSONResponse:
    """Make a tiny real call so you know the key, model and credits work."""
    info = llm.status(settings)
    if info["state"] == "practice":
        return JSONResponse({"ok": False, **info, "message": "Practice mode is on, so nothing was sent to Claude."})
    if info["state"] == "missing":
        return JSONResponse({"ok": False, **info, "message": "No API key yet. " + info["hint"]})
    try:
        result = await llm.test_connection(settings)
    except LLMError as exc:
        return JSONResponse({"ok": False, **info, "message": str(exc)})
    return JSONResponse(
        {
            "ok": True,
            **info,
            "message": f"It works. {result.model} answered in {result.seconds}s.",
            "result": result.meta(),
        }
    )


def _asset_version() -> int:
    return int((APP_DIR / "static" / "styles.css").stat().st_mtime)


@app.post("/api/master")
async def api_save_master(content: str = Form(...)) -> JSONResponse:
    """Save edits to the master resume (data/experience_bank.yaml)."""
    try:
        master = save_master(settings, content)
    except MasterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    masters.remember_active(settings)
    return JSONResponse({"ok": True, "master": {k: v for k, v in master.items() if k != "text"}})


def _master_text(which: str) -> str:
    """Text of the active master ("" / "active"), the upload draft, or a saved version."""
    if which in ("", "active"):
        return load_master(settings)["text"]
    if which == "draft":
        draft = masters.load_draft(settings)
        if draft is None:
            raise HTTPException(status_code=404, detail="No uploaded resume waiting for review.")
        return draft["text"]
    text = masters.get_version_text(settings, which)
    if text is None:
        raise HTTPException(status_code=404, detail="That saved version doesn't exist anymore.")
    return text


@app.get("/api/master/view")
async def api_master_view(which: str = "") -> JSONResponse:
    """The master resume as data, for the readable view and the review step."""
    info = masters.review_info(settings, _master_text(which))
    if which == "draft":
        info["filename"] = (masters.load_draft(settings) or {}).get("filename", "")
    else:
        info["warnings"] = []
    return JSONResponse(info)


@app.post("/api/master/preview")
async def api_master_preview(which: str = Form("")) -> JSONResponse:
    """Build the master resume with the LaTeX template and return the PDF name."""
    text = _master_text(which)
    try:
        tex = masters.write_preview_tex(settings, text)
    except (MasterError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    pdf = tex.with_suffix(".pdf")
    if pdf.is_file():
        return JSONResponse({"ok": True, "pdf": pdf.name, "tex": tex.name})
    if not settings.tex_compile_url:
        raise HTTPException(status_code=503, detail="PDF preview needs the TeX service (start the app with Docker Compose).")
    try:
        pdf_rel = await compile_resume_pdf(settings, f"data/output/{tex.name}")
    except PDFError as exc:
        raise HTTPException(status_code=502, detail=f"PDF build failed: {exc}") from exc
    return JSONResponse({"ok": True, "pdf": Path(pdf_rel).name, "tex": tex.name})


@app.post("/api/master/import")
async def api_master_import(file: UploadFile = File(...)) -> JSONResponse:
    """Read a PDF / Word resume and turn it into a draft master resume to review."""
    data = await file.read(masters.MAX_UPLOAD_BYTES + 1)
    name = file.filename or "resume"
    try:
        text = masters.extract_text(name, data)
        bank = await masters.convert_text(settings, text, name)
    except masters.ImportError_ as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    draft = masters.save_draft(settings, bank, name)
    return JSONResponse({"ok": True, "filename": draft["filename"], **masters.review_info(settings, draft["text"])})


@app.post("/api/master/draft/accept")
async def api_master_accept(name: str = Form(""), activate: bool = Form(True)) -> JSONResponse:
    try:
        saved = masters.accept_draft(settings, name, activate)
    except MasterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({"ok": True, **saved})


@app.delete("/api/master/draft")
async def api_master_discard() -> JSONResponse:
    masters.discard_draft(settings)
    return JSONResponse({"ok": True})


@app.post("/api/master/versions/{version_id}/activate")
async def api_master_activate(version_id: str) -> JSONResponse:
    try:
        info = masters.activate_version(settings, version_id)
    except MasterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({"ok": True, **info})


@app.post("/api/master/versions/{version_id}/rename")
async def api_master_rename(version_id: str, name: str = Form(...)) -> JSONResponse:
    try:
        masters.rename_version(settings, version_id, name)
    except MasterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({"ok": True})


@app.delete("/api/master/versions/{version_id}")
async def api_master_delete(version_id: str) -> JSONResponse:
    try:
        masters.delete_version(settings, version_id)
    except MasterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({"ok": True})


@app.get("/profile", response_class=HTMLResponse)
async def profile_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "profile.html",
        {"profile": load_profile(settings), "asset_version": _asset_version()},
    )


@app.post("/api/profile")
async def api_save_profile(request: Request) -> JSONResponse:
    """Save the structured profile (JSON body) to data/profile.json."""
    try:
        raw = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON") from exc
    return JSONResponse({"ok": True, "profile": save_profile(settings, raw)})


@app.get("/applications", response_class=HTMLResponse)
async def applications_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "applications.html",
        {"apps": list_applications(settings), "asset_version": _asset_version()},
    )


@app.post("/api/applications")
async def api_save_application(
    job_description: str = Form(...),
    company: str = Form(""),
    role: str = Form(""),
    url: str = Form(""),
    files: str = Form(""),
) -> JSONResponse:
    """Record an application: job link/details plus copies of the exact files used."""
    if not (company.strip() or role.strip() or url.strip()):
        raise HTTPException(status_code=400, detail="Add a company, role, or job link.")
    names = [n.strip() for n in files.split(",") if n.strip()]
    meta = save_application(
        settings,
        company=company,
        role=role,
        url=url,
        job_description=job_description,
        output_files=names,
    )
    return JSONResponse({"ok": True, "application": meta})


@app.delete("/api/applications/{app_id}")
async def api_delete_application(app_id: str) -> JSONResponse:
    """Delete a saved application and the copies of files saved with it."""
    if not valid_app_id(app_id):
        raise HTTPException(status_code=400, detail="Invalid application id")
    if not delete_application(settings, app_id):
        raise HTTPException(status_code=404, detail="Application not found")
    return JSONResponse({"ok": True})


@app.get("/applications/{app_id}/{filename}")
async def application_file(app_id: str, filename: str) -> FileResponse:
    safe = Path(filename).name
    if not valid_app_id(app_id) or safe != filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid path")
    path = settings.applications_dir / app_id / safe
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    inline = safe.endswith(".pdf") or safe.endswith(".txt")
    return FileResponse(
        path,
        filename=safe,
        content_disposition_type="inline" if inline else "attachment",
    )


@app.post("/api/cover")
async def api_save_cover(
    filename: str = Form(...),
    content: str = Form(...),
) -> JSONResponse:
    """Overwrite a generated cover letter with the user's edits."""
    safe = Path(filename).name
    if safe != filename or ".." in filename or not safe.endswith(".md"):
        raise HTTPException(status_code=400, detail="Invalid cover letter filename")
    path = _safe_output_file(safe)
    text = content if content.endswith("\n") else content + "\n"
    path.write_text(text, encoding="utf-8")
    return JSONResponse({"ok": True})


@app.get("/health")
async def health() -> dict:
    return {
        "ok": True,
        "provider": settings.provider(),
        "ai": llm.status(settings),
        "data_dir": str(settings.data_dir),
        "bank_exists": settings.experience_bank_path.exists(),
        "background_exists": settings.background_path.exists(),
        "template_exists": settings.resume_template_path.exists(),
        "tex_compile_url": settings.tex_compile_url or None,
        "cloud": cloud.status(settings),
    }


@app.post("/api/cloud/sync")
async def api_cloud_sync() -> JSONResponse:
    """Run a full two-way sync with Supabase now."""
    if not cloud.enabled(settings):
        raise HTTPException(status_code=400, detail="Supabase isn't set up in .env.")
    import asyncio

    counts = await asyncio.to_thread(cloud.sync_all, settings)
    return JSONResponse({"ok": True, **counts, **cloud.status(settings)})


@app.post("/api/generate")
async def api_generate(
    job_description: str = Form(...),
    want_resume: bool = Form(False),
    want_cover: bool = Form(False),
) -> JSONResponse:
    jd = (job_description or "").strip()
    if len(jd) < 40:
        raise HTTPException(
            status_code=400,
            detail="Paste a fuller job description (at least ~40 characters).",
        )
    if not want_resume and not want_cover:
        raise HTTPException(status_code=400, detail="Choose resume and/or cover letter.")

    try:
        sources = load_sources(settings)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=500, detail=f"Missing data file: {exc.filename}") from exc
    except Exception as exc:  # noqa: BLE001 — surface YAML/load errors cleanly
        raise HTTPException(status_code=500, detail=f"Failed to load source data: {exc}") from exc

    resume_tex: str | None = None
    cover_md: str | None = None
    made_by: dict[str, dict] = {}

    try:
        if want_resume:
            res = await generate_resume(settings, jd, sources)
            # Spread any spare room so the resume uses the whole page.
            resume_tex, made_by["resume"] = add_page_fill(_strip_fences(res.text)), res.meta()
        if want_cover:
            cov = await generate_cover_letter(settings, jd, sources)
            cover_md, made_by["cover_letter"] = cov.text, cov.meta()
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    paths = save_outputs(settings, resume_tex=resume_tex, cover_md=cover_md)

    pdf_error: str | None = None
    if paths.get("resume") and settings.tex_compile_url:
        try:
            paths["resume_pdf"] = await compile_resume_pdf(settings, paths["resume"])
        except PDFError as exc:
            # Still return .tex success; surface PDF failure in the payload.
            pdf_error = str(exc)

    return JSONResponse(
        {
            "ok": True,
            "paths": paths,
            "resume": resume_tex,
            "cover_letter": cover_md,
            "pdf_error": pdf_error,
            "made_by": made_by,
            "sources_used": {
                "job_words": len(jd.split()),
                **sources["summary"],
            },
        }
    )


@app.post("/api/recompile")
async def api_recompile(
    filename: str = Form(...),
    content: str = Form(...),
) -> JSONResponse:
    """Save edited .tex under data/output/ and recompile PDF."""
    safe = Path(filename).name
    if safe != filename or ".." in filename or not safe.endswith(".tex"):
        raise HTTPException(status_code=400, detail="Invalid .tex filename")
    if not settings.tex_compile_url:
        raise HTTPException(
            status_code=503,
            detail="PDF compile not configured (TEX_COMPILE_URL). Use Docker Compose.",
        )

    settings.output_dir.mkdir(parents=True, exist_ok=True)
    tex_path = settings.output_dir / safe
    text = content if content.endswith("\n") else content + "\n"
    tex_path.write_text(text, encoding="utf-8")

    rel = f"data/output/{safe}"
    try:
        pdf_rel = await compile_resume_pdf(settings, rel)
    except PDFError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return JSONResponse(
        {
            "ok": True,
            "paths": {"resume": rel, "resume_pdf": pdf_rel},
            "resume": text,
        }
    )


@app.get("/download/{kind}/{filename}")
async def download(kind: str, filename: str) -> FileResponse:
    if kind not in {"resume", "cover", "pdf"}:
        raise HTTPException(status_code=404, detail="Unknown kind")
    path = _safe_output_file(filename)
    safe = path.name
    if safe.endswith(".tex"):
        media = "application/x-tex"
    elif safe.endswith(".md"):
        media = "text/markdown"
    elif safe.endswith(".pdf"):
        media = "application/pdf"
    else:
        media = "application/octet-stream"
    return FileResponse(path, media_type=media, filename=safe)


@app.get("/view/pdf/{filename}")
async def view_pdf(filename: str) -> FileResponse:
    """Inline PDF for the embedded preview (not a forced download)."""
    path = _safe_output_file(filename)
    if not path.name.endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Not a PDF")
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=path.name,
        content_disposition_type="inline",
    )
