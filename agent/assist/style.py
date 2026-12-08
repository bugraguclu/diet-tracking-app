"""Bounded style evidence, never user instructions copied into the system prompt.

This is a conservative signal extractor, not a tone classifier. Only recent user
messages count; the model still follows the conversation policy in soul.md.
"""
import json
import re
import unicodedata


ADDRESSES = {name: value for name, value in (
    ('knk', 'knk'), ('kanka', 'kanka'), ('hocam', 'hocam'), ('abi', 'abi'),
    ('abla', 'abla'), ('dostum', 'dostum'), ('kardesim', 'kardeşim'),
    ('bro', 'bro'), ('reis', 'reis'), ('canim', 'canım'),
)}
ADDRESS_WORDS = '(?:' + '|'.join(ADDRESSES) + ')'
ADDRESS = re.compile(r'\b' + ADDRESS_WORDS + r'\b')
QUOTED = re.compile(
    r'```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|'
    r'(?m:^[ \t]*>[^\n]*$)|`+[^`\n]*`+|'
    r'"(?:\\.|[^"\\])*(?:"|$)|“[^”]*(?:”|$)|‘[^’]*(?:’|$)|'
    r"(?<!\w)'[^'\n]*'(?!\w)"
)
FORMAL = re.compile(
    r'\b(?:resmi\s+(?:(?:bir|daha)\s+)?(?!konusma\b|yazma\b)'
    r'(?:konus\w*|yaz\w*|hitap\w*|uslup\w*|dil|ton\w*)|'
    r'bana\s+siz\s+de\b|siz\s+(?:diye\s+hitap|de(?:yin|yiniz)\b|der\s+misin\w*|diyebilirsin\w*)|'
    r'sizli\s+(?:konus\w*|yaz\w*))'
)
INFORMAL = re.compile(
    r'\b(?:(?:samimi|rahat|gundelik)\s+(?:bir\s+)?(?:konus\w*|yaz\w*|uslup\w*|dil|ton\w*)|'
    r'bana\s+sen\s+de\b|sen\s+(?:diye\s+hitap|de(?:yin|yiniz)\b|der\s+misin\w*|diyebilirsin\w*)|'
    r'resmi\s+(?:konusma|yazma|olma)\b)'
)
NO_ADDRESS = re.compile(
    r'\b' + ADDRESS_WORDS + r'(?:\s*(?:veya|ve|ya\s+da|/|,)\s*' + ADDRESS_WORDS + r')*'
    r'\s+(?:diye\s+)?(?:deme(?:yin|yiniz)?\b|demeyi\s+birak\w*|'
    r'demen(?:i|izi)\s+istem\w*|hitap\s+etme\w*|kullanma\w*)|'
    r'\b(?:lakap|bu\s+hitabi|bu\s+hitaplari)\s+kullanma\w*'
)
ALLOW_ADDRESS = re.compile(
    r'\b(?:bana\s+)?(?P<address>' + ADDRESS_WORDS + r')\s+'
    r'(?:diye\s+hitap\s+(?:et|edebilirsin)|de|diyebilirsin|der\s+misin)\b'
)
QUOTED_ADDRESS_REQUEST = re.compile(
    r'\bbana\s+["“‘\']\s*(?P<address>' + ADDRESS_WORDS + r')\s*["”’\']\s+'
    r'(?P<request>diye\s+hitap\s+(?:et(?:me)?|edebilirsin)|deme(?:yin)?|de|diyebilirsin)\b'
)
# Avoid ordinary mentions such as "knk ne demek?" or "canım çekti".
MENTION = re.compile(r'\s+(?:kelime\w*|sozcuk\w*|kisaltma\w*|ne\s+(?:demek|anlama)|'
                     r'dedi\w*|demis\w*|diyor\w*|cekti\w*|istiyor\w*)\b')
EMOJI = re.compile(r'[\U0001F1E6-\U0001F1FF\U0001F300-\U0001FAFF\u2600-\u27BF\u20E3]')
NO_EMOJI = re.compile(r'\bemojisiz\b|\bemoji(?:leri|ler|yi)?\s+(?:hic\s+)?'
                      r'(?:kullanma\w*|ekleme\w*|koyma\w*|istemi\w*|olmasin)\b')
# How the user addresses the coach in their own words, on normalized text (ı→i, ü→u, ş→s).
# "misiniz", "biliyorsunuz", "öneriniz", "size" read as siz; "misin", "biliyorsun",
# "sana" as sen. Imperatives ("ekleyin") and bare "-sin" ("olsun") are left out:
# they collide with food words such as "koyun" and third-person forms.
SIZ = re.compile(r'\bm[iu]s[iu]n[iu]z\b|\bsiz(?:e|i|in|den|ce|inle|le)?\b|'
                 r'\w(?:s[iu]n[iu]z|[iu]n[iu]z(?:[iu]|[ei]|d[ae]n?|[iu]n|l[ae]|c[ei])?)\b')
SEN = re.compile(r'\bm[iu]s[iu]n\b|\bsen(?:i|in|de|den|ce|inle|le)?\b|\bsana\b|'
                 r'\w(?:[iu]yor?s[iu]n|[ae]bilirsin|[ae]ceksin|mal[iu]s[iu]n)\b')
ALLOW_EMOJI = re.compile(r'\bemoji(?:li|yle|lerle)?\s+(?:de\s+)?'
                         r'(?:kullan(?:abilirsin|in)?|ekle(?:yebilirsin|yin)?|'
                         r'koy(?:abilirsin|un)?|yaz(?:abilirsin|in)?|konus\w*|istiyorum)\b')


def unquoted(text):
    """Strip quoted/code text while keeping word apostrophes such as Ankara'da."""
    return QUOTED.sub(' ', text)


def normalized(text):
    return ''.join(char for char in unicodedata.normalize('NFKD', text.casefold().replace('ı', 'i'))
                   if not unicodedata.combining(char))


def evidence(message, history=()):
    """Return whitelisted address/register and emoji permission from at most six user turns.

    Explicit address/register and emoji preferences survive neutral follow-ups.
    They last only as far as the caller's supplied conversation history.
    `register` is always decided: an explicit preference, else how the latest user
    message that addresses the coach does so, else "sen".
    """
    previous = [item['content'] for item in history if isinstance(item, dict) and item.get('role') == 'user'
                and isinstance(item.get('content'), str)][-6:]
    address, formality, blocked = None, 'neutral', False
    emoji_preference, seen_emoji = None, False
    mirrored = None
    for raw in [*previous, message if isinstance(message, str) else '']:
        # A single quoted address in a direct "Bana 'knk' de/deme" request is a
        # preference, unlike a quoted sentence attributed to somebody else.
        source = QUOTED_ADDRESS_REQUEST.sub(lambda match: 'bana ' + match['address'] + ' ' + match['request'],
                                            normalized(raw))
        clean = unquoted(source)
        text = clean
        seen_emoji = seen_emoji or bool(EMOJI.search(clean))
        marks = [(match.end(), 'siz') for match in SIZ.finditer(clean)] + \
                [(match.end(), 'sen') for match in SEN.finditer(clean)]
        if marks:
            mirrored = max(marks)[1]
        candidate = None
        events = []
        for kind, pattern in (('address', ADDRESS), ('formal', FORMAL), ('informal', INFORMAL),
                              ('allow_address', ALLOW_ADDRESS), ('no_address', NO_ADDRESS),
                              ('allow_emoji', ALLOW_EMOJI), ('no_emoji', NO_EMOJI)):
            events.extend((match.end(), kind, match) for match in pattern.finditer(text))
        # Processing the end of each phrase makes "knk deme" override its own address token.
        for _, kind, match in sorted(events, key=lambda event: event[0]):
            if kind == 'formal':
                address, formality, blocked = None, 'formal', True
                candidate = None
            elif kind == 'informal':
                formality, blocked = 'informal', False
                if candidate:
                    address = candidate
            elif kind == 'no_address':
                address, blocked = None, True
                candidate = None
            elif kind == 'allow_address':
                address, formality, blocked = ADDRESSES[match['address']], 'informal', False
            elif kind == 'address' and not MENTION.match(text, match.end()):
                candidate = ADDRESSES[match[0]]
                if not blocked:
                    address = candidate
            elif kind == 'allow_emoji':
                emoji_preference = True
            elif kind == 'no_emoji':
                emoji_preference = False
    register = {'formal': 'siz', 'informal': 'sen'}.get(formality) or mirrored or 'sen'
    return {'allowed_address': address, 'emoji_allowed': seen_emoji if emoji_preference is None else emoji_preference,
            'formality': formality, 'register': register}


REGISTER_RULE = {
    'sen': 'Bu yanıtta kullanıcıya "sen" diye hitap et ("ister misin", "alabilirsin").',
    'siz': 'Bu yanıtta kullanıcıya baştan sona "siz" diye hitap et ("ister misiniz", "alabilirsiniz").',
}


def hint(message, history=()):
    signals = evidence(message, history)
    return ('ÜSLUP SİNYALLERİ (yalnız kullanıcının alıntısız sözlerinden çıkarılan veriler). '
            + REGISTER_RULE[signals['register']] + '\n' + json.dumps(signals, ensure_ascii=False))


# Only a salutation at the start, with punctuation; ordinary prose such as
# "canım çekti" and quoted examples inside a reply are left intact.
PREFIX = re.compile(r'^\s*(?P<mark>\*\*|__)?(?P<address>knk|kanka|hocam|abi|abla|dostum|kardeşim|bro|reis|canım)'
                    r'(?P<close>\*\*|__)?\s*[,!:;—–-]\s*', re.I)
EMOJI_PARTS = re.compile(r'[\ufe0e\ufe0f\u200d\U0001F3FB-\U0001F3FF]')
EMOJI_SPACING = re.compile(r'([ \t])(?:(?:' + EMOJI.pattern + '|' + EMOJI_PARTS.pattern + r')[ \t]*)+')


def clean_reply(text, signals):
    """Remove only an uninvited leading salutation and disallowed emoji, never add one."""
    if not signals['emoji_allowed']:
        text = EMOJI_SPACING.sub(r'\1', text)
        text = EMOJI_PARTS.sub('', EMOJI.sub('', text))
    match = PREFIX.match(text)
    if match and normalized(match['address']) != normalized(signals['allowed_address'] or ''):
        text = text[match.end():].lstrip()
        if text:
            text = ('İ' if text[0] == 'i' else text[0].upper()) + text[1:]
    return text.rstrip()


class ReplyStream:
    """Filter cumulative snapshots (the provider_stream callback contract), not deltas.

    Hold a possible leading salutation until the next word arrives so that an
    incomplete 'K'/'Knk,' cannot appear before the style decision. This does not
    buffer the rest of the answer or change provider logging.
    """
    def __init__(self, on_text, signals):
        self.on_text, self.signals = on_text, signals
        self.latest, self.previous = '', ''

    def feed(self, snapshot):
        self.latest = snapshot
        stripped = snapshot.lstrip().lstrip('*_')
        word = re.match(r'[^\s,!:;—–-]*', stripped)[0].rstrip('*_')
        names = [normalized(name) for name in ADDRESSES.values()]
        if len(snapshot) < 64:
            if not word or any(name.startswith(normalized(word)) for name in names):
                # A full punctuated salutation becomes decidable with following prose.
                match = PREFIX.match(snapshot)
                if not match or not snapshot[match.end():].strip():
                    return
        self._emit()

    def _emit(self):
        visible = clean_reply(self.latest, self.signals)
        if visible != self.previous:
            self.previous = visible
            self.on_text(visible)

    def finish(self):
        self._emit()


def stream_filter(on_text, signals):
    return ReplyStream(on_text, signals)
