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


class AddonTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = 1000000
        self.credentials = {'username': 'Alice', 'password': 'private-password'}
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
        files = list(Path('resources/language').glob('*/strings.po'))
        self.assertEqual(len(files), 4)
        for path in files:
            keys = re.findall(r'msgctxt "#(\d+)"', path.read_text())
            self.assertFalse(ids - set(keys), path)
            self.assertEqual(len(keys), len(set(keys)), path)
