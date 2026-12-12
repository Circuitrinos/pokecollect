"""
TCGdex-Katalog: durchsuchbares Nachschlagewerk aller Karten.
Read-only; per Stern auf die Wunschliste / in Sammlungen übernehmbar.
"""

import math

from fastapi import APIRouter, BackgroundTasks, Body, Depends, File, Form, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.schemas._grenzen import PG_INTEGER_MAX
from app.api.deps import require_admin
from app.database import get_db, run_with_session
from app.domain.pokedex import GEN_RANGES
from app.domain.search import parse_kurzcode
from app.models.card import PokemonCard
from app.models.tcgdex_catalog import TcgdexCatalog
from app.schemas.catalog import CatalogAddRequest, CatalogDetail, CatalogItem, CatalogListResponse, ManualCatalogCard
from app.services import catalog as catalog_svc, catalog_images, catalog_manual, picture_finder, pokemon_com, regulation, sorting, tcgdex
from app.services import bild_spiegel
from app.services.set_names import english_set_names
from app.services.set_sync import sync_sets
from app.services.settings import get_setting

router = APIRouter(prefix="/catalog", tags=["catalog"])

# Sortierschlüssel des Katalogs: (Spalte, absteigend?) in Grundrichtung
_CATALOG_SORT_KEYS = {
    "set": [(TcgdexCatalog.set_id, False), (TcgdexCatalog.local_id_num, False), (TcgdexCatalog.local_id, False)],
    "name": [(TcgdexCatalog.name, False)],
    "dex": [(TcgdexCatalog.dex_id, False)],
}
_CATALOG_SORT_THEN = {"dex": ["set"]}

@router.get("", response_model=CatalogListResponse)
def list_catalog(
    request: Request,
    q: str | None = None,
    set_code: str | None = None,
    set_id: str | None = None,
    illustrator: str | None = None,
    generation: int | None = None,
    region: str | None = None,   # "west" | "ja" | … (None = alle)
    sort: str = Query("set", pattern="^(set|name|dex)$"),
    reverse: bool = False,   # Reihenfolge umkehren; fehlende Werte bleiben am Ende
    then: str = Query("", max_length=60, pattern=sorting.then_pattern(("set", "name", "dex"))),   # Untersortierungen
    lang: str = Query("DE", pattern="^(DE|EN)$"),   # UI-Sprache: Sortieren nach Name auf Englisch = englischer Name
    no_image: bool = False,   # nur Karten ohne Bild („Bild finden")
    # #117: ohne Obergrenze sprengte (page-1)*limit den OFFSET (bigint) → 500
    page: int = Query(1, ge=1, le=PG_INTEGER_MAX),
    limit: int = Query(60, ge=1, le=500),
    db: Session = Depends(get_db),
):
    query = select(TcgdexCatalog)
    if q:
        # Kurzcode „PFL 001" → Set-Kürzel + Nummer, aber nur wenn das Kürzel
        # wirklich ein Set im Katalog ist (sonst kapert „Mew 151" die
        # Namenssuche). Andernfalls normale Volltextsuche.
        kc = parse_kurzcode(q)
        kc_hit = False
        if kc:
            exists = db.scalar(
                select(TcgdexCatalog.card_id)
                .where(TcgdexCatalog.set_code == kc.code)
                .limit(1)
            )
            if exists:
                query = query.where(
                    TcgdexCatalog.set_code == kc.code,
                    func.ltrim(TcgdexCatalog.local_id, "0") == kc.nr,
                )
                kc_hit = True
        if not kc_hit:
            term = f"%{q.strip()}%"
            query = query.where(or_(
                TcgdexCatalog.name.ilike(term),
                TcgdexCatalog.name_en.ilike(term),
                TcgdexCatalog.illustrator.ilike(term),
                TcgdexCatalog.local_id.ilike(term),
            ))
    if set_code:
        query = query.where(TcgdexCatalog.set_code == set_code)
    if set_id:
        query = query.where(TcgdexCatalog.set_id == set_id)
    if region:
        query = query.where(TcgdexCatalog.region == region)
    if no_image:
        query = query.where(TcgdexCatalog.image_url.is_(None), TcgdexCatalog.image_pfad.is_(None))
    if illustrator:
        query = query.where(TcgdexCatalog.illustrator.ilike(f"%{illustrator}%"))
    if generation and generation in GEN_RANGES:
        lo, hi = GEN_RANGES[generation]
        query = query.where(TcgdexCatalog.dex_id.between(lo, hi))

    keys = _CATALOG_SORT_KEYS
    if lang == "EN":   # „Icognito V" heißt auf Englisch „Unown V" — so auch sortieren
        keys = {**keys, "name": [(func.coalesce(TcgdexCatalog.name_en, TcgdexCatalog.name), False)]}
    query = query.order_by(*sorting.order_clauses(keys, sort, reverse, then, _CATALOG_SORT_THEN,
                                                  last=TcgdexCatalog.card_id))

    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.offset((page - 1) * limit).limit(limit)).all()

    # Besitz-/Pokédex-Status der angezeigten Karten ermitteln (grüner/roter
    # Punkt). CASE-TOLERANT (#67): der Scan schreibt TCGdex-IDs klein
    # („me03-029"), der JP-Katalog führt sie groß — sonst gälte eine
    # scan-erfasste JP-Karte hier als nicht besessen. Beidseitig upper();
    # die Katalog-Seite hat dafür den Ausdrucks-Index (v1.7.3), die
    # Karten-Seite bekommt ihn in den Light-Migrations.
    ids_upper = {r.card_id.upper() for r in rows if r.card_id}
    owned_ids: set[str] = set()
    pokedex_ids: set[str] = set()
    if ids_upper:
        owned_ids = set(db.scalars(
            select(func.upper(PokemonCard.tcgdex_card_id)).where(
                func.upper(PokemonCard.tcgdex_card_id).in_(ids_upper),
                PokemonCard.besessen == True)  # noqa: E712
        ).all())
        pokedex_ids = set(db.scalars(
            select(func.upper(PokemonCard.tcgdex_card_id)).where(
                func.upper(PokemonCard.tcgdex_card_id).in_(ids_upper),
                PokemonCard.im_pokedex == True)  # noqa: E712
        ).all())

    base_url = str(request.base_url)
    set_en = english_set_names(db, (r.set_id for r in rows))
    items = []
    for r in rows:
        ci = CatalogItem.model_validate(r)
        ci.set_name_en = set_en.get(r.set_id)
        # #43: lokal gecachtes Bild bevorzugen, sonst unverändert die CDN-URL
        # (EINE Hilfsfunktion für Liste/Detail/Soll-Slots, DRY).
        ci.image_url = catalog_images.resolve_catalog_image_url(r.image_pfad, r.image_url, base_url)
        if not ci.image_url and r.region == "west":
            cands = pokemon_com.candidate_urls(r.set_id, r.local_id)
            ci.image_fallback = cands[0] if cands else None
        key = r.card_id.upper() if r.card_id else ""
        ci.owned = key in owned_ids
        ci.in_pokedex = key in pokedex_ids
        items.append(ci)

    return CatalogListResponse(
        items=items, total=total, page=page, limit=limit,
        pages=math.ceil(total / limit) if total else 1,
    )


@router.get("/meta")
def catalog_meta(db: Session = Depends(get_db), standard: bool = Query(False)):
    total = db.scalar(select(func.count()).select_from(TcgdexCatalog)) or 0
    enriched = db.scalar(
        select(func.count()).select_from(TcgdexCatalog).where(TcgdexCatalog.enriched == True)  # noqa: E712
    ) or 0
    # #43: Zahl der bereits lokal gecachten Katalogbilder — die Größenschätzung
    # (Stufe "all") rechnet das Frontend aus `total` (kein zweites Backend-Feld
    # für dieselbe Information, DRY).
    cached_images = db.scalar(
        select(func.count()).select_from(TcgdexCatalog).where(TcgdexCatalog.image_pfad.isnot(None))
    ) or 0
    out = {"total": int(total), "enriched": int(enriched), "cached_images": int(cached_images)}
    if standard:
        # Bild-Cache-Stufe "standard" (Admin): wie viele Standard-legale Drucke (mit
        # Reprints) es gibt und wie viele davon schon lokal liegen. Nur auf Anfrage —
        # die Rechnung geht über den ganzen Katalog, die Katalogseite braucht sie nicht.
        legal = regulation.standard_catalog_ids(db)
        rows = [r for r in db.execute(select(TcgdexCatalog.card_id, TcgdexCatalog.image_pfad,
                                             TcgdexCatalog.image_url)
                                      .where(TcgdexCatalog.region == "west")).all()
                if r.card_id in legal and (r.image_pfad or r.image_url)]
        out["standard_total"] = len(rows)
        out["standard_cached"] = sum(1 for r in rows if r.image_pfad)
    return out


@router.post("/sync", dependencies=[Depends(require_admin)])
async def trigger_catalog_sync(background_tasks: BackgroundTasks):
    """Sets voll-syncen + Katalog-Basis aufbauen (Hintergrund). Danach ggf. /enrich."""
    async def _job(db: Session):
        await sync_sets()
        await catalog_svc.sync_catalog(db)
    background_tasks.add_task(run_with_session, _job)
    return {"detail": "Katalog-Sync gestartet (Sets + Katalog-Basis) – läuft im Hintergrund."}


@router.get("/regulation")
def regulation_status(db: Session = Depends(get_db)):
    """Stand der Regulation Marks: niedrigstes Standard-Zeichen + offene Zeilen."""
    return regulation.status(db)


@router.post("/regulation", dependencies=[Depends(require_admin)])
async def trigger_regulation_backfill(background_tasks: BackgroundTasks):
    """Regulation Marks für eigene Karten jetzt nachholen (Hintergrund), danach
    einen Schwung Trainer/Energie für die Reprint-Regel und den Rotations-
    Abgleich mit TCGdex (sonst nächtlich)."""
    async def _job(db: Session):
        await regulation.backfill_catalog(db, limit=5000, owned_only=True)
        await regulation.backfill_catalog(db, limit=3000)
        await regulation.check_rotation(db)
    background_tasks.add_task(run_with_session, _job)
    return {"detail": "Regulation Marks werden im Hintergrund geladen."}


# Das Enrichment (Volldetails) läuft täglich im Katalog-Cron in Etappen —
# die manuellen POST /catalog/enrich(-all)-Endpoints wurden entfernt (Issue #12).


# ── Von Hand angelegte Karten (Admin): TCGdex kennt sie noch nicht ─────────────

@router.get("/manual", dependencies=[Depends(require_admin)])
def manual_cards(request: Request, db: Session = Depends(get_db)):
    rows = catalog_manual.list_cards(db)
    set_en = english_set_names(db, list({r.set_id for r in rows if r.set_id}))
    return {
        "items": [{
            "card_id": r.card_id, "name": r.name_en or r.name, "set_id": r.set_id, "set_code": r.set_code,
            "set_name": set_en.get(r.set_id) or r.set_name, "local_id": r.local_id, "category": r.category,
            "rarity": r.rarity, "image_url": catalog_images.resolve_catalog_image_url(
                r.image_pfad, r.image_url, str(request.base_url)),
            "linked": catalog_manual.linked_cards(db, r.card_id),
        } for r in rows],
        "rarities": catalog_manual.rarities(db),
        "marks": catalog_manual.marks(db),
    }


@router.post("/manual", dependencies=[Depends(require_admin)], status_code=201)
async def add_manual_card(req: ManualCatalogCard, db: Session = Depends(get_db)):
    try:
        row = catalog_manual.add_card(db, **req.model_dump())
    except catalog_manual.ManualCardError as exc:
        raise HTTPException(status_code=409 if exc.existing else 422,
                            detail={"message": str(exc), "card_id": exc.existing})
    await catalog_manual.tell_matcher()
    return {"card_id": row.card_id}


@router.delete("/manual/{card_id}", dependencies=[Depends(require_admin)], status_code=204)
def remove_manual_card(card_id: str, db: Session = Depends(get_db)):
    try:
        catalog_manual.remove_card(db, card_id)
    except catalog_manual.ManualCardError as exc:
        raise HTTPException(status_code=409 if exc.existing else 404,
                            detail={"message": str(exc), "card_id": exc.existing})


@router.get("/illustrators")
def list_illustrators(db: Session = Depends(get_db)):
    """Alle bekannten Illustratoren (für das Filter-Dropdown)."""
    rows = db.scalars(
        select(TcgdexCatalog.illustrator)
        .where(TcgdexCatalog.illustrator.isnot(None))
        .distinct()
        .order_by(TcgdexCatalog.illustrator)
    ).all()
    return [r for r in rows if r]


@router.get("/{card_id}/detail", response_model=CatalogDetail)
async def catalog_card_detail(
    card_id: str, request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db),
):
    """Angereichertes Katalog-Detail fürs Popup: die gespeicherte Zeile plus ein
    LIVE-Abruf bei TCGdex (Regionssprache) — füllt fehlende Felder (dex/rarity/
    illustrator/kategorie/varianten) noch nicht angereicherter Karten und liefert
    aktuelle Preise (€ Cardmarket + $ TCGplayer). Read-only, fehlertolerant: bei
    TCGdex-Ausfall kommen die gespeicherten Felder ohne Preise zurück.

    #43: cached bei Bedarf das Katalogbild NACH dem Response-Versand (Background-
    Task, siehe catalog_images.cache_one_on_demand) — GET bleibt lesend/schnell,
    die Stufe entscheidet NUR, ob der Task überhaupt registriert wird."""
    row = db.get(TcgdexCatalog, card_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Karte nicht im Katalog")

    detail = CatalogDetail.model_validate(row)
    detail.set_name_en = english_set_names(db, [row.set_id]).get(row.set_id)
    # #43: lokal gecachtes Bild bevorzugen, sonst unverändert die CDN-URL.
    detail.image_url = catalog_images.resolve_catalog_image_url(
        row.image_pfad, row.image_url, str(request.base_url))
    # Case-tolerant wie in der Liste (#67)
    cid_upper = card_id.upper()
    detail.owned = bool(db.scalar(select(PokemonCard.id).where(
        func.upper(PokemonCard.tcgdex_card_id) == cid_upper,
        PokemonCard.besessen == True).limit(1)))  # noqa: E712
    detail.in_pokedex = bool(db.scalar(select(PokemonCard.id).where(
        func.upper(PokemonCard.tcgdex_card_id) == cid_upper,
        PokemonCard.im_pokedex == True).limit(1)))  # noqa: E712

    try:
        tc = await tcgdex.get_card(card_id, catalog_svc._catalog_lang(row.region))
    except Exception:
        tc = None  # externe Quelle darf das Popup nicht kippen
    if tc:
        # Fehlende (noch nicht angereicherte) Felder aus dem Live-Abruf auffüllen.
        if detail.dex_id is None:
            detail.dex_id = tc.dex_id
        detail.rarity = detail.rarity or tc.rarity
        detail.illustrator = detail.illustrator or tc.illustrator
        detail.category = detail.category or tc.category
        detail.regulation_mark = detail.regulation_mark or regulation.norm_mark(tc.regulationMark)
        if tc.variants:
            if detail.variants_normal is None:
                detail.variants_normal = tc.variants.normal
            if detail.variants_reverse is None:
                detail.variants_reverse = tc.variants.reverse
            if detail.variants_holo is None:
                detail.variants_holo = tc.variants.holo
            if detail.variants_firstedition is None:
                detail.variants_firstedition = tc.variants.firstEdition
        # „Beides": model_validate hat oben die GECACHTEN Preise + Zeitstempel
        # gesetzt; ein frischer Live-€ überschreibt sie (mit low/trend). Für $ hat
        # der Live-Abruf bei JP-Karten None → der aus TCGCSV gecachte $ bleibt.
        pr = catalog_svc.catalog_prices(tc.pricing)
        if pr["eur"] is not None:
            detail.price_eur = pr["eur"]
            detail.price_eur_low = pr["eur_low"]
            detail.price_eur_trend = pr["eur_trend"]
            detail.price_eur_updated = pr["eur_updated"]
        if pr["usd"] is not None:
            detail.price_usd = pr["usd"]
            detail.price_usd_updated = pr["usd_updated"]

    # #43: On-demand-Cache NUR registrieren, wenn die Stufe überhaupt Downloads
    # erlaubt — bei "urls" (Default) bleibt der Detail-GET ohne jede
    # Schreib-Nebenwirkung. Die feinere Prüfung (welche Karten "owned" erlaubt)
    # macht der Task selbst (stage_allows), mit dem zu diesem Zeitpunkt
    # frischesten Setting-Wert. Panel-Nacharbeit #43: UND nur, wenn die Zeile
    # noch keinen Pfad hat (row liegt hier bereits vor, ganz oben geladen) —
    # spart je Popup-Öffnung einer längst gecachten Karte eine No-op-
    # Background-Session (der Task würde ohnehin sofort an
    # cache_one_on_demand()s eigenem Bereits-gecacht-Check verpuffen, aber
    # erst NACH dem Session-Aufbau).
    stage = get_setting(db, "catalog_image_cache_level")
    if stage != "urls" and not row.image_pfad:
        background_tasks.add_task(catalog_images.cache_one_on_demand, card_id)

    return detail


# ── Bild finden (Admin): Vorschläge aus offenen Quellen, eingefügte Bilder ──

class PictureRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=500)


def _catalog_row(db: Session, card_id: str) -> TcgdexCatalog:
    row = db.get(TcgdexCatalog, card_id) or db.scalars(
        select(TcgdexCatalog).where(func.upper(TcgdexCatalog.card_id) == card_id.upper())).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Karte nicht im Katalog")
    return row


def _picture_result(db: Session, row: TcgdexCatalog, request: Request, updated: int) -> dict:
    return {"image_url": catalog_images.resolve_catalog_image_url(row.image_pfad, row.image_url, str(request.base_url)),
            "image_source": row.image_source, "cards_updated": updated}


@router.get("/{card_id}/pictures", dependencies=[Depends(require_admin)])
async def picture_candidates(card_id: str, request: Request, db: Session = Depends(get_db)):
    """Bildvorschläge für eine Katalogkarte und der Suchbegriff für die Websuche."""
    row = _catalog_row(db, card_id)
    cands = await picture_finder.candidates(row)
    set_en = english_set_names(db, [row.set_id]).get(row.set_id)
    query = " ".join(x for x in (row.name_en or row.name, set_en or row.set_name, row.local_id, "pokemon card") if x)
    return {
        "card_id": row.card_id,
        "current": catalog_images.resolve_catalog_image_url(row.image_pfad, row.image_url, str(request.base_url)),
        "query": query,
        "candidates": [{**c, "spiegel": bild_spiegel.spiegel_pfad(c["url"])} for c in cands],
    }


@router.post("/{card_id}/picture", dependencies=[Depends(require_admin)])
async def use_picture(card_id: str, req: PictureRequest, request: Request, db: Session = Depends(get_db)):
    """Einen Vorschlag (erlaubter Bild-Host) als Katalogbild übernehmen; eigene Karten ohne Bild bekommen es auch."""
    row = _catalog_row(db, card_id)
    if not tcgdex.is_allowed_image_url(req.url):
        raise HTTPException(status_code=422, detail="Bildadresse nicht erlaubt")
    if await bild_spiegel.datei_fuer(req.url) is None:
        raise HTTPException(status_code=404, detail="Bild nicht verfügbar")
    updated = picture_finder.use_url(db, row, req.url)
    await catalog_manual.tell_matcher()   # z. B. von Hand angelegt: der Scanner lernt das Bild
    return _picture_result(db, row, request, updated)


@router.post("/{card_id}/picture/upload", dependencies=[Depends(require_admin)])
async def upload_picture(card_id: str, request: Request, file: UploadFile = File(...), db: Session = Depends(get_db)):
    """Eingefügtes oder hochgeladenes Bild (z. B. aus der Bildersuche kopiert) als Katalogbild speichern."""
    row = _catalog_row(db, card_id)
    data = await file.read(picture_finder.MAX_BYTES + 1)
    if len(data) > picture_finder.MAX_BYTES:
        raise HTTPException(status_code=413, detail="Bild zu groß (max. 15 MB)")
    try:
        updated = picture_finder.store_upload(db, row, data)
    except ValueError:
        raise HTTPException(status_code=400, detail="Bilddatei konnte nicht verarbeitet werden")
    await catalog_manual.tell_matcher()   # Karte ohne TCGdex-Bild: der Scanner lernt das hochgeladene
    return _picture_result(db, row, request, updated)


@router.post("/{card_id}/picture/outline", dependencies=[Depends(require_admin)])
async def picture_outline(card_id: str, file: UploadFile = File(...), quad: str = Form(""),
                          db: Session = Depends(get_db)):
    """Bild zuschneiden (Bild-Finder): grobe Ecken an die Kartenkanten anlegen — über das
    Artwork gleichnamiger Drucke, sonst über einen typischen Kartenrahmen, zuletzt über die
    Kanten. → {"quad", "method", "frame_ok", "reference", "reference_label"}."""
    import httpx

    row = _catalog_row(db, card_id)
    data = await file.read(picture_finder.OUTLINE_MAX_BYTES + 1)
    if not data:
        raise HTTPException(status_code=400, detail="Leere Datei")
    if len(data) > picture_finder.OUTLINE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Bild zu groß (max. 12 MB)")
    try:
        q = picture_finder.parse_rough_quad(quad)
    except ValueError:
        raise HTTPException(status_code=422, detail="Ungültige Ecken")
    refs = picture_finder.same_name_refs(db, row)
    try:
        return await picture_finder.outline_labelled(db, data, q, refs)
    except httpx.HTTPError:
        raise HTTPException(status_code=503, detail="Bild-Abgleich nicht erreichbar")


@router.post("/{card_id}/wishlist")
async def catalog_to_wishlist(
    card_id: str,
    payload: CatalogAddRequest | None = Body(None),
    db: Session = Depends(get_db),
):
    p = payload or CatalogAddRequest()
    new_id = await catalog_svc.add_to_wishlist(
        db, card_id, p.prioritaet,
        sprache=p.sprache, zustand=p.zustand, folierung=p.folierung, erste_edition=p.erste_edition,
    )
    if not new_id:
        raise HTTPException(status_code=404, detail="Katalog-Karte nicht gefunden")
    return {"card_id": new_id}


@router.post("/{card_id}/collection")
async def catalog_to_collection(
    card_id: str,
    background_tasks: BackgroundTasks,
    collection_id: int = Query(...),
    payload: CatalogAddRequest | None = Body(None),
    db: Session = Depends(get_db),
):
    p = payload or CatalogAddRequest()
    new_id = await catalog_svc.add_to_collection(
        db, card_id, collection_id,
        sprache=p.sprache, zustand=p.zustand, folierung=p.folierung, erste_edition=p.erste_edition,
        background_tasks=background_tasks,
    )
    if not new_id:
        raise HTTPException(status_code=404, detail="Katalog-Karte oder Sammlung nicht gefunden")
    return {"card_id": new_id}
