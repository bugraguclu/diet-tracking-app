"""What the coach can read and change: the tools the model calls in assist/agent.py.

A write tool runs at once, through the same endpoint the app's own form uses, so
validation and side effects cannot drift from the rest of the app. The values only the
user can know (age, sex, height, weight, measurements, daily targets, the foods eaten)
must be in the user's own messages, or in the coach's previous reply that the user then
answered; a value the model came up with is refused and the model is told to ask.
Every change is kept as an AssistantAction with the records it touched, so the user can
undo it from the chat as long as nothing changed those records since. Lasting facts the user
tells (an allergy, when they train) become notes (CoachNote) sent with every request; an
earlier day's conversation is read on demand (get_chat), never carried along.
"""
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import cached_property
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from ..food_catalog import UNIT_LABELS, normalized
from ..body_evidence import body_facts, effective_weight
from ..lifecycle import MEAL_UNDO_WINDOW, change_context, snapshot
from ..models import (ChatMessage, CoachNote, CoachTask, EntryTrace, GoalHistory, HabitCheck, Meal, PersonalGoal, Profile,
                      RecordChange, SavedMeal, UserFood, WaterEntry, WeightEntry)
from ..quick_entry import WORD_NUMBER, amount
from ..services import APIError, day, day_totals, goal_for, goal_values, number, text
from .actions import (ACTIVITY, MACROS, MEAL_CLOCK, MEAL_NAMES, MEAL_TYPES, MEASURES, PLAN_AHEAD, PROFILE, SEX, amount_label,
                      call, food_name, foods_from_user, long_date, macro_line, n, numbers_in)
from .confidence import claim_value
from . import chat_search, log as ai_log, schedule, sources
from .schema import SchemaError, conform

from .navigation import BODY_METRICS, NUTRIENTS, PAGES, SECTIONS, app_link

UNDO_WINDOW = timedelta(hours=24)
MAX_WRITES = 8          # changes in one turn; a loop that keeps writing is stopped
# get_history reads any period. A long one is summed up by week, month or year so it stays under
# agent.RESULT_CHARS; cut there, the JSON would lose the latest days, the measurements and the goals.
# Goals and measurements take what they need up to their share; the logged days get the rest.
HISTORY_CHARS = 9500
HISTORY_SHARES = (('goal_changes', 1000), ('measurements', 3000), ('logged_days', None))
NOTES = 30              # notes kept for one user; each is sent with every coach request
READ_LIMIT = 4          # calls of one reading tool in a turn: a model searching day by day is stopped
logger = logging.getLogger(__name__)
CHANGED = 'Bu kayıt sonradan değişti; geri alınamaz. Değişikliği ilgili ekrandan yapabilirsin.'


class Refused(Exception):
    """A call the tool does not carry out; the reason goes back to the model."""


# ---------- What the user said ----------

WORD_VALUE = re.compile(rf'\b{WORD_NUMBER}')
SEX_WORDS = {'female': re.compile(r'\b(kadin|bayan)'), 'male': re.compile(r'\berke[kg]'),
             'unspecified': re.compile(r'\b(belirtmek|soylemek|paylasmak) istemiyorum|\bbelirtmeyeyim')}
DELETE_WORDS = re.compile(r'\b(sil|kaldir|cikar|iptal|yanlis|hatali|duzelt|degistir|degil|yemedim|icmedim|geri al)')
# Words saying a lasting fact no longer holds: "artık vejetaryen değilim", "dizim iyileşti", "unut onu".
OVER_WORDS = re.compile(r'\b(unut|artik|birak|bitti|gecti|iyiles|vazgec)')
WATER_WORDS = re.compile(r'\bsu(y\w*|dan)?\b')
# "Meyve suyu", "şalgam suyu", "maden suyu" are drinks, a meal, not the water count; "su bardağı" is a
# measure ("1 su bardağı süt").
NOT_WATER = re.compile(r'\b(meyve|portakal|elma|visne|nar|seftali|kayisi|domates|limon|havuc|salgam|maden|et|kemik|tavuk|'
                       r'uzum|greyfurt|ananas|karpuz|cilek|mandalina|turp|pancar|hindistan cevizi|soda) suy\w*|\bsu bardag\w*')


def water_said(words):
    """Whether normalized words speak of drinking water itself."""
    return bool(WATER_WORDS.search(NOT_WATER.sub(' ', words)))


# An ingredient that was not in the meal: "peynir yoktu", "şekersiz", "ekmeği çıkar".
LEFT_OUT_WORDS = re.compile(rf'{DELETE_WORDS.pattern}|\b(yoktu|koymadim|koymamistim|eklemedim|olmadan|\w+siz\b|\w+suz\b)')
# A planned meal that was eaten after all, as the meal card's "Yedim".
ATE_WORDS = re.compile(r'\b(yedim|ictim|yedik|ictik|yendi|yenildi|tukettim|yemistim|icmistim)')
MEAL_WORDS = re.compile(r'\b(kahvalti|sabah|ogle|aksam|ara ogun|atistir|gece)')
DAY_WORDS = re.compile(r'\b(dun|bugun|yarin|evvelsi|onceki gun|gecen|pazartesi|sali|carsamba|persembe|cuma|pazar|ocak|subat|mart|'
                       r'nisan|mayis|haziran|temmuz|agustos|eylul|ekim|kasim|aralik)')


def spoken_numbers(value):
    """Numbers written as digits or as Turkish words ('otuz dört', 'iki buçuk')."""
    found = numbers_in(value)
    for match in WORD_VALUE.finditer(normalized(value or '')):
        try:
            found.append(float(amount(match.group(0))))
        except (APIError, ValueError, TypeError):
            continue
    return found


@dataclass
class Turn:
    """What this turn may act on: the user's recent messages (latest first) and the coach's
    previous reply, whose proposed values the user may have accepted with a plain 'olur'.
    `asked` is set when that reply only asked something back ("Hangisini sileyim?") without
    changing anything: the user's latest message is then the answer to the request before it."""
    said: list
    reply: str = ''
    asked: bool = False
    writes: int = 0
    actions: list = field(default_factory=list)
    called: list = field(default_factory=list)
    events: list = field(default_factory=list)
    reply_corrected: bool = False
    attachments: list = field(default_factory=list)
    notes: list = field(default_factory=list)       # the user's coach notes, as sent in the context
    saved: list = field(default_factory=list)       # write tools whose change was made ("remember" of a note already kept too)
    refused: list = field(default_factory=list)     # (write tool, error) for the writes that did not happen
    results: list = field(default_factory=list)     # what the tools returned, for checking the reply's numbers
    sources: list = field(default_factory=list)   # what the reply rests on (assist/sources.py)
    read_goal_ids: set = field(default_factory=set)
    spoken: list = field(default_factory=list)      # the `say` of this round's saved plain writes

    @property
    def latest(self):
        return self.said[0] if self.said else ''

    @cached_property
    def request(self):
        """The user's current request: the latest message, with the one the coach answered
        with a question ("Su içtim" → "Ne kadar?" → "2 bardak")."""
        return self.said[:2] if self.asked else self.said[:1]

    @cached_property
    def asks(self):
        return normalized(' '.join(self.request))

    @cached_property
    def heard(self):
        return [x for message in self.said for x in spoken_numbers(message)]

    @cached_property
    def offered(self):
        return spoken_numbers(self.reply)

    @cached_property
    def words(self):
        return normalized(' '.join(self.said))

    def stated(self, value, scales=(1,), accepted=False):
        """Whether the user wrote this value (1,82 m is 182 cm at scale 100), or accepted it
        from the coach's previous reply."""
        pool = self.heard + (self.offered if accepted else [])
        tolerance = max(.051, abs(value) * .005)
        return any(abs(x * scale - value) <= tolerance for x in pool for scale in scales)


def not_said(label, value, unit=''):
    return (f'{label} ({n(value, 2)}{unit}) kullanıcının mesajlarında yok. Uydurma; kullanıcıya sor '
            '(bir değer önerdiysen önce onayını al).')


# ---------- Tool definitions ----------

def tool(name, description, properties, required=()):
    return {'type': 'function', 'function': {'name': name, 'description': description, 'parameters': {
        'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}}}


DATE = {'type': 'string', 'description': 'YYYY-AA-GG'}
KG = {'type': 'number', 'description': 'kg'}
SPECS = [
    tool('get_app_link', 'Uygulamadaki sayfa veya bölüme bağlantı oluşturur. Grafikte ölçü ve tarih aralığını seçer. '
         'Kayıt değiştirmez; dönen label ve url ile yanıtta Markdown bağlantısı sun.', {
             'page': {'type': 'string', 'enum': list(PAGES)},
             'section': {'type': 'string', 'enum': list(SECTIONS),
                         'description': 'Kilo/ölçü grafiği: measurements; beslenme grafiği: nutrition-chart; '
                                        'beslenme özeti: nutrition-summary; makro dağılımı: macros.'},
             'view': {'type': 'string', 'enum': ['weight', 'nutrition'], 'description': 'Gelişim sekmesi; bölüm verilirse otomatik seçilir.'},
             'metric': {'type': 'string', 'enum': list(BODY_METRICS) + list(NUTRIENTS)},
             'start': DATE, 'end': {**DATE, 'description': 'Aralığın dahil son günü; verilmezse bugün.'},
             'date': {**DATE, 'description': 'today, journal veya sports sayfasında açılacak gün.'},
         }, ['page']),
    tool('get_day', 'Bir günün öğünlerini kimlikleriyle, toplamlarını, günlük hedeflerini ve içilen suyu okur.',
         {'date': {**DATE, 'description': 'YYYY-AA-GG; verilmezse bugün'}}),
    tool('get_history', 'İki tarih arasındaki günlük toplamları, ölçümleri ve hedef değişikliklerini okur; tarih sınırı yok, '
         'ilk kayda kadar okunabilir. Uzun dönem haftalık, aylık veya yıllık özetlenir (grouped): öğünlerde kayıtlı '
         'günlerin günlük ortalaması, ölçüm ve hedefte dönemin son değerleri.',
         {'start': DATE, 'end': {**DATE, 'description': 'YYYY-AA-GG; verilmezse bugün'}}, ['start']),
    tool('find_food', 'Besin veritabanında arar; 100 g başına değerleri, ev ölçülerinin gramını ve kalorisini döndürür.',
         {'query': {'type': 'string', 'description': 'besin adı, ör. "haşlanmış yumurta"'}}, ['query']),
    tool('get_saved_meals', "Kullanıcının Kaydedilenler'deki öğünlerini (şablonlarını) kimlikleriyle okur.", {}),
    tool('get_chat', 'Bir günün sohbetini okur, bugünün "Yeni sohbet"ten önceki kısmı dahil: kullanıcı önceki bir konuşmaya '
         'atıf yaptığında ("dün önerdiğin program"). O gün sohbet yoksa sohbet olan son günleri döndürür.',
         {'date': {**DATE, 'description': 'YYYY-AA-GG; verilmezse bugün'}}),
    tool('delete_water', 'Bir su kaydını siler. Kimliği get_day içindeki water_entries\'ten bul.',
         {'entry_id': {'type': 'string'}}, ['entry_id']),
    tool('update_day', 'Bir günün notunu yazar veya siler, günü tamamlandı olarak işaretler veya yeniden açar. Mevcut not '
         'get_day\'de; yeni bilgi eklerken eskisini de koru.', {
             'date': {**DATE, 'description': 'YYYY-AA-GG; verilmezse bugün'},
             'note': {'type': 'string', 'description': 'günün notunun tamamı, kullanıcının sözleriyle'},
             'clear_note': {'type': 'boolean'},
             'complete': {'type': 'boolean', 'description': 'true: günü tamamla; false: yeniden aç'},
         }),
    tool('search_chat', 'Tüm geçmiş sohbetlerde kelimeyle arar; eşleşen mesajları tarih ve saatleriyle, kısa alıntıyla döndürür. '
         'Kullanıcı önceki bir konuşmayı tarihini bilmeden andığında ("protein tozundan konuşmuştuk") kullan; '
         'bir günün tamamı için sonra get_chat çağır.',
         {'query': {'type': 'string', 'description': '1–6 anahtar kelime, ör. "protein tozu"'}}, ['query']),
    tool('list_tasks', 'Kullanıcının koça kurdurduğu zamanlanmış ve koşullu görevleri kimlikleriyle okur.', {}),
    tool('create_task', 'Koçun kendi kendine çalışacağı bir görev kurar. schedule: belirli saatlerde (her gün, her hafta, '
         'her ay) prompt\'taki işi yapar ve sohbete yazar, ör. "her pazartesi 9\'da haftalık özetimi gönder". condition: '
         'bugünkü bir değer günlük hedefin belirli yüzdesinden fazla sapınca uyarır, ör. "kalori hedefimi %20 aşarsam uyar".', {
        'kind': {'type': 'string', 'enum': ['schedule', 'condition']},
        'title': {'type': 'string', 'description': 'kısa ad, en fazla 60 karakter, ör. "Haftalık özet"'},
        'prompt': {'type': 'string', 'description': 'görev çalışınca koçun yapacağı iş, kullanıcının ağzından, ör. '
                                                    '"Geçen haftanın kalori ve protein ortalamasını özetle"'},
        'frequency': {'type': 'string', 'enum': ['daily', 'weekly', 'monthly'], 'description': 'yalnız schedule'},
        'time': {'type': 'string', 'description': 'SS:DD; schedule için çalışma, condition/below için kontrol saati'},
        'weekday': {'type': 'integer', 'minimum': 0, 'maximum': 6, 'description': 'weekly için; 0 = pazartesi'},
        'month_day': {'type': 'integer', 'minimum': 1, 'maximum': 28, 'description': 'monthly için ayın günü'},
        'metric': {'type': 'string', 'enum': ['calories', 'protein', 'carbs', 'fat', 'fiber', 'water'], 'description': 'yalnız condition'},
        'comparison': {'type': 'string', 'enum': ['above', 'below'], 'description': 'hedefin üstüne çıkınca veya altında kalınca'},
        'percent': {'type': 'integer', 'minimum': 1, 'maximum': 200, 'description': 'hedeften sapma yüzdesi; kullanıcı söylemeli'},
    }, ['kind']),
    tool('cancel_task', 'Bir görevi durdurur. Kimliği list_tasks ile bul.', {'task_id': {'type': 'integer'}}, ['task_id']),
    tool('remember', 'Kullanıcının kendisi hakkında söylediği kalıcı bir bilgiyi not alır veya mevcut bir notu günceller: '
         'alerji veya intolerans, yemediği yiyecekler, beslenme tarzı, sakatlık veya sağlık durumu, antrenman ve öğün düzeni, '
         'benimsediği plan. Notlar her mesajda KULLANICI BAĞLAMI\'nda coach_notes olarak gelir.',
         {'note': {'type': 'string', 'description': 'tek bilgi, kısa, üçüncü tekil kişiyle ve kullanıcının sözlerine yakın; '
                                                     'ör. "Laktoz intoleransı var", "Sabah 7\'de antrenman yapıyor"'},
          'note_id': {'type': 'integer', 'description': 'mevcut bir notu güncellerken coach_notes içindeki id'},
          'evidence': {'type': 'string', 'description': 'kullanıcının mesajından bu bilgiyi doğrulayan, anlamı değiştirmeyen birebir alıntı; olumsuzluğu da içerir'}},
         ['note']),
    tool('forget', 'Artık geçerli olmayan bir notu siler.',
         {'note_id': {'type': 'integer', 'description': 'coach_notes içindeki id'}}, ['note_id']),
    tool('update_profile', 'Profili kaydeder. Yalnız kullanıcının söylediği alanları gönder.', {
        'age': {'type': 'integer', 'minimum': 18, 'maximum': 100},
        'sex': {'type': 'string', 'enum': ['female', 'male', 'unspecified']},
        'height': {'type': 'number', 'description': 'cm'},
        'weight': {'type': 'number', 'description': 'güncel kilo, kg; bugünün tartısı olarak da kaydedilir'},
        'activity': {'type': 'string', 'enum': list(ACTIVITY), 'description': 'günlük hareket düzeyi'},
        'weekly_activity_days': {'type': 'integer', 'minimum': 1, 'maximum': 7, 'description': 'haftada kaç gün spor'},
        'water_target': {'type': 'integer', 'description': 'günlük su hedefi, ml'},
        'water_target_change': {'type': 'integer', 'description': 'su hedefine eklenecek fark, ml; azaltmada negatif'},
        'protein_per_kg': {'type': 'number', 'description': 'kilo başına günlük protein, g (0,8–2,4)'},
    }),
    tool('set_goal', 'Kilo hedefini kurar veya değiştirir. Günlük kalori ve makroları uygulama hesaplar, kaydeder ve döndürür.', {
        'objective_title': {'type': 'string', 'description': 'Kullanıcının kişisel amacı, ör. Yaza kadar karın kası yapmak. Kalori veya protein türü değil.'},
        'goal_id': {'type': 'string', 'description': 'Mevcut hedefin planını güncellerken get_goals içindeki id'},
        'new_objective': {'type': 'boolean', 'description': 'Yeni bağımsız kişisel amaçsa true; her hedefin başlangıcı ve diyeti ayrı saklanır'},
        'goal': {'type': 'string', 'enum': ['lose', 'gain', 'maintain'], 'description': 'vermek, almak, korumak'},
        'target_weight': KG,
        'target_weight_change': {'type': 'number', 'description': 'yalnız kayıtlı hedef kilonun kendisi farkla değişirken ("hedef '
                                 'kilomu 2 kilo düşür"); düşürmede negatif'},
        'change_kg': {'type': 'number', 'description': 'güncel kilodan değişim ("5 kilo vermek"); vermek negatif, almak pozitif'},
        'deadline': {**DATE, 'description': 'hedefe ulaşılacak tarih, YYYY-AA-GG; haftalık hızı uygulama bu tarihe göre hesaplar'},
        'weeks': {'type': 'integer', 'description': 'hedefe kaç haftada ulaşılacak'},
        'weekly_pace_kg': {'type': 'number', 'description': 'yalnız kullanıcı haftalık hız söylediyse'},
        'protein_per_kg': {'type': 'number', 'description': 'kas korumak veya yapmak için 1,8–2,0'},
    }),
    tool('set_daily_targets', 'Kullanıcının kendi verdiği günlük hedefleri kaydeder. Yalnız değişenleri gönder: kullanıcı yeni '
         'değeri söylediyse alanın kendisini, "200 azalt", "20 g artır" dediyse _change alanını (azaltmada negatif).', {
        **{key: {'type': 'number', 'description': unit} for key, _, unit in MACROS},
        **{f'{key}_change': {'type': 'number', 'description': f'mevcut hedefe eklenecek fark, {unit}'} for key, _, unit in MACROS},
    }),
    tool('read_attachment', 'Ekli dosyayı veya görseli okur. Öğün görselinde fotoğrafla öğün ekleme analiziyle besinleri ve değerlerini döndürür. Kayıt yapmaz.', {
        'attachment_id': {'type': 'string', 'description': 'Bağlamdaki attachments listesinden id'},
        'offset': {'type': 'integer', 'minimum': 0, 'description': 'Uzun dosyada okumaya başlanacak karakter; ilk okumada 0. next_offset varsa kalanını oku.'},
    }, ['attachment_id']),
    tool('log_meal', 'Öğünü günlüğe kaydeder; besin değerlerini uygulama hesaplar. Fotoğraf için attachment_id gönder; aynı öğünün fotoğrafları birlikte analiz edilir. İleri tarih plan olur.', {
        'description': {'type': 'string', 'description': 'yiyecek ve içecekler, kullanıcının yazdığı ad ve miktarlarla, ör. "2 yumurta, '
                                                         '1 dilim tam buğday ekmeği, 1 bardak çay"'},
        'attachment_id': {'type': 'string', 'description': 'Ekli fotoğraf veya dosyadan kaydetmek için attachments listesinden id. Fotoğrafta description gerekmez.'},
        'meal_type': {'type': 'string', 'enum': list(MEAL_TYPES)},
        'date': {**DATE, 'description': 'YYYY-AA-GG; verilmezse bugün'},
        'time': {'type': 'string', 'description': 'SS:DD; yalnız kullanıcı söylediyse'},
    }),
    tool('delete_meal', 'Bir öğünü siler. Kimliği get_day ile bul.', {'meal_id': {'type': 'string'}}, ['meal_id']),
    tool('update_meal', 'Kayıtlı bir öğünü düzeltir: içerik miktarı, içerik çıkarma veya ekleme, saat, gün, öğün türü; planlanan '
         'öğünü yendi yapar. Kimliği ve içerik numaralarını (n) get_day ile bul. Yalnız değişenleri gönder.', {
             'meal_id': {'type': 'string'},
             'amounts': {'type': 'array', 'description': 'miktarı değişen içerikler', 'items': {
                 'type': 'object', 'additionalProperties': False, 'required': ['item', 'amount'], 'properties': {
                     'item': {'type': 'integer', 'description': 'get_day içerik numarası (n)'},
                     'amount': {'type': 'number', 'description': 'kullanıcının söylediği miktar'},
                     'unit': {'type': 'string', 'description': 'g, ml veya ölçü (adet, dilim, su bardağı…); verilmezse kayıttaki ölçü'}}}},
             'remove_items': {'type': 'array', 'items': {'type': 'integer'}, 'description': 'öğünde olmayan içeriklerin numaraları'},
             'add': {'type': 'string', 'description': 'eklenecek yiyecekler ve miktarları, ör. "1 dilim tam buğday ekmeği"; öğünde '
                                                     'olan bir besin ("1 yumurta daha") onun miktarına eklenir'},
             'time': {'type': 'string', 'description': 'SS:DD'},
             'date': {**DATE, 'description': 'öğünün doğru günü, YYYY-AA-GG'},
             'meal_type': {'type': 'string', 'enum': list(MEAL_TYPES)},
             'eaten': {'type': 'boolean', 'description': 'true: planlanan öğün yendi; false: yenmedi, plana döner'},
         }, ['meal_id']),
    tool('repeat_meal', 'Önceki bir öğünü (meal_id, get_day ile bul) veya kayıtlı bir öğünü (saved_meal_id, get_saved_meals ile bul) '
         'aynı içerik ve değerlerle yeniden ekler: "dünkü kahvaltının aynısı", "her zamanki yulafım". İleri bir gün plan olur.', {
             'meal_id': {'type': 'string'}, 'saved_meal_id': {'type': 'string'},
             'date': {**DATE, 'description': 'YYYY-AA-GG; verilmezse bugün'},
             'meal_type': {'type': 'string', 'enum': list(MEAL_TYPES)},
             'time': {'type': 'string', 'description': 'SS:DD; yalnız kullanıcı söylediyse'},
         }),
    tool('save_meal', "Kayıtlı bir öğünü Kaydedilenler'e ekler; sonra tek dokunuşla veya repeat_meal ile yeniden eklenir.",
         {'meal_id': {'type': 'string'}}, ['meal_id']),
    tool('add_measurement', 'Tartıyı ve vücut ölçülerini kaydeder; aynı günün ölçümüne eklenir, aynı değeri düzeltir.', {
        'date': {**DATE, 'description': 'YYYY-AA-GG; verilmezse bugün'},
        'weight': KG, 'body_fat': {'type': 'number', 'description': 'yağ oranı, %'},
        'muscle_mass': KG, 'waist': {'type': 'number', 'description': 'bel çevresi, cm'},
        'hip': {'type': 'number', 'description': 'kalça çevresi, cm'},
        'chest': {'type': 'number', 'description': 'göğüs çevresi, cm'},
        'arm': {'type': 'number', 'description': 'kol çevresi, cm'},
        'thigh': {'type': 'number', 'description': 'bacak (uyluk) çevresi, cm'},
        'note': {'type': 'string', 'description': 'ölçüm notu, kullanıcının sözleriyle; ör. "sabah aç karnına"'},
    }),
    tool('delete_measurement', 'Bir günün ölçüm kaydını siler.', {'date': {**DATE, 'description': 'ölçümün günü'}}, ['date']),
    tool('add_habit', 'Haftalık bir alışkanlık ekler.', {
        'kind': {'type': 'string', 'enum': ['protein', 'fiber', 'energy', 'logging', 'custom'],
                 'description': 'protein, lif ve kalori hedefini tutturmak, kayıt tutmak; diğerleri custom'},
        'title': {'type': 'string', 'description': 'custom için kısa ve ölçülebilir, ör. "Direnç antrenmanı"'},
        'target_days': {'type': 'integer', 'minimum': 1, 'maximum': 7, 'description': 'haftada kaç gün'},
    }, ['kind', 'target_days']),
    tool('mark_habit', 'Elle işaretlenen (custom) bir alışkanlığa o gün için işaret koyar veya kaldırır. Kimlik KULLANICI '
         'BAĞLAMI\'ndaki habits içinde.', {
             'habit_id': {'type': 'string'},
             'date': {**DATE, 'description': 'YYYY-AA-GG; verilmezse bugün'},
             'done': {'type': 'boolean', 'description': 'true yapıldı (varsayılan), false işareti kaldır'},
         }, ['habit_id']),
    tool('update_habit', 'Bir alışkanlığın adını veya haftalık gün sayısını değiştirir, onu bitirir ya da yeniden başlatır.', {
        'habit_id': {'type': 'string'},
        'title': {'type': 'string', 'description': 'yalnız custom alışkanlıkta'},
        'target_days': {'type': 'integer', 'minimum': 1, 'maximum': 7},
        'active': {'type': 'boolean', 'description': 'false: bitir (geçmişi kalır); true: yeniden başlat'},
    }, ['habit_id']),
    tool('delete_habit', 'Bir alışkanlığı işaretli günleriyle siler.', {'habit_id': {'type': 'string'}}, ['habit_id']),
    tool('log_water', 'İçilen suyu ekler. Çay, kahve, kola, ayran gibi içecekler log_meal ile kaydedilir.', {
        'amount_ml': {'type': 'integer', 'minimum': 1, 'maximum': 2000},
        'date': {**DATE, 'description': 'YYYY-AA-GG; verilmezse bugün'},
    }, ['amount_ml']),
    tool('rename_coach', 'Kullanıcı sana yeni bir ad verdiğinde ("bundan sonra senin adın Ali", "adını Ali yap") kendi adını '
         'değiştirir. Ad uygulamanın her yerinde görünür.', {
             'name': {'type': 'string', 'description': 'kullanıcının yazdığı ad, ör. "Ali"; varsayılana dönmek için "Koçun"'},
         }, ['name']),
]
from ..features import HABITS_ENABLED, WATER_ENABLED
from . import goal_tools
SPECS.extend(goal_tools.specs(tool, DATE))
if not HABITS_ENABLED:
    SPECS = [spec for spec in SPECS if spec['function']['name'] not in ('add_habit', 'mark_habit', 'update_habit', 'delete_habit')]
if not WATER_ENABLED:
    SPECS = [spec for spec in SPECS if spec['function']['name'] not in ('log_water', 'delete_water')]
    for spec in SPECS:
        properties = spec['function']['parameters'].get('properties', {})
        for key in ('water_target', 'water_target_change'):
            properties.pop(key, None)
        properties.get('plan', {}).get('properties', {}).pop('water_target', None)
        metric = properties.get('metric')
        if metric and 'water' in metric.get('enum', ()):
            metric['enum'] = [value for value in metric['enum'] if value != 'water']
# Writes whose result tells the model nothing its sentence needs: it writes the sentence in `say`, with the
# call, and the turn ends there (agent.settled) instead of a second model round that only says "Not aldım.".
PLAIN_WRITES = {'remember', 'forget', 'log_water', 'delete_water', 'rename_coach', 'update_day', 'mark_habit', 'add_habit',
                'update_habit', 'delete_habit', 'save_meal', 'add_measurement', 'delete_measurement', 'delete_meal', 'cancel_task'}
SAY = {'type': 'string', 'description': 'İşlem yapılınca kullanıcının göreceği tek kısa cümle (ör. "Not aldım."). Kullanıcının yazmadığı sayı içermez.'}
for spec in SPECS:
    if spec['function']['name'] in PLAIN_WRITES:
        spec['function']['parameters']['properties']['say'] = SAY
        spec['function']['parameters']['required'].append('say')   # asked of the model; a call without it still runs
BY_NAME = {spec['function']['name']: spec for spec in SPECS}
# Results name meal types in Turkish; one the model sends back so ("ara öğün") is that type.
MEAL_KEYS = {normalized(name): key for names in (MEAL_NAMES, MEAL_TYPES) for key, name in names.items()}


def execute(user, name, arguments, turn):
    if name in WRITES:
        from .turn_revision import guarded_write
        with guarded_write(user):
            return _guarded_execute(user, name, arguments, turn)
    return _guarded_execute(user, name, arguments, turn)


def _guarded_execute(user, name, arguments, turn):
    started = time.monotonic()
    result, change = _execute(user, name, arguments, turn)
    event = {'tool': name, 'ok': bool(result.get('ok')), 'error_code': result.get('error_code'),
             'rejected_fields': len(result.get('not_saved') or []),
             'status': change.get('status', 'applied') if change else 'unchanged',
             # A tool's time includes the model calls inside it (a meal text or photo read).
             'ms': round((time.monotonic() - started) * 1000)}
    if not result.get('ok'):
        event['error'] = str(result.get('error') or '')[:300]
    turn.events.append(event)
    ai_log.note_tool(event)
    return result, change


def _execute(user, name, arguments, turn):
    """(result for the model, change to keep or None) for one tool call."""
    result, change = run_tool(user, name, arguments, turn)
    if name in WRITES:
        if not result['ok']:
            turn.refused.append((name, result['error']))
        else:
            turn.saved.append(name)
    if result['ok']:
        turn.results.append(result)
    return result, change


def run_tool(user, name, arguments, turn):
    spec = BY_NAME.get(name)
    if spec is None:
        return {'ok': False, 'error_code': 'tool_unknown', 'error': f'"{name}" diye bir araç yok.'}, None
    try:
        raw = json.loads(arguments or '{}') if isinstance(arguments, str) else (arguments or {})
        if isinstance(raw, dict) and isinstance(raw.get('meal_type'), str) and raw['meal_type'] not in MEAL_TYPES:
            raw['meal_type'] = MEAL_KEYS.get(normalized(raw['meal_type']), raw['meal_type'])
        if name in PLAIN_WRITES and isinstance(raw, dict):
            raw.setdefault('say', '')
        params = conform(raw, spec['function']['parameters'])
    except (ValueError, SchemaError) as error:
        return {'ok': False, 'error_code': 'tool_schema', 'error': f'Araç bilgileri geçersiz: {error}'}, None
    params = {key: value for key, value in params.items() if value not in (None, '', [])}
    say = str(params.pop('say', '') or '').strip() if name in PLAIN_WRITES else ''
    turn.called.append(name)
    write = name in WRITES
    if write and turn.writes >= MAX_WRITES:
        return {'ok': False, 'error': 'Bu mesajda yeterince değişiklik yapıldı; kullanıcıya özetle.'}, None
    if not write and name != 'read_attachment' and turn.called.count(name) > READ_LIMIT:
        return {'ok': False, 'error': f'Bu mesajda {name} yeterince çağrıldı; elindeki sonuçlarla yanıtla.'}, None
    try:
        from .budget import remaining
        remaining()
        result, change = (WRITES if write else READS)[name](user, params, turn)
    except Refused as refused:
        return {'ok': False, 'error_code': 'tool_refused', 'error': str(refused)}, None
    except APIError as error:
        return {'ok': False, 'error_code': error.code or 'tool_validation', 'error': error.message}, None
    except Exception:
        # A fault in one tool ends that call, not the turn: earlier changes keep their cards.
        logger.exception('Coach tool %s failed', name)
        return {'ok': False, 'error_code': 'tool_failed', 'error': 'Bu işlem beklenmeyen bir hata yüzünden yapılamadı; kullanıcıya söyle, tekrar deneme.'}, None
    if change:
        change['result']['args'] = params  # replayed as this tool call in later turns' history
        turn.writes += 1
        turn.actions.append(change)
    sources.add(turn.sources, sources.from_write(name, result) if write else sources.from_read(name, result))
    if say:
        turn.spoken.append(say)
    return {'ok': True, **result}, change


# ---------- A reply that disagrees with the tool calls ----------
# The model sometimes writes "not aldım" or "kaydettim" without calling a tool. Told so, it
# mostly writes the same again, so the round after such a claim must call a tool (agent.run
# sends tool_choice), and a final reply that still claims a change no tool made is written
# again before the user reads it (agent.honest).
SAVED_WORDS = re.compile(r'\b(kaydettim|kaydettik|kaydedildi|ekledim|eklendi|guncelledim|guncellendi|kurdum|kuruldu|sildim|silindi|'
                         r'planladim|planlandi|degistirdim|degistirildi|ayarladim|ayarlandi|doldurdum|isledim|duzelttim|'
                         r'duzeltildi|dusurdum|artirdim|azalttim|yukselttim|isaretledim|kaldirdim|cikardim|kaydediyorum)\b')
# The note it says it took or is taking: "not aldım", "not olarak kaydettim", "sağlık notuna ekliyorum",
# "notlarıma ekledim", "aklımda tutacağım", "hatırlayacağım". An offer ("not olarak ekleyebilirim",
# "notlarına ekleyeyim mi?") is not a claim.
NOTE_CLAIM = re.compile(r'\bnot(u|unu|una|lar\w*)? (olarak )?(aldim|aldik|aliyorum|alacagim|ettim|ettik|ediyorum|edecegim|dustum|'
                        r'kaydettim|kaydediyorum|kaydedecegim|tuttum|ekledim|ekledik|ekliyorum|ekleyecegim|eklendi)\b|'
                        r'\b(aklimda tut(acagim|uyorum|tum)|unutmayacagim|hatirlayacagim)\b')
# A record it says it wrote (seen live with Nemotron 3.5, no tool called): "günün notuna 'hastaydım' yazdım",
# "boyunu ve kilonu notladım". Not "sana bir plan yazdım": only a note is a record here.
WROTE_CLAIM = re.compile(r'\bnot(u|unu|una|lar\w*)?\b[^.!?\n]{0,60}\b(yazdim|girdim|isledim)\b|\bnotlad(im|ik)\b')
# A card it says it prepared: "öneri hazırladım", "kartı onaylarsan", "karttan onaylayabilirsin".
CARD_CLAIM = re.compile(r'\b(kart(i|in|ta|tan|taki|la)|(oneri|taslag)\w* (hazirladim|olusturdum))\b')
# Past tense only: "akşamları meyve yiyorum" is a habit for a note, not a meal to log.
MEAL_WRITES = ('log_meal', 'log_water', 'update_meal', 'repeat_meal')
EATEN_WORDS = re.compile(r'\b(yedim|ictim|yedik|ictik|atistirdim)\b')
# An eaten meal already in the records (a plan, an earlier or a saved meal): the model picks the tool.
KNOWN_MEAL_WORDS = re.compile(r'\b(plan\w*|ayni\w*|her zamanki|dunku|onceki|kayitli|kaydettigim)')
# A lasting fact about the user that belongs in a note: a diet, an intolerance or allergy, an injury.
LASTING_WORDS = re.compile(r'\b(alerj|intolera|laktoz|gluten|colyak|vegan|vejetaryen|vejeteryan|pesketaryen|diyabet|'
                           r'insulin direnc|sakatl|menisk|fitik|reflu|gastrit|tiroid)\w*')
# The user speaking about themself: "vejetaryenim", "intoleransım var", "glutensiz besleniyorum".
FIRST_PERSON = re.compile(r'\w(im|um|yim|yum)\b|\b(var|ben|bende|benim)\b')
# ... and not about someone else: "annemin diyabeti var" is the model's call to note.
OTHER_PERSON = re.compile(r'\b(annem|babam|esim|kardesim|arkadasim|oglum|kizim|cocugum|ablam|abim|dedem|ninem|anneannem|'
                          r'babaannem|teyzem|amcam|halam|dayim|sevgilim|partnerim|ailem)\w*')
QUESTION = re.compile(r'\?|\b(ne|neler|kac|nasil|hangi|mi|mu|misin|musun|miydi|muydu)\b')
UNSAVED = 'Bunu kaydedemedim. Bir kez daha yazar mısın?'
# "Kaydedeyim mi?", "çıkarayım mı?", "onaylıyor musun?": asked about a change the user plainly asked for (seen live
# after "kahvaltıda peynir yoktu, onu çıkar"). "Hangisini sileyim?" asks which one and is not this.
ASKS_LEAVE = re.compile(r'\b\w+(eyim|ayim|iyim|uyim)\s+mi\b|\bonayl\w*\s+m[iu]s[iu]n')
# A request to change something, not a question about it. Not "yaz" or "yap": "yaza kadar sörfçü vücudu"
# is a wish the coach rightly answers with a target to agree on ("Bu hedefi kurayım mı?").
CHANGE_WORDS = re.compile(rf'{DELETE_WORDS.pattern}|\b(ekle|kaydet|isle|guncelle|duzenle)\w*|\bkur\b')


@dataclass
class Nudge:
    """One more round for a reply that disagrees with the tool calls: the note the model is given
    and the tool that round must call ('required': any tool; None: the model chooses)."""
    note: str
    tool: str | None = None


def claims(turn, reply):
    """'note' or 'change' when the reply says something was saved that no tool of this turn saved,
    else None. A question with nothing new in it ("kaydettin mi?") may be answered with an
    earlier turn's change."""
    told = normalized(reply)
    if NOTE_CLAIM.search(told) and not {'remember', 'update_day'} & set(turn.saved):   # a day's note is a note too
        claim = 'note'
    elif not turn.saved and (SAVED_WORDS.search(told) or WROTE_CLAIM.search(told)):
        claim = 'change'
    elif cardless(turn) and CARD_CLAIM.search(told):
        claim = 'change'  # a card to approve that no tool made
    else:
        return None
    latest = normalized(turn.latest)
    if QUESTION.search(latest) and not (LASTING_WORDS.search(latest) or EATEN_WORDS.search(latest) or spoken_numbers(turn.latest)):
        return None
    return claim


def cardless(turn):
    """No card to speak of: nothing was made in this turn."""
    return not turn.actions


def wanted_tool(turn, claim):
    """The tool a claimed change needs, read from the user's latest words; 'required' when unclear."""
    from .introduction import requested_name
    latest = normalized(turn.latest)
    eaten = EATEN_WORDS.search(latest)
    if claim != 'note' and requested_name(turn.latest):
        return 'rename_coach'
    if claim == 'note' or (LASTING_WORDS.search(latest) and not eaten):
        return 'remember'
    if eaten and not KNOWN_MEAL_WORDS.search(latest) and not water_said(latest):
        return 'log_meal'
    return 'required'


def nudge(turn, reply):
    """A Nudge when the reply and the tool calls disagree (agent.run), else None."""
    claim = claims(turn, reply)
    if claim:
        if turn.refused:
            # The call was made and refused: the claim is what must go, not another attempt.
            errors = '; '.join(f'{name}: {error}' for name, error in turn.refused[:3])
            return Nudge(f'Bu turda araçlar hata döndürdü ve hiçbir şey kaydedilmedi ({errors}). Nedenini söyle veya eksik '
                         'bilgiyi sor; "kaydettim", "not aldım" deme.')
        return Nudge('Bu turda hiçbir araç çağrılmadı; hiçbir şey kaydedilmedi. Kullanıcının istediğini şimdi uygun araçla yap. '
                     '"Kaydettim", "not aldım" gibi sözleri yalnız araç başarılı döndükten sonra kullan.', wanted_tool(turn, claim))
    latest = normalized(turn.latest)
    asking = QUESTION.search(latest)
    if (ASKS_LEAVE.search(normalized(reply)) and not turn.saved and not turn.refused and not asking
            and (CHANGE_WORDS.search(latest) or EATEN_WORDS.search(latest))):
        return Nudge('Kullanıcı bunu açıkça istedi: onay sormadan uygun araçla yap. Her değişiklik yanıtın altında görünür ve '
                     'geri alınabilir.', 'required')
    # "Bundan sonra senin adın Ali": answered as Ali without the tool, every screen still shows the old name.
    from .introduction import requested_name
    if 'rename_coach' not in turn.called and requested_name(turn.latest):
        return Nudge('Kullanıcı sana yeni bir ad verdi: rename_coach ile adını değiştir; uygulama yeni adı her yerde '
                     'gösterir. Sonra mesajının geri kalanını yanıtla.', 'rename_coach')
    # A refused call counts as none: tea sent to log_water is still a drink to log. Plain water is
    # not logged while water is off.
    if (not set(MEAL_WRITES) & set(turn.saved) and EATEN_WORDS.search(latest) and not asking
            and (WATER_ENABLED or not water_said(latest))):
        return Nudge('Kullanıcı yediğini veya içtiğini yazdı: yeni öğünü log_meal (çay, kahve, kola gibi içecekler de öğündür), '
                     f'{"yalnız suyu log_water ile kaydet; " if WATER_ENABLED else ""}planladığı öğünü '
                     'yediyse update_meal (eaten: true), önceki veya kayıtlı bir öğünün aynısını yediyse repeat_meal kullan. '
                     'Yalnız bir soru soruyorsa kaydetmeden yanıtla.')
    if (turn.attachments and 'log_meal' not in turn.called
            and re.search(r'\b(ekle|kaydet)\w*', latest)
            and re.search(r'\b(ogun|fotograf|gorsel|resim|kahvalti|ogle|aksam|yemeg|bunu)\w*', latest)):
        return Nudge('Kullanıcı ekteki öğünü kaydetmeni istedi. Bağlamdaki doğru attachment_id ile log_meal çağır; ekin içeriğini '
                     'bilmiyorsan önce read_attachment kullan.')
    lasting = {match.group(1) for match in LASTING_WORDS.finditer(latest)}
    if (lasting and 'remember' not in turn.called and tells_lasting_fact(latest) and not OVER_WORDS.search(latest)
            and not any(stem in normalized(note) for note in turn.notes for stem in lasting)):
        return Nudge('Kullanıcı kendisi hakkında kalıcı bir bilgi verdi (beslenme tarzı, intolerans, alerji, sakatlık veya '
                     'sağlık durumu): remember ile kısa bir not al, sonra mesajının geri kalanını yanıtla.', 'remember')
    return None


def tells_lasting_fact(latest):
    """Whether a part of the message states a lasting fact rather than asks about one:
    "laktoz intoleransım var, akşam ne yiyeyim?" does, "gluten nedir?" does not."""
    return any(LASTING_WORDS.search(part) and FIRST_PERSON.search(part) and not QUESTION.search(part)
               and not OTHER_PERSON.search(part) for part in re.split(r'[,.;!?]|\b(?:ama|fakat|ve)\b', latest))


def without_claims(reply, turn=None):
    """The reply without its sentences that claim a change: the last resort when the model
    keeps claiming one no tool made."""
    sentences = re.split(r'(?<=[.!?])\s+', reply.strip())
    patterns = (SAVED_WORDS, NOTE_CLAIM, *((CARD_CLAIM,) if turn is not None and cardless(turn) else ()))
    kept = [s for s in sentences if not any(pattern.search(normalized(s)) for pattern in patterns)]
    text_ = ' '.join(kept).strip()
    return text_ if re.search(r'\w', text_) else ''


WRITTEN_NUMBER = re.compile(r'(?<![\d.,])(\d{1,3}(?:\.\d{3})+(?![\d,])|\d+(?:,\d+)?)')


def result_numbers(turn):
    """Every number this turn's tools returned (the meal just logged, the new target, a day read):
    the reply may state them although they are not the records' totals."""
    found = []

    def walk(value):
        if isinstance(value, bool):
            return
        if isinstance(value, (int, float)):
            found.append(float(value))
        elif isinstance(value, str):
            # Written as the cards write them: "1.673 kcal", "62,5 kg".
            found.extend(claim_value(raw) for raw in WRITTEN_NUMBER.findall(value))
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)

    walk(turn.results)
    walk([action['card'] for action in turn.actions])
    return found


# ---------- Reading ----------

def r(value, digits=0):
    return round(value, digits) if isinstance(value, (int, float)) else value


# Nutrients in what the model reads back are named in Turkish: it repeats the names it sees ("15 g fat").
NUTRIENT_NAMES = {'calories': 'kcal', 'protein': 'protein_g', 'carbs': 'karbonhidrat_g', 'fat': 'yag_g', 'fiber': 'lif_g'}


def nutrients(values):
    return {name: r(values[key]) for key, name in NUTRIENT_NAMES.items() if (values or {}).get(key) is not None}


def ingredient(food, index=None, said=''):
    """An ingredient as the model reads it: the amount to say ('2 adet') and the grams behind it,
    which are the app's arithmetic and said only when the user speaks in grams. `said` is the user's
    words for the meal (actions.food_name)."""
    item = {'n': index} if index is not None else {}
    item.update(name=food_name(food, said)[:60], amount=amount_label(food), grams=r(food.get('grams')))
    return item


def food_line(food, check=(), said=''):
    """'Haşlanmış yumurta · 2 adet' on a card; a food the database could not confirm, or whose amount
    was assumed, is marked as in the meal editor."""
    return f'{food_name(food, said)} · {amount_label(food)}' + (' · kontrol et' if food.get('name') in check else '')


def meal_lines(meal, when, check=(), said=''):
    """A meal's card: title, when, values and ingredients. A meal of one food named after it is one
    line ('Muz · 1 adet'), not the name twice."""
    foods = meal.get('foods') or []
    if len(foods) == 1 and normalized(food_name(foods[0])) == normalized(meal['title']):
        return [food_line(foods[0], check, said), when, macro_line(meal)]
    lines = [meal['title'], when, macro_line(meal), *(food_line(food, check, said) for food in foods[:8])]
    if len(foods) > 8:
        lines.append(f've {len(foods) - 8} içerik daha')
    return lines


def meal_row(meal):
    """A meal as the coach reads it: its ingredients numbered for update_meal."""
    row = {'id': str(meal.pk), 'time': meal.time, 'type': MEAL_NAMES.get(meal.meal_type, meal.meal_type), 'title': meal.title[:80],
           'status': meal.status,
           **nutrients({key: getattr(meal, key) for key in NUTRIENT_NAMES})}
    if meal.foods:
        row['items'] = [{**ingredient(food, index, meal.description), 'kcal': r(food.get('calories'))}
                        for index, food in enumerate(meal.foods, 1)]
    if meal.notes:
        row['notes'] = meal.notes[:200]
    return row


def get_day(user, params, turn):
    from ..models import DayLog
    selected = day(params.get('date')) if params.get('date') else timezone.localdate()
    meals = list(Meal.objects.filter(user=user, date=selected).order_by('time', 'created_at'))
    totals = day_totals([m for m in meals if m.status == 'eaten'])
    result = {'date': str(selected), 'meals': [meal_row(m) for m in meals],
              'eaten_totals': nutrients(totals), 'daily_goals': nutrients(goal_for(user, selected))}
    if WATER_ENABLED:
        water = list(WaterEntry.objects.filter(user=user, date=selected).order_by('created_at'))
        result['water_ml'] = sum(w.amount for w in water)
        if water:
            result['water_entries'] = [{'id': str(w.pk), 'ml': w.amount} for w in water]
    log = DayLog.objects.filter(user=user, date=selected).first()
    if log and (log.notes or log.complete):
        result['day'] = {'note': log.notes, 'complete': log.complete}
    measured = WeightEntry.objects.filter(user=user, date=selected).first()
    if measured:
        # Seen live: with the measurement only in the context, "dünkü tartımı sil" found none.
        keys = ('weight', 'body_fat', 'muscle_mass', 'waist', 'hip', 'chest', 'arm', 'thigh', 'notes')
        result['measurement'] = {key: getattr(measured, key) for key in keys if getattr(measured, key) not in (None, '')}
    return result, None


def get_history(user, params, turn):
    end = day(params.get('end')) if params.get('end') else timezone.localdate()
    start = day(params['start'])
    if start > end:
        start, end = end, start
    days = {}
    for meal in Meal.objects.filter(user=user, status='eaten', date__range=(start, end)):
        days.setdefault(meal.date, []).append(meal)
    logged = []
    for selected, rows in sorted(days.items()):
        totals = day_totals(rows)
        logged.append({'date': str(selected), 'meals': len(rows), **nutrients(totals)})
    keys = ('weight', 'body_fat', 'muscle_mass', 'waist', 'hip', 'chest', 'arm', 'thigh', 'notes')
    measured = [{'date': str(w.date), **{k: getattr(w, k) for k in keys if getattr(w, k) not in (None, '')}}
                for w in WeightEntry.objects.filter(user=user, date__range=(start, end)).order_by('date')]
    goals = [{'date': str(g.date), **nutrients({'calories': g.calories, 'protein': g.protein})}
             for g in GoalHistory.objects.filter(user=user, date__range=(start, end)).order_by('date')]
    rows, grouped, left = {'logged_days': logged, 'measurements': measured, 'goal_changes': goals}, {}, HISTORY_CHARS
    for name, share in HISTORY_SHARES:
        rows[name], period = fitted(rows[name], min(share or left, left), average if name == 'logged_days' else latest)
        left -= len(json.dumps(rows[name], ensure_ascii=False, default=str))
        if period != 'day':
            grouped[name] = period
    result = {'start': str(start), 'end': str(end), **rows}
    if grouped:
        result['grouped'] = grouped
    return result, None


PERIODS = {'week': lambda d: str(d - timedelta(days=d.weekday())), 'month': lambda d: str(d)[:7], 'year': lambda d: str(d)[:4]}


def fitted(rows, budget, combine):
    """Daily rows, or the finest of week, month and year whose rows fit in budget characters."""
    if len(json.dumps(rows, ensure_ascii=False, default=str)) <= budget:
        return rows, 'day'
    for period, key in PERIODS.items():
        groups = {}
        for row in rows:
            groups.setdefault(key(date.fromisoformat(row['date'])), []).append(row)
        merged = [combine(period, start, group) for start, group in groups.items()]
        if len(json.dumps(merged, ensure_ascii=False, default=str)) <= budget or period == 'year':
            return merged, period


def average(period, start, days):
    """Logged days of one period: their count, meals and the average day."""
    names = [name for name in NUTRIENT_NAMES.values() if any(name in row for row in days)]
    return {period: start, 'days': len(days), 'meals': sum(row['meals'] for row in days),
            **{name: round(sum(row.get(name, 0) for row in days) / len(days)) for name in names}}


def latest(period, start, rows):
    """Measurements or goals of one period: each value as last recorded, dated by the last record."""
    return {key: value for row in rows for key, value in row.items()}


def find_food(user, params, turn):
    from ..food_catalog import public_food, search, user_food_entry
    query = text(params.get('query', ''), 'Arama', 80, True)
    custom = [user_food_entry(row) for row in UserFood.objects.filter(user=user)]
    foods = [public_food(food) for food in search(query, custom, limit=5)]
    # One of each measure with its energy: "2 yumurta kaç kalori?" is answered in eggs, not in grams.
    return {'query': query, 'foods': [{'name': f['name'], 'per': '100 ' + ('ml' if f.get('basis_unit') == 'ml' else 'g'),
                       **nutrients(f['per_100g']),
                       'units': [{'unit': u['label'], 'grams': u['grams'], 'kcal': r((f['per_100g'].get('calories') or 0) * u['grams'] / 100)}
                                 for u in f['units'][:4]]} for f in foods]}, None


def get_saved_meals(user, params, turn):
    rows = SavedMeal.objects.filter(user=user).order_by('-updated_at')[:50]
    return {'saved_meals': [{'id': str(row.pk), 'title': row.title[:80], 'type': MEAL_NAMES.get(row.meal_type, row.meal_type),
                             **nutrients(row.payload),
                             'items': [{key: value for key, value in ingredient(food, said=row.payload.get('description') or '').items()
                                        if key != 'grams'}
                                       for food in (row.payload.get('foods') or [])[:8]]}
                            for row in rows]}, None


CHAT_DAY = 40   # messages of one day get_chat returns


def get_chat(user, params, turn):
    """One day's conversation. What it says is history: values in it still have to be in the
    user's messages of this conversation before a tool saves them."""
    selected = day(params.get('date'))
    if selected > timezone.localdate():
        raise Refused('Gelecek bir günün sohbeti yok.')
    rows = list(ChatMessage.objects.filter(user=user, created_at__date=selected).prefetch_related('actions')[:CHAT_DAY])
    messages = []
    for m in rows:
        item = {'time': timezone.localtime(m.created_at).strftime('%H:%M'), 'from': 'kullanıcı' if m.role == 'user' else 'koç',
                'text': m.content[:600]}
        made = [a.card.get('title', a.kind) + (' (geri alındı)' if a.status == 'undone' else '')
                for a in m.actions.all() if a.status in ('applied', 'undone')]
        if made:
            item['changes'] = made
        messages.append(item)
    result = {'date': str(selected), 'messages': messages}
    if not messages:
        days = ChatMessage.objects.filter(user=user).dates('created_at', 'day', order='DESC')[:7]
        result.update(note='Bu gün sohbet yok.', days_with_chat=[str(d) for d in days])
    return result, None


def attachment_for(user, params, turn):
    attachment = next((a for a in turn.attachments if str(a.pk) == params.get('attachment_id') and a.user_id == user.pk), None)
    if attachment is None:
        raise Refused('Bu ek bu konuşmada bulunamadı. Kullanıcının eklediği dosyanın kimliğini kullan.')
    return attachment


def read_attachment(user, params, turn):
    from .attachments import photo_draft
    from .tasks import read_chat_image
    attachment = attachment_for(user, params, turn)
    if not attachment.content_type.startswith('image/'):
        offset = params.get('offset', 0)
        end = offset + 6000
        return {'name': attachment.name, 'text': attachment.extracted_text[offset:end], 'data_only': True,
                'characters': len(attachment.extracted_text),
                'next_offset': end if end < len(attachment.extracted_text) else None}, None
    if attachment.extracted_text:
        return {'name': attachment.name, 'text': attachment.extracted_text, 'data_only': True}, None
    try:
        job = photo_draft(user, attachment, turn.latest)
    except APIError as error:
        if error.code != 'image_unclear' or not attachment.photo_id:
            raise
        with attachment.photo.file.open('rb') as source:
            attachment.extracted_text = read_chat_image(user, source.read())
        attachment.save(update_fields=['extracted_text'])
        return {'name': attachment.name, 'text': attachment.extracted_text, 'data_only': True}, None
    draft = job.result
    return {'attachment_id': str(attachment.pk), 'title': draft['title'], **nutrients(draft),
            'foods': [{**ingredient(food), **nutrients(food)} for food in draft['foods']],
            'notes': draft.get('notes'), 'questions': draft.get('questions'),
            'estimate': True, 'saved': job.status == 'completed'}, None


def search_chat(user, params, turn):
    """Earlier messages with these words. Like get_chat, what they say is history."""
    query = text(params.get('query', ''), 'Arama', 80, True)
    found = chat_search.search(user, query, limit=12)
    matches = [{'date': row['date'], 'time': row['time'], 'from': 'kullanıcı' if row['role'] == 'user' else 'koç',
                'text': row['snippet']} for row in found]
    result = {'query': query, 'matches': matches}
    if not matches:
        result['note'] = 'Eşleşen mesaj yok; başka kelimelerle dene veya kullanıcıya sor.'
    return result, None


def list_tasks(user, params, turn):
    return {'tasks': [{'id': task.pk, 'title': task.title, 'when': schedule.describe(task), 'active': task.active,
                       'prompt': task.prompt} for task in CoachTask.objects.filter(user=user)]}, None


READS = {'get_app_link': app_link, 'get_day': get_day, 'get_history': get_history, 'find_food': find_food, 'get_chat': get_chat,
         'get_saved_meals': get_saved_meals, 'read_attachment': read_attachment, 'search_chat': search_chat,
         'list_tasks': list_tasks}


# ---------- Changing ----------

def last_change(user):
    return RecordChange.objects.filter(user=user).order_by('-pk').values_list('pk', flat=True).first() or 0


def changed_since(user, mark):
    return list(RecordChange.objects.filter(user=user, pk__gt=mark).order_by('pk').values_list('pk', flat=True))


def change(kind, title, lines, payload, undo):
    return {'kind': kind, 'card': {'title': title, 'lines': lines}, 'payload': json.loads(json.dumps(payload, default=str)),
            'result': {'undo': undo}}


def measure(value, unit):
    return f'%{n(value, 1)}' if unit == '%' else f'{n(value, 2)}{" " + unit if unit else ""}'


def height_stated(turn, value):
    words = normalized(' '.join(turn.said))
    if re.search(r'\b(?:boy\w*|cm|santimetre|metre)\b|\d\s*m\b', words):
        return turn.stated(value, (1, 100))
    # Only a direct answer to the coach's immediately preceding height question may be unitless.
    return bool(re.fullmatch(r'\s*\d+(?:[.,]\d+)?\s*', turn.latest)
                and re.search(r'\bboy\w*', normalized(turn.reply)) and turn.stated(value, (1,100)))


def update_profile(user, params, turn):
    from .. import views
    latest = normalized(turn.latest)
    explicit = bool(re.search(r'\bprofil\w*.*\b(guncelle|doldur|olustur|kaydet|degistir)', latest))
    if QUESTION.search(latest) and not explicit:
        raise Refused('Bu bir koç sorusu; profil değiştirmeden yanıtla.')
    profile = Profile.objects.get(user=user)
    patch, refused, relative = {}, [], set()
    if not WATER_ENABLED:
        params.pop('water_target', None)
        params.pop('water_target_change', None)
    delta = params.pop('water_target_change', None)
    if delta is not None and 'water_target' not in params:
        # "Su hedefimi yarım litre artır": the difference is the user's, the new target the app's sum.
        if not turn.stated(abs(delta), (1, 1000), accepted=True):
            refused.append(not_said('Su hedefi farkı', abs(delta), ' ml'))
        elif not profile.water_target:
            refused.append('Su hedefi kayıtlı değil; yeni değeri sor.')
        else:
            params['water_target'] = profile.water_target + delta
            relative.add('water_target')
    for key, value in params.items():
        if key in PROFILE:
            label, unit, low, high, integer = PROFILE[key]
            try:
                value = number(value, label, low, high)
            except APIError as error:
                refused.append(error.message)
                continue
            if key == 'height' and not height_stated(turn, value):
                refused.append('Boy için açık cm/metre birimi veya boy ifadesi gerekir.')
                continue
            scales = {'height': (1, 100), 'water_target': (1, 1000)}.get(key, (1,))
            if key in ('weight', 'age', 'height') and key not in relative:
                # Latest statement about this field wins. A target/old/other person's
                # weight is never evidence for today's weight, even if numbers match.
                direct = re.fullmatch(r'\d+(?:[.,]\d+)?', turn.latest.strip())
                asked = {'weight': r'kilo|tartı', 'height': r'boy', 'age': r'yaş'}[key]
                direct_answer = direct and re.search(asked, turn.reply, re.I)
                fact = ({'value': float(turn.latest.strip().replace(',', '.'))} if direct_answer else
                        next((body_facts(message)[key] for message in turn.said if key in body_facts(message)), None))
                if fact is not None and abs(fact['value'] - value) > .05:
                    refused.append(f'{label} kullanıcının bu alan için söylediği {n(fact["value"], 2)} ile çelişiyor.')
                    continue
                if fact is None and not direct_answer:
                    refused.append(not_said(label, value, f' {unit}' if unit else '') + ' Bu alan için açık beyan gerekiyor.')
                    continue
            if key not in relative and not turn.stated(value, scales, accepted=key in ('water_target', 'protein_per_kg')):
                refused.append(not_said(label, value, f' {unit}' if unit else ''))
                continue
            patch[key] = int(round(value)) if integer else round(value, 2 if key == 'protein_per_kg' else 1)
        elif key == 'sex':
            if not SEX_WORDS[value].search(turn.words):
                refused.append('Cinsiyeti kullanıcı söylemedi; isimden veya üsluptan çıkarma, sor.')
                continue
            patch[key] = value
        elif key == 'activity':
            patch[key] = value
    current_weight = effective_weight(profile, user=user)['value'] if 'weight' in patch else None
    patch = {key: value for key, value in patch.items()
             if getattr(profile, key) != value or key == 'weight' and current_weight != value}
    if not patch:
        if refused:
            raise Refused(' '.join(refused))
        return {'changed': False, 'message': 'Profilde bu bilgiler zaten kayıtlı.'}, None
    lines = []
    for key, value in patch.items():
        if key in ('sex', 'activity'):
            names = SEX if key == 'sex' else ACTIVITY
            lines.append(f'{"Cinsiyet" if key == "sex" else "Hareket düzeyi"}: {names.get(getattr(profile, key), "—")} → {names[value]}')
        else:
            label, unit = PROFILE[key][:2]
            before = getattr(profile, key)
            lines.append(f'{label}: {measure(before, unit) if before else "—"} → {measure(value, unit)}')
    mark = last_change(user)
    call(user, views.profile, 'PUT', patch)
    profile.refresh_from_db()
    missing = [label for key, label in PROFILE_NEEDED if getattr(profile, key) in (None, '')]
    result = {'saved': patch, 'missing_for_daily_targets': missing}
    if refused:
        result['not_saved'] = refused
    return result, change('update_profile', 'Profil güncellendi', lines, patch, {'changes': changed_since(user, mark)})


# What the daily targets are calculated from.
PROFILE_NEEDED = (('age', 'yaş'), ('sex', 'cinsiyet'), ('height', 'boy'), ('weight', 'kilo'), ('activity', 'hareket düzeyi'))


def weeks_until(params, today):
    if params.get('weeks'):
        return params['weeks']
    if params.get('deadline'):
        deadline = day(params['deadline'])
        if deadline > today:
            return max(1, -(-(deadline - today).days // 7))
    return None


# The dates the prompt names for "yaza kadar" and "yılbaşına kadar": the next 1 June and 1 January.
UNTIL = [(re.compile(r'\byaz(a|in basina) kadar'), 6), (re.compile(r'\b(yilbasina|yil sonuna) kadar'), 1)]


def said_time_frame(turn, today):
    """The time frame in the user's request ("yaza kadar", "3 ayda"), for a goal the model sent
    without one: {'deadline'}, {'weeks'} or {}."""
    from ..goal_plan import SPAN, WEEKS_PER
    for pattern, month in UNTIL:
        if pattern.search(turn.asks):
            deadline = today.replace(month=month, day=1)
            return {'deadline': str(deadline if deadline > today else deadline.replace(year=today.year + 1))}
    span = SPAN.search(turn.asks)
    if span:
        try:
            return {'weeks': max(1, round(float(amount(span['n'])) * WEEKS_PER[span['unit']]))}
        except (APIError, ValueError, TypeError):
            pass
    return {}


@transaction.atomic
def set_goal(user, params, turn):
    from .. import views
    from . import views as ai_views
    latest = normalized(turn.latest)
    explicit = bool(re.search(r'\bhedef\w*.*\b(belirle|kur|degistir|ayarla|kaydet)', latest))
    if QUESTION.search(latest) and not explicit:
        raise Refused('Bu bir koç sorusu; hedef değiştirmeden yanıtla.')
    views.user_lock(user)
    from .checks import text_intent
    from .tasks import goal_intent_from, plan_for
    said = text_intent(' '.join(turn.request))
    sent = dict(params)
    if params.get('target_weight_change') is not None and said.get('change'):
        # "5 kilo vermek istiyorum" is a change from today's weight, not of the target already set.
        del params['target_weight_change']
        params['change_kg'] = said['change']
    target = params.get('target_weight')
    if target is not None and params.get('change_kg') is None and not turn.stated(target, accepted=True) and said.get('change'):
        # "5 kilo vermek istiyorum" sent as a target weight the user did not say (63, or 73 the wrong
        # way): the change the user said is used instead.
        params['change_kg'] = said['change']
        del params['target_weight']
    if said.get('goal') and params.get('goal') not in (None, said['goal']):
        params['goal'] = said['goal']  # "vermek" is losing, whatever the model sent
    corrected = None
    if params != sent:
        # Told to the model, which otherwise explains the difference from what it sent.
        stated = said.get('change')
        corrected = 'Hedef kullanıcının sözüne göre kuruldu' + \
            (f' ({n(abs(stated), 1)} kg {"vermek" if stated < 0 else "almak"})' if stated else '') + \
            '; gönderdiğin değerler kullanılmadı, bunu anlatma.'
    if not any(params.get(key) for key in ('deadline', 'weeks', 'weekly_pace_kg')):
        params.update(said_time_frame(turn, timezone.localdate()))
    for key, label in (('target_weight', 'Hedef kilo'), ('target_weight_change', 'Hedef kilo farkı'), ('change_kg', 'Kilo değişimi'),
                       ('weekly_pace_kg', 'Haftalık hız')):
        if params.get(key) is not None and not turn.stated(abs(params[key]), accepted=True):
            raise Refused(not_said(label, abs(params[key]), ' kg'))
    # A value the user gave for one field is not accepted for another ("70" said as the target).
    stated_goal = next((text_intent(message) for message in turn.said if text_intent(message)), {})
    for key, field in (('target_weight', 'target_weight'), ('change_kg', 'change'), ('weekly_pace_kg', 'pace'), ('weeks', 'weeks')):
        expected = stated_goal.get(field)
        if expected is not None and params.get(key) is not None and abs(params[key] - expected) > (.5 if key == 'weeks' else .05):
            raise Refused(f'{key} kullanıcının bu alan için belirttiği değerle çelişiyor; yeniden sor.')
    if params.get('goal') and stated_goal.get('goal') and params['goal'] != stated_goal['goal']:
        raise Refused('Hedef yönü kullanıcının isteğiyle çelişiyor.')
    profile = Profile.objects.get(user=user)
    difference = params.pop('target_weight_change', None)
    if difference is not None and params.get('target_weight') is None:
        # "Hedef kilomu 2 kilo düşür": from the target already set.
        if profile.target_weight is None:
            raise Refused('Kayıtlı bir hedef kilo yok; hedef kiloyu sor.')
        params['target_weight'] = round(profile.target_weight + difference, 1)
        params.setdefault('goal', profile.goal or None)
    today = timezone.localdate()
    deadline = day(params['deadline']) if params.get('deadline') else None
    if deadline is not None and deadline <= today:
        raise Refused('Hedef tarihi bugünden sonra olmalı; tarihi sor.')
    intent = goal_intent_from({'goal': params.get('goal'), 'target_weight': params.get('target_weight'),
                               'change_kg': params.get('change_kg'), 'weeks': None if deadline else weeks_until(params, today),
                               'weekly_pace_kg': params.get('weekly_pace_kg')})
    if deadline:
        # The date itself sets the pace (goal_plan.pace_for), to the day.
        intent['deadline'] = str(deadline)
    if not any(key in intent for key in ('goal', 'target_weight', 'change')):
        raise Refused('Hedefin yönü yok: kilo vermek, almak veya korumak mı istediğini sor.')
    protein = params.get('protein_per_kg')
    if protein is not None:
        protein = number(protein, 'Kilo başına protein', .8, 2.4)
    profile.diet_pattern = 'balanced'
    missing = [label for key, label in PROFILE_NEEDED if getattr(profile, key) in (None, '')]
    try:
        plan = plan_for(user, profile, intent, protein)  # a weight said this turn is already saved
        if not plan['goals']:
            raise APIError(plan['goals_error'] or 'Günlük hedefler hesaplanamadı.')
    except APIError as error:
        # The goal waits for the profile: asked for, then set with the same words.
        raise Refused(error.message + (f' Profilde eksik: {", ".join(missing)}. Bunları tek mesajda sor; kullanıcı söyleyince '
                                       'update_profile, ardından aynı hedefle set_goal çağır.' if missing else ''))
    pace = plan['effective_pace'] or plan['pace']
    lines = [plan['title']]
    if plan['goal'] == 'maintain':
        lines.append(f'Kilonu {n(plan["weight"], 1)} kg civarında korumak')
    else:
        line = f'{n(plan["weight"], 1)} → {n(plan["target_weight"], 1)} kg' if plan['target_weight'] is not None else \
            ('Kilo vermek' if plan['goal'] == 'lose' else 'Kilo almak')
        line += f' · haftada {n(pace, 2)} kg'
        if plan['weeks']:
            line += f' · {plan["weeks"]} hafta ({long_date(day(plan["arrival"]))})'
        lines.append(line)
    lines.append('Günlük ' + macro_line(plan['goals']))
    if protein:
        lines.append(f'Protein kilo başına {n(protein, 1)} g')
    if plan['deadline_met'] is False:
        lines.append(f'{long_date(day(plan["deadline"]))} için haftada {n(plan["required_pace"], 2)} kg gerekir; güvenli hızla varış '
                     f'{long_date(day(plan["arrival"]))}')
    payload = {'approved': True, 'goal': plan['goal'], 'weight': None, 'target_weight': plan['target_weight'],
               'pace': plan['pace'], 'protein_per_kg': protein, 'goals': plan['goals'], 'habits': [], 'diet_pattern': 'balanced'}
    from ..goal_tracking import data_for
    objective = {}
    if params.get('objective_title'):
        objective['title'] = params['objective_title']
    elif re.search(r'\b(karin|kas|yaza|fit|maraton|sikilas)\w*', latest):
        objective['title'] = turn.latest[:300]
    if params.get('goal_id'):
        objective['id'] = params['goal_id']
    elif objective.get('title'):
        active = next((g for g in data_for(user)['goals'] if g['is_active_plan']), None)
        objective['new'] = not active or active['title'] != objective['title']
    if params.get('new_objective'):
        objective['new'] = True
    if plan['deadline'] or plan['arrival']:
        # The goal's date: the one the user gave (or the time frame's end), else when the plan gets there.
        objective['deadline'] = plan['deadline'] or plan['arrival']
        objective['pace_mode'] = 'deadline' if plan['deadline'] else 'pace'
    payload['objective'] = objective
    mark = last_change(user)
    call(user, ai_views.goal_apply, 'POST', payload)
    slowed = bool(plan['effective_pace'] and plan['pace'] and plan['effective_pace'] < plan['pace'] - .005)
    if slowed:
        # The energy floor or the 1%/week cap slowed the plan: said, not hidden.
        lines.append(f'Güvenli sınır nedeniyle hız haftada {n(plan["pace"], 2)} yerine {n(plan["effective_pace"], 2)} kg')
    result = {'goal': plan['title'], 'weight': plan['weight'], 'target_weight': plan['target_weight'],
              'weekly_pace_kg': pace, 'weeks': plan['weeks'], 'arrival': plan['arrival'] and long_date(day(plan['arrival'])),
              'daily_targets': nutrients(plan['goals']), 'slowed_for_safety': slowed}
    if plan['deadline']:
        result.update(deadline=long_date(day(plan['deadline'])), deadline_met=plan['deadline_met'])
        if plan['deadline_met'] is False:
            result['pace_needed_for_deadline'] = plan['required_pace']
    if corrected:
        result['note'] = corrected
    return result, change('set_goal', 'Hedef kuruldu', lines, payload, {'changes': changed_since(user, mark)})


@transaction.atomic
def set_daily_targets(user, params, turn):
    from .. import views
    if QUESTION.search(normalized(turn.latest)) and not re.search(r'\b(yap|ayarla|guncelle|degistir)\b', normalized(turn.latest)):
        raise Refused('Bu bir koç sorusu; günlük hedefi değiştirmeden yanıtla.')
    views.user_lock(user)
    current = goal_for(user, timezone.localdate()) or {}
    changes = {key: params[key] for key, _, _ in MACROS if params.get(key) is not None}
    for key, value in changes.items():
        label, unit = next((label, unit) for k, label, unit in MACROS if k == key)
        if not turn.stated(value, (1, 1000) if key == 'calories' else (1,), accepted=True):
            raise Refused(not_said(label, value, f' {unit}'))
    for key, label, unit in MACROS:
        # "Kalorimi 200 azalt": the user said the difference; the app adds it to the current target.
        delta = params.get(f'{key}_change')
        if delta is None or key in changes:
            continue
        if not current.get(key):
            raise Refused(f'{label} için kayıtlı bir hedef yok; yeni değeri sor.')
        if not turn.stated(abs(delta), (1, 1000) if key == 'calories' else (1,), accepted=True):
            raise Refused(not_said(f'{label} farkı', abs(delta), f' {unit}'))
        changes[key] = round(current[key] + delta, 1)
    if not changes:
        raise Refused('Hangi günlük hedefin değişeceği belli değil.')
    values = goal_values({key: changes.get(key, current.get(key)) for key, _, _ in MACROS})
    if 0 < values['calories'] < 1200:
        raise Refused('Günlük 1200 kcal altında hedef kaydedilmez; güvenli alt sınırı açıkla.')
    lines = [f'{label}: {n(current.get(key))} → {n(values[key])} {unit}' for key, label, unit in MACROS
             if key in changes and values[key] != current.get(key)]
    if not lines:
        return {'changed': False, 'message': 'Günlük hedefler zaten böyle.'}, None
    energy = values['protein'] * 4 + values['carbs'] * 4 + values['fat'] * 9
    result = {'daily_targets': nutrients({k: v for k, v in values.items() if k in changes})}
    if values['calories'] and energy and abs(energy - values['calories']) > .1 * values['calories']:
        lines.append(f'Makrolar {n(energy)} kcal ediyor; kaloriyle uyumlu değil')
        result['warning'] = f'Makrolar {n(energy)} kcal ediyor, kalori hedefi {n(values["calories"])} kcal.'
    payload = {key: values[key] for key, _, _ in MACROS}
    mark = last_change(user)
    call(user, views.goals, 'PUT', payload)
    return result, change('set_daily_targets', 'Günlük hedefler güncellendi', lines, payload, {'changes': changed_since(user, mark)})


def meal_draft(user, description):
    """The meal as "Koçun ile ekle" reads it (tasks.meal_from_text): the database's arithmetic when the parser
    reads it in full and nothing the user told the coach reads it otherwise, else the meal task's model."""
    from .tasks import meal_from_text
    # Reading the meal with the model is a second model call; like every call it counts against the
    # site's shared NVIDIA allowance (client.post).
    draft = meal_from_text(user, description, requested='coach')
    if EntryTrace.objects.filter(pk=draft['trace_id'], method='reference').exists():
        assumed = {item['food']['name'] for item in draft['items']
                   if (item.get('amount_assumed') or item.get('counted_whole')) and item.get('food')}
        return draft, 'reference', assumed
    review = {food['name'] for food in draft['foods'] if (food.get('ai_check') or {}).get('needs_review')}
    return draft, 'ai_text', review


def meal_day(params):
    """(day, planned) for a meal: a later day is a plan, as in the meal editor."""
    today = timezone.localdate()
    selected = day(params.get('date')) if params.get('date') else today
    if selected > today + PLAN_AHEAD:
        raise Refused(f'En fazla {PLAN_AHEAD.days} gün sonrasına öğün planlanabilir.')
    return selected, selected > today


# The meal the user's words name, for a meal the model sent without meal_type: "sabah 2 yumurta
# yedim" is breakfast, not lunch because it was written at noon.
SAID_MEALS = (('breakfast', re.compile(r'\b(kahvalti|sabah)')), ('lunch', re.compile(r'\b(ogle(?!den sonra)|oglen)')),
              ('dinner', re.compile(r'\baksam')), ('snack', re.compile(r'\b(ara ogun|atistir|gece)')))


def said_meal(turn):
    """The meal type the user's request names, when it names one ("sabah … öğlen …" names none)."""
    said = {kind for kind, pattern in SAID_MEALS if pattern.search(turn.asks)}
    return said.pop() if len(said) == 1 else None


def meal_clock(params, meal_type, selected, planned):
    """(meal type, time): the time the user said; otherwise now, if that is near the meal's
    usual time, else the usual time (lunch reported at 15:30 is put at 13:00)."""
    now = timezone.localtime().strftime('%H:%M')
    if meal_type not in MEAL_TYPES:
        meal_type = 'breakfast' if now < '11:00' else 'lunch' if now < '15:30' else 'snack' if now < '18:00' else 'dinner'
    clock = params.get('time') if re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', params.get('time') or '') else None
    today = selected == timezone.localdate()
    if clock is None:
        clock = now if today and abs(minutes(now) - minutes(MEAL_CLOCK[meal_type])) <= 90 else MEAL_CLOCK[meal_type]
    if today and clock > now and not planned:
        clock = now
    return meal_type, clock


def log_meal(user, params, turn):
    from .. import views
    from .attachments import photo_draft
    attachment = attachment_for(user, params, turn) if params.get('attachment_id') else None
    photo = attachment and attachment.content_type.startswith('image/')
    description = text(params.get('description') or '', 'Öğün', 1000, not photo)
    job = None
    if photo:
        if attachment.extracted_text:
            raise Refused('Bu görselden bir öğün belirlenemedi. Kullanıcıdan öğün fotoğrafı veya yiyecek açıklaması iste.')
        job = photo_draft(user, attachment, turn.latest)
        if job.status == 'completed':
            raise Refused('Bu fotoğraftaki öğün zaten kaydedildi; aynı fotoğrafı yeniden ekleme.')
        draft, method = job.result, 'photo'
        check = {f['name'] for f in draft['foods'] if (f.get('ai_check') or {}).get('needs_review')}
        if normalized(description) == normalized(attachment.name):
            description = ''  # seen live: the file name sent as what was eaten, kept as the meal's description
        description = description or draft.get('description') or draft['title']
    else:
        said = [attachment.extracted_text] if attachment else turn.said
        if not foods_from_user(description, {'said': said}):
            raise Refused('Bu yiyecekleri kullanıcının mesajlarında veya seçtiği dosyada göremedim; ne yediğini sor.')
    today = timezone.localdate()
    selected, planned = meal_day(params)
    if not photo:
        draft, method, check = meal_draft(user, description)
    # The parser's hint comes from the meal's words ("kahvaltıda"); an AI estimate's is a guess from the dish (dolma at
    # four o'clock went to lunch), so the time it is now decides instead.
    hint = draft.get('meal_type_hint') if method == 'reference' else None
    meal_type, clock = meal_clock(params, params.get('meal_type') or said_meal(turn) or hint, selected, planned)
    payload = {'title': draft['title'], 'portion': draft.get('portion') or '', 'notes': draft.get('notes') or '',
               'description': description, 'foods': draft['foods'], 'date': str(selected), 'time': clock,
               'meal_type': meal_type, 'status': 'planned' if planned else 'eaten',
               'input_method': method}
    if not photo:
        payload['trace_ids'] = [draft['trace_id']]
    mark = last_change(user)
    body = call(user, views.confirm_analysis, 'POST', payload, pk=job.pk) if photo else call(user, views.meals, 'POST', payload)
    if body.get('already_confirmed'):
        raise Refused('Bu fotoğraftaki öğün zaten kaydedildi; tekrar eklenmedi.')
    meal = body['meal']
    when = 'Bugün' if selected == today else long_date(selected)
    said = ' '.join([description, *turn.request])
    lines = meal_lines(meal, f'{when} {clock} · {MEAL_TYPES[meal_type]}', check, said)
    result = {'meal_id': meal['id'], 'title': meal['title'], 'date': str(selected), 'time': clock, 'meal_type': MEAL_NAMES[meal_type],
              'status': meal['status'], **nutrients(meal), 'items': [ingredient(f, said=said) for f in meal['foods'][:12]],
              'source': 'veritabanı' if method == 'reference' else 'Fotoğraf tahmini' if photo else 'AI tahmini'}
    if check:
        result['check'] = sorted(check)
    title = 'Öğün planlandı' if planned else 'Öğün kaydedildi'
    return result, change('log_meal', title, lines, {'meal_id': meal['id']}, {'changes': changed_since(user, mark)})


def meal_reference_words(value):
    from .context import word_forms
    generic = {'kahvalti', 'sabah', 'ogle', 'aksam', 'ara', 'ogun', 'yemek', 'bugun', 'dun', 'yarin'}
    return {form for word in re.findall(r'[a-z]+', normalized(value))
            if word not in generic and not DELETE_WORDS.search(word)
            for form in word_forms(word) if len(form) >= 3 and form[:4] not in NOTE_FILLER}


def delete_meal(user, params, turn):
    from .. import views
    if not DELETE_WORDS.search(turn.asks):
        raise Refused('Kullanıcı bir öğünü kaldırmak istemedi; silmeden önce sor.')
    try:
        meal = Meal.objects.filter(user=user, pk=params['meal_id']).first()
    except (ValidationError, ValueError):
        meal = None
    if meal is None:
        raise Refused('Bu kimlikte öğün yok; get_day ile doğru öğünü bul.')
    peers = list(Meal.objects.filter(user=user, date=meal.date, meal_type=meal.meal_type).order_by('time', 'pk'))
    if len(peers) > 1 and not re.search(r'\b(hepsi|hepsini|tum|butun|ikisini|ikisinin)\b', turn.asks):
        words = meal_reference_words(' '.join(turn.request))
        own = meal_reference_words(meal.title + ' ' + ' '.join(f.get('name', '') for f in meal.foods))
        others = set().union(*(meal_reference_words(p.title + ' ' + ' '.join(f.get('name', '') for f in p.foods))
                               for p in peers if p.pk != meal.pk))
        clock = re.escape(meal.time).replace(':', '[:.]')
        named = bool((own - others) & words or re.search(r'(?<!\d)' + clock + r'(?!\d)', turn.asks))
        first = re.search(r'\bilk(?:ini|i)?\b', turn.asks) and meal.pk == peers[0].pk
        last = re.search(r'\bson(?:uncu)?(?:yu|nu)?\b', turn.asks) and meal.pk == peers[-1].pk
        if not (named or first or last):
            raise Refused('Aynı gün ve öğün türünde birden fazla kayıt var. Hangisini silmek istediğini saat veya içeriğiyle sor.')
    body = call(user, views.meal_detail, 'DELETE', {}, pk=meal.pk)
    when = 'Bugün' if meal.date == timezone.localdate() else long_date(meal.date)
    lines = [meal.title, f'{when} {meal.time} · {MEAL_TYPES.get(meal.meal_type, "")} · {n(meal.calories)} kcal']
    return {'deleted': meal.title, 'date': str(meal.date)}, change('delete_meal', 'Öğün silindi', lines, {'meal_id': str(meal.pk)},
                                           {'deleted_meal': str(meal.pk), 'day_complete': body.get('day_was_complete') is True})


SCALED = ('calories', 'protein', 'carbs', 'fat', 'fiber', 'saturated_fat', 'unsaturated_fat', 'trans_fat')


def minutes(clock):
    return int(clock[:2]) * 60 + int(clock[3:])


def own_meal(user, meal_id):
    try:
        meal = Meal.objects.filter(user=user, pk=meal_id).first()
    except (ValidationError, ValueError):
        meal = None
    if meal is None:
        raise Refused('Bu kimlikte öğün yok; get_day ile doğru öğünü bul.')
    return meal


def unit_grams(food, unit):
    """(unit key, grams of one) for the unit the user named, None for grams; refuses a measure the food has not."""
    from ..food_catalog import catalog
    key = normalized(unit or '').replace(' ', '_')
    if key in ('', 'g', 'gr', 'gram', 'ml', 'mililitre'):
        return None, None
    units = {}
    known = catalog().get(food.get('food_key') or '')
    if known:
        units.update(known.get('units') or {})
    elif str(food.get('food_key', '')).startswith('user:'):
        own = UserFood.objects.filter(pk=food['food_key'][5:]).first()
        units.update((own.units or {}) if own else {})
    if food.get('unit') and food.get('unit_grams'):
        units[food['unit']] = food['unit_grams']
    for name, grams in units.items():
        if key in (name, normalized(UNIT_LABELS.get(name, name)).replace(' ', '_')):
            return name, float(grams)
    raise Refused(f'{food.get("name")} için "{unit}" ölçüsü yok; gram olarak sor.')


def scaled(food, grams, quantity=None, unit=None):
    """The ingredient at a new amount, every value from its per-100 g basis as in the meal editor."""
    before = food.get('grams') or 0
    basis = food.get('per_100g') or {key: (food[key] * 100 / before if before else 0) if food.get(key) is not None else None
                                     for key in SCALED}
    item = {key: value for key, value in food.items() if key not in ('nutrient_sources', 'quantity', 'unit', 'unit_grams')}
    item.update({'per_100g': dict(basis), 'grams': round(grams, 2)})
    for key in SCALED:
        item[key] = None if basis.get(key) is None else round(basis[key] * grams / 100, 3)
    if unit:
        item.update({'quantity': round(quantity, 6), 'unit': unit, 'unit_grams': round(grams / quantity, 6)})
    elif food.get('basis_unit') == 'ml':
        item.update({'quantity': round(grams, 6), 'unit': 'ml', 'unit_grams': 1})
    quality = dict(food.get('data_quality') or {})
    # The user said the amount; values measured for the old amount no longer are.
    quality.update({'amount_method': 'household' if unit else 'reported', 'measured_fields': []})
    if quality.get('verification') == 'measured':
        quality['verification'] = 'confirmed'
    item['data_quality'] = quality
    return item


def household(food):
    """The household measure an ingredient is counted in ('adet'), None for grams or ml."""
    return food.get('unit') if food.get('unit') not in (None, 'g', 'ml') else None


def same_measure(food, other):
    """The same catalog food in the same kind of measure: an amount added to a meal is counted with it."""
    return bool(food.get('food_key')) and food.get('food_key') == other.get('food_key') and household(food) == household(other)


# "1 yumurta daha", "bir dilim fazla", "1 tane eksikti": the user said the difference, not the new amount.
MORE_WORDS = re.compile(r'\b(daha(?! az)|fazla|ilave|artir)')
LESS_WORDS = re.compile(r'\b(eksik|azalt|daha az)')


def said_difference(turn, quantity, food, unit):
    """Whether a new amount the user did not say is the recorded one plus or minus what they said:
    "1 yumurta daha" with 2 recorded is sent as 3."""
    before = food.get('quantity') if unit and unit == household(food) else food.get('grams') if not unit else None
    if not before or abs(quantity - before) < 1e-6:
        return False
    words = MORE_WORDS if quantity > before else LESS_WORDS
    return bool(words.search(turn.asks)) and turn.stated(abs(quantity - before))


def update_meal(user, params, turn):
    """Changes a saved meal through the meal editor's endpoint: ingredient amounts, ingredients
    left out or added, time, day, meal type, and a plan marked as eaten."""
    from .. import views
    meal = own_meal(user, params['meal_id'])
    today = timezone.localdate()
    foods = [dict(food) for food in meal.foods]
    payload, lines = {}, []
    said = ' '.join([meal.description or '', params.get('add') or '', *turn.request])
    edits = params.get('amounts') or []
    remove = sorted({index for index in params.get('remove_items') or [] if isinstance(index, int)})
    if (edits or remove or params.get('add')) and not foods:
        raise Refused('Bu öğün yalnız toplam değerlerle kayıtlı, içerik listesi yok: silip doğrusunu log_meal ile kaydet.')
    for edit in edits:
        index, quantity = edit.get('item'), edit.get('amount')
        if not isinstance(index, int) or not 1 <= index <= len(foods):
            raise Refused('Bu numarada içerik yok; get_day ile bak.')
        if not quantity or quantity <= 0:
            raise Refused('Miktar sıfırdan büyük olmalı; içeriği çıkarmak için remove_items kullan.')
        food = foods[index - 1]
        unit, per_unit = unit_grams(food, edit.get('unit') if edit.get('unit') is not None else food.get('unit'))
        if not turn.stated(quantity) and not said_difference(turn, quantity, food, unit):
            raise Refused(not_said(f'{food_name(food, said)} miktarı', quantity))
        grams = quantity * per_unit if per_unit else quantity
        if grams > 5000:
            raise Refused('Bir içerik en fazla 5000 g olabilir.')
        foods[index - 1] = scaled(food, grams, quantity if unit else None, unit)
        lines.append(f'{food_name(food, said)}: {amount_label(food)} → {amount_label(foods[index - 1])}')
    if remove:
        if not LEFT_OUT_WORDS.search(turn.asks):
            raise Refused('Kullanıcı bir içeriği çıkarmak istemedi; sor.')
        if remove[0] < 1 or remove[-1] > len(foods):
            raise Refused('Bu numarada içerik yok; get_day ile bak.')
        lines += [f'Çıkarıldı: {food_name(foods[index - 1], said)}' for index in remove]
        foods = [food for index, food in enumerate(foods, 1) if index not in remove]
    check = set()
    if params.get('add'):
        description = text(params['add'], 'Eklenecek yiyecekler', 1000, True)
        if not foods_from_user(description, {'said': turn.said}):
            raise Refused('Eklenecek yiyecekleri kullanıcının mesajlarında göremedim; sor.')
        draft, _, check = meal_draft(user, description)
        added = []
        for new in draft['foods']:
            # "Kahvaltıma 1 yumurta daha ekle": the 2 eggs there become 3, not a second egg row.
            index = next((i for i, food in enumerate(foods) if same_measure(food, new)), None)
            if index is None:
                foods.append(new)
                added.append(food_line(new, check, said))
                continue
            old = foods[index]
            unit = household(old)
            foods[index] = scaled(old, old['grams'] + new['grams'], old['quantity'] + new['quantity'] if unit else None, unit)
            lines.append(f'{food_name(old, said)}: {amount_label(old)} → {amount_label(foods[index])}')
        if added:
            lines.append('Eklendi: ' + ', '.join(added))
    if edits or remove or params.get('add'):
        if not foods:
            raise Refused('Öğünde içerik kalmıyor; öğünü kaldırmak için delete_meal kullan.')
        payload['foods'] = foods
        from ..quick_entry import auto_title
        # A title made from the ingredients follows them, as in the meal editor: the cheese taken out
        # leaves the title too. A title the user or the model gave stays.
        if meal.title == auto_title([food.get('name', '') for food in meal.foods]):
            payload['title'] = auto_title([food.get('name', '') for food in foods]) or meal.title
    selected = day(params['date']) if params.get('date') else meal.date
    if selected != meal.date:
        if not DAY_WORDS.search(turn.asks) and not turn.stated(selected.day):
            raise Refused('Kullanıcı öğünün gününü söylemedi; sor.')
        if selected > today + PLAN_AHEAD:
            raise Refused(f'En fazla {PLAN_AHEAD.days} gün sonrasına öğün planlanabilir.')
        payload['date'] = str(selected)
        lines.append(f'Gün: {long_date(meal.date)} → {long_date(selected)}')
    status = meal.status
    if params.get('eaten') is not None and ('eaten' if params['eaten'] else 'planned') != meal.status:
        status = 'eaten' if params['eaten'] else 'planned'
        if status == 'eaten' and not ATE_WORDS.search(turn.asks):
            raise Refused('Kullanıcı bu öğünü yediğini söylemedi; sor.')
        if status == 'planned' and not (DELETE_WORDS.search(turn.asks) or 'plan' in turn.asks):
            raise Refused('Kullanıcı bu öğünü yemediğini söylemedi; sor.')
        payload['status'] = status
        lines.append('Durum: ' + ('Planlandı → Yendi' if status == 'eaten' else 'Yendi → Planlandı'))
    if status == 'eaten' and selected > today:
        raise Refused('İleri bir gündeki öğün yenmiş sayılamaz; önce gününü düzelt.')
    meal_type = params.get('meal_type') or meal.meal_type
    if meal_type != meal.meal_type:
        if not MEAL_WORDS.search(turn.asks):
            raise Refused('Kullanıcı öğün türünü söylemedi; sor.')
        payload['meal_type'] = meal_type
        lines.append(f'Öğün: {MEAL_TYPES.get(meal.meal_type, meal.meal_type)} → {MEAL_TYPES[meal_type]}')
    clock = params.get('time') or meal.time
    if not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', clock):
        raise Refused('Saat SS:DD biçiminde olmalı.')
    if clock != meal.time:
        hour = int(clock[:2])
        if not turn.stated(hour) and not turn.stated(hour - 12):
            raise Refused(f'Saat ({clock}) kullanıcının mesajlarında yok; sor.')
    elif meal_type != meal.meal_type and abs(minutes(clock) - minutes(MEAL_CLOCK[meal_type])) > 90:
        # Lunch at 13:00 that was dinner moves to dinner time; a time near the new meal stays.
        clock = MEAL_CLOCK[meal_type]
    if clock != meal.time:
        payload['time'] = clock
        lines.append(f'Saat: {meal.time} → {clock}')
    if not payload:
        return {'changed': False, 'message': 'Öğün zaten böyle kayıtlı.'}, None
    calories = meal.calories
    mark = last_change(user)
    saved = call(user, views.meal_detail, 'PUT', payload, pk=meal.pk)['meal']
    if 'foods' in payload:
        lines.append(f'Toplam: {n(calories)} → {n(saved["calories"])} kcal')
    title = 'Öğün yendi olarak işaretlendi' if set(payload) == {'status'} and status == 'eaten' else 'Öğün güncellendi'
    when = 'Bugün' if selected == today else long_date(selected)
    result = {'meal_id': saved['id'], 'title': saved['title'], 'date': saved['date'], 'time': saved['time'], 'status': saved['status'],
              **nutrients(saved), 'items': [ingredient(food, index, said) for index, food in enumerate(saved['foods'], 1)]}
    if check:
        result['check'] = sorted(check)
    return result, change('update_meal', title, [f'{saved["title"]} · {when} {saved["time"]}', *lines],
                          {'meal_id': saved['id']}, {'changes': changed_since(user, mark)})


# "Dünkünün aynısı", "her zamanki yulafım", "kayıtlı protein kahvaltım".
REPEAT_WORDS = re.compile(r'\b(ayni|tekrar|yine|gene|bir daha|her zamanki|kaydettigim|kayitli|kaydedilen|sablon|favori)')
SAVE_WORDS = re.compile(r'\b(kaydedilen|sablon|favori|kayitlilar|hazir ogun)')


def meal_payload(meal, **overrides):
    """The meal as the app sends a copy, a repeat or a template (frontend mealPayload)."""
    unknown = [] if meal.get('foods') else (meal.get('data_quality') or {}).get('unknown_fields', [])
    payload = {key: meal.get(key) for key in ('title', 'meal_type', 'date', 'time', 'description', 'notes', 'portion')}
    payload.update({key: None if key in unknown else meal.get(key) for key in SCALED})
    payload.update(status=meal.get('status') or 'eaten', foods=meal.get('foods') or [])
    payload.update({key: meal[key] for key in ('context', 'currency') if meal.get(key)})
    if meal.get('cost') not in (None, ''):
        payload['cost'] = meal['cost']
    return {**payload, **overrides}


def own_template(user, template_id):
    try:
        row = SavedMeal.objects.filter(user=user, pk=template_id).first()
    except (ValidationError, ValueError):
        row = None
    if row is None:
        raise Refused('Bu kimlikte kayıtlı öğün yok; get_saved_meals ile bul.')
    return row


def repeat_meal(user, params, turn):
    """Adds an earlier meal or a saved one again: its ingredients and values come from the
    record, so nothing is guessed; the user only says which one."""
    from .. import views
    from ..services import serialize_meal
    if bool(params.get('meal_id')) == bool(params.get('saved_meal_id')):
        raise Refused('Ya meal_id (önceki öğün) ya saved_meal_id (kayıtlı öğün) ver.')
    if params.get('meal_id'):
        source = own_meal(user, params['meal_id'])
        base = meal_payload(serialize_meal(source))
    else:
        base = dict(own_template(user, params['saved_meal_id']).payload)
    if not REPEAT_WORDS.search(turn.asks) and not note_words(base['title']) & note_words(' '.join(turn.request)):
        raise Refused('Kullanıcı bu öğünü yeniden eklemek istemedi; hangi öğünü eklemek istediğini sor.')
    selected, planned = meal_day(params)
    meal_type, clock = meal_clock(params, params.get('meal_type') or base.get('meal_type'), selected, planned)
    payload = {**base, 'date': str(selected), 'time': clock, 'meal_type': meal_type,
               'status': 'planned' if planned else 'eaten', 'input_method': 'copy'}
    mark = last_change(user)
    meal = call(user, views.meals, 'POST', payload)['meal']
    when = 'Bugün' if selected == timezone.localdate() else long_date(selected)
    said = base.get('description') or ''
    lines = meal_lines(meal, f'{when} {clock} · {MEAL_TYPES[meal_type]}', said=said)
    result = {'meal_id': meal['id'], 'title': meal['title'], 'date': str(selected), 'time': clock, 'meal_type': MEAL_NAMES[meal_type],
              'status': meal['status'], **nutrients(meal), 'items': [ingredient(f, said=said) for f in meal['foods'][:12]]}
    return result, change('repeat_meal', 'Öğün planlandı' if planned else 'Öğün tekrar eklendi', lines, {'meal_id': meal['id']},
                          {'changes': changed_since(user, mark)})


def save_meal(user, params, turn):
    """Adds a logged meal to Kaydedilenler, as the meal card's save button."""
    from .. import views
    from ..services import serialize_meal
    if not SAVE_WORDS.search(turn.asks):
        raise Refused("Kullanıcı bu öğünü Kaydedilenler'e eklemek istemedi; sor.")
    meal = own_meal(user, params['meal_id'])
    before = {str(pk) for pk in SavedMeal.objects.filter(user=user).values_list('pk', flat=True)}
    template = call(user, views.saved_meals, 'POST', meal_payload(serialize_meal(meal)))['template']
    if template['id'] in before:
        return {'already': template['title'], 'saved_meal_id': template['id']}, None
    row = SavedMeal.objects.get(pk=template['id'])
    return {'saved': template['title'], 'saved_meal_id': template['id']}, \
        change('save_meal', "Kaydedilenler'e eklendi", [template['title'], macro_line(template)], {'meal_id': str(meal.pk)},
               {'templates': [{'id': template['id'], 'updated_at': row.updated_at.isoformat()}]})


def add_measurement(user, params, turn):
    from .. import views
    from ..measurements import measurement_values
    values = {key: params[key] for key in MEASURES if params.get(key) is not None}
    if not values and not params.get('note'):
        raise Refused('Kaydedilecek bir ölçüm yok.')
    for key, value in values.items():
        if not turn.stated(value):
            raise Refused(not_said(MEASURES[key][0], value, f' {MEASURES[key][1]}'))
    today = timezone.localdate()
    selected = day(params.get('date')) if params.get('date') else today
    if selected > today:
        raise Refused('Gelecek bir tarihe ölçüm kaydedilemez.')
    profile = Profile.objects.get(user=user)
    existing = WeightEntry.objects.filter(user=user, date=selected).first()
    if params.get('note'):
        values['notes'] = text(params['note'], 'Ölçüm notu', 500, True)
        if not in_users_words(values['notes'], turn, existing.notes if existing else ''):
            raise Refused('Ölçüm notunu kullanıcının sözlerinden yaz.')
    measurement_values({**values, 'date': str(selected)}, profile, existing)
    payload = {'date': str(selected), **values}
    mark = last_change(user)
    call(user, views.measurements, 'POST', payload)
    lines = [f'{MEASURES[key][0]}: {measure(value, MEASURES[key][1])}' for key, value in values.items() if key in MEASURES]
    if values.get('notes'):
        lines.append(f'Not: {values["notes"]}')
    lines.insert(0, 'Bugün' if selected == today else long_date(selected))
    return {'saved': payload}, change('add_measurement', 'Ölçüm kaydedildi', lines, payload, {'changes': changed_since(user, mark)})


def add_habit(user, params, turn):
    from .. import views
    from ..views import personal_goal_values, running_goals
    data = {'kind': params.get('kind') or 'custom', 'target_days': params.get('target_days'), 'title': params.get('title') or ''}
    values = personal_goal_values(data)
    if values['kind'] != 'custom' and running_goals(user).filter(kind=values['kind']).exists():
        raise Refused('Bu türde bir alışkanlık zaten var.')
    payload = {k: data[k] for k in ('kind', 'target_days')} | ({'title': values['title']} if values['kind'] == 'custom' else {})
    habit = call(user, views.personal_goals, 'POST', payload)['goal']
    line = habit['title'] + (f' · haftada {habit["target_days"]} gün' if habit['kind'] == 'custom' and habit['target_days'] else '')
    return {'habit': habit['title'], 'target_days': habit['target_days']}, \
        change('add_habit', 'Alışkanlık eklendi', [line], payload, {'habits': [habit['id']]})


def log_water(user, params, turn):
    from .. import views
    if not water_said(turn.asks):
        # Seen live: "bir bardak çay içtim iki şekerli" went to log_water, then "su olarak ekleyeyim mi?".
        raise Refused('Kullanıcı su içtiğini söylemedi. Çay, kahve, kola, ayran, süt, meyve suyu gibi içecekleri log_meal '
                      'ile öğün olarak kaydet; sorma.')
    if not spoken_numbers(' '.join(turn.request)):
        raise Refused('Kullanıcı ne kadar su içtiğini söylemedi; sor.')
    today = timezone.localdate()
    selected = day(params.get('date')) if params.get('date') else today
    amount_ml = int(number(params.get('amount_ml'), 'Su miktarı', 1, 2000))
    entry = call(user, views.water, 'POST', {'amount': amount_ml, 'date': str(selected)})
    when = 'Bugün' if selected == today else long_date(selected)
    total = sum(WaterEntry.objects.filter(user=user, date=selected).values_list('amount', flat=True))
    return {'added_ml': amount_ml, 'day_total_ml': total, 'date': str(selected)}, \
        change('log_water', 'Su eklendi', [f'{n(amount_ml)} ml · {when}'], {'amount': amount_ml, 'date': str(selected)},
               {'water': [entry['id']]})


# ---------- Habits, water, the day, measurements ----------

# "Bugün antrenman yaptım", "10 bin adım attım", "spora gittim".
DONE_WORDS = re.compile(r'\b(yaptim|yaptik|tamamladim|bitirdim|gittim|attim|yurudum|kostum|uyudum|calistim|isaretle|tikla|ictim|'
                        r'yedim|okudum|kaldirdim|basardim)')
NOT_DONE_WORDS = re.compile(rf'{DELETE_WORDS.pattern}|\b(yapmadim|yapamadim|gitmedim|kacirdim|atladim)')
ARCHIVE_WORDS = re.compile(r'\b(arsiv|birak|vazgec|bitir|tamamla|durdur|artik)')
# "Suyu iki kez girmişim", "fazladan yazılmış".
WATER_OUT_WORDS = re.compile(rf'{DELETE_WORDS.pattern}|\b(iki kez|iki defa|fazla|cift)')
CLOSE_WORDS = re.compile(r'\b(tamamla|kapat|bitti|bitir)')
OPEN_WORDS = re.compile(r'\b(ac|geri al|tamamlanmadi|devam)')


def said_day(params, turn, future=False):
    """The day the user named; today when none was given."""
    today = timezone.localdate()
    selected = day(params['date']) if params.get('date') else today
    if selected > today and not future:
        raise Refused('Gelecek bir gün için yapılamaz.')
    if selected != today and not DAY_WORDS.search(turn.asks) and not turn.stated(selected.day):
        raise Refused('Kullanıcı hangi gün olduğunu söylemedi; sor.')
    return selected


def own_habit(user, habit_id):
    try:
        habit = PersonalGoal.objects.filter(user=user, pk=habit_id).first()
    except (ValidationError, ValueError):
        habit = None
    if habit is None:
        raise Refused('Bu kimlikte alışkanlık yok; KULLANICI BAĞLAMI\'ndaki habits id\'sini kullan.')
    return habit


def mark_habit(user, params, turn):
    """Marks a day of a habit the user ticks by hand, as the Habits screen does."""
    from .. import views
    habit = own_habit(user, params['habit_id'])
    if habit.kind != 'custom' or not habit.target_days:
        raise Refused('Bu alışkanlık kayıtlardan kendiliğinden ölçülür; işaretlenmez.')
    done = params.get('done', True)
    selected = said_day(params, turn)
    if done and not DONE_WORDS.search(turn.asks) and not note_words(habit.title) & note_words(' '.join(turn.request)):
        raise Refused('Kullanıcı bu alışkanlığı yaptığını söylemedi; sor.')
    if not done and not NOT_DONE_WORDS.search(turn.asks):
        raise Refused('Kullanıcı bu alışkanlığı yapmadığını söylemedi; sor.')
    if HabitCheck.objects.filter(goal=habit, date=selected).exists() == done:
        return {'changed': False, 'message': 'Bu gün zaten öyle işaretli.'}, None
    progress = call(user, views.personal_goal_check, 'POST', {'date': str(selected), 'done': done}, pk=habit.pk)['goal'].get('progress') or {}
    when = 'Bugün' if selected == timezone.localdate() else long_date(selected)
    lines = [f'{habit.title} · {when}']
    if progress.get('target_days'):
        lines.append(f'Bu hafta {progress["met_days"]}/{progress["target_days"]} gün')
    return {'habit': habit.title, 'date': str(selected), 'done': done, 'this_week_met_days': progress.get('met_days'),
            'target_days': progress.get('target_days')}, \
        change('mark_habit', 'Alışkanlık işaretlendi' if done else 'Alışkanlık işareti kaldırıldı', lines,
               {'habit_id': str(habit.pk), 'date': str(selected), 'done': done},
               {'habit_check': {'habit': str(habit.pk), 'date': str(selected), 'done': done}})


HABIT_FIELDS = ('title', 'target_days', 'completed')


def update_habit(user, params, turn):
    """Renames a habit, changes its days a week, or ends or restarts it."""
    from .. import views
    habit = own_habit(user, params['habit_id'])
    before = {key: getattr(habit, key) for key in HABIT_FIELDS}
    data, lines = {}, []
    if params.get('target_days') is not None and params['target_days'] != habit.target_days:
        if not turn.stated(params['target_days']):
            raise Refused(not_said('Haftalık gün sayısı', params['target_days']))
        data['target_days'] = params['target_days']
        lines.append(f'Haftada: {habit.target_days or "—"} → {params["target_days"]} gün')
    if params.get('title') and params['title'] != habit.title:
        if habit.kind != 'custom':
            raise Refused('Ölçülen alışkanlığın adı değişmez; gün sayısını değiştirebilirsin.')
        if not in_users_words(params['title'], turn, habit.title):
            raise Refused('Yeni adı kullanıcının sözlerinden yaz; sor.')
        data['title'] = params['title']
        lines.append(f'Ad: {habit.title} → {params["title"]}')
    if params.get('active') is not None and params['active'] == habit.completed:
        if not params['active'] and not ARCHIVE_WORDS.search(turn.asks):
            raise Refused('Kullanıcı bu alışkanlığı bitirmek istemedi; sor.')
        if params['active'] and not re.search(r'\b(yeniden|tekrar|devam|geri)', turn.asks):
            raise Refused('Kullanıcı bu alışkanlığı yeniden başlatmak istemedi; sor.')
        data['completed'] = not params['active']
        lines.append('Bitirildi; geçmişi kalır' if habit.completed is False else 'Yeniden başladı')
    if not data:
        return {'changed': False, 'message': 'Alışkanlık zaten böyle.'}, None
    saved = call(user, views.personal_goal_detail, 'PUT', data, pk=habit.pk)['goal']
    habit.refresh_from_db()
    after = {key: getattr(habit, key) for key in HABIT_FIELDS}
    return {'habit': saved['title'], 'target_days': saved['target_days'], 'active': not saved['completed']}, \
        change('update_habit', 'Alışkanlık güncellendi', [saved['title'], *lines], data,
               {'habit_edit': {'habit': str(habit.pk), 'before': before, 'after': after}})


def delete_habit(user, params, turn):
    from .. import views
    habit = own_habit(user, params['habit_id'])
    if not DELETE_WORDS.search(turn.asks) and not ARCHIVE_WORDS.search(turn.asks):
        raise Refused('Kullanıcı bu alışkanlığı silmek istemedi; sor.')
    kept = call(user, views.personal_goal_detail, 'DELETE', {}, pk=habit.pk)['snapshot']
    marked = len(kept.get('checks') or [])
    lines = [kept['title']] + ([f'{marked} işaretli gün de silindi'] if marked else [])
    return {'deleted': kept['title'], 'marked_days': marked}, \
        change('delete_habit', 'Alışkanlık silindi', lines, {'habit_id': str(habit.pk)}, {'restore_habit': kept})


def delete_water(user, params, turn):
    from .. import views
    if not WATER_OUT_WORDS.search(turn.asks):
        raise Refused('Kullanıcı bir su kaydını silmek istemedi; sor.')
    try:
        entry = WaterEntry.objects.filter(user=user, pk=params['entry_id']).first()
    except (ValidationError, ValueError):
        entry = None
    if entry is None:
        raise Refused('Bu kimlikte su kaydı yok; get_day ile bul.')
    call(user, views.water_detail, 'DELETE', {}, pk=entry.pk)
    when = 'Bugün' if entry.date == timezone.localdate() else long_date(entry.date)
    total = sum(WaterEntry.objects.filter(user=user, date=entry.date).values_list('amount', flat=True))
    return {'deleted_ml': entry.amount, 'day_total_ml': total}, \
        change('delete_water', 'Su kaydı silindi', [f'{n(entry.amount)} ml · {when}'], {'entry_id': str(entry.pk)},
               {'restore_water': {'id': str(entry.pk), 'date': str(entry.date), 'amount': entry.amount,
                                  'created_at': entry.created_at.isoformat()}})


def update_day(user, params, turn):
    """The day's note and its completed mark, as the calendar's day panel."""
    from .. import views
    from ..models import DayLog
    selected = said_day(params, turn)
    log = DayLog.objects.filter(user=user, date=selected).first()
    before = {'notes': log.notes if log else '', 'complete': bool(log and log.complete)}
    data, lines = {'date': str(selected)}, []
    if params.get('clear_note'):
        if not DELETE_WORDS.search(turn.asks):
            raise Refused('Kullanıcı gün notunu silmek istemedi; sor.')
        data['notes'] = ''
    elif params.get('note'):
        note = text(params['note'], 'Gün notu', 1000, True)
        if not in_users_words(note, turn, before['notes']):
            raise Refused('Notu kullanıcının sözlerinden yaz; eski not varsa onu da koru.')
        data['notes'] = note
    if 'notes' in data and data['notes'] != before['notes']:
        lines.append(f'Not: {data["notes"]}' if data['notes'] else 'Not silindi')
    if params.get('complete') is not None and params['complete'] != before['complete']:
        if not (CLOSE_WORDS if params['complete'] else OPEN_WORDS).search(turn.asks):
            raise Refused('Kullanıcı günü ' + ('tamamlamak' if params['complete'] else 'yeniden açmak') + ' istemedi; sor.')
        data['complete'] = params['complete']
        lines.append('Gün tamamlandı' if params['complete'] else 'Gün yeniden açıldı')
    if not lines:
        return {'changed': False, 'message': 'Gün zaten böyle.'}, None
    saved = call(user, views.day_log, 'PUT', data)
    when = 'Bugün' if selected == timezone.localdate() else long_date(selected)
    return {'date': saved['date'], 'note': saved['notes'], 'complete': saved['complete']}, \
        change('update_day', 'Gün güncellendi', [when, *lines], data,
               {'day_log': {'date': str(selected), 'before': before, 'after': {'notes': saved['notes'], 'complete': saved['complete']}}})


def delete_measurement(user, params, turn):
    from .. import views
    if not DELETE_WORDS.search(turn.asks):
        raise Refused('Kullanıcı bir ölçümü silmek istemedi; sor.')
    selected = day(params['date'])
    row = WeightEntry.objects.filter(user=user, date=selected).first()
    if row is None:
        raise Refused('Bu tarihte ölçüm yok; get_history ile bak.')
    kept = call(user, views.measurement_detail, 'DELETE', {}, pk=row.pk)['snapshot']
    values = [f'{MEASURES[key][0]} {measure(kept[key], MEASURES[key][1])}' for key in MEASURES if kept.get(key) is not None]
    return {'deleted': str(selected)}, change('delete_measurement', 'Ölçüm silindi', [long_date(selected), ' · '.join(values)],
                                              {'date': str(selected)}, {'restore_measurement': kept})


# Generic words that say nothing about this user: a note made of them alone is not grounded
# in what the user said ("yemek istiyor" fits any message that asks about food).
NOTE_FILLER = {'kull', 'isti', 'iste', 'yapi', 'yapm', 'sevi', 'sevm', 'yeme', 'yemi', 'yiyo', 'iciy', 'icmi', 'olar', 'icin',
               'gibi', 'daha', 'sonr', 'once', 'zama', 'haft', 'gunl', 'gund', 'gene', 'olan', 'olma', 'terc', 'ediy', 'etmi',
               'kend', 'bunu', 'bana', 'beni', 'sana', 'seni',
               # How a note is worded, not what it says: "Vejetaryen beslenme tarzı izliyor".
               'besl', 'tarz', 'izli', 'taki', 'uygu', 'sahi', 'dura', 'kisi'}


def note_words(value):
    """The first four letters of each telling word: Turkish suffixes vary ("midem", "midesi")."""
    return {word[:4] for word in re.findall(r'[a-z]+', normalized(value)) if len(word) >= 4 and word[:4] not in NOTE_FILLER}


def in_users_words(value, turn, kept=''):
    """Whether most of the text's telling words, and every number in it, come from the user's own
    messages (or from `kept`, the text it replaces): never from a record, a tool result or a guess."""
    words = note_words(value)
    heard = note_words(' '.join(turn.said) + ' ' + kept)
    return bool(words) and len(words & heard) >= (len(words) + 1) // 2 and \
        all(turn.stated(x) or x in numbers_in(kept) for x in numbers_in(value))


def remember(user, params, turn):
    from . import memory
    row, delta = memory.save_note(user, params.get('note', ''), said=turn.said, quote=params.get('evidence', ''),
                                  note_id=params.get('note_id'), current=turn.request)
    if delta is None:
        return {'already': row.text, 'note_id': row.pk}, None
    return {'note_id': row.pk, 'note': row.text}, change(
        'remember', 'Not güncellendi' if delta['before'] else 'Not alındı', [row.text], {'note': row.text}, {'memory': delta})


def forget(user, params, turn):
    if not DELETE_WORDS.search(turn.asks) and not OVER_WORDS.search(turn.asks):
        raise Refused('Kullanıcı bu bilginin değiştiğini veya silinmesini söylemedi; silmeden önce sor.')
    row = CoachNote.objects.filter(user=user, pk=params['note_id']).first()
    if row is None:
        raise Refused('Bu kimlikte not yok; coach_notes içindeki id\'yi kullan.')
    from . import memory
    kept = row.text
    delta = memory.delete_note(user, row.pk, source='coach')
    return {'forgotten': kept}, change('forget', 'Not silindi', [kept], {'note_id': params['note_id']}, {'memory': delta})


# A task is set up only when the user's latest message asks for something regular or a warning.
TASK_WORDS = re.compile(r'\b(her (gun|sabah|aksam|gece|hafta|ay|pazartesi|sali|carsamba|persembe|cuma|cumartesi|pazar)\w*|'
                        r'gunluk|haftalik|aylik|hatirlat\w*|uyar\w*|haber ver\w*|bildir\w*|takip et\w*|zamanla\w*|rapor\w*|'
                        r'gecersem|asarsam|asarsa|duserse|kalirsam|kalirsa)')
STOP_WORDS = re.compile(r'\b(durdur|kapat|dondur|istemiyorum|gerek yok)')


def create_task(user, params, turn):
    if not TASK_WORDS.search(normalized(turn.latest)):
        raise Refused('Kullanıcı son mesajında düzenli bir iş veya uyarı istemedi; görev kurmadan önce sor.')
    if params['kind'] == 'condition' and params.get('percent') is not None and not turn.stated(params['percent'], accepted=True):
        raise Refused(not_said('Eşik yüzdesi', params['percent'], '%'))
    data = {key: params[key] for key in ('kind', 'title', 'prompt', 'frequency', 'time', 'weekday', 'month_day', 'metric',
                                         'comparison', 'percent') if key in params}
    task = schedule.save(user, data)
    when = schedule.describe(task)
    lines = [task.title] + ([when] if when != task.title else []) + ([task.prompt] if task.kind == 'schedule' else [])
    return {'task_id': task.pk, 'title': task.title, 'when': when}, \
        change('create_task', 'Görev kuruldu', lines, {'task_id': task.pk}, {'tasks': [task.pk]})


def cancel_task(user, params, turn):
    latest = normalized(turn.latest)
    if not (DELETE_WORDS.search(latest) or OVER_WORDS.search(latest) or STOP_WORDS.search(latest)):
        raise Refused('Kullanıcı son mesajında bir görevi durdurmak istemedi; durdurmadan önce sor.')
    task = CoachTask.objects.filter(user=user, pk=params['task_id']).first()
    if task is None:
        raise Refused('Bu kimlikte görev yok; list_tasks ile doğru görevi bul.')
    if not task.active:
        return {'already_stopped': task.title}, None
    task.active, task.next_run_at = False, None
    task.save(update_fields=['active', 'next_run_at'])
    return {'stopped': task.title}, change('cancel_task', 'Görev durduruldu', [task.title, schedule.describe(task)],
                                           {'task_id': task.pk}, {'resume_task': task.pk})


RENAME_WORDS = re.compile(r'\b(adin|ismin|adini|ismini)\b|\bsana\b.*\bdi(y|ye)')
# "bi önceki mesaj", "demiştim": the name was given in an earlier message of this conversation.
EARLIER_WORDS = re.compile(r'\b(demistim|dedim|soyledim|soylemistim|yazdim|yazmistim|once\w*|az once|yukari\w*|tekrar|'
                           r'yine|geri al\w*|yap|olsun|degistir\w*)\b')


def rename_coach(user, params, turn):
    from .. import views
    from .introduction import NAME_PATTERN, NON_NAMES, display, requested_name
    name = ' '.join(params['name'].split()).strip(' "“”\'.!')
    asks = normalized(' '.join(turn.request))
    # The name must be the user's own, given with a rename in this message or, when this message
    # points back to it ("demiştim"), in an earlier one of this conversation (turn.said).
    given = [m for m in turn.said if RENAME_WORDS.search(normalized(m)) and f' {normalized(name)} ' in f' {normalized(m)} ']
    if not given or not (RENAME_WORDS.search(asks) or EARLIER_WORDS.search(asks) or given[0] in turn.request):
        raise Refused('Bu ad kullanıcının bu konuşmadaki mesajlarında geçmiyor. Kullanıcıya, kendisine değil sana '
                      '(koça) hangi adı vermek istediğini sor.')
    if (not re.fullmatch(NAME_PATTERN, name) or len(name) > 40
            or any(word in NON_NAMES for word in normalized(name).split())):
        raise Refused('Bu bir ad gibi görünmüyor; kullanıcıya sana hangi adı vermek istediğini sor.')
    found = next((value for value in map(requested_name, given) if value), None)
    name = found if found and normalized(found) == normalized(name) else display(name)
    profile = Profile.objects.get(user=user)
    before = profile.coach_name
    if before == name:
        return {'changed': False, 'coach_name': name}, None
    mark = last_change(user)
    call(user, views.profile, 'PUT', {'coach_name': name})
    # Seen live: "Asena, adını güncelledim" — the model took the new name for the user's.
    return {'coach_name': name, 'note': f'Artık senin, yani koçun adın {name}; kullanıcının adı değil. Yanıtı bu adla kendin '
            f'ver ("Artık adım {name}."), kullanıcıya {name} diye hitap etme.'}, change('rename_coach', 'Adım değişti', [f'{before} → {name}'], {'coach_name': name},
                                        {'changes': changed_since(user, mark)})


READS['get_goals'] = goal_tools.get_goals
READS['recommend_goal'] = goal_tools.recommend_goal
WRITES = {'manage_goal': goal_tools.manage_goal, 'update_profile': update_profile, 'set_goal': set_goal, 'set_daily_targets': set_daily_targets,
          'log_meal': log_meal, 'delete_meal': delete_meal, 'update_meal': update_meal, 'repeat_meal': repeat_meal,
          'save_meal': save_meal, 'add_measurement': add_measurement,
          'add_habit': add_habit, 'mark_habit': mark_habit, 'update_habit': update_habit, 'delete_habit': delete_habit,
          'log_water': log_water, 'delete_water': delete_water, 'update_day': update_day, 'delete_measurement': delete_measurement,
          'remember': remember, 'forget': forget, 'create_task': create_task, 'cancel_task': cancel_task,
          'rename_coach': rename_coach}
# A task the coach runs on its own reads, never writes: the user is not there to undo a change.
READ_SPECS = [spec for spec in SPECS if spec['function']['name'] in READS and spec['function']['name'] != 'read_attachment']


# ---------- Undo ----------

ENTITIES = {'profile': Profile, 'measurement': WeightEntry, 'goal': GoalHistory, 'meal': Meal}


def undoable(action):
    info = (action.result or {}).get('undo') if isinstance(action.result, dict) else None
    if action.status != 'applied' or not info or action.decided_at is None:
        return False
    window = MEAL_UNDO_WINDOW if action.kind == 'delete_meal' else UNDO_WINDOW
    return action.decided_at > timezone.now() - window


def same(model, name, first, second):
    """Equal as field values: a time saved as 12:30+03:00 reads back as 09:30Z."""
    model_field = model._meta.get_field(name)
    try:
        return model_field.to_python(first) == model_field.to_python(second)
    except ValidationError:
        return first == second


def restore_plan(user, change_ids):
    """The records these recorded changes touched and the values to put back; raises when
    one of them changed after the coach's change, so a later edit is never overwritten."""
    rows = list(RecordChange.objects.filter(user=user, pk__in=change_ids).order_by('pk'))
    if len(rows) != len(set(change_ids)):
        raise APIError(CHANGED, 409, 'undo_conflict')
    states = {}
    for row in rows:
        if row.entity not in ENTITIES or row.action == 'delete':
            raise APIError(CHANGED, 409, 'undo_conflict')
        state = states.setdefault((row.entity, row.entity_id), {'created': row.action == 'create', 'before': row.before, 'fields': set()})
        state['after'] = row.after
        state['fields'] |= set(row.changes)
    steps = []
    for (entity, pk), state in states.items():
        model = ENTITIES[entity]
        current = (model.all_objects if model is Meal else model.objects).filter(user=user, pk=pk).first()
        if current is None or getattr(current, 'deleted_at', None) is not None:
            if state['created']:
                continue  # already removed by the user
            raise APIError(CHANGED, 409, 'undo_conflict')
        now = snapshot(current)
        if any(not same(model, name, now.get(name), state['after'].get(name)) for name in state['fields']):
            raise APIError(CHANGED, 409, 'undo_conflict')
        steps.append((current, state))
    return steps


def undo_records(user, info):
    """Puts back a habit mark or edit, a deleted habit, water entry or measurement, and the day's
    note; a record changed since the coach's change is left alone (conflict)."""
    from .. import views
    from ..models import DayLog
    conflict = APIError(CHANGED, 409, 'undo_conflict')
    mark = info.get('habit_check')
    if mark:
        habit = PersonalGoal.objects.filter(user=user, pk=mark['habit']).first()
        if habit is None or HabitCheck.objects.filter(goal=habit, date=mark['date']).exists() != mark['done']:
            raise conflict
        if mark['done']:
            HabitCheck.objects.filter(goal=habit, date=mark['date']).delete()
        else:
            HabitCheck.objects.create(goal=habit, date=mark['date'])
    edit = info.get('habit_edit')
    if edit:
        habit = PersonalGoal.objects.filter(user=user, pk=edit['habit']).first()
        if habit is None or {key: getattr(habit, key) for key in HABIT_FIELDS} != edit['after']:
            raise conflict
        for key, value in edit['before'].items():
            setattr(habit, key, value)
        habit.save()
    if info.get('restore_habit'):
        call(user, views.personal_goals, 'POST', {**info['restore_habit'], 'restore': True})
    water = info.get('restore_water')
    if water and not WaterEntry.objects.filter(pk=water['id']).exists():
        WaterEntry.objects.create(id=water['id'], user=user, date=water['date'], amount=water['amount'])
        WaterEntry.objects.filter(pk=water['id']).update(created_at=water['created_at'])
    log = info.get('day_log')
    if log:
        row = DayLog.objects.filter(user=user, date=log['date']).first()
        if {'notes': row.notes if row else '', 'complete': bool(row and row.complete)} != log['after']:
            raise conflict
        DayLog.objects.update_or_create(user=user, date=log['date'], defaults=log['before'])
    kept = info.get('restore_measurement')
    if kept:
        if WeightEntry.objects.filter(user=user, date=kept['date']).exists():
            raise APIError('Bu güne sonra yeni bir ölçüm girildi; geri alınamaz.', 409, 'undo_conflict')
        keys = ('weight', 'height', 'waist', 'body_fat', 'muscle_mass', 'hip', 'chest', 'arm', 'thigh', 'notes', 'data_quality',
                'event_timezone', 'occurred_at')
        call(user, views.measurements, 'POST', {'date': kept['date'], **{key: kept[key] for key in keys if key in kept}})


def undo(user, action):
    """Puts back what this change did, all or nothing."""
    from .. import views
    info = action.result['undo']
    with transaction.atomic(), change_context(user, 'assistant.undo'):
        views.user_lock(user)
        if info.get('memory'):
            from .memory import undo_memory
            undo_memory(user, info['memory'])
        steps = restore_plan(user, info.get('changes') or [])
        habits = list(PersonalGoal.objects.filter(user=user, pk__in=info.get('habits') or []))
        if HabitCheck.objects.filter(goal__in=habits).exists():
            raise APIError('Bu alışkanlığa işaret koydun; Alışkanlıklar ekranından silebilirsin.', 409, 'undo_conflict')
        for current, state in reversed(steps):
            if state['created'] and isinstance(current, Meal):
                call(user, views.meal_detail, 'DELETE', {}, pk=current.pk)
            elif state['created']:
                current.delete()
            else:
                for name in state['fields']:
                    model_field = current._meta.get_field(name)
                    setattr(current, model_field.attname, model_field.to_python(state['before'].get(name)))
                current.save()
        for habit in habits:
            habit.delete()
        undo_records(user, info)
        WaterEntry.objects.filter(user=user, pk__in=info.get('water') or []).delete()
        for saved in info.get('templates') or []:
            row = SavedMeal.objects.filter(user=user, pk=saved['id']).first()
            if row and row.updated_at.isoformat() != saved['updated_at']:
                raise APIError("Bu kayıtlı öğünü sonra düzenledin; Kaydedilenler'den kaldırabilirsin.", 409, 'undo_conflict')
            if row:
                row.delete()
        CoachNote.objects.filter(user=user, pk__in=info.get('notes') or []).delete()
        CoachTask.objects.filter(user=user, pk__in=info.get('tasks') or []).delete()
        if info.get('resume_task'):
            task = CoachTask.objects.filter(user=user, pk=info['resume_task']).first()
            if task is None:
                raise APIError('Bu görev silinmiş; yeniden kurabilirsin.', 409, 'undo_conflict')
            schedule.save(user, {'active': True}, task)
        kept = info.get('restore_note')
        notes = [normalized(t) for t in CoachNote.objects.filter(user=user).values_list('text', flat=True)]
        if kept and normalized(kept['text']) not in notes:  # the user may have told it again since
            if len(notes) >= NOTES:
                raise APIError(f'Koçun en fazla {NOTES} notu olabilir; önce birini sil.', 409, 'undo_conflict')
            restored = CoachNote.objects.create(user=user, text=kept['text'])
            CoachNote.objects.filter(pk=restored.pk).update(created_at=kept['created_at'])
        if info.get('deleted_meal'):
            try:
                call(user, views.meal_restore, 'POST', {'day_complete': info.get('day_complete') is True}, pk=info['deleted_meal'])
            except APIError:
                raise APIError('Silinen öğün artık geri getirilemiyor.', 410, 'undo_expired')
