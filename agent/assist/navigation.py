"""Validated links the coach can offer to a specific part of the app."""
from urllib.parse import urlencode
from django.utils import timezone
from ..services import APIError, day

PAGES = {
    'today': 'Günün kayıtlarını aç', 'journal': 'Öğün geçmişini aç', 'sports': 'Spor kayıtlarını aç',
    'saved': 'Kaydedilenleri aç', 'progress': 'Gelişimi aç', 'settings': 'Ayarları aç',
    'boost': 'Hedefleri aç', 'assistant': 'Sohbeti aç',
}
SECTIONS = {
    'weight-summary': ('progress', 'weight', 'Kilo özetini aç'),
    'measurements': ('progress', 'weight', 'Ölçüm grafiğini aç'),
    'measurement-history': ('progress', 'weight', 'Ölçüm geçmişini aç'),
    'nutrition-summary': ('progress', 'nutrition', 'Beslenme özetini aç'),
    'nutrition-chart': ('progress', 'nutrition', 'Beslenme grafiğini aç'),
    'macros': ('progress', 'nutrition', 'Makro dağılımını aç'),
    'profile': ('settings', None, 'Profilini aç'),
    'daily-goals': ('settings', None, 'Günlük hedeflerini aç'),
    'goal': ('settings', None, 'Kilo hedefini aç'),
}
BODY_METRICS = {
    'weight': 'Kilo', 'bmi': 'VKİ', 'body_fat': 'Yağ oranı', 'muscle_mass': 'Kas kütlesi',
    'waist': 'Bel çevresi', 'hip': 'Kalça çevresi', 'chest': 'Göğüs çevresi', 'arm': 'Kol çevresi',
    'thigh': 'Bacak çevresi', 'waist_height_ratio': 'Bel / boy oranı', 'fat_mass': 'Yağ kütlesi',
    'lean_mass': 'Yağsız kütle',
}
NUTRIENTS = {'calories': 'Enerji', 'protein': 'Protein', 'carbs': 'Karbonhidrat', 'fat': 'Yağ', 'fiber': 'Lif'}


def app_link(user, params, turn):
    page = params['page']
    legacy_goal = page == 'boost'
    if legacy_goal:
        page = 'settings'
    section = 'goal' if legacy_goal else params.get('section')
    metric = params.get('metric')
    query = {}
    label = PAGES[page]
    view = params.get('view', 'weight')
    if section:
        section_page, section_view, label = SECTIONS[section]
        if section_page != page:
            raise APIError('Bu bölüm seçilen sayfada yok.')
        view = section_view or view
        query['section'] = section
    if page == 'progress':
        query['view'] = view
        if metric:
            metrics = BODY_METRICS if view == 'weight' else NUTRIENTS
            if metric not in metrics:
                raise APIError('Bu ölçü seçilen gelişim bölümünde yok.')
            query['metric'] = metric
            if section in ('measurements', 'nutrition-chart'):
                label = f'{metrics[metric]} grafiğini aç'
        if params.get('start') or params.get('end'):
            if not params.get('start'):
                raise APIError('Tarih aralığı için başlangıç tarihi gerekli.')
            start = day(params['start'])
            end = day(params.get('end'))
            if start > end or end > timezone.localdate():
                raise APIError('Geçmiş aralığında başlangıç bitişten sonra, bitiş bugünden sonra olamaz.')
            if view == 'nutrition' and (end - start).days >= 3660:
                raise APIError('Beslenme tarih aralığı en fazla 3660 gün olabilir.')
            query.update(start=str(start), end=str(end))
    elif any(key in params for key in ('view', 'metric', 'start', 'end')):
        raise APIError('Ölçü ve tarih aralığı yalnız Gelişim sayfasında kullanılabilir.')
    if params.get('date'):
        if page not in ('today', 'journal', 'sports'):
            raise APIError('Gün seçimi yalnız günlük kayıt sayfalarında kullanılabilir.')
        query['date'] = str(day(params['date']))
    url = f'#/{page}' + (f'?{urlencode(query)}' if query else '')
    return {'url': url, 'label': label,
            'instruction': 'Yanıtında bu bağlantıyı [label](url) biçiminde sun. Kullanıcı dokununca açılır.'}, None
