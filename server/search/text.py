import re

WORD_RE = re.compile(r'[0-9a-zA-Zа-яёА-ЯЁ]+', re.UNICODE)

STOP = {
    'и', 'в', 'во', 'не', 'что', 'он', 'на', 'я', 'с', 'со', 'как', 'а', 'то', 'все', 'она',
    'так', 'его', 'но', 'да', 'ты', 'к', 'у', 'же', 'вы', 'за', 'бы', 'по', 'только', 'ее',
    'мне', 'было', 'вот', 'от', 'меня', 'еще', 'нет', 'о', 'из', 'ему', 'теперь', 'когда',
    'даже', 'ну', 'ли', 'если', 'уже', 'или', 'ни', 'быть', 'был', 'него', 'до', 'вас',
    'the', 'a', 'an', 'of', 'to', 'in', 'is', 'it', 'and', 'for', 'on', 'with', 'this', 'that',
}

QUESTION_WORDS = {'как', 'почему', 'зачем', 'что', 'где', 'когда', 'кто', 'какой', 'какая',
                  'сколько', 'чем', 'куда', 'how', 'why', 'what', 'where', 'when', 'who'}

TOPIC_PREPS = {'про', 'о', 'об', 'по'}

SYNONYMS = {
    'ии': 'искусственный интеллект',
    'мат': 'математика',
    'матан': 'математика',
    'физра': 'спорт',
    'прога': 'программирование',
    'кодинг': 'программирование',
    'инфа': 'информатика',
    'бухучет': 'бухгалтерия',
    'пк': 'компьютер',
    'авто': 'машина',
    'тачка': 'машина',
    'инглиш': 'английский',
}

LAYOUT = {
    'q': 'й', 'w': 'ц', 'e': 'у', 'r': 'к', 't': 'е', 'y': 'н', 'u': 'г', 'i': 'ш', 'o': 'щ',
    'p': 'з', '[': 'х', ']': 'ъ', 'a': 'ф', 's': 'ы', 'd': 'в', 'f': 'а', 'g': 'п', 'h': 'р',
    'j': 'о', 'k': 'л', 'l': 'д', ';': 'ж', "'": 'э', 'z': 'я', 'x': 'ч', 'c': 'с', 'v': 'м',
    'b': 'и', 'n': 'т', 'm': 'ь', ',': 'б', '.': 'ю',
}

TRANSLIT = [
    ('shch', 'щ'), ('sch', 'щ'), ('yo', 'ё'), ('zh', 'ж'), ('kh', 'х'), ('ts', 'ц'),
    ('ch', 'ч'), ('sh', 'ш'), ('yu', 'ю'), ('ya', 'я'), ('ye', 'е'), ('eh', 'э'),
    ('a', 'а'), ('b', 'б'), ('v', 'в'), ('g', 'г'), ('d', 'д'), ('e', 'е'), ('z', 'з'),
    ('i', 'и'), ('j', 'й'), ('k', 'к'), ('l', 'л'), ('m', 'м'), ('n', 'н'), ('o', 'о'),
    ('p', 'п'), ('r', 'р'), ('s', 'с'), ('t', 'т'), ('u', 'у'), ('f', 'ф'), ('h', 'х'),
    ('c', 'ц'), ('y', 'ы'), ('w', 'в'), ('x', 'кс'), ('q', 'к'),
]

ENDINGS = (
    'иями', 'ями', 'ами', 'ения', 'ение', 'ении', 'ениях', 'ость', 'ости', 'остью',
    'ыми', 'ими', 'его', 'ого', 'ему', 'ому', 'ых', 'их', 'ая', 'яя', 'ое', 'ее', 'ые', 'ие',
    'ам', 'ям', 'ах', 'ях', 'ом', 'ем', 'ой', 'ей', 'ов', 'ев', 'ью', 'ия', 'ие', 'ии',
    'ать', 'ять', 'еть', 'ить', 'уть', 'ыть', 'ешь', 'ишь', 'ете', 'ите', 'ует', 'ует',
    'ла', 'ло', 'ли', 'ть', 'ся', 'сь',
    'ing', 'ers', 'ed', 'es', 's',
    'а', 'я', 'о', 'е', 'ы', 'и', 'у', 'ю', 'й', 'ь',
)


def words(text):
    return WORD_RE.findall(str(text or '').lower().replace('ё', 'е'))


def stem(word):
    w = str(word or '').lower().replace('ё', 'е')
    if len(w) <= 4:
        return w
    for end in ENDINGS:
        if len(w) - len(end) >= 3 and w.endswith(end):
            return w[: -len(end)]
    return w


def norm_query(text):
    return ' '.join(words(text))


def layout_fix(text):
    src = str(text or '').lower()
    if not src:
        return ''
    latin = [c for c in src if c.isalpha()]
    if not latin or any(c > 'z' for c in latin):
        return ''
    out = ''.join(LAYOUT.get(c, c) for c in src)
    return out if out != src else ''


def translit(text):
    src = str(text or '').lower()
    if not src or any(c > 'z' and c.isalpha() for c in src):
        return ''
    out = src
    for lat, cyr in TRANSLIT:
        out = out.replace(lat, cyr)
    return out if out != src else ''


def trigrams(word):
    w = '  ' + str(word or '') + ' '
    return {w[i:i + 3] for i in range(len(w) - 2)}


def edit_distance(a, b, cap=2):
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        if min(cur) > cap:
            return cap + 1
        prev = cur
    return prev[-1]


def expand(text, correct=True):
    raw = norm_query(text)
    fixed = None
    if not raw:
        return {'raw': '', 'norm': '', 'terms': [], 'fixed': None, 'intent': 'тема'}
    parts = raw.split()
    swapped = []
    for p in parts:
        if correct and p in SYNONYMS:
            swapped.extend(SYNONYMS[p].split())
        else:
            swapped.append(p)
    if swapped != parts:
        fixed = ' '.join(swapped)
    kept = [p for p in swapped if p not in STOP]
    if not kept:
        kept = swapped
    terms = []
    for p in kept:
        s = stem(p)
        if s and s not in terms:
            terms.append(s)
    intent = 'вопрос' if (len(parts) > 4 or any(p in QUESTION_WORDS for p in parts)) else 'тема'
    return {'raw': raw, 'norm': ' '.join(swapped), 'terms': terms, 'fixed': fixed,
            'intent': intent, 'words': kept, 'topicish': any(p in TOPIC_PREPS for p in parts)}


def index_terms(fields):
    out = {}
    for text, weight in fields:
        seen = set()
        for w in words(text):
            if w in STOP or len(w) < 2:
                continue
            s = stem(w)
            if not s:
                continue
            bump = weight if s not in seen else weight * 0.3
            seen.add(s)
            out[s] = out.get(s, 0.0) + bump
    return out


def key_phrases(texts, corpus_df, total_docs, limit=30):
    counts = {}
    pairs = {}
    for text in texts:
        ws = [w for w in words(text) if w not in STOP and len(w) > 2]
        prev = None
        for w in ws:
            s = stem(w)
            counts[s] = counts.get(s, 0) + 1
            if prev:
                pairs[prev + ' ' + s] = pairs.get(prev + ' ' + s, 0) + 1
            prev = s
    scored = []
    for term, n in counts.items():
        df = corpus_df.get(term, 1)
        weight = n * (1.0 + (total_docs / float(df + 1)) ** 0.25)
        scored.append((weight, term))
    for term, n in pairs.items():
        if n < 2:
            continue
        scored.append((n * 2.5, term))
    scored.sort(reverse=True)
    return [t for _, t in scored[:limit]]
