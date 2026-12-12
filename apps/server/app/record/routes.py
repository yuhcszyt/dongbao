from datetime import date, datetime, time, timedelta, timezone
from io import BytesIO
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import wave

import httpx
from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import FileResponse
from mutagen import File as MutagenFile, MutagenError
from sqlalchemy import select
from sqlalchemy.orm import Session

# 错误信封只有一个实现（与鉴权侧共用）；本地沿用 error 这个名字，避免全文件改名噪音
from ..auth.dependencies import api_error as error, current_user
from ..auth.models import User
from ..config import get_config
from .audio_convert import MAX_AUDIO_SECONDS, MP3_PADDING_TOLERANCE_MS
from .database import get_db
from .models import Baby, BabyRecord, MediaAsset, RecordDraft, RecordMedia, now
from .providers import ProviderUnavailable, extract_draft, transcribe_audio
from ..family.service import require_manager
from .schemas import BabyCreate, BabyOut, BabyUpdate, DailySummary, DraftConfirm, DraftOut, DraftRequest, MediaOut, RecordCreate, RecordOut, RecordUpdate, RecordType
from .storage import media_path, media_root

router = APIRouter()

MAX_AUDIO_BYTES = 10 * 1024 * 1024
MAX_IMAGE_BYTES = 20 * 1024 * 1024
RECORD_TYPES = {"feeding", "complementary_food", "vitamin_ad", "sleep", "stool", "diaper", "crying", "growth", "vaccine", "medication", "custom"}


def baby_for(db: Session, baby_id: UUID, family_id: UUID) -> Baby:
    baby = db.scalar(select(Baby).where(Baby.id == baby_id, Baby.family_id == family_id))
    if not baby:
        raise error(404, "baby_not_found", "没有找到宝宝档案")
    return baby

def record_for(db: Session, baby_id: UUID, record_id: UUID, family_id: UUID, include_deleted: bool = False) -> BabyRecord:
    query = select(BabyRecord).where(BabyRecord.id == record_id, BabyRecord.baby_id == baby_id, BabyRecord.family_id == family_id)
    if not include_deleted:
        query = query.where(BabyRecord.deleted_at.is_(None))
    record = db.scalar(query)
    if not record:
        raise error(404, "record_not_found", "没有找到这条记录")
    return record

def media_out(media: MediaAsset) -> MediaOut:
    url = "" if media.is_private else f"/api/v1/media/{media.id}"
    return MediaOut(id=media.id, baby_id=media.baby_id, media_type=media.media_type, mime_type=media.mime_type, size_bytes=media.size_bytes, duration_ms=media.duration_ms, url=url)

def record_out(db: Session, record: BabyRecord) -> RecordOut:
    media = db.scalars(select(MediaAsset).join(RecordMedia, RecordMedia.media_id == MediaAsset.id).where(RecordMedia.record_id == record.id)).all()
    draft = db.scalar(select(RecordDraft).join(RecordMedia, RecordMedia.media_id == RecordDraft.media_id).where(RecordMedia.record_id == record.id)) if media else None
    return RecordOut.model_validate(record, from_attributes=True).model_copy(update={"media": [media_out(item) for item in media], "transcript": draft.transcript if draft else None, "created_by_name": (db.get(User, record.created_by).display_name if record.created_by and db.get(User, record.created_by) else "家人")})

@router.get("/health")
def health():
    get_config()
    return {"status": "ok"}

@router.post("/api/v1/babies", response_model=BabyOut, status_code=201)
def create_baby(body: BabyCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    require_manager(db, user)
    baby = Baby(family_id=user.family_id, **body.model_dump())
    db.add(baby); db.commit(); db.refresh(baby)
    return baby

@router.get("/api/v1/babies", response_model=list[BabyOut])
def list_babies(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return db.scalars(select(Baby).where(Baby.family_id == user.family_id).order_by(Baby.created_at)).all()

@router.get("/api/v1/babies/{baby_id}", response_model=BabyOut)
def get_baby(baby_id: UUID, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return baby_for(db, baby_id, user.family_id)

@router.patch("/api/v1/babies/{baby_id}", response_model=BabyOut)
@router.put("/api/v1/babies/{baby_id}", response_model=BabyOut)
def update_baby(baby_id: UUID, body: BabyUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    baby = baby_for(db, baby_id, user.family_id)
    require_manager(db, user)
    for key, value in body.model_dump().items(): setattr(baby, key, value)
    db.commit(); db.refresh(baby)
    return baby

MAGIC = {
    "image/jpeg": lambda b: b.startswith(b"\xff\xd8\xff"),
    "image/png": lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"),
    "audio/wav": lambda b: len(b) > 12 and b.startswith(b"RIFF") and b[8:12] == b"WAVE",
    "audio/x-wav": lambda b: len(b) > 12 and b.startswith(b"RIFF") and b[8:12] == b"WAVE",
    "audio/aac": lambda b: len(b) >= 7 and b[0] == 0xFF and b[1] & 0xF6 == 0xF0,
    "audio/mpeg": lambda b: b.startswith(b"ID3") or (len(b) > 1 and b[0] == 0xFF and b[1] & 0xE0 == 0xE0 and b[1] & 0x06),
    "audio/mp4": lambda b: len(b) > 12 and b[4:8] == b"ftyp",
    "audio/x-m4a": lambda b: len(b) > 12 and b[4:8] == b"ftyp",
    "audio/webm": lambda b: b.startswith(b"\x1aE\xdf\xa3"),
}
EXTENSIONS = {"image/jpeg": ".jpg", "image/png": ".png", "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/mpeg": ".mp3", "audio/aac": ".aac", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/webm": ".webm"}
# uni.uploadFile 在小程序/开发者工具里常把录音标成 octet-stream 或错误 MIME，以魔数为准。
OPAQUE_TYPES = {"", "application/octet-stream", "binary/octet-stream"}


def detect_mime(content_type: str | None, data: bytes) -> str | None:
    declared = (content_type or "").lower().split(";")[0].strip()
    sniffed = next((mime for mime, check in MAGIC.items() if check(data)), None)
    if sniffed:
        if declared in OPAQUE_TYPES or declared == sniffed:
            return sniffed
        # 声明与魔数冲突时仍信魔数（微信开发者工具「mp3」内容可能是别的封装）
        if sniffed.startswith(("audio/", "image/")):
            return sniffed
    if declared in MAGIC and MAGIC[declared](data):
        return declared
    return None


def audio_duration_ms(mime: str, data: bytes, reported_duration_ms: int | None) -> int:
    if mime in {"audio/wav", "audio/x-wav"}:
        try:
            with wave.open(BytesIO(data)) as audio:
                return round(audio.getnframes() / audio.getframerate() * 1000)
        except (wave.Error, EOFError, ZeroDivisionError):
            raise error(422, "invalid_audio", "无法读取录音，请重新录制") from None
    if mime == "audio/webm":
        if reported_duration_ms is None or reported_duration_ms <= 0:
            raise error(422, "invalid_audio", "无法读取录音时长，请重新录制")
        return reported_duration_ms
    try:
        parsed = MutagenFile(BytesIO(data))
    except MutagenError as exc:
        raise error(422, "invalid_audio", "无法读取录音，请重新录制") from exc
    if parsed and getattr(parsed, "info", None) and getattr(parsed.info, "length", None):
        return round(parsed.info.length * 1000)
    # 开发者工具录音 mutagen 读不出时长时，退回客户端上报的录音时长。
    if reported_duration_ms is not None and reported_duration_ms > 0:
        return reported_duration_ms
    raise error(422, "invalid_audio", "无法读取录音，请重新录制")


@router.post("/api/v1/media", response_model=MediaOut, status_code=201)
async def upload_media(baby_id: UUID = Form(...), reported_duration_ms: int | None = Form(default=None, alias="duration_ms"), purpose: str | None = Form(default=None), file: UploadFile = File(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    baby_for(db, baby_id, user.family_id)
    if purpose not in {None, "cry_analysis"}:
        raise error(422, "invalid_media_purpose", "媒体用途无效")
    declared = (file.content_type or "").lower().split(";")[0].strip()
    # 未声明类型时按音频上限读，再用魔数收紧
    limit = MAX_IMAGE_BYTES if declared.startswith("image/") else MAX_AUDIO_BYTES
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise error(413, "media_too_large", "文件过大，请重新选择")
    mime = detect_mime(file.content_type, data)
    if not mime:
        raise error(422, "invalid_media", "文件内容与格式不符，请重新选择")
    typed_limit = MAX_IMAGE_BYTES if mime.startswith("image/") else MAX_AUDIO_BYTES
    if len(data) > typed_limit:
        raise error(413, "media_too_large", "文件过大，请重新选择")
    duration_ms = None
    if mime.startswith("audio/"):
        duration_ms = audio_duration_ms(mime, data, reported_duration_ms)
        padding_ms = MP3_PADDING_TOLERANCE_MS if mime == "audio/mpeg" else 0
        if duration_ms > MAX_AUDIO_SECONDS * 1000 + padding_ms:
            raise error(422, "audio_too_long", f"录音不能超过 {MAX_AUDIO_SECONDS} 秒")
    if purpose == "cry_analysis" and not mime.startswith("audio/"):
        raise error(422, "invalid_cry_audio", "哭声分析需要音频文件")
    media_id = uuid4()
    key = f"{media_id.hex[:2]}/{media_id.hex}{EXTENSIONS[mime]}"
    target = media_path(key)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    private = purpose == "cry_analysis"
    media = MediaAsset(id=media_id, family_id=user.family_id, baby_id=baby_id, media_type="image" if mime.startswith("image/") else "audio", mime_type=mime, object_key=key, size_bytes=len(data), duration_ms=duration_ms, is_private=private, expires_at=now() + timedelta(days=7) if private else None)
    db.add(media)
    try:
        db.commit()
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return media_out(media)

@router.get("/api/v1/media/{media_id}")
def read_media(media_id: UUID, db: Session = Depends(get_db)):
    # 免 token：uni.previewImage / createInnerAudioContext 无法带请求头，UUID 即能力凭证。
    # URL 只在已鉴权的列表 / 详情响应里下发，所以不可枚举。
    media = db.scalar(select(MediaAsset).where(MediaAsset.id == media_id, MediaAsset.is_private.is_(False)))
    if not media: raise error(404, "media_not_found", "没有找到这个媒体文件")
    root = media_root().resolve()
    path = media_path(media.object_key).resolve()
    if root not in path.parents or not path.is_file(): raise error(404, "media_not_found", "媒体文件不可用")
    return FileResponse(path, media_type=media.mime_type, headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"})

async def make_draft(body: DraftRequest, source: str, expected_media: str, db: Session, family_id: UUID) -> RecordDraft:
    baby_for(db, body.baby_id, family_id)
    media = db.scalar(select(MediaAsset).where(MediaAsset.id == body.media_id, MediaAsset.baby_id == body.baby_id, MediaAsset.family_id == family_id))
    if not media or media.media_type != expected_media:
        raise error(404, "media_not_found", "没有找到可用的来源文件")
    path = media_path(media.object_key)
    transcript = None
    warnings: list[str] = []
    extracted: dict = {}
    try:
        if source == "voice": transcript = await transcribe_audio(path, media.mime_type)
        extracted = await extract_draft(content=transcript, image_path=path if source == "photo" else None, mime_type=media.mime_type)
    except (ProviderUnavailable, ValueError, KeyError, IndexError, TypeError, AttributeError, httpx.HTTPError) as exc:
        warnings.append(str(exc) if isinstance(exc, ProviderUnavailable) else "识别暂时失败，已保留来源文件，请手动补充")
    record_type = extracted.get("record_type") if extracted.get("record_type") in RECORD_TYPES else None
    payload = extracted.get("payload") if isinstance(extracted.get("payload"), dict) else ({"kind": record_type} if record_type else {})
    missing = extracted.get("missing_fields") if isinstance(extracted.get("missing_fields"), list) else ([] if record_type else ["record_type"])
    model_warnings = extracted.get("recognition_warnings") if isinstance(extracted.get("recognition_warnings"), list) else []
    draft = RecordDraft(family_id=family_id, baby_id=body.baby_id, media_id=body.media_id, record_type=record_type, occurred_at=body.occurred_at or now(), payload=payload, note=extracted.get("note") if isinstance(extracted.get("note"), str) else None, missing_fields=[str(v) for v in missing], source=source, transcript=transcript, recognition_warnings=warnings + [str(v) for v in model_warnings], status="draft")
    db.add(draft); db.commit(); db.refresh(draft)
    return draft

@router.post("/api/v1/record-drafts/from-voice", response_model=DraftOut, status_code=201)
async def draft_voice(body: DraftRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return await make_draft(body, "voice", "audio", db, user.family_id)

@router.post("/api/v1/record-drafts/from-photo", response_model=DraftOut, status_code=201)
async def draft_photo(body: DraftRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return await make_draft(body, "photo", "image", db, user.family_id)

@router.post("/api/v1/record-drafts/{draft_id}/confirm", response_model=RecordOut, status_code=201)
def confirm_draft(draft_id: UUID, body: DraftConfirm, user: User = Depends(current_user), db: Session = Depends(get_db)):
    draft = db.scalar(select(RecordDraft).where(RecordDraft.id == draft_id, RecordDraft.family_id == user.family_id).with_for_update())
    if not draft: raise error(404, "draft_not_found", "没有找到这份草稿")
    if draft.capture_context is not None:
        raise error(409, "quick_capture", "请在懂宝 AI 中补充这条记录")
    if draft.status != "draft": raise error(409, "draft_already_confirmed", "这份草稿已经确认过")
    draft.status = "confirmed"
    record = BabyRecord(family_id=user.family_id, baby_id=draft.baby_id, record_type=body.record_type, occurred_at=body.occurred_at, source=draft.source, payload=body.payload.model_dump(mode="json"), note=body.note, created_by=user.id)
    db.add(record); db.flush()
    if draft.media_id: db.add(RecordMedia(record_id=record.id, media_id=draft.media_id))
    draft.status = "saved"
    db.commit(); db.refresh(record)
    return record_out(db, record)

@router.post("/api/v1/babies/{baby_id}/records", response_model=RecordOut, status_code=201)
def create_record(baby_id: UUID, body: RecordCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    baby_for(db, baby_id, user.family_id)
    record = BabyRecord(family_id=user.family_id, baby_id=baby_id, record_type=body.record_type, occurred_at=body.occurred_at, source="manual", payload=body.payload.model_dump(mode="json"), note=body.note, created_by=user.id)
    db.add(record); db.commit(); db.refresh(record)
    return record_out(db, record)

@router.get("/api/v1/babies/{baby_id}/records", response_model=list[RecordOut])
def list_records(baby_id: UUID, record_type: RecordType | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    baby_for(db, baby_id, user.family_id)
    query = select(BabyRecord).where(BabyRecord.baby_id == baby_id, BabyRecord.family_id == user.family_id, BabyRecord.deleted_at.is_(None))
    if record_type: query = query.where(BabyRecord.record_type == record_type)
    records = db.scalars(query.order_by(BabyRecord.occurred_at.desc(), BabyRecord.created_at.desc())).all()
    return [record_out(db, item) for item in records]

@router.get("/api/v1/babies/{baby_id}/records/{record_id}", response_model=RecordOut)
def get_record(baby_id: UUID, record_id: UUID, user: User = Depends(current_user), db: Session = Depends(get_db)):
    baby_for(db, baby_id, user.family_id)
    return record_out(db, record_for(db, baby_id, record_id, user.family_id))

@router.patch("/api/v1/babies/{baby_id}/records/{record_id}", response_model=RecordOut)
@router.put("/api/v1/babies/{baby_id}/records/{record_id}", response_model=RecordOut)
def update_record(baby_id: UUID, record_id: UUID, body: RecordUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    record = record_for(db, baby_id, record_id, user.family_id)
    if record.record_type != body.payload.kind: raise error(422, "payload_kind_mismatch", "记录类型与填写内容不一致")
    record.occurred_at = body.occurred_at; record.payload = body.payload.model_dump(mode="json"); record.note = body.note
    db.commit(); db.refresh(record)
    return record_out(db, record)

@router.delete("/api/v1/babies/{baby_id}/records/{record_id}", status_code=204)
def delete_record(baby_id: UUID, record_id: UUID, user: User = Depends(current_user), db: Session = Depends(get_db)):
    record = record_for(db, baby_id, record_id, user.family_id)
    record.deleted_at = now(); db.commit()

@router.post("/api/v1/babies/{baby_id}/records/{record_id}/restore", response_model=RecordOut)
def restore_record(baby_id: UUID, record_id: UUID, user: User = Depends(current_user), db: Session = Depends(get_db)):
    record = record_for(db, baby_id, record_id, user.family_id, include_deleted=True)
    if record.deleted_at is None: raise error(409, "record_not_deleted", "这条记录没有被删除")
    record.deleted_at = None; db.commit(); db.refresh(record)
    return record_out(db, record)

@router.get("/api/v1/babies/{baby_id}/daily-summary", response_model=DailySummary)
def daily_summary(baby_id: UUID, day: date = Query(alias="date", default_factory=date.today), timezone_name: str = Query("Asia/Shanghai", alias="timezone"), user: User = Depends(current_user), db: Session = Depends(get_db)):
    baby_for(db, baby_id, user.family_id)
    try: zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError: raise error(422, "invalid_timezone", "时区名称无效")
    start = datetime.combine(day, time.min, zone).astimezone(timezone.utc)
    end = datetime.combine(day, time.max, zone).astimezone(timezone.utc)
    records = db.scalars(select(BabyRecord).where(BabyRecord.baby_id == baby_id, BabyRecord.family_id == user.family_id, BabyRecord.deleted_at.is_(None), BabyRecord.occurred_at >= start, BabyRecord.occurred_at <= end)).all()
    feeding = sum(int(r.payload.get("amount_ml") or 0) for r in records if r.record_type == "feeding")
    sleep = 0
    for item in (r for r in records if r.record_type == "sleep"):
        if item.payload.get("duration_minutes") is not None: sleep += int(item.payload["duration_minutes"])
        elif item.payload.get("start_at") and item.payload.get("end_at"):
            sleep += max(0, round((datetime.fromisoformat(item.payload["end_at"]) - datetime.fromisoformat(item.payload["start_at"])).total_seconds() / 60))
    return DailySummary(date=day, timezone=timezone_name, feeding_ml=feeding, sleep_minutes=sleep, diaper_count=sum(r.record_type == "diaper" for r in records), complementary_food_count=sum(r.record_type == "complementary_food" for r in records))
