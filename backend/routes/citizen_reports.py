"""Citizen report persistence and private Supabase Storage integration."""

import json
import logging
import os
import uuid
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy.orm import Session

from database import get_session
from db_models import CitizenReport
from routes.auth import get_current_admin

logger = logging.getLogger("plasticnet.routes.citizen_reports")
router = APIRouter()
BUCKET = "plastic-reports"
MAX_MEDIA_BYTES = 50 * 1024 * 1024


def _supabase_request(method: str, path: str, payload: bytes | None = None, content_type: str | None = None):
    base = os.environ.get("SUPABASE_URL", "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    if not base or not key:
        raise HTTPException(status_code=503, detail="Supabase Storage is not configured on the backend.")
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    if content_type:
        headers["Content-Type"] = content_type
    request = Request(f"{base}{path}", data=payload, headers=headers, method=method)
    try:
        with urlopen(request, timeout=60) as response:
            raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        logger.error("Supabase Storage returned HTTP %s: %s", exc.code, detail)
        raise HTTPException(status_code=502, detail="Could not store report media securely. Please try again.")
    except (URLError, TimeoutError) as exc:
        logger.exception("Supabase Storage request failed")
        raise HTTPException(status_code=502, detail="Supabase Storage is temporarily unavailable.")


def _upload_media(upload: UploadFile | None, report_id: str, kind: str) -> str | None:
    if upload is None:
        return None
    data = upload.file.read(MAX_MEDIA_BYTES + 1)
    if not data:
        raise HTTPException(status_code=400, detail=f"{kind} file is empty.")
    if len(data) > MAX_MEDIA_BYTES:
        raise HTTPException(status_code=413, detail=f"{kind} exceeds the 50 MB upload limit.")
    suffix = (upload.filename or "upload.bin").rsplit(".", 1)[-1].lower()
    suffix = "".join(ch for ch in suffix if ch.isalnum())[:8] or "bin"
    object_path = f"citizen-reports/{report_id}/{kind}.{suffix}"
    _supabase_request(
        "POST",
        f"/storage/v1/object/{BUCKET}/{object_path}",
        data,
        upload.content_type or "application/octet-stream",
    )
    return object_path


def _signed_url(object_path: str | None) -> str | None:
    if not object_path:
        return None
    result = _supabase_request(
        "POST",
        f"/storage/v1/object/sign/{BUCKET}/{object_path}",
        json.dumps({"expiresIn": 3600}).encode("utf-8"),
        "application/json",
    )
    signed = result.get("signedURL") or result.get("signedUrl")
    if not signed:
        return None
    base = os.environ.get("SUPABASE_URL", "").rstrip("/")
    return signed if signed.startswith("http") else f"{base}/storage/v1{signed}"


def _serialize(report: CitizenReport):
    return {
        "reportId": report.report_id,
        "filename": report.original_image_path.rsplit("/", 1)[-1] if report.original_image_path else None,
        "mediaType": report.media_type,
        "mediaPreviewUrl": _signed_url(report.original_image_path),
        "aiMaskUrl": _signed_url(report.ai_mask_path),
        "aiOverlayUrl": _signed_url(report.ai_overlay_path),
        "description": report.description,
        "submittedBy": report.reporter_name,
        "reportStatus": report.report_status,
        "severity": report.severity,
        "zone": report.zone,
        "latitude": report.latitude,
        "longitude": report.longitude,
        "gpsAccuracy": report.gps_accuracy,
        "locationName": report.location_name,
        "timezone": report.timezone,
        "aiPrediction": report.ai_prediction or {},
        "segmentationResult": report.segmentation_result or {},
        "detectionResult": report.detection_result or {},
        "classificationResult": report.classification_result or {},
        "uploadedAt": report.submitted_at.isoformat() if report.submitted_at else None,
    }


@router.post("/citizen-reports")
def create_citizen_report(
    reportId: str = Form(...),
    mediaType: str = Form(...),
    description: str = Form(...),
    submittedBy: str = Form("Anonymous"),
    severity: str = Form("unknown"),
    latitude: float = Form(...),
    longitude: float = Form(...),
    gpsAccuracy: float | None = Form(None),
    locationName: str | None = Form(None),
    timezoneName: str | None = Form(None, alias="timezone"),
    zone: str | None = Form(None),
    aiPrediction: str = Form("{}"),
    segmentationResult: str = Form("{}"),
    detectionResult: str = Form("{}"),
    classificationResult: str = Form("{}"),
    media: UploadFile = File(...),
    aiMask: UploadFile | None = File(None),
    aiOverlay: UploadFile | None = File(None),
    session: Session = Depends(get_session),
):
    if mediaType not in {"image", "video"}:
        raise HTTPException(status_code=400, detail="Media type must be image or video.")
    if session.get(CitizenReport, reportId):
        raise HTTPException(status_code=409, detail="This report reference already exists.")

    try:
        prediction = json.loads(aiPrediction)
        segmentation = json.loads(segmentationResult)
        detection = json.loads(detectionResult)
        classification = json.loads(classificationResult)
        if not all(isinstance(value, dict) for value in (prediction, segmentation, detection, classification)):
            raise ValueError("Expected JSON objects")
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Report analysis fields must be valid JSON objects.")

    original_path = _upload_media(media, reportId, "original")
    mask_path = _upload_media(aiMask, reportId, "mask")
    overlay_path = _upload_media(aiOverlay, reportId, "overlay")
    record = CitizenReport(
        report_id=reportId,
        reporter_name=(submittedBy or "Anonymous")[:200],
        description=description[:10000],
        media_type=mediaType,
        original_image_path=original_path,
        ai_mask_path=mask_path,
        ai_overlay_path=overlay_path,
        report_status="submitted",
        severity=severity if severity in {"low", "moderate", "high", "unknown"} else "unknown",
        zone=zone,
        latitude=latitude,
        longitude=longitude,
        gps_accuracy=gpsAccuracy,
        location_name=locationName,
        timezone=timezoneName,
        ai_prediction=prediction,
        segmentation_result=segmentation,
        detection_result=detection,
        classification_result=classification,
        submitted_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    try:
        session.add(record)
        session.commit()
        session.refresh(record)
        return _serialize(record)
    except Exception:
        session.rollback()
        logger.exception("Could not save citizen report %s", reportId)
        raise HTTPException(status_code=500, detail="Could not save the report. Please try again.")


@router.get("/citizen-reports")
def list_citizen_reports(session: Session = Depends(get_session), admin=Depends(get_current_admin)):
    reports = session.query(CitizenReport).order_by(CitizenReport.submitted_at.desc()).limit(500).all()
    return [_serialize(report) for report in reports]


@router.get("/citizen-reports/public")
def list_public_citizen_reports(session: Session = Depends(get_session)):
    """Return a privacy-filtered, read-only feed for the public community page."""
    reports = session.query(CitizenReport).order_by(CitizenReport.submitted_at.desc()).limit(100).all()
    return [
        {
            "reportId": report.report_id,
            "mediaType": report.media_type,
            "mediaPreviewUrl": _signed_url(report.original_image_path),
            "description": report.description,
            "reportStatus": report.report_status,
            "severity": report.severity,
            "zone": report.zone,
            "locationName": report.location_name,
            "uploadedAt": report.submitted_at.isoformat() if report.submitted_at else None,
        }
        for report in reports
    ]


@router.patch("/citizen-reports/{report_id}")
def change_citizen_report_status(report_id: str, body: dict, session: Session = Depends(get_session), admin=Depends(get_current_admin)):
    status = body.get("reportStatus")
    if status not in {"submitted", "under_review", "in_progress", "resolved", "rejected"}:
        raise HTTPException(status_code=400, detail="Invalid report status.")
    report = session.get(CitizenReport, report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found.")
    report.report_status = status
    report.updated_at = datetime.now(timezone.utc)
    session.commit()
    session.refresh(report)
    return _serialize(report)
