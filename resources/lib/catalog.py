"""Local movie selection. Only the visible page needs Kodi ListItems."""
import json
import re

import xbmc
import xbmcgui

from resources.lib import localization as l


def normalize(text):
    text = text.casefold().replace('ё', 'е')
    return re.sub(r'[\W_]+', ' ', re.sub(r"['’‘`]", '', text)).strip()


def year(value):
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    return int(text) if re.fullmatch(r'[1-9][0-9]{3}', text) else 0


def rating(value):
    if isinstance(value, bool):
        return 0
    try:
        number = float(str(value).strip().replace(',', '.'))
        return number if 0 < number <= 10 else 0
    except ValueError:
        return 0


def flag(value):
    if isinstance(value, str):
        value = value.strip().casefold()
    if value in (1, '1', 'true'):
        return True
    if value in (0, '0', 'false'):
        return False
    return None


def labels(value):
    if isinstance(value, str):
        value = value.split(',')
    elif isinstance(value, dict):
        value = [value]
    if isinstance(value, list):
        for item in value:
            name = item.get('name') if isinstance(item, dict) else item
            if isinstance(name, str) and name.strip():
                yield name.strip()


def topics(row):
    return list(dict.fromkeys([*labels(row.get('genres')), *labels(row.get('interests'))]))


def franchise(row):
    value = row.get('franchise')
    return value.strip() if isinstance(value, str) else next(labels(value), '')


FIELDS = {
    'query': l.search, 'genre': l.genre, 'franchise': l.franchise,
    'from': l.year_from, 'to': l.year_to, 'imdb_rating': l.imdb_min,
    'kinopoisk_rating': l.kp_min, '4k': l.only_4k, 'watched': l.view_state, 'sort': l.sort_by
}
SORTS = {'title': l.by_title, 'year': l.by_year, 'imdb_rating': l.by_imdb,
         'kinopoisk_rating': l.by_kp}
STATUS = {'1': l.watched, '0': l.unwatched}


def decode(raw):
    options = json.loads(raw or '{}')
    if not isinstance(options, dict):
        return {}
    return {k: v for k, v in options.items() if k in FIELDS and isinstance(v, str) and v}


def encode(options):
    return json.dumps(options, ensure_ascii=False, separators=(',', ':'))


def select(movies, kind, options):
    words = normalize(options.get('query', '')).split()
    start, end = year(options.get('from')), year(options.get('to'))
    minimums = [(k, rating(options[k])) for k in ('imdb_rating', 'kinopoisk_rating') if k in options]

    def matches(movie):
        row = movie.data
        if words:
            titles = (row.get(k) for k in ('title_ru', 'title', 'title_original'))
            text = normalize(' '.join(t for t in titles if isinstance(t, str)))
            if not all(word in text for word in words):
                return False
        if 'genre' in options and options['genre'].casefold() not in (v.casefold() for v in topics(row)):
            return False
        if 'franchise' in options and franchise(row).casefold() != options['franchise'].casefold():
            return False
        if (start or end) and not (start or 1) <= year(row.get('year')) <= (end or 9999):
            return False
        if '4k' in options and flag(row.get('4k')) is not True:
            return False
        if 'watched' in options and flag(row.get('watched')) is not flag(options['watched']):
            return False
        return all(rating(row.get(k)) >= minimum for k, minimum in minimums)

    result = [m for m in movies if matches(m)] if options else list(movies)
    order = options.get('sort')
    if order == 'title' or (not order and kind == 'all'):
        result.sort(key=lambda m: m.title().casefold().replace('ё', 'е'))
    elif order in ('year', 'imdb_rating', 'kinopoisk_rating'):
        number = year if order == 'year' else rating
        result.sort(key=lambda m: number(m.data.get(order)), reverse=True)
    elif kind == 'latest':
        result.sort(key=lambda m: m.mid, reverse=True)
    return result


def display(key, value):
    if key == 'sort':
        return SORTS.get(value, l.default_order)
    if not value:
        return l.any_value
    if key == 'watched':
        return STATUS.get(value, l.any_value)
    return l.only_4k if key == '4k' else value


def summary(options):
    return ' · '.join(display(k, options[k]) if k in ('4k', 'sort', 'watched')
                      else '{} {}'.format(title, options[k])
                      for k, title in FIELDS.items() if k in options)


def choices(key, movies):
    if key == 'sort':
        return list(SORTS)
    if key == 'watched':
        return list(STATUS)
    if key in ('imdb_rating', 'kinopoisk_rating'):
        return [str(n / 2) for n in range(2, 21)]
    if key in ('from', 'to'):
        return sorted({str(year(m.data.get('year'))) for m in movies} - {'0'}, reverse=True)
    if key == 'genre':
        values = (name for m in movies for name in topics(m.data))
    else:
        values = (franchise(m.data) for m in movies)
    return sorted({v.casefold(): v for v in values if v}.values(), key=str.casefold)


def edit(movies, current):
    options = dict(current)
    dialog = xbmcgui.Dialog()
    focus = 0
    while True:
        items = [l.apply_filters]
        for key, title in FIELDS.items():
            value = display(key, options.get(key))
            items.append('{} — {}'.format(title, value) if key != '4k' else
                         ('[x] ' if key in options else '[ ] ') + title)
        items.append(l.reset_filters)
        focus = dialog.select(l.movie_options, items, preselect=focus)
        if focus < 0:
            return current
        if focus == 0:
            return options
        if focus == len(items) - 1:
            return {}
        key = list(FIELDS)[focus - 1]
        if key == 'query':
            keyboard = xbmc.Keyboard(options.get(key, ''), l.search)
            keyboard.doModal()
            if not keyboard.isConfirmed():
                continue
            value = keyboard.getText().strip()
        elif key == '4k':
            value = '' if key in options else '1'
        else:
            values = [''] + choices(key, movies)
            index = values.index(options[key]) if options.get(key) in values else 0
            choice = dialog.select(FIELDS[key], [display(key, v) for v in values], preselect=index)
            if choice < 0:
                continue
            value = values[choice]
        if value:
            options[key] = value
        else:
            options.pop(key, None)
        if 'from' in options and 'to' in options and options['from'] > options['to']:
            options['to' if key == 'from' else 'from'] = value
