import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Dict, Generator, Optional
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from geoalchemy2.shape import from_shape
from datetime import datetime, timezone
from typing import List, Literal, Optional
from pydantic import BaseModel, ConfigDict, EmailStr
from shapely.geometry import Point, shape
from tenacity import retry, stop_after_attempt, wait_fixed

from app.database import SessionLocal, engine
from app.engine import analyze_area
from app.models import AnalysisResult, Base, Ticket
from app.report_utils import download_and_save_image, generate_pdf_report


jobs: Dict[str, dict] = {}

BASE_DIR = Path(__file__).resolve().parent
REPORTS_DIR = BASE_DIR / "reports"
REPORTS_DIR.mkdir(parents=True, exist_ok=True)

IST = ZoneInfo("Asia/Kolkata")


@retry(wait=wait_fixed(2), stop=stop_after_attempt(10))
def init_db() -> None:
    Base.metadata.create_all(bind=engine)


@asynccontextmanager
async def lifespan(app: FastAPI):
    print("Starting up — creating database tables if they do not exist…")
    init_db()
    yield


app = FastAPI(title="UrbanEye GEE API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory=str(REPORTS_DIR)), name="static")


class AreaRequest(BaseModel):
    lat: Optional[float] = None
    lon: Optional[float] = None
    radius: Optional[int] = None
    polygon: Optional[Dict] = None
    date1_start: str
    date1_end: str
    date2_start: str
    date2_end: str


TicketStatus = Literal[
    "submitted",
    "under_review",
    "field_verification",
    "resolved",
    "rejected",
]


class TicketCreate(BaseModel):
    analysis_id: int
    title: str
    description: str
    citizen_name: str
    citizen_email: EmailStr
    location_name: str
    latitude: Optional[float] = None
    longitude: Optional[float] = None


class TicketStatusUpdate(BaseModel):
    status: TicketStatus
    officer_notes: Optional[str] = None


class TicketUpdate(BaseModel):
    status: Optional[str] = None
    officer_notes: Optional[str] = None


ALLOWED_STATUSES = {"submitted", "in_review", "resolved"}


class TicketOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    analysis_id: int
    title: str
    description: str
    citizen_name: str
    citizen_email: EmailStr
    location_name: str
    latitude: Optional[float]
    longitude: Optional[float]
    risk_level: str
    encroachment_percent: Optional[float]
    status: str
    officer_notes: Optional[str]
    created_at: datetime
    updated_at: datetime


def get_db() -> Generator:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def now_ist():
    return datetime.now(IST)


def run_analysis(job_id: str, request: AreaRequest) -> None:
    db = SessionLocal()

    try:
        jobs[job_id]["status"] = "processing"
        jobs[job_id]["message"] = "Validating selected area and preparing analysis context..."
        jobs[job_id]["updated_at"] = now_ist().isoformat()

        jobs[job_id]["message"] = "Fetching baseline and comparison satellite imagery..."
        jobs[job_id]["updated_at"] = now_ist().isoformat()

        result = analyze_area(
            request.lat,
            request.lon,
            request.radius,
            request.date1_start,
            request.date1_end,
            request.date2_start,
            request.date2_end,
            request.polygon,
        )

        jobs[job_id]["message"] = "Computing change layers and encroachment signals..."
        jobs[job_id]["updated_at"] = now_ist().isoformat()

        if request.polygon:
            shapely_geom = shape(request.polygon)
        elif request.lat is not None and request.lon is not None:
            shapely_geom = Point(request.lon, request.lat)
        else:
            raise ValueError("Either polygon or lat/lon must be provided.")

        db_result = AnalysisResult(
            encroachment_percent=result["encroachment_percent"],
            risk_level=result["risk_level"],
            area_geom=from_shape(shapely_geom, srid=4326),
        )
        db.add(db_result)
        db.commit()
        db.refresh(db_result)

        analysis_id = db_result.id
        folder = REPORTS_DIR / str(analysis_id)
        folder.mkdir(parents=True, exist_ok=True)

        jobs[job_id]["message"] = "Saving evidence imagery for before-and-after review..."
        jobs[job_id]["updated_at"] = now_ist().isoformat()

        t0_path = download_and_save_image(result["t0_thumb"], str(folder), "t0.png")
        t1_path = download_and_save_image(result["t1_thumb"], str(folder), "t1.png")

        jobs[job_id]["message"] = "Adding detected change overlay and evidence package..."
        jobs[job_id]["updated_at"] = now_ist().isoformat()

        enc_path = download_and_save_image(result["encroach_thumb"], str(folder), "encroachment.png")

        jobs[job_id]["message"] = "Compiling municipal analysis report..."
        jobs[job_id]["updated_at"] = now_ist().isoformat()

        metadata = {
            "date1_start": request.date1_start,
            "date1_end": request.date1_end,
            "date2_start": request.date2_start,
            "date2_end": request.date2_end,
            "generated_on": now_ist(),
            "timezone_label": "IST",
        }

        pdf_path = generate_pdf_report(str(folder), result, metadata, analysis_id)

        db_result.report_path = pdf_path
        db_result.t0_image_path = t0_path
        db_result.t1_image_path = t1_path
        db_result.enc_image_path = enc_path
        db.commit()

        jobs[job_id]["status"] = "completed"
        jobs[job_id]["message"] = "Analysis completed successfully. Evidence and report are ready."
        jobs[job_id]["updated_at"] = now_ist().isoformat()
        jobs[job_id]["result"] = {
            **result,
            "report_id": analysis_id,
            "t0_thumb": f"/static/{analysis_id}/t0.png",
            "t1_thumb": f"/static/{analysis_id}/t1.png",
            "encroach_thumb": f"/static/{analysis_id}/encroachment.png",
            "meta": {
                **result.get("meta", {}),
                "generated_at": now_ist().isoformat(),
                "timezone": "Asia/Kolkata",
            },
        }

    except Exception as exc:
        jobs[job_id]["status"] = "failed"
        jobs[job_id]["message"] = f"Analysis failed: {str(exc)}"
        jobs[job_id]["error"] = str(exc)
        jobs[job_id]["updated_at"] = now_ist().isoformat()

    finally:
        db.close()


@app.post("/analyze", status_code=202)
def analyze(request: AreaRequest, background_tasks: BackgroundTasks):
    if request.polygon is None and (request.lat is None or request.lon is None):
        raise HTTPException(
            status_code=422,
            detail="Provide either 'polygon' or both 'lat' and 'lon'.",
        )

    job_id = str(uuid.uuid4())
    jobs[job_id] = {
        "status": "queued",
        "result": None,
        "error": None,
        "message": "Job accepted. Waiting to start analysis.",
        "created_at": now_ist().isoformat(),
        "updated_at": now_ist().isoformat(),
    }

    background_tasks.add_task(run_analysis, job_id, request)
    return {"job_id": job_id, "status": "queued", "message": "Analysis job created successfully."}


@app.get("/job/{job_id}")
def get_job(job_id: str):
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    return {"job_id": job_id, **job}


@app.get("/report/{report_id}")
def download_report(report_id: int, db=Depends(get_db)):
    report = db.query(AnalysisResult).filter(AnalysisResult.id == report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")
    if not report.report_path or not os.path.exists(report.report_path):
        raise HTTPException(status_code=404, detail="PDF file not found on disk.")

    return FileResponse(
        report.report_path,
        media_type="application/pdf",
        filename=f"urbaneye_report_{report_id}.pdf",
    )


@app.post("/tickets", response_model=TicketOut, status_code=201)
def create_ticket(payload: TicketCreate, db=Depends(get_db)):
    analysis = (
        db.query(AnalysisResult)
        .filter(AnalysisResult.id == payload.analysis_id)
        .first()
    )
    if not analysis:
        raise HTTPException(status_code=404, detail="Analysis result not found.")

    ticket = Ticket(
        analysis_id=payload.analysis_id,
        title=payload.title.strip(),
        description=payload.description.strip(),
        citizen_name=payload.citizen_name.strip(),
        citizen_email=payload.citizen_email.strip(),
        location_name=payload.location_name.strip(),
        latitude=payload.latitude,
        longitude=payload.longitude,
        risk_level=analysis.risk_level,
        encroachment_percent=analysis.encroachment_percent,
        status="submitted",
    )

    db.add(ticket)
    db.commit()
    db.refresh(ticket)
    return ticket


@app.get("/tickets", response_model=List[TicketOut])
def list_tickets(
    role: Optional[str] = None,
    citizen_email: Optional[EmailStr] = None,
    status: Optional[str] = None,
    db=Depends(get_db),
):
    query = db.query(Ticket)

    if role == "citizen" and citizen_email:
        query = query.filter(Ticket.citizen_email == citizen_email)

    if status:
        query = query.filter(Ticket.status == status)

    tickets = query.order_by(Ticket.created_at.desc()).all()
    return tickets


@app.get("/tickets/{ticket_id}", response_model=TicketOut)
def get_ticket(ticket_id: int, db=Depends(get_db)):
    ticket = db.query(Ticket).filter(Ticket.id == ticket_id).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found.")
    return ticket


@app.get("/tickets/{ticket_id}/details")
def get_ticket_detail(ticket_id: int, db=Depends(get_db)):
    ticket = db.query(Ticket).filter(Ticket.id == ticket_id).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    analysis = db.query(AnalysisResult).filter(AnalysisResult.id == ticket.analysis_id).first()

    return {
        "id": ticket.id,
        "analysis_id": ticket.analysis_id,
        "report_path": analysis.report_path if analysis else None,
        "t0_image_path": analysis.t0_image_path if analysis else None,
        "t1_image_path": analysis.t1_image_path if analysis else None,
        "enc_image_path": analysis.enc_image_path if analysis else None,
        "report_url": f"/report/{analysis.id}" if analysis else None,
        "t0_image_url": f"/static/{analysis.id}/t0.png" if analysis else None,
        "t1_image_url": f"/static/{analysis.id}/t1.png" if analysis else None,
        "enc_image_url": f"/static/{analysis.id}/encroachment.png" if analysis else None,
        "latitude": ticket.latitude,
        "longitude": ticket.longitude,
        "location_name": ticket.location_name,
        "status": ticket.status,
        "officer_notes": ticket.officer_notes,
    }


@app.patch("/tickets/{ticket_id}", response_model=TicketOut)
def update_ticket(ticket_id: int, payload: TicketUpdate, db=Depends(get_db)):
    ticket = db.query(Ticket).filter(Ticket.id == ticket_id).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    if payload.status is not None:
        if payload.status not in ALLOWED_STATUSES:
            raise HTTPException(status_code=400, detail="Invalid ticket status")
        ticket.status = payload.status

    if payload.officer_notes is not None:
        ticket.officer_notes = payload.officer_notes

    ticket.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(ticket)
    return ticket


@app.patch("/tickets/{ticket_id}/status", response_model=TicketOut)
def update_ticket_status(ticket_id: int, payload: TicketStatusUpdate, db=Depends(get_db)):
    ticket = db.query(Ticket).filter(Ticket.id == ticket_id).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found.")

    ticket.status = payload.status
    ticket.officer_notes = payload.officer_notes.strip() if payload.officer_notes else None
    ticket.updated_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(ticket)
    return ticket