"""Offline regression tests. Run with python3 -m unittest discover -s tests -v."""
import email.message
import email.utils
import gzip
import io
import json
from pathlib import Path
import re
import ssl
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
import urllib.request
import urllib.response
import xml.etree.ElementTree as ET


class Player:
    def onPlayBackPaused(self):
        pass

    def onPlayBackStopped(self):
        pass

    def onPlayBackEnded(self):
        pass


kodi = {name: MagicMock() for name in ('xbmc', 'xbmcgui', 'xbmcaddon', 'xbmcplugin', 'xbmcvfs')}
kodi['xbmc'].Player = Player
del kodi['xbmc'].Actor  # Matrix API by default. Exercise the newer setters separately.
kodi['xbmc'].__version__ = '2.25.0'
settings = kodi['xbmcaddon'].Addon.return_value
settings.getLocalizedString.side_effect = str
kodi['xbmcvfs'].translatePath.return_value = 'unused'
with patch.dict(sys.modules, kodi), patch.object(sys, 'argv', ['plugin://test', '1', '']):
    import addon


MOVIE = {'id': 42, 'title': 'Movie', 'title_ru': 'Фильм', 'liked': '0', 'watched': 0}
LOGIN = {'ok': 1, 'token': 'private-token', 'till': 2000000}
OK = {'ok': 1}


def response(data, status=200, **headers):
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    message = email.message.Message()
    for name, value in headers.items():
        message[name] = value
    result = urllib.response.addinfourl(io.BytesIO(raw), message, 'https://api.soap4.me/v2/', status)
    result.msg = 'synthetic'
    return result


def family(fid):
    return {'family': [{'fid': '007', 'name': ' Alice '}, {'fid': 8, 'name': 'Bob'}],
            'selected': {'fid': fid} if fid is not None else None}


class AddonTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = 1000000
        self.credentials = {'username': 'Alice', 'password': 'private-password', 'family_profiles': 'true'}
        settings.getSetting.side_effect = lambda name: self.credentials.get(name, '')
        addon.xbmc.reset_mock()
        addon.xbmcplugin.reset_mock()
        addon.xbmcgui.Dialog.return_value.select.return_value = 0
        self.responses = []
        self.requests = []

        def send(req):
            self.requests.append(req)
            if not self.responses:
                self.fail('unexpected API request')
            result = self.responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result if hasattr(result, 'read') else response(result)

        clock = Mock()
        clock.time.side_effect = clock.monotonic.side_effect = lambda: self.now
        for target in (patch.object(addon, 'soappath', temp.name), patch.object(addon, 'time', clock),
                       patch.object(urllib.request.HTTPSHandler, 'https_open', side_effect=send)):
            target.start()
            self.addCleanup(target.stop)
        self.responses.append(LOGIN)
        self.api = addon.SoapApi()
        self.cache = self.api.client.cache
        self.assertTrue(self.api.is_auth)
        self.requests.clear()

    def paths(self):
        return [r.selector for r in self.requests]

    def test_shared_catalog_ttl_and_popular(self):
        self.api.config.russian_titles = True
        self.responses.extend([[MOVIE], [], {'loged': 1}, []])
        self.assertEqual(self.api.get_movies('all')[0].title, 'Фильм')
        self.now += 301
        self.assertEqual(addon.SoapApi().get_movies('latest')[0].link['mid'], '42')
        self.assertEqual(self.api.get_movies('favorite'), [])
        self.assertEqual(self.api.get_movies('popular'), [])
        self.now += 3299
        self.assertEqual(addon.SoapApi().get_movies('all'), [])
        self.assertEqual(self.paths(), ['/v2/movies/', '/v2/movies/popular/', '/v2/auth/check/', '/v2/movies/'])

    def test_transient_check_and_catalog_failure(self):
        self.responses.extend([[MOVIE], TimeoutError(), {'logged': 1}, response({}, 502)])
        self.api.get_movies('all')
        self.now += 3601
        for _ in range(2):
            self.assertEqual(len(addon.SoapApi().get_movies('latest')), 1)
        self.assertEqual(self.paths(), ['/v2/movies/', '/v2/auth/check/'])
        self.now += 16
        self.assertEqual(len(addon.SoapApi().get_movies('all')), 1)
        self.assertEqual(self.paths()[-2:], ['/v2/auth/check/', '/v2/movies/'])
        self.now += 86400
        self.responses.append(TimeoutError())
        self.assertEqual(self.api.get_movies('all'), [])

    def test_no_stale_on_denial_or_bad_payload(self):
        self.responses.extend([[MOVIE], response({}, 403), response(b'not JSON'), {'ok': 0}, [{}],
                               urllib.error.URLError(ssl.SSLCertVerificationError('bad certificate'))])
        self.api.get_movies('all')
        self.now += 3600
        for _ in range(5):
            self.assertEqual(self.api.get_movies('latest'), [])
            self.assertEqual(self.cache.get('/movies/')['data'], [MOVIE])

    def test_atomic_write_and_damaged_cache(self):
        self.responses.extend([[MOVIE], []])
        self.api.get_movies('all')
        with patch.object(addon.os, 'replace', side_effect=OSError()):
            self.cache.set('/movies/', {})
        self.assertEqual(len(self.api.get_movies('all')), 1)
        Path(self.cache.filename('/movies/')).write_bytes(b'{')
        self.assertEqual(self.api.get_movies('all'), [])
        self.assertEqual(len(self.requests), 2)

    def test_movie_changes_both_lists_and_later_refresh(self):
        self.responses.extend([[MOVIE], [MOVIE], OK, OK, {'ok': 0}, OK, OK, OK, [MOVIE]])
        self.api.get_movies('all')
        self.now += 10
        self.api.get_movies('popular')
        self.now += 1
        self.assertTrue(self.api.movie_action(42, 'like'))
        self.assertTrue(self.api.movie_action(42, 'watch'))
        self.assertFalse(self.api.movie_action(42, 'unlike'))
        for kind in ('all', 'latest', 'popular', 'favorite'):
            row = addon.SoapApi().get_movies(kind)[0]
            self.assertTrue(row.is_watched)
            self.assertIn('movie_unlike', row.context[0][1])
        self.assertTrue(self.api.movie_action(42, 'unwatch'))
        self.assertTrue(self.api.movie_action(42, 'unlike'))
        self.assertFalse(self.api.get_movies('popular')[0].is_watched)
        self.assertEqual(self.api.get_movies('favorite'), [])
        self.api.movie_action(42, 'like')
        self.assertEqual(sum(r.get_method() == 'GET' for r in self.requests), 2)
        self.now += 3589
        self.assertEqual(self.api.get_movies('favorite'), [])
        self.assertIn('movie_unlike', self.api.get_movies('popular')[0].context[0][1])

    def test_large_catalog_sorts_filters_and_renders_only_page(self):
        self.responses.append([dict(id=i, title=str(10001-i).zfill(5), liked=i % 50 == 0)
                               for i in range(1, 10001)])
        parts = addon.KodiUrl({'page': 'MovieList', 'param': 'all'})
        rows = self.api.process(parts)
        self.assertEqual(len(rows), 101)
        self.assertEqual([row.title for row in rows[:-1]], [str(i).zfill(5) for i in range(1, 101)])
        self.assertTrue(rows[-1].is_folder)
        self.assertIn('offset=100', parts.uri(rows[-1].link))
        addon.kodi_draw_list(parts, rows)
        self.assertEqual(addon.xbmcplugin.addDirectoryItem.call_count, 101)
        self.assertEqual(self.api.process(addon.KodiUrl(rows[-1].link))[0].title, '00101')
        self.assertEqual(self.api.get_movies('latest', 9900)[-1].link['mid'], '1')
        favorites = self.api.get_movies('favorite', 100)
        self.assertEqual(len(favorites), 100)
        self.assertEqual(favorites[0].link['mid'], '5050')
        self.assertEqual(self.paths(), ['/v2/movies/'])

    def test_movie_language_changes_all_lists_sort_and_playback_but_not_search(self):
        rows = [dict(MOVIE, title='Zulu', title_original='Zorro', title_ru='Альфа', liked=1),
                dict(MOVIE, id=43, title='Alpha', title_ru='Яблоко', liked=1)]
        detail = dict(rows[0], stream_url='https://example.invalid/video')
        self.responses.extend([rows, rows, detail, detail])
        for setting, expected in (('0', ['Alpha', 'Zulu']), ('1', ['Альфа', 'Яблоко'])):
            self.credentials['movie_title_language'] = setting
            api = addon.SoapApi()
            for kind in ('all', 'latest', 'popular', 'favorite'):
                result = api.get_movies(kind, options={'sort': 'title'})[1:]
                self.assertEqual([row.title for row in result], expected)
                self.assertEqual([row.meta['title'] for row in result], expected)
            result = api.get_movies('all', options={'query': 'zorro альфа zulu'})[1]
            self.assertEqual(result.meta['originaltitle'], 'Zorro')
            with patch.object(addon.SoapVideo, 'play'):
                self.assertTrue(api.play_movie(42))
                addon.xbmcgui.ListItem.assert_called_with(label=result.title)
        self.assertEqual(self.paths(), ['/v2/movies/', '/v2/movies/popular/'] +
                         ['/v2/movies/description/42/'] * 2)

    def test_title_fallback_and_binary_personal_playcount(self):
        self.assertEqual(addon.SoapMovie(MOVIE).title(), 'Movie')
        self.assertEqual(addon.SoapMovie(dict(MOVIE, title=' ', title_original='Roma')).title(), 'Roma')
        self.assertEqual(addon.SoapMovie(dict(MOVIE, title_ru=None), True).title(), 'Movie')
        self.assertEqual(addon.SoapMovie(dict(MOVIE, title=None)).title(), 'Фильм')
        for flag, count in (('0', 0), (False, 0), ('1', 1), (True, 1)):
            movie = addon.SoapMovie(dict(MOVIE, watched=flag, count=900, playcount=50))
            self.assertEqual(movie.metadata()['playcount'], count)
            for row in (movie.menu(), addon.MenuRow({}, 'Episode', is_watched=bool(count))):
                item = row.item(addon.KodiUrl({}))[2]
                self.assertEqual(item.setInfo.call_args.kwargs['infoLabels']['playcount'], count)
        self.assertNotIn('playcount', addon.SoapMovie({'id': 42, 'count': 12}).metadata())

    def test_localized_movie_options_and_profile_separator(self):
        settings_xml = ET.parse('resources/settings.xml')
        language = settings_xml.find(".//setting[@id='movie_title_language']")
        self.assertEqual(language.get('default'), '0')
        self.assertEqual(language.get('lvalues'), '30016|30017')
        for path in Path('resources/language').glob('*/strings.po'):
            po = path.read_text()
            self.assertNotRegex(po, r'\\[uUx][a-fA-F0-9]+')
            self.assertIn('msgid "Profile · {0}"', po)
            for key in ('30014', '30015', '30016', '30017'):
                self.assertIn('msgctxt "#' + key + '"', po)


    def test_entry_movie_information_cached_static_fields_and_fresh_playback(self):
        self.credentials.update(family_profiles='false', movie_title_language='1')
        detail = dict(actors=[{'name': 'Ann', 'url': 'private-link'}, 'Ben'], writers=['Kate'],
                      directors=[{'name': 'Sam'}], genres=['Drama'], description_ru='Сюжет',
                      runtime='1ч 30м', stream_url='https://example.invalid/?private-link',
                      start_from=321, liked=True, watched=1, cookie='secret-cookie', count=999)
        row = dict(MOVIE, countries='UK, USA', interests=[{'name': 'Topic'}], franchise='Saga',
                   title_original='Roma', covers={'small': 'poster'}, imdb_rating=8, imdb_votes='111')
        self.responses.extend([[row], detail, dict(detail, stream_url='https://example.invalid/fresh', start_from=17)])
        _, movie_url = self.open_folder(self.MOVIES)
        item = addon.xbmcgui.ListItem.return_value
        scope = self.cache.get('family')['scope']
        command = item.addContextMenuItems.call_args.args[0][-1][1]
        self.assertIn('movie_info, 42, ' + scope, command)
        self.assertEqual(self.paths(), ['/v2/movies/'])
        dialog = addon.xbmcgui.Dialog.return_value.info
        dialog.reset_mock()
        for _ in range(2):
            with patch.object(sys, 'argv', ['plugin://test/', 'movie_info', '42', scope]):
                addon.addon_main()
        self.assertEqual(dialog.call_count, 2)
        dialog.assert_called_with(item)
        self.assertIn('page=PlayMovie&mid=42&scope=' + scope, item.setPath.call_args.args[0])
        addon.xbmc.executebuiltin.assert_not_called()
        addon.xbmcplugin.setResolvedUrl.assert_not_called()
        cache = addon.SoapCache('Alice', 'ordinary')
        saved = json.dumps(cache.get('movie_details'))
        for value in ('private-link', 'secret-cookie', 'stream_url', 'start_from', 'watched', 'liked', 'count'):
            self.assertNotIn(value, saved)
        self.assertIn('Ann', saved)
        self.assertEqual(self.paths(), ['/v2/movies/', '/v2/movies/description/42/'])
        item.reset_mock()
        self.open_folder(self.MOVIES)
        info = item.setInfo.call_args.kwargs['infoLabels']
        self.assertEqual(info['title'], 'Фильм')
        self.assertEqual(info['originaltitle'], 'Roma')
        self.assertEqual(info['playcount'], 0)
        self.assertEqual(info['plot'], 'Сюжет')
        self.assertEqual(info['genre'], ['Drama', 'Topic'])
        self.assertEqual(info['country'], ['UK', 'USA'])
        self.assertEqual(info['set'], 'Saga')
        self.assertEqual(info['duration'], 5400)
        self.assertEqual(info['director'], ['Sam'])
        self.assertEqual(info['writer'], ['Kate'])
        item.setCast.assert_called_once_with([{'name': 'Ann'}, {'name': 'Ben'}])
        item.setRating.assert_called_once_with('imdb', 8, 111, True)
        with patch.object(addon.SoapVideo, 'play', autospec=True) as play:
            self.open_folder(movie_url)
        video = play.call_args.args[0]
        self.assertEqual(video.url, 'https://example.invalid/fresh')
        self.assertEqual(video.start_from, 17)
        self.assertEqual(self.paths(), ['/v2/movies/'] + ['/v2/movies/description/42/'] * 2)
        self.assertNotIn('private-link', str(addon.xbmc.log.call_args_list))

    def test_movie_tag_setters_on_kodi_20_and_newer(self):
        movie = addon.SoapMovie(dict(MOVIE, title_original='Cinema', actors=['Ann'], genres=['Drama'],
                                     countries=[{'name': 'UK'}], description='Plot', year=2020,
                                     runtime='95 min', franchise='Saga', directors=['Sam'], writers=['Lee'],
                                     imdb_rating='7,4', imdb_votes=17, kinopoisk_rating=9, soap_rating=8))
        with patch.object(addon.xbmc, 'Actor', create=True, side_effect=lambda name: 'Actor ' + name):
            item = addon.xbmcgui.ListItem.return_value
            for create in (movie.playback_item, lambda: movie.menu().item(addon.KodiUrl({}))[2]):
                item.reset_mock()
                create()
                item.setInfo.assert_not_called()
                tag = item.getVideoInfoTag.return_value
                tag.setMediaType.assert_called_once_with('movie')
                tag.setTitle.assert_called_once_with('Movie')
                tag.setOriginalTitle.assert_called_once_with('Cinema')
                tag.setCast.assert_called_once_with(['Actor Ann'])
                tag.setYear.assert_called_once_with(2020)
                tag.setGenres.assert_called_once_with(['Drama'])
                tag.setCountries.assert_called_once_with(['UK'])
                tag.setSet.assert_called_once_with('Saga')
                tag.setPlot.assert_called_once_with('Plot')
                tag.setDuration.assert_called_once_with(5700)
                tag.setPlaycount.assert_called_once_with(0)
                tag.setDirectors.assert_called_once_with(['Sam'])
                tag.setWriters.assert_called_once_with(['Lee'])
                tag.setRating.assert_any_call(7.4, 17, 'imdb', True)
                tag.setRating.assert_any_call(9, 0, 'kinopoisk', False)
                tag.setRating.assert_any_call(8, 0, 'soap', False)

    def test_playback_enriches_catalog_without_leaking_state_across_profiles(self):
        self.responses.extend([family(7), dict(MOVIE, actors=['Alice'], description='Plot',
                                               stream_url='https://example.invalid/signed', start_from=111),
                               family(7), [dict(MOVIE, stream_url='sensitive', start_from=234)],
                               OK, family(8), [MOVIE]])
        self.api.family.bind()
        with patch.object(addon.SoapVideo, 'play'):
            self.assertTrue(self.api.play_movie(42))
        card = self.api.get_movies('all')[0]
        self.assertEqual(card.meta['cast'], ['Alice'])
        self.assertEqual(card.description, 'Plot')
        snapshot = self.api.client.cache.get('/movies/')['data'][0]
        self.assertNotIn('start_from', snapshot)
        self.assertNotIn('stream_url', snapshot)
        with patch.object(Player, 'isPlaying', return_value=False, create=True):
            self.api.family.switch('8')
        self.assertIsNone(self.api.client.cache.get('movie_details'))
        self.assertNotIn('cast', self.api.get_movies('popular')[0].meta)
        self.assertEqual(self.paths().count('/v2/movies/description/42/'), 1)

    def test_movie_details_expire_reject_invalid_and_keep_bound(self):
        self.api.DETAIL_LIMIT = 2
        self.responses.extend([{'id': 42, 'description': 'Old'}, {'description': 'New'},
                               {'description': 'Other'}, {'description': 'Third'},
                               {'ok': 0}, {'id': 11, 'description': 'Wrong'}, {}])
        self.assertEqual(self.api._movie_detail(42)[0].plot(), 'Old')
        self.now += self.api.DETAIL_TTL - 1
        self.assertEqual(self.api._movie_detail(42)[0].plot(), 'Old')
        self.now += 1
        self.assertEqual(self.api._movie_detail(42)[0].plot(), 'New')
        self.api._movie_detail(43)
        self.api._movie_detail(44)
        for _ in range(3):
            with self.assertRaises(addon.SoapException):
                self.api._movie_detail(45)
        self.assertEqual(set(self.api._movie_details()), {'43', '44'})
        self.assertEqual(len(self.requests), 7)


    def test_title_search_normalizes_words_and_punctuation(self):
        self.responses.append([dict(MOVIE, title_ru='Ёлки — «Новый год»', title="New Year's Eve",
                                    title_original='Capodanno'), dict(id=9, title='Unrelated')])
        for query in ('ГОД  елк', 'ёЛКИ: ноВ', 'year’s, new', 'CAPOD', 'eve елк'):
            rows = self.api.get_movies('all', options={'query': query})
            self.assertEqual([r.link['mid'] for r in rows if not r.is_folder], ['42'])
        self.assertEqual(self.paths(), ['/v2/movies/'])

    def test_combined_filters_missing_values_and_reset(self):
        match = dict(MOVIE, genres=['Drama'], interests=[{'name': 'Music'}],
                     franchise={'name': 'A, B'}, year='2021', imdb_rating='8,2',
                     kinopoisk_rating=7.5, watched='0', **{'4k': '1'})
        bad = dict(year='2021.8', imdb_rating=True, kinopoisk_rating=11, watched=None,
                   franchise={}, interests=[None, {}], **{'4k': '0'})
        self.responses.append([match, {}, {'id': 8, 'runtime': -5.2}] +
                              [dict(match, id=i, **{k: v}) for i, (k, v) in enumerate(bad.items(), 100)])
        filters = {'genre': 'Music', 'franchise': 'A, B', 'from': '2020', 'to': '2021',
                   'imdb_rating': '8', 'kinopoisk_rating': '7.5', '4k': '1', 'watched': '0'}
        rows = self.api.get_movies('all', options=filters)
        self.assertEqual([r.link['mid'] for r in rows[1:]], ['42'])
        self.assertIn('Music', rows[0].title)
        self.assertIn('Drama', rows[1].meta['genre'])
        empty = self.api.get_movies('all', options=dict(filters, watched='1'))
        self.assertEqual(len(empty), 1)
        self.assertIn(addon.l.no_movies, empty[0].title)
        self.assertEqual(empty[0].link['page'], 'MovieOptions')
        self.assertEqual(len(self.api.get_movies('all', options={})), len(bad) + 3)
        self.assertEqual(self.paths(), ['/v2/movies/'])

    def test_sort_modes_and_default_order(self):
        data = [dict(id=2, title='Z', year=2024, imdb_rating='7', kinopoisk_rating=9),
                dict(id=3, title='A', year=2019, imdb_rating=8.5, kinopoisk_rating='7,5'),
                dict(id=1, title='B', year={}, imdb_rating='nan', kinopoisk_rating=-1)]
        self.responses.extend([data, data])
        for kind, sort, expected in [('popular', '', '231'), ('latest', '', '321'),
                                     ('all', 'title', '312'), ('popular', 'year', '231'),
                                     ('latest', 'imdb_rating', '321'), ('all', 'kinopoisk_rating', '231')]:
            rows = self.api.get_movies(kind, options={'sort': sort} if sort else {})
            self.assertEqual(''.join(r.link['mid'] for r in rows[1:]), expected)
        self.assertEqual(len(self.requests), 2)

    def test_movie_navigation_large_filtered_catalog_round_trip(self):
        self.responses.append([dict(id=i, title='Мир + 1', year=2000 + i % 25, watched=i % 2)
                               for i in range(1, 10001)])
        options = dict(query='мир + 1', watched='1', sort='year')
        parts = addon.KodiUrl(dict(self.api.movies_menu()[-1].link, options=addon.catalog.encode(options)))
        rows = self.api.process(parts)
        self.assertEqual(len(rows), 102)
        self.assertEqual(rows[1].meta['year'], 2024)
        for link in (rows[-1].link, rows[1].link):
            query = '?' + parts.uri(link).split('?', 1)[1]
            with patch.object(sys, 'argv', ['plugin://test', '1', query]):
                restored = addon.KodiUrl.init()
            self.assertEqual(addon.catalog.decode(restored.options), options)
            if restored.page == 'MovieList':
                page = addon.SoapApi().process(restored)
                self.assertEqual(page[1].meta['year'], 2024)
                self.assertTrue(all(r.is_watched for r in page if not r.is_folder))
                self.assertFalse({r.link['mid'] for r in rows[1:-1]} & {r.link['mid'] for r in page[1:-1]})
        self.assertEqual(self.paths(), ['/v2/movies/'])

    def test_keyboard_dialog_and_movie_art(self):
        self.responses.append([dict(MOVIE, covers={'small': 'poster'}, description='plot',
                                    imdb_rating='7.2', kinopoisk_rating=8, runtime='2ч 10м')])
        parts = addon.KodiUrl(self.api.movies_menu()[-1].link)
        rows = self.api.process(parts)
        item = addon.xbmcgui.ListItem.return_value
        item.reset_mock()
        addon.kodi_draw_list(parts, rows)
        addon.xbmcplugin.setContent.assert_called_once_with(1, 'movies')
        item.setArt.assert_any_call({'poster': 'poster'})
        item.setRating.assert_any_call('imdb', 7.2, 0, True)
        item.setRating.assert_any_call('kinopoisk', 8, 0, False)
        self.assertEqual(rows[1].meta['duration'], 7800)
        self.assertEqual(rows[1].meta['plot'], 'plot')
        with patch.object(addon.xbmcgui.Dialog.return_value, 'select', side_effect=[1, 8, 0, -1, 11]):
            keyboard = addon.xbmc.Keyboard.return_value
            keyboard.isConfirmed.return_value = True
            keyboard.getText.return_value = 'Фильм'
            opts = addon.catalog.edit([], {})
            self.assertEqual(opts, {'query': 'Фильм', '4k': '1'})
            self.assertEqual(addon.catalog.edit([], opts), opts)
            self.assertEqual(addon.catalog.edit([], opts), {})
        self.assertEqual(self.paths(), ['/v2/movies/'])

    def test_family_formats_and_selection(self):
        raw = family('007')
        raw['family'].extend([None, {}, {'name': 'junk', 'fid': '1/2'}, {'fid': 7, 'name': 'dup'}])
        self.assertEqual(addon.parse_family(raw), ({'7': 'Alice', '8': 'Bob'}, '7'))
        self.assertEqual(addon.parse_family(family(None))[1], '0')
        for bad in ({}, {'family': []}, {'family': {}, 'selected': None}, family(9),
                    family(True), family([7]), family(0), dict(family(None), ok=0)):
            with self.subTest(data=bad), self.assertRaises(addon.ProfileError):
                addon.parse_family(bad)

    @patch.object(addon.l, 'current_profile', 'Profile · {0}')
    def test_family_switch_unset_and_session_reuse(self):
        self.responses.extend([family(None), OK, family(7), {'ok': '1'}, family(None)])
        self.api.family.bind()
        base = self.api.client.cache.path
        self.assertIn(addon.l.no_profile, self.api.main()[-1].title)
        with patch.object(Player, 'isPlaying', return_value=False, create=True):
            with patch.object(addon.xbmcgui.Dialog.return_value, 'select', return_value=1) as choose:
                self.api.family.choose()
            self.assertEqual(choose.call_args.kwargs['preselect'], 0)
            again = addon.SoapApi()
            again.family.bind()
            self.assertEqual(again.family.state['fid'], '7')
            self.assertIn('Alice', again.main()[-1].title)
            self.assertNotEqual(base, again.client.cache.path)
            again.family.switch('7')
            again.family.switch('0')
            self.assertEqual(again.client.cache.path, base)
        self.assertEqual(self.paths(), ['/v2/family/', '/v2/family/set/7/', '/v2/family/',
                                        '/v2/family/unset', '/v2/family/'])
        self.assertEqual([r.data for r in self.requests], [None, b'fid=7', None, b'', None])
        for req in self.requests:
            self.assertEqual(req.get_header('X-api-token'), LOGIN['token'])
        self.assertEqual(self.cache.get('session')['token'], LOGIN['token'])

    def test_family_unsupported_and_empty_accounts(self):
        for status in (404, 405, 200):
            self.credentials['username'] = 'ordinary' + str(status)
            self.responses.extend([LOGIN, response({'family': [], 'selected': None}, status), [MOVIE], OK])
            self.requests.clear()
            api = addon.SoapApi()
            api.family.bind()
            self.assertEqual(api.family.state['supported'], status == 200)
            self.assertEqual(len(api.get_movies('all')), 1)
            again = addon.SoapApi()
            again.family.bind()
            self.assertTrue(again.movie_action(42, 'like'))
            self.assertEqual(len(again.get_movies('favorite')), 1)
            self.assertEqual(self.paths(), ['/v2/auth/', '/v2/family/', '/v2/movies/', '/v2/movies/like/42/'])

    def test_family_network_failure_is_not_no_profile(self):
        self.responses.append(TimeoutError())
        with self.assertRaises(addon.ProfileError):
            self.api.family.bind()
        self.assertIsNone(self.cache.get('family'))
        self.assertIsNone(self.api.family.state)
        self.now += 16
        self.responses.extend([family(7), response({}, 404)])
        self.api.family.bind()
        with self.assertRaises(addon.ProfileError):
            self.api.family.bind(refresh=True)
        self.assertEqual(self.cache.get('family')['fid'], '7')
        self.assertFalse(self.api.save_movie_position(42, 88))
        self.assertEqual(self.paths(), ['/v2/family/'] * 3)

    def test_family_rejected_unconfirmed_and_lost_switch(self):
        self.responses.append(family(7))
        self.api.family.bind()
        previous = self.api.family.state
        path = self.api.client.cache.path
        with patch.object(Player, 'isPlaying', return_value=False, create=True):
            for replies in ([{'ok': 0}], [response({}, 403)], [OK, family(7)],
                            [OK, {'family': []}], [OK, TimeoutError()]):
                self.responses.extend(replies)
                with self.assertRaises(addon.SoapException):
                    self.api.family.switch('8')
                self.assertEqual(self.api.client.cache.path, path)
                self.assertEqual(self.cache.get('family'), previous)
                self.assertFalse(self.api.movie_action(42, 'watch'))
                self.assertEqual(self.responses, [])
                self.now += 16
                self.responses.append(family(7))
                self.api.family.bind()
                previous = self.api.family.state
        self.assertNotIn('/v2/movies/watch/42/', self.paths())

    def test_family_account_catalog_status_and_position_isolation(self):
        self.cache.set('pos_movie_42', 901)
        self.cache.set('/movies/', {'at': self.now, 'data': []})
        self.responses.extend([family(7), [MOVIE], family(7), OK, family(7), OK, family(7), [],
                               OK, family(8), [MOVIE], OK, family(7)])
        self.api.family.bind()
        first = self.api.client.cache
        self.assertIsNone(first.get('pos_movie_42'))
        self.assertEqual(len(self.api.get_movies('all')), 1)
        self.assertTrue(self.api.movie_action(42, 'like'))
        self.assertTrue(self.api.movie_action(42, 'watch'))
        self.api.get_list('my')
        first.set('pos_movie_42', 123)
        first.set('pos_3', 456)
        with patch.object(Player, 'isPlaying', return_value=False, create=True):
            self.api.family.switch('8')
            other = self.api.client.cache
            for key in ('pos_movie_42', 'pos_3', '/movies/', '/soap/my/', 'movie_changes'):
                self.assertIsNone(other.get(key))
            self.assertFalse(self.api.get_movies('all')[0].is_watched)
            self.assertEqual(self.api.get_movies('favorite'), [])
            self.api.family.switch('7')
        self.assertTrue(self.api.get_movies('favorite')[0].is_watched)
        self.assertEqual(self.api.client.cache.get('pos_3'), 456)
        self.credentials['username'] = 'Another'
        self.responses.extend([LOGIN, family(7)])
        account = addon.SoapApi()
        account.family.bind()
        for key in ('pos_movie_42', 'pos_3', '/movies/', '/soap/my/', 'movie_changes'):
            self.assertIsNone(account.client.cache.get(key))
        self.assertFalse(self.api.save_movie_position(42, 221))

    def test_family_rejects_stale_player_and_context_after_switch(self):
        self.responses.extend([family(7), dict(MOVIE, stream_url='https://example.invalid/movie'),
                               OK, family(8)])
        self.api.family.bind()
        scope = self.api.family.state['scope']
        with patch.object(addon.SoapVideo, 'play', autospec=True) as play:
            self.assertTrue(self.api.play_movie(42))
        video = play.call_args.args[0]
        other = addon.SoapApi()
        other.family.bind()
        with patch.object(Player, 'isPlaying', return_value=True, create=True):
            with self.assertRaises(addon.ProfileError):
                other.family.switch('8')
        with patch.object(Player, 'isPlaying', return_value=False, create=True):
            other.family.switch('8')
        video.save(123)
        self.assertFalse(video.cb_watched())
        self.assertEqual(video.get_pos(), 123)
        self.assertIsNone(other.client.cache.get('pos_movie_42'))
        with self.assertRaises(addon.ProfileError):
            other.prepare_profile(None, scope)
        self.assertEqual(self.paths(), ['/v2/family/', '/v2/movies/description/42/',
                                        '/v2/family/set/8/', '/v2/family/'])

    def test_family_server_drift_blocks_post_and_reconciles(self):
        self.responses.extend([family(7), family(8), family(8)])
        self.api.family.bind()
        self.assertFalse(self.api.save_movie_position(42, 101))
        self.assertFalse(self.api.movie_action(42, 'watch'))
        self.assertEqual(self.cache.get('family')['fid'], '7')
        new = addon.SoapApi()
        new.family.bind()
        self.assertEqual(new.family.state['fid'], '8')
        self.assertEqual(self.paths(), ['/v2/family/'] * 3)

    def test_clearcache_does_not_replace_a_held_lock(self):
        second = addon.SoapCache('Bob')
        second.set('pos_3', 300)
        with self.cache.lock():
            with patch.object(sys, 'argv', ['plugin://test/', 'clearcache']), patch.object(addon, 'message_error') as error:
                addon.addon_main()
            with self.assertRaises(addon.SoapException), addon.SoapCache('Alice').lock():
                self.fail('second lock acquired while original lock is held')
            error.assert_called_once()
            self.assertEqual(self.cache.get('session')['token'], LOGIN['token'])
            self.assertEqual(second.get('pos_3'), 300)
        with patch.object(sys, 'argv', ['plugin://test/', 'clearcache']):
            addon.addon_main()
        self.assertIsNone(self.cache.get('session'))
        self.assertIsNone(second.get('pos_3'))
        with addon.SoapCache('Alice').lock():
            with self.assertRaises(addon.SoapException), self.cache.lock():
                self.fail('old and new cache handles must share a lock')

    def test_family_guards_concurrent_operations(self):
        self.responses.append(family(7))
        self.api.family.bind()
        with self.cache.lock():
            self.assertFalse(self.api.save_movie_position(42, 120))
            with self.assertRaises(addon.SoapException):
                self.api.family.switch('8')
        self.assertEqual(self.paths(), ['/v2/family/'])

    def test_family_cached_navigation_and_scoped_actions(self):
        self.responses.extend([family(7), [dict(MOVIE, id=i) for i in range(1, 202)]])
        parts = addon.KodiUrl(self.api.movies_menu()[-1].link)
        self.api.prepare_profile(parts, None)
        rows = self.api.process(parts)
        scope = parts.scope
        _, path, item, _ = rows[1].item(parts)
        self.assertIn('scope=' + scope, path)
        self.assertIn(scope, item.addContextMenuItems.call_args.args[0][0][1])
        for offset in ('0', '100', '200'):
            again = addon.SoapApi()
            parts.offset = offset
            parts.options = addon.catalog.encode({'query': 'фильм', 'sort': 'title'})
            again.prepare_profile(parts, scope)
            self.assertTrue(again.process(parts)[1:])
        self.assertEqual(self.paths(), ['/v2/family/', '/v2/movies/'])

    def open_folder(self, url=''):
        addon.xbmcplugin.addDirectoryItem.reset_mock()
        with patch.object(sys, 'argv', ['plugin://test/', '1', '?' + url.partition('?')[2]]):
            addon.addon_main()
        return [call.args[1] for call in addon.xbmcplugin.addDirectoryItem.call_args_list]

    def movie_script(self, scope):
        with patch.object(sys, 'argv', ['plugin://test/', 'movie_like', '42', scope]):
            addon.addon_main()

    MOVIES = '?page=MovieList&param=all&options=%7B%7D'
    EMPTY = {'family': [], 'selected': None}

    def test_entry_default_mode_never_calls_family(self):
        option = ET.parse('resources/settings.xml').find(".//setting[@id='family_profiles']")
        self.assertEqual(option.get('default'), 'false')
        self.credentials['family_profiles'] = option.get('default')
        self.cache.rm('session')
        self.responses.extend([LOGIN, [MOVIE], OK, []])
        root = self.open_folder()
        self.assertTrue(root)
        self.assertFalse(any('page=Family' in url for url in root))
        self.assertEqual(len(self.open_folder(self.MOVIES)), 2)
        ordinary = self.cache.get('family')
        self.movie_script(ordinary['scope'])
        self.assertEqual(len(self.open_folder(self.MOVIES.replace('all', 'favorite'))), 2)
        self.open_folder('?page=All')
        self.assertEqual(self.paths(), ['/v2/auth/', '/v2/movies/', '/v2/movies/like/42/', '/v2/soap/'])
        self.credentials['family_profiles'] = 'true'
        self.responses.extend([self.EMPTY, [MOVIE]])
        self.assertEqual(len(self.open_folder(self.MOVIES)), 2)
        self.assertNotEqual(self.cache.get('family')['scope'], ordinary['scope'])
        self.assertEqual(len(self.open_folder(self.MOVIES.replace('all', 'favorite'))), 1)
        self.movie_script(ordinary['scope'])
        self.assertEqual(self.paths()[4:], ['/v2/family/', '/v2/movies/'])

    def test_entry_incompatible_family_does_not_prevent_explicit_opt_out(self):
        for i, invalid in enumerate((response({}, 403), b'not JSON', {'family': []},
                                     {'family': [{}], 'selected': None}, TimeoutError())):
            with self.subTest(case=i):
                self.credentials.update(username='ordinary' + str(i), family_profiles='true')
                self.requests.clear()
                self.responses.extend([LOGIN, invalid, [MOVIE]])
                self.assertEqual(self.open_folder(self.MOVIES), [])
                self.assertIsNone(addon.SoapCache(self.credentials['username']).get('family'))
                self.credentials['family_profiles'] = 'false'
                self.now += 16
                self.assertEqual(len(self.open_folder(self.MOVIES)), 2)
                self.assertEqual(self.paths(), ['/v2/auth/', '/v2/family/', '/v2/movies/'])

    def test_entry_enabling_profiles_stops_ordinary_player_before_discovery(self):
        self.credentials['family_profiles'] = 'false'
        self.responses.append(dict(MOVIE, stream_url='https://example.invalid/movie'))
        with patch.object(addon.SoapVideo, 'play', autospec=True) as play:
            self.open_folder('?page=PlayMovie&mid=42')
        video = play.call_args.args[0]
        self.credentials['family_profiles'] = 'true'
        video.save(123)
        self.assertEqual(video.get_pos(), 123)
        self.responses.append(family(7))
        self.assertTrue(self.open_folder())
        self.assertFalse(video.cb_watched())
        self.assertIsNone(addon.SoapCache('Alice', '7').get('pos_movie_42'))
        self.assertEqual(self.paths(), ['/v2/movies/description/42/', '/v2/family/'])

    def test_entry_setting_cannot_bypass_known_family(self):
        self.responses.extend([family(7), [MOVIE], {'logged': 1}, response({}, 403)])
        self.assertEqual(len(self.open_folder(self.MOVIES)), 2)
        previous = self.cache.get('family')
        self.credentials['family_profiles'] = 'false'
        self.now += 601
        self.assertEqual(self.open_folder(self.MOVIES), [])
        self.assertEqual(self.cache.get('family'), previous)
        self.assertEqual(self.paths(), ['/v2/family/', '/v2/movies/', '/v2/auth/check/', '/v2/family/'])

    def test_entry_timeout_after_auth_keeps_cache_read_only_until_recovery(self):
        self.responses.extend([self.EMPTY, [MOVIE], {'logged': 1}, TimeoutError()])
        rows = self.open_folder(self.MOVIES)
        self.assertEqual(len(rows), 2)
        previous = self.cache.get('family')
        self.now += 601
        self.assertEqual(self.open_folder(self.MOVIES), rows)
        self.assertEqual(self.cache.get('family'), previous)
        self.movie_script(previous['scope'])
        self.assertEqual(self.open_folder(self.MOVIES), rows)
        self.assertEqual(self.paths(), ['/v2/family/', '/v2/movies/', '/v2/auth/check/', '/v2/family/'])
        self.now += 16
        self.responses.extend([self.EMPTY, OK])
        self.movie_script(previous['scope'])
        self.assertEqual(self.paths()[4:], ['/v2/family/', '/v2/movies/like/42/'])

    def test_entry_named_profile_cache_survives_temporary_refresh_only_in_same_session(self):
        self.responses.extend([family(7), [MOVIE], {'logged': 1}, response({}, 503)])
        rows = self.open_folder(self.MOVIES)
        self.assertEqual(len(rows), 2)
        self.now += 601
        self.assertEqual(self.open_folder(self.MOVIES), rows)
        self.now += 16
        self.cache.rm('session')
        self.responses.extend([LOGIN, TimeoutError()])
        self.assertEqual(self.open_folder(self.MOVIES), [])
        self.assertEqual(self.paths()[-2:], ['/v2/auth/', '/v2/family/'])

    def test_entry_pending_switch_disallows_cached_navigation_and_writes(self):
        self.responses.extend([family(7), [MOVIE], family(7), TimeoutError()])
        self.assertEqual(len(self.open_folder(self.MOVIES)), 2)
        switch = next(url for url in self.open_folder() if 'page=Family' in url)
        previous = self.cache.get('family')
        with patch.object(Player, 'isPlaying', return_value=False, create=True), patch.object(
                addon.xbmcgui.Dialog.return_value, 'select', return_value=2):
            self.open_folder(switch)
        self.credentials['family_profiles'] = 'false'
        self.now += 16
        self.responses.append(TimeoutError())
        self.assertEqual(self.open_folder(self.MOVIES), [])
        self.movie_script(previous['scope'])
        self.assertEqual(self.cache.get('family'), previous)
        self.assertEqual(self.paths(), ['/v2/family/', '/v2/movies/', '/v2/family/',
                                        '/v2/family/set/8/', '/v2/family/'])
        self.now += 16
        self.responses.append(family(8))
        self.movie_script(previous['scope'])
        self.assertEqual(self.cache.get('family')['fid'], '8')
        self.assertEqual(self.paths()[5:], ['/v2/family/'])

    def test_entry_player_rechecks_empty_family_at_ttl_without_navigation(self):
        self.responses.extend([self.EMPTY, dict(MOVIE, stream_url='https://example.invalid/movie'),
                               OK, self.EMPTY, OK, OK, family(7)])
        with patch.object(addon.SoapVideo, 'play', autospec=True) as play:
            self.open_folder('?page=PlayMovie&mid=42')
        video = play.call_args.args[0]
        self.now += 599
        video.save(599)
        self.now += 1
        video.save(600)
        self.now += 120
        video.save(720)
        self.now += 481
        video.save(1201)
        self.assertEqual(video.get_pos(), 1201)
        self.assertFalse(video.cb_watched())
        save = '/v2/movies/savets/42/'
        self.assertEqual(self.paths(), ['/v2/family/', '/v2/movies/description/42/', save,
                                        '/v2/family/', save, save, '/v2/family/'])

    def test_entry_player_timeout_on_empty_family_refresh_blocks_writes(self):
        self.responses.extend([self.EMPTY, dict(MOVIE, stream_url='https://example.invalid/movie'),
                               TimeoutError()])
        with patch.object(addon.SoapVideo, 'play', autospec=True) as play:
            self.open_folder('?page=PlayMovie&mid=42')
        video = play.call_args.args[0]
        self.now += 601
        video.save(601)
        self.assertEqual(video.get_pos(), 601)
        self.assertFalse(video.cb_watched())
        self.assertEqual(self.paths(), ['/v2/family/', '/v2/movies/description/42/', '/v2/family/'])

    def test_kodi_entry_routes_catalog_editor_and_stale_script(self):
        self.responses.extend([family(7), family(7), [MOVIE], family(7), OK, family(7), OK, family(8)])
        root = self.open_folder('')
        scope = self.cache.get('family')['scope']
        sections = self.open_folder(next(url for url in root if 'page=Movies' in url))
        all_movies = next(url for url in sections if 'param=all' in url)
        editor, movie = self.open_folder(all_movies)
        self.assertIn('scope=' + scope, movie)
        with patch.object(addon.catalog, 'edit', return_value={'query': 'Мир + 1'}):
            self.open_folder(editor)
        update = addon.xbmc.executebuiltin.call_args.args[0]
        self.assertTrue(update.startswith('Container.Update('))
        filtered = self.open_folder(update[len('Container.Update('):-len(',replace)')])
        self.assertEqual(len(filtered), 1)
        self.assertIn('page=MovieOptions', filtered[0])
        self.assertEqual(self.paths(), ['/v2/family/', '/v2/family/', '/v2/movies/'])
        with patch.object(sys, 'argv', ['plugin://test/', 'movie_like', '42', scope]):
            addon.addon_main()
        self.assertEqual(self.paths()[-1], '/v2/movies/like/42/')
        with patch.object(Player, 'isPlaying', return_value=False, create=True), patch.object(
                addon.xbmcgui.Dialog.return_value, 'select', return_value=2):
            self.open_folder(next(url for url in root if 'page=Family' in url))
        self.assertEqual(self.cache.get('family')['fid'], '8')
        count = len(self.requests)
        with patch.object(sys, 'argv', ['plugin://test/', 'movie_watch', '42', scope]):
            addon.addon_main()
        self.open_folder(movie)
        self.assertEqual(len(self.requests), count)
        addon.xbmcplugin.setResolvedUrl.assert_called_once()
        self.assertFalse(addon.xbmcplugin.setResolvedUrl.call_args.args[1])

    def test_family_relogin_with_reused_token_and_offline_ordinary_cache(self):
        self.responses.extend([family(7), LOGIN, dict(family(None), family=[]), [MOVIE], TimeoutError()])
        self.api.family.bind()
        self.cache.rm('session')
        again = addon.SoapApi()
        again.family.bind()
        self.assertEqual(again.family.state['fid'], '0')
        self.assertEqual(len(again.get_movies('all')), 1)
        self.now += 3601
        offline = addon.SoapApi()
        offline.family.bind()
        self.assertEqual(len(offline.get_movies('all')), 1)
        self.assertFalse(offline.movie_action(42, 'like'))
        self.assertEqual(self.paths(), ['/v2/family/', '/v2/auth/', '/v2/family/',
                                        '/v2/movies/', '/v2/auth/check/'])

    def test_family_new_login_invalidates_old_player_even_with_same_token_and_fid(self):
        self.responses.extend([family(7), LOGIN, family(7)])
        self.api.family.bind()
        scope = self.api.family.state['scope']
        self.cache.rm('session')
        again = addon.SoapApi()
        again.family.bind()
        self.assertNotEqual(again.family.state['scope'], scope)
        self.assertFalse(self.api.save_movie_position(42, 84))
        self.assertEqual(self.paths(), ['/v2/family/', '/v2/auth/', '/v2/family/'])

    def test_family_player_uses_refreshed_profile_list_before_writing(self):
        self.responses.extend([{'family': [], 'selected': None}, family(None), family(7)])
        self.api.family.bind()
        again = addon.SoapApi()
        again.family.bind(refresh=True)
        self.assertFalse(self.api.save_movie_position(42, 85))
        self.assertEqual(self.paths(), ['/v2/family/'] * 3)

    def test_family_rechecks_after_session_replacement(self):
        self.responses.extend([family(7), dict(LOGIN, token='replacement'), family(None)])
        self.api.family.bind()
        old = self.api.client.cache
        old.set('pos_movie_42', 123)
        self.cache.rm('session')
        again = addon.SoapApi()
        again.family.bind()
        self.assertEqual(again.family.state['fid'], '0')
        self.assertIsNone(again.client.cache.get('pos_movie_42'))
        self.assertFalse(self.api.movie_action(42, 'watch'))
        self.assertEqual(self.paths(), ['/v2/family/', '/v2/auth/', '/v2/family/'])

    def test_account_switch_isolates_cookie_session_catalog_and_position(self):
        self.cache.set('pos_movie_42', 83)
        self.responses.extend([[MOVIE], response(dict(LOGIN, token='other'),
                                                 **{'Set-Cookie': 'sid=private-cookie; Path=/; Secure'}), [], []])
        self.api.get_movies('all')
        self.credentials['username'] = 'Bob'
        other = addon.SoapApi()
        self.assertIsNone(other.client.cache.get('pos_movie_42'))
        self.assertEqual(addon.SoapApi().get_movies('all'), [])
        self.assertEqual(self.requests[-1].get_header('Cookie'), 'sid=private-cookie')
        self.assertEqual(self.requests[-1].get_header('X-api-token'), 'other')
        self.credentials['username'] = 'Alice'
        original = addon.SoapApi()
        self.assertEqual(len(original.get_movies('all')), 1)
        original.get_movies('popular')
        self.assertIsNone(self.requests[-1].get_header('Cookie'))
        self.assertEqual(self.requests[-1].get_header('X-api-token'), 'private-token')

    def test_invalid_session_checks_once_and_does_not_repeat_post(self):
        self.now += 601
        self.responses.extend([{'loged': 0}, LOGIN, response({}, 401)])
        self.assertFalse(addon.SoapApi().movie_action(42, 'watch'))
        self.assertEqual(self.paths(), ['/v2/auth/check/', '/v2/auth/', '/v2/movies/watch/42/'])
        self.assertIsNone(self.cache.get('session'))

    def test_movie_401_keeps_progress_without_more_requests_or_login(self):
        self.responses.extend([dict(MOVIE, stream_url='https://example.invalid/movie'), response({}, 401)])
        with patch.object(addon.SoapVideo, 'play', autospec=True) as play:
            self.assertTrue(self.api.play_movie(42))
        video = play.call_args.args[0]
        self.now += 120
        video.tick(120)
        self.assertIsNone(self.api.client.token)
        self.assertFalse(self.api.is_auth)
        self.assertIsNone(self.cache.get('session'))
        self.assertEqual(self.cache.get(video.pos_key), 120)
        self.now += 120
        video.tick(240)
        video.save(250)
        video.save(275)
        self.assertFalse(video.cb_watched())
        self.assertEqual(video.get_pos(), 275)
        self.assertEqual(self.paths(), ['/v2/movies/description/42/', '/v2/movies/savets/42/'])
        self.responses.append(LOGIN)
        self.assertTrue(addon.SoapApi().is_auth)
        self.assertEqual(self.paths()[-1], '/v2/auth/')

    def test_late_401_does_not_remove_a_new_session(self):
        self.cache.rm('session')
        self.responses.extend([dict(LOGIN, token='new'), response({}, 401)])
        self.assertTrue(addon.SoapApi().is_auth)
        self.assertFalse(self.api.save_movie_position(42, 121))
        self.assertFalse(self.api.save_movie_position(42, 252))
        self.assertEqual(addon.SoapApi().client.token, 'new')
        self.assertEqual(self.paths(), ['/v2/auth/', '/v2/movies/savets/42/'])

    def test_episode_401_keeps_position_through_completion(self):
        episodes = Mock()
        episodes.get_episode.return_value = ({'sid': 7, 'eid': 3, 'ehash': 'test'}, 'poster')
        self.responses.extend([dict(OK, title='Episode', stream='https://example.invalid/episode',
                                    start_from=0), response({}, 401)])
        player = addon.SoapPlayer()
        player.play = Mock()
        addon.xbmc.Monitor.return_value.abortRequested.return_value = True
        with patch.object(addon, 'SoapPlayer', return_value=player), patch.object(addon.xbmc, 'sleep'):
            self.api.get_play(episodes, 1, 1, 3)
        player.watched_time, player.total_time = 30, 100
        player.onPlayBackPaused()
        player.watched_time = 95
        player.ontime_callback(95)
        player.onPlayBackEnded()
        self.assertEqual(self.cache.get('pos_3'), 95)
        self.assertEqual(self.paths(), ['/v2/play/episode/3/', '/v2/play/episode/3/savets/'])
        addon.xbmc.executebuiltin.assert_not_called()

    def test_operation_403_preserves_session_and_other_operations(self):
        self.responses.extend([response({}, 403), OK, [MOVIE]])
        self.assertFalse(self.api.movie_action(42, 'like'))
        self.assertIsNone(self.cache.get('movie_changes'))
        self.assertTrue(self.api.save_movie_position(42, 123))
        self.assertEqual(len(addon.SoapApi().get_movies('all')), 1)
        self.assertEqual(self.paths(), ['/v2/movies/like/42/', '/v2/movies/savets/42/', '/v2/movies/'])
        for request in self.requests:
            self.assertEqual(request.get_header('X-api-token'), LOGIN['token'])

    def test_movie_savets_403_stops_posts_but_keeps_local_progress(self):
        self.responses.extend([dict(MOVIE, stream_url='https://example.invalid/movie'), response({}, 403)])
        with patch.object(addon.SoapVideo, 'play', autospec=True) as play:
            self.assertTrue(self.api.play_movie(42))
        video = play.call_args.args[0]
        self.now += 120
        video.tick(120)
        self.now += 120
        video.tick(240)
        self.assertEqual(self.cache.get(video.pos_key), 240)
        video.save(250)
        video.save(275)
        self.assertEqual(video.get_pos(), 275)
        self.assertEqual(self.paths(), ['/v2/movies/description/42/', '/v2/movies/savets/42/'])
        self.assertTrue(self.api.is_auth)

        self.responses.extend([OK, OK, OK])
        self.assertTrue(self.api.movie_action(42, 'like'))
        self.assertTrue(self.api.save_movie_position(43, 125))
        self.assertTrue(addon.SoapApi().save_movie_position(42, 300))
        self.assertEqual(self.paths()[2:], ['/v2/movies/like/42/', '/v2/movies/savets/43/',
                                           '/v2/movies/savets/42/'])

    def test_episode_savets_403_stops_posts_on_pause_and_stop(self):
        self.responses.append(response({}, 403))
        video = addon.SoapVideo(42, 'https://example.invalid/episode', 0, MagicMock(), Mock(),
                                lambda pos: self.api.save_position(42, pos), self.cache)
        video.save(30)
        video.tick(45)
        video.save(60)
        self.assertEqual(self.cache.get(video.pos_key), 60)
        self.assertEqual(self.paths(), ['/v2/play/episode/42/savets/'])
        addon.xbmc.executebuiltin.assert_not_called()
        self.responses.append(OK)
        self.assertTrue(self.api.save_movie_position(42, 90))

    def test_episode_refresh_only_after_confirmed_save(self):
        self.responses.extend([{'ok': 0}, {}, [], OK])
        for pos in (10, 20, 30):
            self.assertFalse(self.api.save_position(3, pos))
            addon.xbmc.executebuiltin.assert_not_called()
        self.assertTrue(self.api.save_position(3, 40))
        addon.xbmc.executebuiltin.assert_called_once_with('Container.Refresh')

    def test_transient_save_failure_allows_later_checkpoint(self):
        self.responses.extend([response({}, 503), OK])
        self.assertFalse(self.api.save_movie_position(42, 120))
        self.now += 120
        self.assertTrue(self.api.save_movie_position(42, 240))
        self.assertEqual(self.paths(), ['/v2/movies/savets/42/'] * 2)

    def test_session_check_403_allows_one_clean_login(self):
        self.now += 601
        self.responses.extend([response({}, 403), dict(LOGIN, token='new')])
        self.assertTrue(addon.SoapApi().is_auth)
        self.assertEqual(self.paths(), ['/v2/auth/check/', '/v2/auth/'])
        self.assertIsNone(self.requests[-1].get_header('X-api-token'))
        self.assertEqual(self.cache.get('session')['token'], 'new')

    def test_login_rejections_throttle_only_that_account_across_runs(self):
        for status in (200, 401, 403):
            with self.subTest(status=status):
                self.credentials['username'] = 'rejected-{}'.format(status)
                self.requests.clear()
                self.responses.extend([response({'ok': 0}, status), LOGIN])
                self.assertFalse(addon.SoapApi().is_auth)
                self.assertFalse(addon.SoapApi().is_auth)
                self.now += 59
                self.assertFalse(addon.SoapApi().is_auth)
                self.assertEqual(self.paths(), ['/v2/auth/'])
                self.now += 1
                self.assertTrue(addon.SoapApi().is_auth)
                self.assertEqual(self.paths(), ['/v2/auth/', '/v2/auth/'])
        self.assertNotIn('private-password', str(addon.xbmc.log.call_args_list))

    def test_rejected_login_does_not_delay_a_different_account(self):
        self.cache.rm('session')
        self.responses.extend([response({}, 403), LOGIN])
        self.assertFalse(addon.SoapApi().is_auth)
        self.credentials['username'] = 'Bob'
        self.assertTrue(addon.SoapApi().is_auth)
        self.credentials['username'] = 'Alice'
        self.assertFalse(addon.SoapApi().is_auth)
        self.assertEqual(self.paths(), ['/v2/auth/', '/v2/auth/'])

    def test_429_persists_seconds_date_and_default(self):
        for header, seconds in [('35', 35), ('bad', 60), (None, 60),
                                (email.utils.formatdate(self.now + 200, usegmt=True), 45)]:
            headers = {'Retry-After': header} if header else {}
            self.responses.append(response({}, 429, **headers))
            self.assertFalse(self.api.save_movie_position(1, 22))
            before = len(self.requests)
            self.now += seconds - 1
            self.assertFalse(addon.SoapApi().movie_action(1, 'like'))
            self.assertEqual(len(self.requests), before)
            self.now += 1
        self.responses.append(OK)
        self.assertTrue(self.api.movie_action(1, 'like'))

    def test_diagnostics_gzip_and_timeout(self):
        self.responses.extend([response(gzip.compress(b'[]'), **{'Content-Encoding': 'gzip'}),
                               TimeoutError('https://stream/?private-signature')])
        self.api.get_movies('all')
        self.api.get_movies('all')
        self.api.get_movies('popular')
        self.assertEqual(self.requests[0].timeout, 15)
        log = str(addon.xbmc.log.call_args_list)
        for part in ('cache miss', 'cache hit', 'bytes', 'ms', 'TimeoutError'):
            self.assertIn(part, log)
        self.assertNotIn('private-', log)

    def test_series_lists_episodes_and_targeted_invalidation(self):
        show = dict(sid=7, title='Show', covers={'big': 'poster'}, watching=1, unwatched=0)
        episodes = {'episodes': [dict(season=1, episode=1, title_en='Episode',
                                      files=[dict(eid=3, quality=1, translate=1, hash='test')])]}
        self.responses.extend([[MOVIE], [show], episodes, OK, OK, [], response({}, 404)])
        self.api.get_movies('all')
        self.cache.set('pos_3', 10)
        self.assertTrue(self.api.get_serials('my')[0].is_watched)
        self.assertEqual(self.api.get_serials('my', {'unwatched': True}), [])
        rows = self.api.process(addon.KodiUrl({'page': 'Episodes', 'sid': '7'}))
        self.assertEqual(rows[0].link['eid'], 3)
        self.assertTrue(addon.run_action(self.api, 'watch', '7'))
        self.assertIsNotNone(self.cache.get('/episodes/7/'))
        self.assertTrue(addon.run_action(self.api, 'mark_watched', 'E7|1|1'))
        self.assertIsNone(self.cache.get('/episodes/7/'))
        self.assertEqual(self.cache.get('pos_3'), 10)
        self.assertEqual(len(self.api.get_movies('all')), 1)
        self.assertEqual(self.api.get_serials('my'), [])
        self.assertEqual(self.api.get_continue_episodes(), [])
        self.assertEqual(self.paths(), ['/v2/movies/', '/v2/soap/my/', '/v2/episodes/7/',
                                        '/v2/soap/watch/7/', '/v2/episodes/watch/7/1/1/',
                                        '/v2/soap/my/', '/v2/episodes/continue/'])

    def test_denied_auth_never_executes_an_action(self):
        self.now += 601
        self.responses.extend([response({}, 401), {'ok': 0}])
        with patch.object(sys, 'argv', ['plugin://test', 'mark_watched', 'A7']):
            addon.addon_main()
        self.assertEqual(self.paths(), ['/v2/auth/check/', '/v2/auth/'])
        addon.xbmc.executebuiltin.assert_not_called()
        self.assertIsNone(self.cache.get('session'))

    def test_movie_hls_limit_uses_optional_isa_only_for_explicit_preference(self):
        option = ET.parse('resources/settings.xml').find(".//setting[@id='movie_quality']")
        self.assertEqual(option.get('default'), '0')
        url = 'https://example.invalid/path/master.M3U8?sig=private-signature'
        for setting, version, expected in (('1', '20.2.0', '720p'), ('2', '21.5.0', '1080p'),
                                           ('1', '22.0.1', '720p')):
            self.credentials.update(movie_quality=setting, quality='4')
            api = addon.SoapApi()
            self.responses.append(dict(MOVIE, stream_url=url))
            isa = MagicMock()
            isa.getAddonInfo.return_value = version
            item = addon.xbmcgui.ListItem.return_value
            item.reset_mock()
            with patch.object(addon.xbmc, 'getCondVisibility', return_value=True), patch.object(
                    addon.xbmcaddon, 'Addon', return_value=isa), patch.object(addon.SoapVideo, 'play', autospec=True) as play:
                self.assertTrue(api.play_movie(42))
                self.assertEqual(play.call_args.args[0].url, url)
            props = dict(call.args for call in item.setProperty.call_args_list)
            self.assertEqual(props['inputstream'], 'inputstream.adaptive')
            self.assertEqual(props['inputstream.adaptive.chooser_resolution_max'], expected)
            self.assertEqual(props['inputstream.adaptive.stream_selection_type'], 'fixed-res')
            self.assertEqual(props.get('inputstream.adaptive.manifest_type'), 'hls' if version.startswith('20.') else None)
            item.setContentLookup.assert_called_once_with(False)
            item.setMimeType.assert_called_once_with('application/vnd.apple.mpegurl')
        self.assertEqual(self.paths(), ['/v2/movies/description/42/'] * 3)
        self.assertNotIn('private-signature', str(addon.xbmc.log.call_args_list))

    def test_movie_native_fallback_for_auto_missing_old_or_non_hls(self):
        hls = 'https://example.invalid/movie.m3u8'
        self.credentials['quality'] = '2'
        self.assertIsNone(addon.SoapConfig().movie_limit)
        for url, limit, enabled, version in (
                (hls, None, True, '21.0.0'), (hls, '720p', False, '21.0.0'),
                (hls, '720p', True, '19.9.9'), (hls, '1080p', True, '20.1.2'),
                (hls, '720p', True, ''), (hls + '|Cookie=private-cookie', '720p', True, '21.0.0'),
                ('https://example.invalid/movie.mp4?token=private-token.m3u8', '720p', True, '21.0.0')):
            item = MagicMock()
            isa = MagicMock()
            isa.getAddonInfo.return_value = version
            with patch.object(addon.xbmc, 'getCondVisibility', return_value=enabled), patch.object(
                    addon.xbmcaddon, 'Addon', return_value=isa):
                addon.configure_movie_stream(item, url, limit)
            item.setProperty.assert_not_called()
            item.setContentLookup.assert_not_called()
            item.setMimeType.assert_not_called()
        self.assertNotIn('private-', str(addon.xbmc.log.call_args_list))
        self.assertEqual(self.requests, [])

    def test_movie_startup_events_separate_player_av_and_first_time_without_secrets(self):
        player = addon.SoapPlayer()
        url = 'https://example.invalid/movie.m3u8?secret-token'
        player.isPlaying = Mock(return_value=True)
        player.getPlayingFile = Mock(return_value=url)
        player.getTime = Mock(return_value=1)
        player.getTotalTime = Mock(return_value=100)
        player.set_callback(Mock(), Mock(), Mock(), Mock())
        player.bind_movie(url, MagicMock())
        self.now += 1
        with patch.object(Player, 'onPlayBackStarted', create=True):
            player.onPlayBackStarted()
        self.now += 2
        player.onAVStarted()
        self.now += 1
        with patch.object(addon.xbmc, 'getInfoLabel', side_effect=['HEVC', '1080', 'secret-decoder']), patch.object(
                addon.xbmc, 'getCondVisibility', return_value=True):
            player.update_time()
            player.update_time()
        player.onPlayBackError()
        log = str(addon.xbmc.log.call_args_list)
        for stage in ('player-started 1000 ms', 'av-ready 3000 ms', 'player-error-event 4000 ms',
                      'first-position codec=hevc resolution=1080 decoder=hardware 4000 ms'):
            self.assertIn(stage, log)
        self.assertEqual(log.count('first-position'), 1)
        self.assertNotIn('secret', log)
        self.assertNotIn('example.invalid', log)
        player.watched_time = False
        with patch.object(addon.xbmc, 'getInfoLabel', return_value=url):
            player.update_time()
        self.assertNotIn('secret', str(addon.xbmc.log.call_args_list))

    def test_movie_monitor_timeout_does_not_stop_or_retry(self):
        video = self.video()
        player = addon.SoapPlayer()
        player.isPlaying = Mock(return_value=False)
        player.stop = Mock()
        addon.xbmc.Monitor.return_value.abortRequested.return_value = False

        def advance(ms):
            self.now += ms / 1000

        with patch.object(addon, 'SoapPlayer', return_value=player), patch.object(
                addon.xbmc, 'sleep', advance), patch.object(addon, 'message_error') as notify:
            video.play()
        notify.assert_called_once_with(addon.l.movie_monitor_timeout)
        addon.xbmcplugin.setResolvedUrl.assert_called_once_with(1, True, video.li)
        player.stop.assert_not_called()
        log = str(addon.xbmc.log.call_args_list)
        self.assertIn('handoff 0 ms', log)
        self.assertIn('monitor-timeout 30000 ms', log)
        self.assertNotIn('first-position', log)
        self.assertEqual(self.paths(), [])


    def test_movie_description_resume_cancel_and_rewatch(self):
        detail = dict(MOVIE, stream_url='https://example.invalid/?private-signature',
                      watched=1, start_from='75', year='2020')
        self.responses.extend([detail, detail])
        addon.xbmcgui.Dialog.return_value.select.return_value = -1
        self.api.play_movie(42)
        self.assertFalse(addon.xbmcplugin.setResolvedUrl.call_args.args[1])
        addon.xbmcgui.Dialog.return_value.select.return_value = 1
        with patch.object(addon.SoapVideo, 'play', autospec=True) as play:
            self.api.play_movie(42)
        video = play.call_args.args[0]
        self.assertEqual(video.get_pos(), 0)
        self.assertEqual(video.li.setInfo.call_args.kwargs['infoLabels']['year'], 2020)
        video.cb_watched()
        self.assertEqual(self.paths(), ['/v2/movies/description/42/'] * 2)
        self.assertNotIn('private-signature', str(addon.xbmc.log.call_args_list))
        self.assertIsNone(self.cache.get('/movies/description/42/'))

    def test_movie_completion_saves_then_marks_once(self):
        self.responses.extend([[MOVIE], dict(MOVIE, stream_url='https://example.invalid/movie'), OK, OK])
        self.api.get_movies('all')
        player = addon.SoapPlayer()
        player.isPlaying = Mock(return_value=True)
        player.getPlayingFile = Mock(return_value='https://example.invalid/movie')
        player.getTime = Mock(return_value=90)
        player.getTotalTime = Mock(return_value=100)
        addon.xbmc.Monitor.return_value.abortRequested.return_value = False

        def end(ms):
            player.onPlayBackEnded()
            player.onPlayBackStopped()

        with patch.object(addon, 'SoapPlayer', return_value=player), patch.object(addon.xbmc, 'sleep', end):
            self.assertTrue(self.api.play_movie(42))
        self.assertEqual(self.paths(), ['/v2/movies/', '/v2/movies/description/42/',
                                        '/v2/movies/savets/42/', '/v2/movies/watch/42/'])
        self.assertEqual(self.requests[2].data, b'time=90')
        self.assertTrue(self.api.get_movies('all')[0].is_watched)
        self.assertIsNone(self.cache.get('pos_movie_42'))

    def test_unrelated_stream_never_starts_monitor(self):
        video = self.video()
        player = addon.SoapPlayer()
        player.isPlaying = Mock(return_value=True)
        player.getPlayingFile = Mock(return_value=video.url + '2')
        player.getTime = Mock(return_value=900)
        addon.xbmc.Monitor.return_value.abortRequested.return_value = False

        def advance(ms):
            self.now += ms / 1000

        with patch.object(addon, 'SoapPlayer', return_value=player), patch.object(addon.xbmc, 'sleep', advance):
            video.play()
        player.getTime.assert_not_called()
        self.saved.assert_not_called()
        self.watched.assert_not_called()

    def test_empty_episodes_and_continue_are_not_retried(self):
        self.responses.extend([response({}, 404), [], []])
        self.assertEqual(self.api.process(addon.KodiUrl({'page': 'Episodes', 'sid': '7'})), [])
        self.assertEqual(self.api.get_continue_episodes(), [])
        self.assertEqual(self.api.get_continue_episodes(), [])
        self.assertEqual(self.paths(), ['/v2/episodes/7/', '/v2/episodes/continue/', '/v2/episodes/continue/'])

    def video(self, movie=True):
        self.watched = Mock(return_value=True)
        self.saved = Mock(return_value=True)
        return addon.SoapVideo('movie_42' if movie else 42, 'https://example.invalid/video', 300,
                               MagicMock(), self.watched, self.saved, self.cache, movie=movie)

    def test_periodic_pause_failure_rewind_and_resume(self):
        video = self.video()
        for i in range(1, 600):
            self.now += 1
            video.tick(i)
        video.save(599.5)
        video.save(599.8)
        self.assertEqual([c.args[0] for c in self.saved.call_args_list], [120, 240, 360, 480, 599])
        self.assertEqual(video.get_pos(), 300)
        self.saved.return_value = False
        video.save(32)
        self.assertEqual(video.get_pos(), 32)
        self.saved.return_value = True
        self.now += 120
        video.tick(32)
        self.assertIsNone(self.cache.get(video.pos_key))

    def test_movie_monitor_handles_pause_switch_and_double_stop(self):
        video = self.video()
        player = addon.SoapPlayer()
        player.isPlaying = Mock(return_value=True)
        player.getPlayingItem = Mock(side_effect=RuntimeError())
        player.getPlayingFile = Mock(return_value=video.url)
        player.getTime = Mock(return_value=89)
        player.getTotalTime = Mock(return_value=100)
        addon.xbmc.Monitor.return_value.abortRequested.return_value = False

        def switch(ms):
            player.getTime.return_value = 90
            player.onPlayBackPaused()
            player.getPlayingFile.return_value = video.url + '2'
            player.getTime.return_value = 999

        with patch.object(addon, 'SoapPlayer', return_value=player), patch.object(addon.xbmc, 'sleep', switch):
            video.play()
        player._finalize()
        self.saved.assert_called_once_with(90)
        self.watched.assert_called_once_with()

    def test_movie_end_without_callback_and_with_marker(self):
        video = self.video()
        player = addon.SoapPlayer()
        player.isPlaying = Mock(return_value=True)
        player.getPlayingItem = Mock(return_value=video.li)
        video.li.getProperty.side_effect = lambda key: player.play_id
        player.getTime = Mock(return_value=49.3)
        player.getTotalTime = Mock(return_value=100)
        addon.xbmc.Monitor.return_value.abortRequested.return_value = False
        with patch.object(addon, 'SoapPlayer', return_value=player), patch.object(
                addon.xbmc, 'sleep', lambda ms: setattr(player.isPlaying, 'return_value', False)):
            video.play()
        player.onPlayBackEnded()
        player.onPlayBackStopped()
        self.saved.assert_called_once_with(49)
        self.watched.assert_not_called()

    def test_series_threshold_and_no_periodic_post(self):
        video = self.video(movie=False)
        self.now += 300
        video.tick(330)
        self.saved.assert_not_called()
        self.assertEqual(video.get_pos(), 330)
        player = addon.SoapPlayer()
        player.set_callback(Mock(), self.watched, video.save, video.tick)
        player.watched_time, player.total_time = 90, 100
        player._finalize()
        self.saved.assert_called_once_with(90)
        self.watched.assert_not_called()
        player.watched_time = 91
        player._finalize()
        self.watched.assert_called_once_with()


class Resources(unittest.TestCase):
    def test_xml_and_strings(self):
        ET.parse('addon.xml')
        ET.parse('resources/settings.xml')
        names = set(re.findall(r'\bl\.(\w+)', Path('addon.py').read_text() + Path('resources/lib/catalog.py').read_text()))
        self.assertFalse(names - vars(addon.l).keys())
        ids = set(re.findall(r'loc_str\((\d+)\)', Path('resources/lib/localization.py').read_text()))
        ids.add(ET.parse('resources/settings.xml').find(".//setting[@id='family_profiles']").get('label'))
        files = list(Path('resources/language').glob('*/strings.po'))
        self.assertEqual(len(files), 4)
        for path in files:
            keys = re.findall(r'msgctxt "#(\d+)"', path.read_text())
            self.assertFalse(ids - set(keys), path)
            self.assertEqual(len(keys), len(set(keys)), path)
