from server.search.text import stem, words

TREE = [
    ('nauka', 'Наука', ['наука', 'физика', 'химия', 'биология', 'астрономия', 'квант', 'молекула',
                        'эксперимент', 'теория', 'исследование', 'нейрон', 'вселенная', 'гипотеза'],
     [('matematika', 'Математика', ['математика', 'интеграл', 'производная', 'уравнение', 'теорема',
                                    'алгебра', 'геометрия', 'матрица', 'предел', 'доказательство',
                                    'функция', 'вероятность', 'ряд', 'логарифм']),
      ('fizika', 'Физика', ['физика', 'механика', 'термодинамика', 'оптика', 'электричество',
                            'релятивизм', 'частица']),
      ('kosmos', 'Космос', ['космос', 'планета', 'галактика', 'ракета', 'спутник', 'марс', 'луна'])]),
    ('uchyoba', 'Учёба', ['учёба', 'учеба', 'урок', 'школа', 'экзамен', 'огэ', 'егэ', 'институт',
                          'лекция', 'конспект', 'задача', 'домашка', 'репетитор'],
     [('yazyki', 'Языки', ['английский', 'немецкий', 'язык', 'грамматика', 'слова', 'перевод',
                           'произношение']),
      ('postupleniye', 'Поступление', ['поступление', 'вуз', 'бюджет', 'олимпиада', 'баллы'])]),
    ('tehnologii', 'Технологии', ['технология', 'гаджет', 'смартфон', 'компьютер', 'процессор',
                                  'нейросеть', 'искусственный', 'интеллект', 'сервер', 'робот'],
     [('programmirovanie', 'Программирование', ['программирование', 'код', 'питон', 'rust', 'java',
                                                'алгоритм', 'функция', 'переменная', 'компилятор',
                                                'база', 'запрос', 'сервер', 'фронтенд']),
      ('obzory', 'Обзоры техники', ['обзор', 'распаковка', 'сравнение', 'тест', 'камера', 'экран',
                                    'батарея', 'наушники'])]),
    ('igry', 'Игры', ['игра', 'прохождение', 'стрим', 'геймплей', 'катка', 'босс', 'уровень',
                      'сборка', 'мод', 'шутер', 'стратегия'],
     [('obzory_igr', 'Обзоры игр', ['оценка', 'релиз', 'трейлер']),
      ('prohozhdenia', 'Прохождения', ['прохождение', 'гайд', 'секрет', 'концовка'])]),
    ('yumor', 'Юмор', ['юмор', 'смешно', 'прикол', 'мем', 'шутка', 'пародия', 'скетч', 'ржака',
                       'нарезка', 'фейл'], []),
    ('muzyka', 'Музыка', ['музыка', 'песня', 'трек', 'альбом', 'гитара', 'бит', 'вокал', 'аккорд',
                          'концерт', 'клип'],
     [('razbor_pesen', 'Разборы песен', ['аккорд', 'табы', 'ноты', 'аппликатура'])]),
    ('kino', 'Кино', ['кино', 'фильм', 'сериал', 'трейлер', 'актер', 'режиссер', 'сюжет', 'сезон',
                      'экранизация'], []),
    ('sport', 'Спорт', ['спорт', 'футбол', 'матч', 'тренировка', 'бег', 'хоккей', 'гол', 'турнир',
                        'чемпионат'],
     [('fitnes', 'Фитнес', ['фитнес', 'зал', 'упражнение', 'мышцы', 'подход', 'жим', 'разминка'])]),
    ('eda', 'Еда', ['еда', 'рецепт', 'готовка', 'кухня', 'тесто', 'соус', 'блюдо', 'выпечка',
                    'завтрак', 'приготовить', 'готовим', 'борщ', 'суп', 'пирог', 'салат', 'ужин'], []),
    ('avto', 'Авто', ['авто', 'машина', 'двигатель', 'ремонт', 'колесо', 'масло', 'коробка',
                      'подвеска', 'тюнинг', 'гараж'],
     [('remont_avto', 'Ремонт машин', ['ремонт', 'двигатель', 'замена', 'диагностика', 'свеча',
                                       'сцепление', 'тормоза'])]),
    ('dom', 'Дом и ремонт', ['ремонт', 'квартира', 'плитка', 'стена', 'обои', 'инструмент',
                             'сантехника', 'мебель', 'дача'], []),
    ('novosti', 'Новости', ['новости', 'событие', 'заявил', 'итоги', 'власти', 'рынок'], []),
    ('dengi', 'Деньги', ['деньги', 'финансы', 'вклад', 'инвестиции', 'акция', 'налог', 'ипотека',
                         'бюджет', 'доход', 'бухгалтерия'], []),
    ('zdorovye', 'Здоровье', ['здоровье', 'врач', 'сон', 'витамин', 'боль', 'диета', 'иммунитет',
                              'давление'], []),
    ('psihologiya', 'Психология', ['психология', 'тревога', 'отношения', 'мотивация', 'привычка',
                                   'выгорание', 'самооценка'], []),
    ('zhivotnye', 'Животные', ['животное', 'кот', 'кошка', 'собака', 'щенок', 'аквариум', 'птица',
                               'питомец'], []),
    ('puteshestviya', 'Путешествия', ['путешествие', 'поездка', 'билет', 'отель', 'город', 'море',
                                      'поход', 'виза'], []),
    ('moda', 'Мода и красота', ['мода', 'стиль', 'макияж', 'уход', 'кожа', 'прическа', 'образ',
                                'одежда'], []),
    ('rukodelie', 'Руками', ['своими', 'руками', 'поделка', 'самоделка', 'выжигание', 'чертеж',
                             'паяльник', 'сварка'], []),
    ('istoriya', 'История', ['история', 'век', 'война', 'империя', 'археология', 'династия',
                             'революция'], []),
    ('priroda', 'Природа', ['природа', 'лес', 'река', 'горы', 'погода', 'океан', 'вулкан'], []),
    ('biznes', 'Бизнес', ['бизнес', 'клиент', 'продажи', 'маркетинг', 'команда', 'стартап',
                          'выручка'], []),
    ('deti', 'Дети', ['дети', 'ребенок', 'родители', 'малыш', 'школьник', 'воспитание'], []),
    ('avto_tehnika', 'Техника и станки', ['станок', 'фреза', 'токарный', 'подшипник', 'редуктор',
                                          'привод', 'чертеж'], []),
    ('prochee', 'Прочее', [], []),
]

OTHER = 'prochee'


def flat():
    out = []
    for slug, title, markers, subs in TREE:
        out.append({'slug': slug, 'parent': None, 'title': title, 'markers': markers})
        for sub_slug, sub_title, sub_markers in subs:
            out.append({'slug': sub_slug, 'parent': slug, 'title': sub_title, 'markers': sub_markers})
    return out


def siblings(slug):
    for top, _title, _m, subs in TREE:
        names = [top] + [s[0] for s in subs]
        if slug in names:
            return [n for n in names if n != slug]
    return []


NEAR = {
    'nauka': ['uchyoba', 'tehnologii'],
    'uchyoba': ['nauka', 'yazyki'],
    'tehnologii': ['nauka', 'igry', 'programmirovanie'],
    'igry': ['tehnologii', 'yumor'],
    'yumor': ['igry', 'kino'],
    'muzyka': ['kino'],
    'kino': ['muzyka', 'yumor'],
    'sport': ['zdorovye', 'fitnes'],
    'eda': ['zdorovye', 'dom'],
    'avto': ['avto_tehnika', 'dom'],
    'dom': ['rukodelie', 'avto'],
    'dengi': ['biznes', 'novosti'],
    'zdorovye': ['sport', 'psihologiya'],
    'psihologiya': ['zdorovye', 'deti'],
}


def neighbours(slug):
    out = list(NEAR.get(slug, []))
    for s in siblings(slug):
        if s not in out:
            out.append(s)
    return out


EN = {
    'nauka': ['science', 'experiment', 'research', 'molecule', 'biology', 'chemistry', 'lecture'],
    'matematika': ['math', 'mathematics', 'equation', 'theorem', 'geometry', 'algebra', 'calculus'],
    'fizika': ['physics', 'mechanics', 'optics', 'magnet', 'electricity', 'pendulum', 'laser'],
    'kosmos': ['space', 'nasa', 'planet', 'galaxy', 'rocket', 'launch', 'astronaut', 'orbit', 'mars',
               'moon', 'satellite', 'iss', 'telescope', 'spacecraft', 'esa'],
    'uchyoba': ['lesson', 'tutorial', 'school', 'exam', 'course', 'education', 'learn'],
    'yazyki': ['english', 'grammar', 'language', 'pronunciation'],
    'tehnologii': ['technology', 'gadget', 'smartphone', 'computer', 'processor', 'robot', 'hardware'],
    'programmirovanie': ['programming', 'code', 'coding', 'python', 'javascript', 'software', 'linux',
                         'algorithm', 'developer', 'compiler', 'database', 'git', 'wikipedia'],
    'obzory': ['review', 'unboxing', 'comparison', 'camera'],
    'igry': ['game', 'gameplay', 'gaming', 'walkthrough', 'speedrun', 'minecraft', 'videogame',
             'playthrough', 'level', 'boss'],
    'yumor': ['funny', 'comedy', 'joke', 'prank', 'meme', 'fail'],
    'muzyka': ['music', 'song', 'guitar', 'piano', 'violin', 'concert', 'orchestra', 'band', 'drum',
               'singing', 'choir', 'cello', 'performance'],
    'kino': ['film', 'movie', 'trailer', 'cinema', 'animation', 'actor', 'short film'],
    'sport': ['sport', 'football', 'soccer', 'match', 'hockey', 'basketball', 'race', 'running',
              'tournament', 'championship', 'marathon', 'cycling', 'tennis'],
    'fitnes': ['fitness', 'workout', 'exercise', 'yoga', 'gym', 'training', 'stretching', 'pilates',
               'gymnastics', 'aerobics'],
    'eda': ['food', 'cooking', 'recipe', 'kitchen', 'baking', 'bread', 'cake', 'dish', 'chef', 'meal',
            'soup', 'cook', 'pasta', 'dough', 'frying', 'breakfast'],
    'avto': ['car', 'cars', 'engine', 'automobile', 'vehicle', 'motor', 'truck', 'motorsport', 'rally',
             'tire', 'wheel', 'garage', 'driving', 'drive'],
    'remont_avto': ['repair', 'mechanic', 'brake', 'gearbox'],
    'dom': ['house', 'renovation', 'furniture', 'tiles', 'plumbing'],
    'novosti': ['news', 'report', 'press'],
    'dengi': ['money', 'finance', 'investing', 'tax', 'economy'],
    'zdorovye': ['health', 'doctor', 'medicine', 'sleep', 'diet', 'hospital'],
    'psihologiya': ['psychology', 'anxiety', 'motivation', 'habit', 'mindfulness'],
    'zhivotnye': ['animal', 'animals', 'cat', 'cats', 'kitten', 'dog', 'dogs', 'puppy', 'bird', 'birds',
                  'wildlife', 'zoo', 'horse', 'fish', 'insect', 'bee', 'owl', 'duck', 'squirrel'],
    'puteshestviya': ['travel', 'trip', 'city', 'tour', 'walk', 'street', 'train', 'airport', 'beach',
                      'timelapse', 'tourism', 'downtown', 'station', 'journey', 'railway'],
    'moda': ['fashion', 'makeup', 'style', 'hairstyle', 'clothes'],
    'rukodelie': ['diy', 'handmade', 'craft', 'handicraft', 'woodworking', 'pottery', 'blacksmith',
                  'carving', 'knitting', 'weaving', 'forge', 'woodturning', 'sewing'],
    'istoriya': ['history', 'historical', 'war', 'empire', 'archaeology', 'ancient', 'medieval',
                 'archive', 'newsreel', 'world war'],
    'priroda': ['nature', 'forest', 'river', 'mountain', 'mountains', 'weather', 'ocean', 'volcano',
                'waterfall', 'waves', 'sea', 'lake', 'snow', 'sunset', 'clouds', 'storm', 'glacier'],
    'biznes': ['business', 'marketing', 'startup', 'sales'],
    'deti': ['kids', 'children', 'child', 'parenting'],
    'avto_tehnika': ['machine', 'lathe', 'milling', 'cnc', 'factory', 'industrial'],
}


def _marker_index():
    index = {}
    for item in flat():
        for marker in item['markers'] + EN.get(item['slug'], []):
            for part in marker.split():
                key = stem(part)
                if item['slug'] not in index.get(key, []):
                    index.setdefault(key, []).append(item['slug'])
    return index


MARKERS = _marker_index()


def guess(title, description='', transcript='', channel_topics=None, limit=3):
    score = {}
    for text, weight in ((title, 3.0), (description, 1.5), (transcript, 0.6)):
        seen = set()
        for word in words(text):
            s = stem(word)
            for slug in MARKERS.get(s, ()):
                bump = weight if (slug, s) not in seen else weight * 0.25
                seen.add((slug, s))
                score[slug] = score.get(slug, 0.0) + bump
    for slug, weight in (channel_topics or {}).items():
        score[slug] = score.get(slug, 0.0) + 1.2 * float(weight or 0)
    ranked = sorted(score.items(), key=lambda kv: -kv[1])
    ranked = [(slug, value) for slug, value in ranked if value >= 1.5][:limit]
    if not ranked:
        return [(OTHER, 1.0)]
    top = ranked[0][1]
    return [(slug, round(value / top, 3)) for slug, value in ranked]


def title_of(slug):
    for item in flat():
        if item['slug'] == slug:
            return item['title']
    return slug
