"""Short dictionary definitions, never an LLM's guess about a name.

Only the chosen coach name is sent to these two fixed public dictionary hosts.
Missing entries, malformed responses and outages all mean 'no verified meaning'.
"""
import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import quote

import httpx
from django.core.cache import cache


class NameDefinition(HTMLParser):
    """Only the first definition under the Turkish proper-name heading."""
    def __init__(self):
        super().__init__()
        self.heading, self.heading_text, self.turkish, self.proper = None, [], False, False
        self.capture, self.depth, self.parts, self.definition = False, 0, [], ''

    def handle_starttag(self, tag, attrs):
        if tag in ('h2', 'h3', 'h4'):
            self.heading, self.heading_text = tag, []
        if self.turkish and self.proper and tag == 'li' and not self.definition:
            if not self.capture:
                self.capture, self.depth = True, 1
            else:
                self.depth += 1
        if self.capture and tag in ('ul', 'dl'):
            # Examples and quotations nested in a definition are not its meaning.
            self.definition = ''.join(self.parts)
            self.capture = False

    def handle_data(self, value):
        if self.heading:
            self.heading_text.append(value)
        if self.capture:
            self.parts.append(value)

    def handle_endtag(self, tag):
        if tag == self.heading:
            label = ''.join(self.heading_text).strip()
            if tag == 'h2':
                self.turkish = label.startswith('Türkçe')
            self.proper = tag == 'h3' and label.startswith(('Özel ad', 'Özel isim'))
            self.heading = None
        if tag == 'li' and self.capture:
            self.depth -= 1
            if not self.depth:
                self.definition, self.capture = ''.join(self.parts), False


def clean(value):
    if not isinstance(value, str):
        return ''
    value = unescape(re.sub(r'<[^>]*>', '', value))
    value = re.sub(r'\[\d+\]', '', value)
    value = re.sub(r'^(?:Bir\s+)?(?:kız|erkek|kadın|kişi)\s+(?:adı|ismi)\.?\s*', '', value, flags=re.I)
    value = ' '.join(value.split()).strip(' .;:')
    # A long entry, cross-reference, markup or incomplete definition is not a short meaning.
    if not 2 <= len(value) <= 160 or len(value.split()) > 22 or any(char in value for char in '[]{}<>') or '►' in value:
        return ''
    return value


def folded(name):
    return name.replace('I', 'ı').replace('İ', 'i').casefold()


def lookup(name):
    key = 'coach-name-meaning:' + folded(name)
    cached = cache.get(key)
    if cached is not None:
        return cached or None
    result = None
    headers = {'User-Agent': 'YemekTakibi/1.1 (coach name dictionary lookup)', 'Accept': 'application/json'}
    # Bound connection/read waits; never follow a user-provided URL.
    with httpx.Client(timeout=httpx.Timeout(3, connect=2), headers=headers) as transport:
        try:
            response = transport.get('https://tr.wiktionary.org/w/api.php', params={
                'action': 'parse', 'page': name, 'prop': 'text', 'format': 'json', 'formatversion': 2,
            })
            response.raise_for_status()
            data = response.json().get('parse', {})
            # No redirects to another name: only this entry can establish its meaning.
            if folded(data.get('title', '')) == folded(name):
                parser = NameDefinition()
                parser.feed(data.get('text', '')[:200_000])
                meaning = clean(parser.definition)
                if meaning:
                    url = 'https://tr.wiktionary.org/wiki/' + quote(data['title'])
                    result = {'meaning': meaning, 'source': url, 'label': 'Vikisözlük'}
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            pass
        if result is None:
            try:
                response = transport.get('https://sozluk.gov.tr/gts', params={'ara': name.lower().replace('i̇', 'i')})
                response.raise_for_status()
                rows = response.json()
                for row in rows if isinstance(rows, list) else []:
                    if not isinstance(row, dict) or folded(row.get('madde', '')) != folded(name):
                        continue
                    definitions = row.get('anlamlarListe') or []
                    meaning = clean(definitions[0].get('anlam')) if definitions else ''
                    if meaning:
                        result = {'meaning': meaning, 'source': 'https://sozluk.gov.tr/?ara=' + quote(name), 'label': 'TDK'}
                        break
            except (httpx.HTTPError, ValueError, TypeError, AttributeError, IndexError, KeyError):
                pass
    cache.set(key, result or {}, 86400 if result else 300)
    return result
