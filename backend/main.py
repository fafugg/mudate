import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

from fastapi import BackgroundTasks, Body, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from geocoding_tasks import run_geocode
from house_fields import migrate_publish_fields
from location_migration import apply_location_backfill, migrate_location_fields
from location_scope import coordinate_status, resolve_scope, scoped_house
from scheduler import get_scheduler_status, setup_scheduler
from deduplicator import apply_dedup, find_duplicates
from same_engine_dedup import apply_same_engine_dedup, find_same_engine_duplicates
from schemas import (
    AllHousesResponse,
    BulkReviewRequest,
    CountryRequest,
    CreateSessionRequest,
    DedupApplyRequest,
    DedupApplyResponse,
    DedupPreviewResponse,
    DupGroupResponse,
    DupHouseInfo,
    ErrorResponse,
    GeocodeResponse,
    OkResponse,
    RunCreatedResponse,
    RunResponse,
    SameEngineDedupApplyRequest,
    SameEngineDedupApplyResponse,
    SameEngineDedupPreviewResponse,
    SchedulerResponse,
    SearchSource,
    SessionResponse,
    UpdateHouseRequest,
    UpdateSessionRequest,
    UserResponse,
)
from scrapers import run_scrape, make_run
from storage import DB_PATH, _now, atomic_update, read_db
from config import settings

# In-memory run status store (keyed by run_id)
runs: Dict[str, dict] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan: startup and shutdown events."""
    migrate_location_fields()
    # Backfill publish-tracking fields on legacy houses (idempotent).
    migrate_publish_fields()
    setup_scheduler(runs)
    yield


app = FastAPI(title="Mudate", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Performance middlewares ───────────────────────────────────────────────────
# Registration order matters: Starlette's last-added middleware ends up
# outermost, so ETag is registered first (inner — it hashes the raw JSON) and
# GZip second (outer — it compresses whatever the ETag layer produced).


@app.middleware("http")
async def _etag_middleware(request, call_next):
    """Weak ETag on GET JSON responses: unchanged payloads answer 304.

    The session payload is 1.7–2.6 MB; polling endpoints (runs, sessions)
    re-sent it in full even when nothing changed. Cache-Control: no-cache tells
    clients to revalidate before reusing a stored copy — which is what makes the
    conditional request (and therefore the 304) happen at all.
    """
    if request.method != "GET":
        return await call_next(request)
    response = await call_next(request)
    if response.status_code != 200:
        return response
    if "application/json" not in response.headers.get("content-type", ""):
        return response
    if response.headers.get("content-disposition", "").startswith("attachment"):
        # /api/admin/export-db: a 6 MB backup must stream, not be buffered and
        # rebuilt in memory just to hash it. (isinstance() is no help here —
        # BaseHTTPMiddleware hands back a _StreamingResponse, not the original
        # FileResponse.)
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    etag = 'W/"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    headers = {"etag": etag, "cache-control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    headers.update(dict(response.headers))
    headers["etag"] = etag
    return Response(
        content=body,
        status_code=response.status_code,
        headers=headers,
        background=response.background,
    )


# uvicorn serves everything uncompressed by default: index.html went over the
# wire as 132 KB (≈24 KB gzipped), app.js as 52 KB (≈13 KB).
app.add_middleware(GZipMiddleware, minimum_size=1000)


# ── Users & sessions ─────────────────────────────────────────────────────────

@app.get("/api/users/{username}", response_model=UserResponse)
async def get_user(username: str):
    """Devuelve los datos del usuario y sus sesiones ordenadas por última ejecución."""
    username = _validate_username(username)
    db = read_db()
    is_new = username not in db["users"]
    user_data = db["users"].get(username, {"sessions": {}})
    sessions = []
    for sid, session in user_data["sessions"].items():
        active = sum(
            1
            for hid in session.get("house_ids", [])
            if db["houses"].get(hid, {}).get("status") == "active"
        )
        sessions.append({**session, "active_count": active})
    sessions.sort(
        key=lambda s: s.get("last_executed") or s["created_at"], reverse=True
    )
    return {"username": username, "is_new": is_new, "country": user_data.get("country"), "sessions": sessions}


@app.post("/api/users/{username}", status_code=201, response_model=OkResponse)
async def create_user(username: str, body: CountryRequest):
    username = _validate_username(username)

    def update(db: dict):
        if username in db["users"]:
            raise HTTPException(409, "El usuario ya existe.")
        db["users"][username] = {"country": body.country, "sessions": {}}

    atomic_update(update)
    return {"ok": True}


@app.put("/api/users/{username}", response_model=OkResponse)
async def update_user_country(username: str, body: CountryRequest):
    username = _validate_username(username)

    def update(db: dict):
        user = db["users"].get(username)
        if user is None:
            raise HTTPException(404, "Usuario no encontrado.")
        user["country"] = body.country

    atomic_update(update)
    return {"ok": True}


@app.post("/api/users/{username}/sessions", status_code=201)
async def create_session(username: str, body: CreateSessionRequest):
    """Crea una nueva sesión de búsqueda para el usuario."""
    username = _validate_username(username)

    search_sources = []
    for s in body.search_sources:
        if s.engine not in settings.valid_engines:
            raise HTTPException(400, f"Invalid search engine: '{s.engine}'")
        search_sources.append({"engine": s.engine, "filter": s.filter})

    # Build label from engine names if not provided
    if not body.label:
        engines = list({s["engine"] for s in search_sources})
        body.label = " + ".join(e.capitalize() for e in engines)

    session_id = str(uuid.uuid4())
    now = _now()
    session = {
        "id": session_id,
        "created_at": now,
        "last_executed": None,
        "search_sources": search_sources,
        "label": body.label,
        "province": body.province,
        "house_ids": [],
    }

    def update(db: dict):
        user = db["users"].get(username)
        if user is None:
            raise HTTPException(404, "Primero creá el usuario y definí su país.")
        if not (user.get("country") or "").strip():
            raise HTTPException(400, "Primero definí el país del usuario.")
        user["sessions"][session_id] = session

    atomic_update(update)
    return session


@app.get("/api/users/{username}/sessions/{session_id}", response_model=SessionResponse)
async def get_session(username: str, session_id: str):
    """Devuelve una sesión con sus propiedades asociadas."""
    username = _validate_username(username)
    db = read_db()
    session = _session_or_404(db, username, session_id)
    country = db["users"][username].get("country")
    houses = [scoped_house(db["houses"][hid], country, session.get("province"))
              for hid in session["house_ids"] if hid in db["houses"]]
    return {**session, "houses": houses}


@app.get("/api/users/{username}/houses", response_model=AllHousesResponse)
async def get_all_houses(username: str):
    """Devuelve todas las propiedades del usuario entre todas sus búsquedas.

    Una propiedad que aparece en más de una búsqueda se guarda una sola vez en
    db.json, así que la unión se deduplica por internal_id.
    """
    username = _validate_username(username)
    db = read_db()
    user_data = db["users"].get(username, {"sessions": {}})
    sessions = list(user_data.get("sessions", {}).values())
    sessions.sort(key=lambda s: s.get("last_executed") or s["created_at"], reverse=True)
    seen = set()
    houses = []
    for session in sessions:
        for hid in session.get("house_ids", []):
            if hid in seen:
                continue
            seen.add(hid)
            house = db["houses"].get(hid)
            if house is not None:
                houses.append(scoped_house(house, user_data.get("country"), house.get("province"), hide_unsafe=False))
    return {"houses": houses}


@app.delete("/api/users/{username}/sessions/{session_id}", response_model=OkResponse)
async def delete_session(username: str, session_id: str):
    """Elimina una sesión y todas sus propiedades asociadas."""
    username = _validate_username(username)
    def update(db: dict):
        session = _session_or_404(db, username, session_id)
        for hid in session.get("house_ids", []):
            db["houses"].pop(hid, None)
        del db["users"][username]["sessions"][session_id]
    atomic_update(update)
    return {"ok": True}


@app.put("/api/users/{username}/sessions/{session_id}", response_model=OkResponse)
async def update_session(username: str, session_id: str, body: UpdateSessionRequest):
    """Actualiza los filtros de búsqueda o etiqueta de una sesión."""
    username = _validate_username(username)
    def update(db: dict):
        session = _session_or_404(db, username, session_id)
        if body.search_sources is not None:
            session["search_sources"] = [{"engine": s.engine, "filter": s.filter} for s in body.search_sources]
        if body.label is not None:
            session["label"] = body.label
        if "province" in body.model_fields_set:
            if body.province is None:
                raise HTTPException(400, "La provincia es obligatoria.")
            session["province"] = body.province

    atomic_update(update)
    return {"ok": True}


@app.post("/api/users/{username}/sessions/{session_id}/run", response_model=RunCreatedResponse)
async def run_session(
    username: str, session_id: str, background_tasks: BackgroundTasks
):
    """Lanza un scraping en background para la sesión indicada."""
    username = _validate_username(username)
    db = read_db()
    session = _session_or_404(db, username, session_id)

    # Check if a run is already active for this session
    for r in runs.values():
        if r.get("session_id") == session_id and r.get("status") == "running":
            return {"run_id": r["id"], "already_running": True}

    _prune_runs(runs)
    run_id = str(uuid.uuid4())
    runs[run_id] = make_run(run_id, session_id=session_id, triggered_by="manual")
    background_tasks.add_task(
        run_scrape,
        session=session,
        username=username,
        run_id=run_id,
        runs=runs,
    )
    return {"run_id": run_id}


@app.patch("/api/houses/bulk", response_model=OkResponse)
async def bulk_update_houses(body: BulkReviewRequest):
    """Actualiza el review de varias propiedades en UNA sola escritura.

    Registered before /api/houses/{house_id} so "bulk" isn't swallowed by the
    path parameter. One PATCH per house meant N full rewrites of db.json
    (~4 s and 320 MB of writes for 50 selected houses).
    """
    if body.house_ids:
        def update(db: dict):
            for hid in body.house_ids:
                house = db["houses"].get(hid)
                if house is not None:
                    house["review"] = body.review
        atomic_update(update)
    return {"ok": True}


@app.patch("/api/houses/{house_id}", response_model=OkResponse)
async def update_house(house_id: str, body: UpdateHouseRequest):
    """Actualiza review, notas o dirección manual de una propiedad."""
    def update(db: dict):
        if house_id not in db["houses"]:
            raise HTTPException(404, "House not found")
        if "review" in body.model_fields_set:
            db["houses"][house_id]["review"] = body.review
        if "notes" in body.model_fields_set:
            db["houses"][house_id]["notes"] = body.notes
        if "manual_address" in body.model_fields_set:
            db["houses"][house_id]["manual_address"] = body.manual_address
            db["houses"][house_id]["geocode_failed"] = False
            db["houses"][house_id].pop("geocode_provider", None)
            db["houses"][house_id].pop("geocode_precision", None)
            db["houses"][house_id].pop("geocode_attribution", None)
            db["houses"][house_id].pop("geocode_attribution_url", None)
            db["houses"][house_id]["lat"] = None
            db["houses"][house_id]["lng"] = None
    atomic_update(update)
    return {"ok": True}


@app.get("/api/houses/{house_id}", response_model=Dict[str, Any])
async def get_house(house_id: str, username: str = None, session_id: str = None):
    """Devuelve los datos completos de una propiedad."""
    db = read_db()
    house = db["houses"].get(house_id)
    if not house:
        raise HTTPException(404, "House not found")
    if username:
        country, province = _house_scope(db, house_id, username, session_id)
        return scoped_house(house, country, province, hide_unsafe=bool(session_id))
    if session_id:
        raise HTTPException(400, "Indicá el usuario de la búsqueda.")
    return house


@app.post("/api/houses/{house_id}/geocode", response_model=GeocodeResponse)
async def geocode_house(house_id: str, background_tasks: BackgroundTasks, username: str = None, session_id: str = None):
    """Lanza la geocodificación de una propiedad individual."""
    db = read_db()
    house = db["houses"].get(house_id)
    if not house:
        raise HTTPException(404, "House not found")
    if not username:
        raise HTTPException(400, "Indicá el usuario para geocodificar.")
    username = _validate_username(username)
    country, province = _house_scope(db, house_id, username, session_id)
    country, province = _require_scope(country, province)
    address = house.get("manual_address") or house.get("address")
    if not address:
        return {"run_id": None, "already_done": True}
    if coordinate_status(house.get("lat"), house.get("lng"), country, province) == "verified":
        return {"run_id": None, "already_done": True}

    _prune_runs(runs)
    run_id = str(uuid.uuid4())
    runs[run_id] = make_run(run_id, total=1, message="Geocodificando…", triggered_by="geocode_single")
    # force=True: an explicit single-house geocode bypasses the negative
    # address cache (the address may have just changed, or the user is retrying).
    background_tasks.add_task(run_geocode, house_ids=[house_id], run_id=run_id, runs=runs, force=True,
                              username=username, session_id=session_id, country=country, province=province)
    return {"run_id": run_id, "already_done": False}


@app.get("/api/runs/{run_id}", response_model=RunResponse)
async def get_run(run_id: str):
    """Devuelve el estado de un scraping o geocodificación en curso."""
    if run_id not in runs:
        raise HTTPException(404, "Run not found")
    return runs[run_id]


@app.delete("/api/runs/{run_id}", response_model=OkResponse)
async def cancel_run(run_id: str):
    """Cancela un scraping o geocodificación en curso."""
    if run_id not in runs:
        raise HTTPException(404, "Run not found")
    run = runs[run_id]
    if run.get("status") == "running":
        run["cancelled"] = True
        run["status"] = "cancelled"
        run["message"] = "Cancelado por el usuario."
        run["finished_at"] = _now()
    return {"ok": True}


# ── Geocoding ────────────────────────────────────────────────────────────────

@app.post("/api/users/{username}/sessions/{session_id}/geocode", response_model=GeocodeResponse)
async def geocode_session(
    username: str, session_id: str, background_tasks: BackgroundTasks,
    force: bool = False,
):
    """Lanza la geocodificación en background para todas las propiedades de la sesión."""
    username = _validate_username(username)
    db = read_db()
    session = _session_or_404(db, username, session_id)
    country, province = _require_scope(db["users"][username].get("country"), session.get("province"))

    # Check if a geocode run is already active for this session
    for r in runs.values():
        if r.get("session_id") == session_id and r.get("triggered_by") == "geocode" and r.get("status") == "running":
            return {"run_id": r["id"], "already_running": True, "already_done": False}

    needs_api: List[str] = []
    for hid in session.get("house_ids", []):
        house = db["houses"].get(hid)
        if not house or not (house.get("manual_address") or house.get("address")):
            continue
        if coordinate_status(house.get("lat"), house.get("lng"), country, province) == "verified":
            continue  # already inside the search's province
        if house.get("geocode_failed") and not force:
            continue  # previously failed, skip unless forced
        needs_api.append(hid)

    if not needs_api:
        return {"run_id": None, "already_done": True}

    _prune_runs(runs)
    run_id = str(uuid.uuid4())
    runs[run_id] = make_run(
        run_id,
        session_id=session_id,
        total=len(needs_api),
        message="Geocodificando direcciones…",
        triggered_by="geocode",
    )
    background_tasks.add_task(run_geocode, house_ids=needs_api, run_id=run_id, runs=runs, force=force,
                              username=username, session_id=session_id, country=country, province=province)
    return {"run_id": run_id, "already_done": False}


# ── Deduplication ────────────────────────────────────────────────────────────────────────────────

@app.post("/api/users/{username}/sessions/{session_id}/deduplicate/preview", response_model=DedupPreviewResponse)
async def dedup_preview(username: str, session_id: str):
    """Encuentra propiedades duplicadas en la sesión usando fuzzy matching."""
    username = _validate_username(username)
    db = read_db()
    session = _session_or_404(db, username, session_id)
    # CPU-bound (O(N²) over up to ~1000 houses): run in a thread so the event
    # loop — and the run/geocode polling — keeps serving requests meanwhile.
    groups = await asyncio.to_thread(find_duplicates, session, username)
    return {"groups": groups}


@app.post("/api/users/{username}/sessions/{session_id}/deduplicate/apply", response_model=DedupApplyResponse)
async def dedup_apply(username: str, session_id: str, body: DedupApplyRequest = Body(default_factory=DedupApplyRequest)):
    """Elimina propiedades duplicadas de la sesión, manteniendo la del primer provider."""
    username = _validate_username(username)
    db = read_db()
    session = _session_or_404(db, username, session_id)
    all_groups = await asyncio.to_thread(find_duplicates, session, username)
    if body.selected_groups is not None:
        groups = [all_groups[i] for i in body.selected_groups if 0 <= i < len(all_groups)]
    else:
        groups = all_groups
    if not groups:
        return {"removed_count": 0}
    removed = apply_dedup(session, username, groups)
    return {"removed_count": removed}


# ── Same-engine dedup (reactivation detection) ───────────────────────────────

@app.post(
    "/api/users/{username}/sessions/{session_id}/same-engine-dedup/preview",
    response_model=SameEngineDedupPreviewResponse,
)
async def same_engine_dedup_preview(username: str, session_id: str):
    """Detecta propiedades reactivadas por el mismo portal (agente desactivó y volvió a publicar)."""
    username = _validate_username(username)
    db = read_db()
    session = _session_or_404(db, username, session_id)
    groups = await asyncio.to_thread(find_same_engine_duplicates, session, username)
    return {"groups": groups}


@app.post(
    "/api/users/{username}/sessions/{session_id}/same-engine-dedup/apply",
    response_model=SameEngineDedupApplyResponse,
)
async def same_engine_dedup_apply(
    username: str,
    session_id: str,
    body: SameEngineDedupApplyRequest = Body(default_factory=SameEngineDedupApplyRequest),
):
    """Fusiona propiedades reactivadas: conserva la original y transfiere datos de la nueva."""
    username = _validate_username(username)
    db = read_db()
    session = _session_or_404(db, username, session_id)
    all_groups = await asyncio.to_thread(find_same_engine_duplicates, session, username)
    if body.selected_groups is not None:
        groups = [all_groups[i] for i in body.selected_groups if 0 <= i < len(all_groups)]
    else:
        groups = all_groups
    if not groups:
        return {"merged_count": 0}
    merged = apply_same_engine_dedup(session, username, groups)
    return {"merged_count": merged}


# ── DB export ────────────────────────────────────────────────────────────────

@app.get("/api/admin/export-db")
async def export_db() -> FileResponse:
    """Descarga una copia de respaldo de la base de datos."""
    if not os.path.exists(DB_PATH):
        raise HTTPException(404, "Database file not found")
    return FileResponse(
        DB_PATH,
        media_type="application/json",
        filename="db-backup.json",
    )


@app.post("/api/admin/import-db", response_model=OkResponse)
async def import_db(file: UploadFile = File(...)):
    """Importa un respaldo JSON reemplazando la base de datos actual."""
    # 1. Filename check
    if file.filename != "db-backup.json":
        raise HTTPException(
            400,
            f"El archivo debe llamarse 'db-backup.json' (recibido: '{file.filename}'). "
            "Renombrá el archivo antes de importar.",
        )

    content = await file.read()

    if len(content) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(400, "File too large (max 50 MB)")

    # 2. JSON validity check
    try:
        data = json.loads(content)
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"JSON inválido: {e}")

    if not isinstance(data, dict):
        raise HTTPException(400, "El archivo no contiene un objeto JSON válido.")

    # 3. Required keys check
    required = {"users", "houses"}
    missing = required - set(data.keys())
    if missing:
        raise HTTPException(
            400,
            f"Faltan claves requeridas en el archivo: {', '.join(sorted(missing))}. "
            "¿Es realmente un backup de Mudate?",
        )

    # Old backups receive the same idempotent backfill before being imported.
    apply_location_backfill(data)

    # 4. Atomic replace. Compact like atomic_update() writes it, so the file
    # has one format whether it came from a restore or from a save.
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=os.path.dirname(DB_PATH), delete=False
    ) as tmp:
        json.dump(data, tmp, ensure_ascii=False)
        tmp_path = tmp.name
    os.replace(tmp_path, DB_PATH)

    return {"ok": True}


# ── Clear geo data ───────────────────────────────────────────────────────────

@app.delete("/api/users/{username}/sessions/{session_id}/geodata", response_model=OkResponse)
async def clear_geodata(username: str, session_id: str):
    """Borra las coordenadas geográficas de todas las propiedades de la sesión."""
    username = _validate_username(username)
    def update(db: dict):
        session = _session_or_404(db, username, session_id)
        for hid in session.get("house_ids", []):
            if hid in db["houses"]:
                db["houses"][hid]["lat"] = None
                db["houses"][hid]["lng"] = None
                db["houses"][hid]["geocode_failed"] = False
                db["houses"][hid].pop("geocode_provider", None)
                db["houses"][hid].pop("geocode_precision", None)
                db["houses"][hid].pop("geocode_attribution", None)
                db["houses"][hid].pop("geocode_attribution_url", None)
    atomic_update(update)
    return {"ok": True}


# ── Scheduler status ─────────────────────────────────────────────────────────

@app.get("/api/scheduler", response_model=SchedulerResponse)
async def scheduler_status():
    """Devuelve el estado del programador de tareas."""
    return get_scheduler_status()


# ── Helpers ──────────────────────────────────────────────────────────────────

def _prune_runs(runs: dict, max_age_hours: int = settings.run_prune_hours) -> None:
    """Remove finished runs older than max_age_hours to prevent unbounded growth."""
    from datetime import timedelta
    from datetime import timezone
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    stale = [
        rid for rid, r in runs.items()
        if r.get("status") != "running" and r.get("finished_at")
        and datetime.fromisoformat(r["finished_at"].rstrip("Z")) < cutoff
    ]
    for rid in stale:
        del runs[rid]

def _validate_username(username: str) -> str:
    username = username.lower()
    if not re.match(r"^[a-zA-Z0-9_-]{1,32}$", username):
        raise HTTPException(
            400, "Username can only contain letters, numbers, _ and - (max 32 chars)"
        )
    return username


def _session_or_404(db: dict, username: str, session_id: str) -> dict:
    user = db.get("users", {}).get(username)
    if not user:
        raise HTTPException(404, f"User '{username}' not found")
    session = user.get("sessions", {}).get(session_id)
    if not session:
        raise HTTPException(404, f"Session '{session_id}' not found")
    return session


def _require_scope(country: str, province: str):
    if not country or not province:
        raise HTTPException(400, "Definí el país del usuario y la provincia de la búsqueda para geocodificar.")
    scope = resolve_scope(country, province)
    if scope is None:
        raise HTTPException(400, "No se reconoce el país o la provincia; por ahora se admiten provincias de Argentina.")
    return scope


def _house_scope(db: dict, house_id: str, username: str, session_id: str = None):
    username = _validate_username(username)
    user = db.get("users", {}).get(username)
    if user is None:
        raise HTTPException(404, "Usuario no encontrado.")
    if session_id:
        session = _session_or_404(db, username, session_id)
        if house_id not in session.get("house_ids", []):
            raise HTTPException(404, "La propiedad no pertenece a esta búsqueda.")
        return user.get("country"), session.get("province")
    if not any(house_id in s.get("house_ids", []) for s in user.get("sessions", {}).values()):
        raise HTTPException(404, "La propiedad no pertenece al usuario.")
    return user.get("country"), db["houses"][house_id].get("province")


# ── Static files (frontend) ───────────────────────────────────────────────────

_frontend = os.path.join(os.path.dirname(__file__), "..", "frontend")
if os.path.isdir(_frontend):
    app.mount("/", StaticFiles(directory=_frontend, html=True), name="static")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8010, reload=True)
