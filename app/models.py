from datetime import datetime, timezone

from geoalchemy2 import Geometry
from sqlalchemy import Column, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import relationship

from app.database import Base


def utc_now():
    return datetime.now(timezone.utc)


class AnalysisResult(Base):
    __tablename__ = "analysis_results"

    id = Column(Integer, primary_key=True, index=True)
    encroachment_percent = Column(Float, nullable=False)
    risk_level = Column(String, nullable=False)

    area_geom = Column(Geometry("GEOMETRY", srid=4326), nullable=True)

    report_path = Column(String, nullable=True)
    t0_image_path = Column(String, nullable=True)
    t1_image_path = Column(String, nullable=True)
    enc_image_path = Column(String, nullable=True)

    tickets = relationship("Ticket", back_populates="analysis", cascade="all, delete-orphan")


class Ticket(Base):
    __tablename__ = "tickets"

    id = Column(Integer, primary_key=True, index=True)
    analysis_id = Column(Integer, ForeignKey("analysis_results.id"), nullable=False, index=True)

    title = Column(String(200), nullable=False)
    description = Column(Text, nullable=False)

    citizen_name = Column(String(120), nullable=False)
    citizen_email = Column(String(160), nullable=False)

    location_name = Column(String(255), nullable=False)
    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)

    risk_level = Column(String(20), nullable=False)
    encroachment_percent = Column(Float, nullable=True)

    status = Column(String(30), nullable=False, default="submitted")
    officer_notes = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    analysis = relationship("AnalysisResult", back_populates="tickets")