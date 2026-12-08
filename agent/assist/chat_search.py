"""Searching the user's whole conversation with the coach: the chat's search field and the
coach's search_chat tool. Every word must appear; Turkish letters and case are folded, so
"yogurt" finds "Yoğurt", and a word whose last consonant softens before an ending is found in that
form too: "yoğurt" finds "yoğurdu", "ekmek" "ekmeği". Only the latest SCAN messages are searched."""
import re
from django.utils import timezone
from ..food_catalog import normalized
from ..models import ChatMessage

SCAN = 5000
SNIPPET = 140
SOFTENS = {'k': 'g', 'p': 'b', 't': 'd'}    # "ekmek" → "ekmeği", "kebap" → "kebabı", "yoğurt" → "yoğurdu"


def fold(value):
    """normalized() with every character kept in place, so a match maps back to the text."""
    return ''.join(normalized(ch) or ' ' for ch in value)


def found_at(folded, word):
    """Where `word` is in the folded text, or -1. As written it is also found with an ending ("yogurtlu",
    "cayi"); a word ending in k, p or t is also found where an ending softened it ("yogurdu"), read
    back with the endings the coach's notes are read with (context.word_forms)."""
    at = folded.find(word)
    if at >= 0 or len(word) < 4 or word[-1] not in SOFTENS:
        return at
    from .context import word_forms
    for match in re.finditer(r'\b' + re.escape(word[:-1] + SOFTENS[word[-1]]) + r'[a-z]+', folded):
        if word in word_forms(match.group()):
            return match.start()
    return -1


def snippet(content, words):
    folded = fold(content)
    start = min((at for at in (found_at(folded, word) for word in words) if at >= 0), default=0)
    left = max(0, start - SNIPPET // 3)
    if left:
        space = content.find(' ', left)
        left = space + 1 if 0 <= space < start else left
    text = ' '.join(content[left:left + SNIPPET].split())
    return ('…' if left else '') + text + ('…' if left + SNIPPET < len(content) else '')


def search(user, query, limit=30):
    """Messages that contain every word of `query`, newest first."""
    words = [word for word in normalized(query).split() if len(word) >= 2][:6]
    if not words:
        return []
    rows = (ChatMessage.objects.filter(user=user).order_by('-id')
            .values_list('id', 'role', 'content', 'created_at', 'task__title')[:SCAN])
    found = []
    for pk, role, content, created, task in rows:
        folded = fold(content)
        if all(found_at(folded, word) >= 0 for word in words):
            local = timezone.localtime(created)
            found.append({'id': pk, 'role': role, 'created_at': created.isoformat(), 'date': str(local.date()),
                          'time': local.strftime('%H:%M'), 'snippet': snippet(content, words),
                          **({'task': task} if task else {})})
            if len(found) >= limit:
                break
    return found
