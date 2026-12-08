"""Private chat uploads and the same photo draft used by the meal editor."""
import io
import uuid
import zipfile
from pathlib import PurePath
from xml.etree import ElementTree
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from ..models import AnalysisJob, ChatAttachment, Photo
from ..services import APIError, limit

# What the chat sends for attachments without words (views.staged_message). The photo one has one meaning,
# so the coach logs the meal without asking the model first (agent.photo_meal).
PHOTO_MEAL = 'Fotoğraftaki öğünü analiz et ve günlüğüme ekle.'
FILE_REVIEW = 'Eklediğim dosyayı incele.'
DOCUMENT_TYPES = {'.pdf': 'application/pdf', '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                  '.txt': 'text/plain', '.md': 'text/markdown', '.csv': 'text/csv'}
IMAGE_TYPES = {'.jpg', '.jpeg', '.png', '.webp'}


def document_text(data, suffix):
    try:
        if suffix == '.pdf':
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted:
                raise APIError('Şifreli PDF açılamıyor. Şifresiz bir kopya ekle.')
            value = '\n'.join(page.extract_text() or '' for page in reader.pages)
        elif suffix == '.docx':
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                entry = archive.getinfo('word/document.xml')
                root = ElementTree.fromstring(archive.read(entry))
                ns = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
                value = '\n'.join(''.join(p.itertext()) for p in root.iter(ns + 'p'))
        else:
            try:
                value = data.decode('utf-8-sig')
            except UnicodeDecodeError:
                value = data.decode('cp1254')
            if '\x00' in value:
                raise ValueError('binary file')
    except APIError:
        raise
    except Exception:
        raise APIError('Dosya okunamadı. Geçerli bir PDF, Word veya metin dosyası ekle.')
    value = value.strip()
    if not value:
        raise APIError('Dosyada okunabilir metin yok. Taranmış belgeyi JPEG, PNG veya WebP görsel olarak ekleyebilirsin.')
    return value


def upload(user, files):
    from ..views import clean_photo
    from . import client
    if sum(PurePath(file.name).suffix.lower() in IMAGE_TYPES for file in files) > settings.MAX_ANALYSIS_PHOTOS:
        raise APIError('Ekler eklenemedi. Dosyaları yeniden seçip tekrar dene.')
    if not files:
        return []
    limit(f'upload:{user.pk}', 20)
    prepared = []
    # Validate the whole selection before writing anything to disk.
    for file in files:
        name = PurePath(file.name.replace('\\', '/')).name[:180]
        suffix = PurePath(name).suffix.lower()
        if not file.size or (suffix in IMAGE_TYPES and file.size > settings.MAX_CHAT_ATTACHMENT_BYTES):
            raise APIError('Bu görsel veya dosya eklenemedi. Başka bir dosya seçip tekrar dene.')
        if suffix in IMAGE_TYPES:
            if not client.ready('vision'):
                raise APIError('Görsel analizi henüz kullanıma hazır değil.', 503, 'ai_unavailable')
            clean, captured = clean_photo(file, max_bytes=settings.MAX_CHAT_ATTACHMENT_BYTES)
            prepared.append((name, file.size, 'image/jpeg', clean.getvalue(), '', captured or {}))
        elif suffix in DOCUMENT_TYPES:
            data = file.read()
            prepared.append((name, file.size, DOCUMENT_TYPES[suffix], data, document_text(data, suffix), {}))
        else:
            raise APIError('JPEG, PNG, WebP, PDF, DOCX, TXT, MD veya CSV dosyası seç.')
    result, primary = [], None
    try:
        for name, size, mime, data, words, captured in prepared:
            attachment = ChatAttachment(user=user, name=name, size=size, content_type=mime,
                                        extracted_text=words, metadata=captured)
            if mime.startswith('image/'):
                photo = Photo.objects.create(user=user, primary_photo=primary,
                                             file=ContentFile(data, name=f'{uuid.uuid4()}.jpg'))
                primary = primary or photo
                attachment.photo = photo
            else:
                attachment.file.save(f'{uuid.uuid4()}{PurePath(name).suffix.lower()}', ContentFile(data), save=False)
            try:
                attachment.save()
            except Exception:
                attachment.file.delete(save=False)
                if attachment.photo_id:
                    attachment.photo.delete()
                raise
            result.append(attachment)
    except Exception:
        discard(result)
        raise
    return result


def discard(attachments):
    for attachment in attachments:
        if attachment.message_id is None:
            attachment.delete()


def data(attachment):
    return {'id': str(attachment.pk), 'name': attachment.name, 'size': attachment.size,
            'content_type': attachment.content_type,
            'url': f'/api/ai/chat/attachments/{attachment.pk}/',
            'image': attachment.content_type.startswith('image/'),
            'available': bool(attachment.photo_id or attachment.file)}


def for_context(attachments):
    return [{**{key: data(a)[key] for key in ('id', 'name', 'image', 'available')},
             'captured_at': a.metadata or None} for a in attachments]


def photo_draft(user, attachment, description=''):
    from . import tasks
    photo = attachment.photo
    if photo is None:
        raise APIError('Bu fotoğraf artık saklanmıyor. Yeniden ekle.')
    primary = photo.primary_photo or photo
    job = AnalysisJob.objects.filter(user=user, photo=primary).first()
    if job:
        return job
    draft = tasks.analyze_photo(primary, description=description, user=user)
    for food in draft.get('foods', []):
        food.setdefault('entry_id', str(uuid.uuid4()))
    with transaction.atomic():
        Photo.objects.select_for_update().get(pk=primary.pk, user=user)
        existing = AnalysisJob.objects.filter(user=user, photo=primary).first()
        return existing or AnalysisJob.objects.create(user=user, photo=primary, status='needs_review', result=draft,
                                                       completed_at=timezone.now())
