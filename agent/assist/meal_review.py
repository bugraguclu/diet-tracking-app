"""Review meal labels before a model answer becomes a food draft.

Identity checks use both Turkish and English: an English title must still expose
a fish/chicken contradiction before its language is corrected. These checks do
not decide what is in a photo or replace one food's nutrients with another's.
"""
import re
from ..food_catalog import normalized
from ..services import APIError


FOOD_IDENTITIES = {
    'balık': r'balik|baligi|balikli|fish|somon|salmon|uskumru|mackerel|levrek|cupra|hamsi|anchovy|sardalya|sardine|palamut|lufer|alabalik|trout|mezgit|barbun|tuna',
    'tavuk': r'tavuk|tavugu|tavuklu|chicken',
    'hindi': r'hindi|hindili|turkey',
    'dana': r'dana|danali|sigir|beef|veal',
    'kuzu': r'kuzu|kuzulu|koyun|lamb|mutton',
    'domuz': r'domuz|pork|bacon',
    'karides': r'karides|shrimp|prawn',
    'kalamar': r'kalamar|squid|calamari',
}
IDENTITIES = {name: re.compile(r'\b(?:' + words + r')\b') for name, words in FOOD_IDENTITIES.items()}

# Common model drift in meal labels. Turkish loanwords such as protein, pasta,
# hamburger, tost and wrap are deliberately allowed, as are product/brand names.
ENGLISH = set(('grilled fried boiled baked roasted steamed raw cooked fish chicken turkey beef pork lamb '
               'salmon tuna mackerel anchovy sardine trout shrimp prawn squid breast bread sandwich salad '
               'lettuce onion tomato cucumber cheese rice potato potatoes egg eggs milk butter olive '
               'oil sauce yoghurt lentil soup meatball meatballs vegetables vegetable fruit '
               'breakfast lunch dinner snack meal food photo image blurry please with and the serving servings portion portions '
               'slice slices cup cups tablespoon tablespoons teaspoon teaspoons estimated unknown').split())


def food_identities(name):
    name = normalized(name or '')
    return {identity for identity, pattern in IDENTITIES.items() if pattern.search(name)}


def compatible_foods(left, right):
    """Explicitly different food types cannot be paired by a search query."""
    left, right = food_identities(left), food_identities(right)
    return not left or not right or left == right


def identity_problems(parsed, check_title=True):
    foods = parsed.get('foods') or []
    named = set().union(*(food_identities(food.get('name')) for food in foods))
    missing = food_identities(parsed.get('title')) - named if check_title else set()
    problems = []
    if missing:
        problems.append('Öğün başlığındaki ' + ', '.join(sorted(missing)) +
                        ' içerik listesinde yok. Başlık ve içerikleri aynı fotoğraf/açıklamaya göre yeniden değerlendir; '
                        'yalnız başlığı değiştirerek çelişkiyi gizleme, besin türünden emin değilsen status="unclear" döndür.')

    def review_food(food):
        if not compatible_foods(food.get('name'), food.get('match_name')):
            problems.append(f'“{food["name"]}” ile arama adı “{food["match_name"]}” farklı besin türleri. '
                            'name ve match_name aynı besini belirtmeli; türü değiştirme.')
        for alternative in food.get('alternatives') or []:
            review_food(alternative)

    for food in foods:
        review_food(food)
    return problems


def has_english(text):
    return bool(set(re.findall(r'\b[a-z]+\b', normalized(text or ''))) & ENGLISH)


def language_problems(parsed, include_title=True):
    fields = ['portion', 'notes', 'message'] + (['title'] if include_title else [])
    labels = [(key, parsed.get(key)) for key in fields]
    labels += [('questions', question) for question in parsed.get('questions') or []]

    def add_food(food):
        labels.extend((key, food.get(key)) for key in
                      ('name', 'match_name', 'amount_text', 'assumptions', 'cooking_method'))
        for alternative in food.get('alternatives') or []:
            add_food(alternative)

    for food in parsed.get('foods') or []:
        add_food(food)
    return [f'“{value}” ({key}) Türkçe olmalı. İngilizce yemek adı veya açıklama kullanma.'
            for key, value in labels if has_english(value)]


def turkish_title(parsed, foods):
    """If only the title still drifts, use the already reviewed Turkish food names."""
    title = (parsed.get('title') or '').strip()
    if not title or has_english(title):
        return ', '.join(food['name'] for food in foods[:3])[:160]
    return title


def reviewed_title(parsed, foods=None, photo=False):
    """Final checks shared by the versioned tasks and the older meal API."""
    if foods is None:
        foods = parsed.get('foods') or []
    if identity_problems(parsed, check_title=False) or identity_problems({**parsed, 'foods': foods}):
        raise APIError('Öğün adı ile içerikler tutarlı değil. Besin türünü doğrulayamadım. '
                       'Daha net bir fotoğraf ekle veya yemeğin içindekileri yaz.', 422,
                       'image_unclear' if photo else 'ai_invalid')
    if language_problems(parsed, include_title=False):
        raise APIError('Yemek analizi Türkçe olarak doğrulanamadı. Yeniden dene veya elle gir.', 502, 'ai_invalid')
    return turkish_title(parsed, foods)
