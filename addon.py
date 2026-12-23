#!/usr/bin/python
# -*- coding: utf-8 -*-


import xbmc, xbmcgui, xbmcplugin, xbmcaddon, xbmcvfs
import urllib.request, urllib.parse, urllib.error, os, sys
import datetime as dt
import re
import resources.lib.localization as l
from resources.lib import catalog

import ssl
import math
import uuid
import http.client
import email.utils
import tempfile
import zlib
from contextlib import ExitStack, contextmanager, suppress

__settings__ = xbmcaddon.Addon(id='plugin.video.soap4.me')

DEBUG = False

if DEBUG:
    sys.path.append('/Users/ufian/tests/soap4me/debug-eggs/pycharm-debug')

import json
import hashlib

from collections import defaultdict
import http.cookiejar
import gzip
import shutil
import time

__addon__ = xbmcaddon.Addon(id = 'plugin.video.soap4.me')

addon_icon      = __addon__.getAddonInfo('icon')
addon_fanart  = __addon__.getAddonInfo('fanart')
addon_path      = __addon__.getAddonInfo('path')
addon_type      = __addon__.getAddonInfo('type')
addon_id      = __addon__.getAddonInfo('id')
addon_author  = __addon__.getAddonInfo('author')
addon_name      = __addon__.getAddonInfo('name')
addon_version = __addon__.getAddonInfo('version')
addon_profile = __addon__.getAddonInfo('profile')

icon   = xbmcvfs.translatePath(addon_icon)
fanart = xbmcvfs.translatePath(addon_fanart)
profile = xbmcvfs.translatePath(addon_profile)

if getattr(xbmcgui.Dialog, 'notification', False):
    def message_ok(message):
        xbmcgui.Dialog().notification("Soap4.me", message, icon=xbmcgui.NOTIFICATION_INFO, sound=False)

    def message_error(message):
        xbmcgui.Dialog().notification("Soap4.me", message, icon=xbmcgui.NOTIFICATION_ERROR, sound=False)
else:
    def show_message(message):
        xbmc.executebuiltin('XBMC.Notification("%s", "%s", %s, "%s")'%("Soap4.me", message, 3000, icon))

    message_ok = show_message
    message_error = show_message

soappath = os.path.join(profile, "soap4me")

def clean_cache():
    if os.path.isdir(soappath):
        # Acquire all existing account locks before deleting anything. Never unlink
        # a lock file, even when idle: another process may already have it open.
        with ExitStack() as locks:
            targets = []
            for entry in list(os.scandir(soappath)):
                if entry.is_dir(follow_symlinks=False) and re.fullmatch('[0-9a-f]{64}', entry.name):
                    lock = locks.enter_context(SoapCache.lock_dir(entry.path))
                    targets.extend(item for item in os.scandir(entry.path) if item.path != lock)
                else:
                    targets.append(entry)
            for item in targets:
                if item.is_dir(follow_symlinks=False):
                    shutil.rmtree(item.path)
                else:
                    os.remove(item.path)
    __addon__.setSetting('_token', '0')
    __addon__.setSetting('_token_sid', '0')
    __addon__.setSetting('_token_valid', '0')
    __addon__.setSetting('_token_till', '0')
    __addon__.setSetting('_token_check', '0')
    __addon__.setSetting('_message_till_days', '0')

ACTIONS = (
    'clearcache',
    'watch',
    'unwatch',
    'mark_watched',
    'mark_unwatched',
    'movie_info',
    'movie_like',
    'movie_unlike',
    'movie_watch',
    'movie_unwatch'
)

if sys.argv[1] not in ACTIONS:
    h = int(sys.argv[1])
    xbmcplugin.setPluginFanart(h, fanart)


class SoapException(Exception):
    def __init__(self, message='', code=None):
        super().__init__(message)
        self.code = code


def get_time(sec):
    sec = int(sec)
    min = sec // 60
    sec = sec % 60

    return "%02d:%02d" %(min, sec)


def configure_movie_stream(item, url, limit):
    """Pass an explicit HLS preference to ISA without fetching or rewriting the URL."""
    path = url.split('|', 1)[0].split('?', 1)[0].split('#', 1)[0].lower()
    hls = path.startswith(('https://', 'http://')) and path.endswith('.m3u8')
    mode = 'native'
    if limit and hls and '|' not in url and xbmc.getCondVisibility('System.AddonIsEnabled(inputstream.adaptive)'):
        try:
            version = xbmcaddon.Addon('inputstream.adaptive').getAddonInfo('version')
            major, minor = map(int, version.split('.')[:2])
        except (RuntimeError, ValueError, AttributeError):
            major, minor = 0, 0
        if (major, minor) >= (20, 2):
            item.setMimeType('application/vnd.apple.mpegurl')
            item.setContentLookup(False)
            item.setProperty('inputstream', 'inputstream.adaptive')
            if major == 20:
                item.setProperty('inputstream.adaptive.manifest_type', 'hls')
            item.setProperty('inputstream.adaptive.stream_selection_type', 'fixed-res')
            item.setProperty('inputstream.adaptive.chooser_resolution_max', limit)
            mode = 'isa-fixed'
    xbmc.log('Soap4.me movie stream format={} player={} requested={}'.format(
        'm3u8' if hls else 'unknown', mode, limit or 'auto'),
        xbmc.LOGWARNING if limit and mode == 'native' else xbmc.LOGDEBUG)


class SoapPlayer(xbmc.Player):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.is_start = False
        self.watched_time = False
        self.total_time = False
        self.end_callback = None
        self.stop_callback = None
        self.ontime_callback = None
        self.movie_url = None
        self.finalized = False

    def set_callback(self, play_callback, end_callback, stop_callback, ontime_callback):
        self.play_callback = play_callback
        self.end_callback = end_callback
        self.stop_callback = stop_callback
        self.ontime_callback = ontime_callback

    def bind_movie(self, url, item):
        self.movie_url = url.split('|', 1)[0]
        self.play_id = uuid.uuid4().hex
        item.setProperty('soap4me.play_id', self.play_id)
        self.started_waiting = time.monotonic()

    def movie_event(self, event, level=xbmc.LOGDEBUG):
        elapsed = int((time.monotonic() - self.started_waiting) * 1000)
        xbmc.log('Soap4.me movie {} {} ms'.format(event, elapsed), level)

    def onAVStarted(self):
        if self.movie_url and self.playing_movie():
            self.movie_event('av-ready')

    def onPlayBackError(self):
        # Kodi's error callback has no item identifier. Never act on it alone.
        if self.movie_url and not self.finalized:
            self.movie_event('player-error-event', xbmc.LOGWARNING)

    def playing_movie(self):
        if self.finalized or not self.isPlaying():
            return False
        try:
            # Kodi may resolve a redirect. Prefer our item marker when available.
            play_id = self.getPlayingItem().getProperty('soap4me.play_id')
            if play_id:
                return play_id == self.play_id
        except (AttributeError, RuntimeError):
            pass
        try:
            return self.getPlayingFile().split('|', 1)[0] == self.movie_url
        except RuntimeError:
            return False

    def _finished(self):
        if not self.watched_time or not self.total_time or self.end_callback is None:
            return False
        if self.watched_time <= 0 or self.total_time <= 0:
            return False
        progress = self.watched_time / self.total_time
        return progress >= 0.9 if self.movie_url else progress > 0.9

    def _finalize(self):
        if self.movie_url:
            if self.finalized or not self.is_start:
                return
            self.finalized = True
        finished = self._finished()
        if self.watched_time and self.stop_callback is not None \
                and (self.movie_url or not finished):
            self.stop_callback(self.watched_time)
        if finished:
            self.end_callback()

    def onPlayBackStarted(self):
        """Will be called when xbmc starts playing a file."""
        if not self.movie_url or self.playing_movie():
            if self.movie_url:
                self.movie_event('player-started')
            self.is_start = True
            self.play_callback(self)
        return super().onPlayBackStarted()

    def onPlayBackEnded(self):
        """Will be called when xbmc stops playing a file."""
        self._finalize()

        return super().onPlayBackEnded()

    def onPlayBackStopped(self):
        """Will be called when user stops xbmc playing a file."""

        self._finalize()

        return super().onPlayBackStopped()

    def onPlayBackPaused(self):
        """Will be called when user pauses a playing file."""
        if self.movie_url:
            if not self.playing_movie():
                return
            self.update_time()
        if self.watched_time and not self.finalized:
            self.stop_callback(self.watched_time)
        return super().onPlayBackPaused()

    def onPlayBackResumed(self):
        """Will be called when user resumes a paused file."""
        return super().onPlayBackResumed()

    def is_soap_play(self, url):
        if not self.is_start:
            return True
        if not self.isPlaying() or url not in self.getPlayingFile():
            return False
        self.update_time()
        return True

    def update_time(self):
        if self.movie_url:
            if not self.playing_movie():
                return
            self.is_start = True
        try:
            pos = self.getTime()
        except RuntimeError:
            return
        try:
            total = self.getTotalTime()
        except RuntimeError:
            total = self.total_time
        if self.movie_url and (not math.isfinite(pos) or pos <= 0):
            return
        if self.movie_url and not self.watched_time:
            # Only log known labels, never arbitrary text supplied by a stream.
            codec = resolution = decoder = 'unknown'
            with suppress(RuntimeError, AttributeError):
                value = xbmc.getInfoLabel('VideoPlayer.VideoCodec').lower()
                if value in ('h264', 'avc', 'hevc', 'h265', 'av1', 'vp9', 'mpeg2video', 'mpeg4'):
                    codec = value
                value = xbmc.getInfoLabel('VideoPlayer.VideoResolution').lower()
                if value in ('480', '540', '576', '720', '1080', '1440', '2160', '4k', '8k'):
                    resolution = value
                if xbmc.getInfoLabel('Player.Process(videodecoder)'):
                    decoder = 'hardware' if xbmc.getCondVisibility('Player.Process(videohwdecoder)') else 'software'
            self.movie_event('first-position codec={} resolution={} decoder={}'.format(codec, resolution, decoder))
        self.watched_time = pos
        self.total_time = total
        self.ontime_callback(pos)


class SoapVideo(object):
    SAVE_INTERVAL = 120
    LOCAL_INTERVAL = 15

    def __init__(self, eid, url, start_from, li, cb_watched, cb_save_pos, cache, movie=False):
        self.eid = eid
        self.li = li
        self.url = url
        self.start_from = start_from
        self.cb_watched = cb_watched
        self.cb_save_pos = cb_save_pos
        self.movie = movie
        self.cache = cache
        self.pos_key = 'pos_{}'.format(eid)
        self.last_saved = None
        self.last_attempt = None
        self.last_local_at = self.last_saved_at = time.monotonic()
        self.last_local = None

    def save(self, pos):
        if not self.movie:
            self.cache.set(self.pos_key, pos)
            with suppress(SoapException):
                self.cb_save_pos(pos)
            return
        seconds = int(pos)
        if seconds <= 0:
            return
        if seconds == self.last_saved:
            if self.last_local != seconds:
                self.cache.rm(self.pos_key)
                self.last_local = seconds
            return
        if (seconds == self.last_attempt == self.last_local
                and time.monotonic() - self.last_saved_at < self.LOCAL_INTERVAL):
            return
        self.cache.set(self.pos_key, seconds)
        self.last_attempt = self.last_local = seconds
        self.last_local_at = self.last_saved_at = time.monotonic()
        if self.cb_save_pos(seconds):
            self.last_saved = seconds
            self.cache.rm(self.pos_key)

    def tick(self, pos):
        if not self.movie:
            self.cache.set(self.pos_key, pos)
            return
        now = time.monotonic()
        seconds = int(pos)
        if seconds <= 0:
            return
        if seconds == self.last_saved or now - self.last_saved_at >= self.SAVE_INTERVAL:
            self.save(pos)
        elif seconds != self.last_local and now - self.last_local_at >= self.LOCAL_INTERVAL:
            self.cache.set(self.pos_key, seconds)
            self.last_local = seconds
            self.last_local_at = now

    def get_pos(self):
        local = self.cache.get(self.pos_key)
        try:
            # Only unsent movie progress is kept locally, including a seek backwards.
            if self.movie:
                pos = float(local or self.start_from)
            else:
                pos = max(float(local or 0), float(self.start_from))
        except (ValueError, TypeError, OverflowError):
            return 0
        if not math.isfinite(pos) or pos < 10:
            return 0

        dialog = xbmcgui.Dialog()
        ret = dialog.select(l.play, [l.from_time.format(get_time(pos)), l.from_start])

        if ret < 0:  # cancel
            pos = -1
        elif ret == 1:  # from the begin
            pos = 0

        return pos

    def play(self):
        pos = self.get_pos()

        if pos < 0:  # cancel
            if self.movie:
                xbmcplugin.setResolvedUrl(h, False, self.li)
            return

        p = SoapPlayer()
        watched_sent = [False]

        def watched_cb():
            if not watched_sent[0]:
                watched_sent[0] = True
                with suppress(SoapException):
                    if self.cb_watched() and not self.movie:
                        self.cache.rm(self.pos_key)

        def play_callback(player):
            # 0 - default, 1 - translate, 2 - original
            audio = str(__addon__.getSetting('audio'))
            audios = player.getAvailableAudioStreams()
            if len(audios) > 1 and audio != '0':
                result = dict()
                for i, lang in enumerate(audios):
                    if 'rus' in lang.lower():
                        result['rus'] = i
                    elif 'eng' in lang.lower():
                        result['eng'] = i

                if audio == '1' and 'rus' in result:
                    player.setAudioStream(result['rus'])
                if audio == '2' and 'eng' in result:
                    player.setAudioStream(result['eng'])

                # 0 - default, 1 - translate, 2 - original, 3 - off

            subtitle = str(__addon__.getSetting('subtitle'))
            subtitles = player.getAvailableSubtitleStreams()
            if len(subtitles) > 1 and subtitle != '0':
                result = dict()
                for i, lang in enumerate(subtitles):
                    if 'rus' in lang.lower():
                        result['rus'] = i
                    elif 'eng' in lang.lower():
                        result['eng'] = i

                if subtitle == '1' and 'rus' in result:
                    player.setSubtitleStream(result['rus'])
                if subtitle == '2' and 'eng' in result:
                    player.setSubtitleStream(result['eng'])
                if subtitle == 3:
                    player.disableSubtitles()

        p.set_callback(play_callback, watched_cb, self.save, self.tick)
        self.li.setProperty('StartOffset', str(pos))
        monitor = xbmc.Monitor()
        if self.movie:
            self.li.setPath(self.url)
            p.bind_movie(self.url, self.li)
            p.movie_event('handoff')
            xbmcplugin.setResolvedUrl(h, True, self.li)
            deadline = time.monotonic() + 30
            while not monitor.abortRequested() and not p.is_start and not p.playing_movie():
                if time.monotonic() >= deadline:
                    p.movie_event('monitor-timeout', xbmc.LOGERROR)
                    message_error(l.movie_monitor_timeout)
                    return
                xbmc.sleep(250)
            if not monitor.abortRequested():
                p.movie_event('monitor-attached')
            try:
                while not monitor.abortRequested() and p.playing_movie():
                    p.update_time()
                    xbmc.sleep(1000)
            finally:
                # A stop callback may be late or absent when Kodi changes files.
                p._finalize()
        else:
            p.play(self.url, self.li)
            xbmc.sleep(1000)
            deadline = time.monotonic() + 30
            while not monitor.abortRequested() and p.is_soap_play(self.url):
                if not p.is_start and time.monotonic() >= deadline:
                    break
                xbmc.sleep(1000)


class SoapCache:
    """All persistent state, including cookies and resume points, belongs to one login."""

    def __init__(self, login, fid=None):
        self.path = os.path.join(soappath, hashlib.sha256(login.encode('utf-8')).hexdigest())
        if fid is not None:
            self.path = os.path.join(self.path, 'profile-' + fid)
        os.makedirs(self.path, mode=0o700, exist_ok=True)

    def lock(self):
        return self.lock_dir(self.path)

    @staticmethod
    @contextmanager
    def lock_dir(path):
        # OS locks are released on close, including after an interrupted Kodi invocation.
        filename = os.path.join(path, hashlib.sha256(b'session.lock').hexdigest())
        with open(filename, 'a+b') as handle:
            try:
                if os.name == 'nt':
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (OSError, ImportError):
                raise SoapException('Session busy') from None
            yield filename

    def filename(self, key):
        return os.path.join(self.path, hashlib.sha256(key.encode('utf-8')).hexdigest())

    def get(self, key):
        try:
            with open(self.filename(key), encoding='utf-8') as stream:
                return json.load(stream)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            xbmc.log('Soap4.me cache read failed', xbmc.LOGWARNING)
            return None

    @contextmanager
    def atomic_write(self, key):
        try:
            with tempfile.NamedTemporaryFile(dir=self.path, delete=False) as stream:
                temp = stream.name
        except OSError:
            xbmc.log('Soap4.me cache unavailable', xbmc.LOGWARNING)
            yield None
            return
        try:
            yield temp
            os.replace(temp, self.filename(key))
            temp = None
        except OSError:
            xbmc.log('Soap4.me cache write failed', xbmc.LOGWARNING)
        finally:
            if temp:
                with suppress(OSError):
                    os.remove(temp)

    def set(self, key, value):
        with self.atomic_write(key) as temp:
            if temp is None:
                return
            with open(temp, 'w', encoding='utf-8') as stream:
                json.dump(value, stream, ensure_ascii=False, separators=(',', ':'))

    def rm(self, key):
        with suppress(FileNotFoundError):
            os.remove(self.filename(key))


class TemporaryError(SoapException):
    pass


def retry_after(value):
    try:
        if str(value).strip().isdigit():
            return int(value)
        return max(0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, OverflowError, OSError):
        return 60


class SoapHttpClient:
    HOST = 'https://api.soap4.me/v2'
    TIMEOUT = 15

    def __init__(self, login):
        self.login = login
        self.account = self.cache = SoapCache(login)
        self.family = None
        self.token = None
        self.generation = ''
        self.cookies = http.cookiejar.MozillaCookieJar(self.account.filename('cookies'))
        self.offline = False
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))

    def request(self, url, params=None):
        if self.family:
            return self.family.request(url, params)
        return self._request(url, params)

    def _request(self, url, params=None):
        # A player can outlive its session. Only explicit login may run without a token.
        if not self.token and url != SoapAuth.AUTH_URL:
            raise SoapException('No active session', 401)
        if self.offline:
            raise TemporaryError()
        until = self.account.get('retry_until')
        if isinstance(until, (int, float)) and until > time.time():
            xbmc.log('Soap4.me request deferred (Retry-After)', xbmc.LOGWARNING)
            raise TemporaryError()

        body = urllib.parse.urlencode(params).encode() if params is not None else None
        req = urllib.request.Request(self.HOST + url, data=body)
        req.add_header('User-Agent', 'Kodi: plugin.soap4me v{0}'.format(addon_version))
        req.add_header('Accept-Encoding', 'gzip')
        if self.token:
            req.add_unredirected_header('X-API-TOKEN', self.token)

        # Log only the API category, never arguments, headers, response data or exception text.
        category = url.split('?', 1)[0].split('/')[1]
        if category == 'movies':
            operation = url.split('/')[2]
            if operation in ('popular', 'like', 'watch', 'unwatch', 'savets', 'description'):
                category += '/' + operation
        started = time.monotonic()
        size = 0
        result = 'failed'
        try:
            with self.opener.open(req, timeout=self.TIMEOUT) as response:
                raw = response.read()
                size = len(raw)
                if response.headers.get('Set-Cookie'):
                    with self.account.atomic_write('cookies') as temp:
                        if temp:
                            self.cookies.save(temp, ignore_discard=True)
                if response.headers.get('Content-Encoding') == 'gzip':
                    raw = gzip.decompress(raw)
                data = json.loads(raw)
                result = 'API error' if isinstance(data, dict) and data.get('ok') == 0 else 'ok'
                return data
        except urllib.error.HTTPError as err:
            result = 'HTTP {}'.format(err.code)
            err.close()
            if err.code in (408, 429) or 500 <= err.code < 600:
                header = (err.headers or {}).get('Retry-After')
                delay = retry_after(header) if header or err.code == 429 else 15
                self.account.set('retry_until', time.time() + delay)
                raise TemporaryError() from None
            if err.code == 401 and self.token:
                token, self.token = self.token, None
                session = self.account.get('session')
                # Another Kodi invocation may already have obtained a different token.
                if isinstance(session, dict) and session.get('token') == token:
                    self.account.rm('session')
            raise SoapException(result, err.code) from None
        except (OSError, http.client.HTTPException, EOFError, zlib.error) as err:
            reason = getattr(err, 'reason', err)
            result = type(reason).__name__
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise SoapException('TLS verification failed') from None
            self.account.set('retry_until', time.time() + 15)
            raise TemporaryError() from None
        except ValueError:
            result = 'invalid JSON'
            raise SoapException(result) from None
        finally:
            xbmc.log('Soap4.me {} {} {} bytes {} ms {}'.format(
                req.get_method(), category, size, int((time.monotonic() - started) * 1000), result),
                xbmc.LOGDEBUG if result == 'ok' else xbmc.LOGWARNING)

    def catalog(self, url, ttl, stale_ttl=0, episodes=False):
        movies = url.startswith('/movies/')

        def valid(data):
            if episodes:
                return (isinstance(data, dict) and data.get('ok') != 0
                        and isinstance(data.get('episodes'), list))
            if not isinstance(data, list):
                return False
            if movies and data:
                return any(isinstance(row, dict) and str(row.get('id')).isdigit() for row in data)
            return True

        cached = self.cache.get(url) if ttl else None
        now = time.time()
        if (isinstance(cached, dict) and isinstance(cached.get('at'), (float, int))
                and valid(cached.get('data')) and 0 <= now - cached['at'] < max(ttl, stale_ttl)):
            if now - cached['at'] < ttl:
                xbmc.log('Soap4.me cache hit ' + url.split('/')[1], xbmc.LOGDEBUG)
                return cached
        else:
            cached = None

        xbmc.log('Soap4.me cache miss ' + url.split('/')[1], xbmc.LOGDEBUG)
        try:
            data = self.request(url)
        except TemporaryError:
            if not cached:
                raise
            xbmc.log('Soap4.me using stale catalog', xbmc.LOGWARNING)
            return cached
        except SoapException as err:
            if err.code == 404 and not movies:
                return {'at': now, 'data': {'episodes': []} if episodes else []}
            raise

        if not valid(data):
            xbmc.log('Soap4.me invalid catalog', xbmc.LOGWARNING)
            raise SoapException('Invalid catalog')
        if movies:
            for row in data:
                if isinstance(row, dict):
                    row.pop('stream_url', None)
                    row.pop('start_from', None)
        entry = {'at': now, 'data': data}
        if ttl:
            self.cache.set(url, entry)
        return entry


to_int = lambda s: int(s) if s != '' else 0


class KodiConfig:
    @staticmethod
    def kodi_get_auth():
        if not __addon__.getSetting('username') or not __addon__.getSetting('password'):
            __addon__.openSettings()
        return {'login': __addon__.getSetting('username'), 'password': __addon__.getSetting('password')}


class SoapConfig(object):
    def __init__(self):
        self.russian_titles = __addon__.getSetting('movie_title_language') == '1'
        self.movie_limit = {'1': '720p', '2': '1080p'}.get(__addon__.getSetting('movie_quality'))
        self.quality = to_int(__addon__.getSetting('quality')) # 0 all, 1 SD, 2 720p, 3 FullHD, 4 4K
        self.translate = to_int(__addon__.getSetting('translate')) # 0 all, 1 subs, 2 voice
        self.audio =  to_int(__addon__.getSetting('audio')) == 1 # 0 all, 1 rus 2 orig
        self.subtitle =  to_int(__addon__.getSetting('subtitle')) == 1 # 0 all, 1 rus 2 orig
        self.reverse = to_int(__addon__.getSetting('sorting')) == 1 # 0 down, 1 up
        self.list_unwatched_season = __addon__.getSetting('list_unwatched_season') == 'true'
        self.hide_watched_finished = __addon__.getSetting('hide_watched_finished') == 'true'

    def _choice_quality(self, files):
        qualities = set([to_int(f['quality']) for f in files])

        if self.quality != 0:
            if all(q > self.quality for q in qualities):
                qualities = set([min(qualities)])
            else:
                qualities = set([max([q for q in qualities if q <= self.quality])])

        return qualities

    def _choice_translate(self, files):
        translates = set([to_int(f['translate']) for f in files])

        if self.audio == 2 and (len(translates) > 1 or 4 not in translates):
            translates = set( t for t in translates if t < 4 )

        if self.translate != 0:
            if self.translate == 1 and (2 in translates or 3 in translates):
                translates = set(t for t in translates if t in (2, 3))

                if self.subtitle != 0:
                    if self.subtitle == 1 and 3 in translates:
                        translates = set([3])
                    elif self.subtitle == 2 and 2 in translates:
                        translates = set([2])

            if self.translate == 2 and 4 in translates:
                translates = set([4])

        return translates

    def filter_files(self, files):
        translates = self._choice_translate(files)
        qualities = self._choice_quality(files)

        return [
            f for f in files
            if to_int(f['translate']) in translates and to_int(f['quality']) in qualities
        ]

    @classmethod
    def name_quality(cls, quality):
        if quality == 1:
            return 'SD'
        elif quality == 2:
            return '720p'
        elif quality == 3:
            return 'FullHD'
        elif quality == 4:
            return '4K'

    @classmethod
    def name_translate(cls, translate):
        if translate == 1:
            return l.original
        elif translate == 2:
            return l.original_sub
        elif translate == 3:
            return l.russian_sub
        elif translate == 4:
            return l.translated


class SoapAuth:
    AUTH_URL = '/auth/'
    CHECK_URL = '/auth/check/'
    LOGIN_COOLDOWN = 60

    def __init__(self, client):
        self.client = client
        self.cache = client.account

    def check(self):
        session = self.cache.get('session')
        now = time.time()
        if (not isinstance(session, dict) or not isinstance(session.get('token'), str)
                or not session['token'] or not all(isinstance(session.get(k), (int, float))
                                                 for k in ('valid', 'till', 'check'))):
            return False
        if session['valid'] <= now or (session['till'] and session['till'] <= now):
            return False
        try:
            self.client.cookies.load(ignore_discard=True)
        except (OSError, ValueError):
            pass
        self.client.token = session['token']
        self.client.generation = session.get('generation', '')
        if session['check'] > now:
            return True

        try:
            data = self.client.request(self.CHECK_URL)
        except TemporaryError:
            # Existing, unexpired session: allow cached navigation only.
            self.client.offline = True
            return True
        except SoapException as err:
            if err.code in (401, 403):
                return False
            raise SoapException('Session check failed') from None
        logged = data.get('loged', data.get('logged')) if isinstance(data, dict) else None
        if logged not in (0, 1):
            raise SoapException('Invalid session check')
        if not logged:
            return False
        session['check'] = now + 600
        self.cache.set('session', session)
        return True

    def auth(self, credentials):
        if not all(credentials.values()):
            return False
        if self.check():
            return True
        self.client.token = None
        until = self.cache.get('login_retry_until')
        if isinstance(until, (int, float)) and until > time.time():
            return False
        self.cache.rm('session')
        self.client.cookies.clear()
        self.cache.rm('cookies')
        try:
            data = self.client.request(self.AUTH_URL, credentials)
        except SoapException as err:
            if err.code not in (401, 403):
                raise
            data = None
        if (not isinstance(data, dict) or data.get('ok') != 1
                or not isinstance(data.get('token'), str) or not data['token']):
            self.cache.set('login_retry_until', time.time() + self.LOGIN_COOLDOWN)
            return False
        self.cache.rm('login_retry_until')
        # A new login can replace the cookie session even if the token is reused.
        self.client.generation = uuid.uuid4().hex
        self.client.token = data['token']
        now = time.time()
        self.cache.set('session', dict(token=self.client.token, generation=self.client.generation,
                                       till=int(data.get('till') or 0),
                                       valid=now + 7 * 86400, check=now + 600))
        return True

    def message_till_days(self):
        session = self.cache.get('session') or {}
        now = time.time()
        if session.get('till') and (self.cache.get('notified') or 0) + 43200 < now:
            self.cache.set('notified', now)
            message_ok(l.days_left.format(int((session['till'] - now) / 86400)))


def _color(color, text):
    return "[COLOR={0}]{1}[/COLOR]".format(color, text)

def _light(text):
    return "[LIGHT]{0}[/LIGHT]".format(text)

if (xbmc.__version__ < '2.24.0') or (xbmc.getSkinDir() != 'skin.estuary'):
    _light = lambda text: text

class MenuRow(object):
    __slots__ = ('link', 'title', 'description', 'img', 'is_folder', 'is_watched', 'is_finished', 'meta', 'context', 'ratings')

    def __init__(self, link, title, description='', img=None,
                 is_folder=False, is_watched=None, is_finished=False, meta=None, context=None, ratings=None):
        self.link = link
        self.title = title
        self.description = description
        self.img = img
        self.is_folder = is_folder
        self.is_watched = is_watched
        self.is_finished = is_finished
        self.meta = meta
        self.context = context
        self.ratings = ratings

    def item(self, parts):
        info = {}
        info['label'] = self.title
        info['plot'] = self.description or ''

        vtype = 'video'

        li = xbmcgui.ListItem(label=self.title)
        li.setArt({'icon':str(self.img)})
        li.setArt({'thumb':str(self.img)})

        if self.is_watched is not None:
            info['playcount'] = int(bool(self.is_watched))

        if self.meta and isinstance(self.meta, dict):
            info.update(self.meta)

        if info.get('mediatype') == 'movie':
            li.setArt({'poster': str(self.img)})
            set_movie_info(li, info, self.ratings)
        else:
            li.setInfo(type=vtype, infoLabels=info)

        if self.context:
            context = self.context
            if parts.scope:
                context = [(title, cmd[:-1] + ', ' + parts.scope + ')') for title, cmd in context]
            li.addContextMenuItems(context)

        if not self.is_folder:
            li.setProperty('IsPlayable', 'true')


        return h, parts.uri(self.link), li, bool(self.is_folder)

    @staticmethod
    def get_new(count):
        if count > 0:
            return "  " + _color("AAAAAAAA", _light("({0})".format(count)))
        else:
            return ""

    @staticmethod
    def count_watching(count):
        if count > 0:
            return "  " + _color("AAAAAAAA", _light(l.views.format(count)))
        else:
            return ""

    @staticmethod
    def get_meta_title(episode_file):
        quality = "[{0}]".format(SoapConfig.name_quality(int(episode_file['quality'])))
        translate = "[{0}]".format(SoapConfig.name_translate(int(episode_file['translate'])))
        return _light("{0}{1}".format(
            _color("AAAACCAA", quality),
            _color("AAAAAACC", translate)
        ))

    @staticmethod
    def get_episode_num(episode):
        return _light('{0}{1}'.format(
            _color("99CCAAAA", "S{0}".format(int(episode['season']))),
            _color("99AACCAA", "E{0:02}".format(int(episode['episode'])))
        ))



class SoapSerial(object):
    def __init__(self, sid, data=None):
        self.sid = sid
        self.data = data

    def is_watched(self):
        return self.data.get('watching', 0) == 1 and self.data.get('unwatched', -1) == 0

    def is_finished(self):
        return self.data.get('status', '0') == '1'

    def get_context(self):
        param = 'A{sid}'.format(sid=self.sid)
                
        return [
            (l.add_to_my_shows, 'RunScript(plugin.video.soap4.me, watch, {0})'.format(self.sid))
            if self.data.get('watching', 0) == 0 else
            (l.remove_from_my_shows, 'RunScript(plugin.video.soap4.me, unwatch, {0})'.format(self.sid))
        ] + [
            (l.mark_as_unwatched, 'RunScript(plugin.video.soap4.me, mark_unwatched, {0})'.format(param))
            if self.is_watched() else
            (l.mark_as_watched, 'RunScript(plugin.video.soap4.me, mark_watched, {0})'.format(param))
        ]

    def menu(self):
        # TODO Use english/russian
        title = self.data['title']
        if self.data.get('unwatched', 0) > 0:
            title += MenuRow.get_new(self.data['unwatched'])

        meta = {
            'IMDBNumber': self.data.get('imdb_id'),
            'Votes': self.data.get('imdb_votes'),
            'Rating': self.data.get('imdb_rating'),
            'Year': self.data.get('year'),
            'Country': self.data.get('country'),
            'ChannelName': self.data.get('network')
        }

        if self.data.get('updated'):
            ts = dt.datetime.fromtimestamp(float(self.data.get('updated', 0)))
            meta['Date'] = ts.strftime('%d-%m-%Y')

        if self.data.get('count'):
            title += MenuRow.count_watching(int(self.data.get('count')))

        return MenuRow(
            {'page': 'Episodes', 'sid': str(self.sid)},
            title,
            self.data.get('description'),
            img=self.data['covers']['big'],
            is_folder=True,
            is_watched=self.is_watched(),   # PlayCount=1 only for watching shows
            is_finished=self.is_finished(),
            meta=meta,
            context=self.get_context()
        )

class SoapEpisode(object):
    def __init__(self, data, sid=None, img=None):
        self.data = data
        self.sid = sid or self.data.get('sid')
        self.season = int(self.data.get('season'))
        self.epnum = int(self.data.get('episode'))
        self.img = img or self.data.get('covers', {}).get('big')

    def label(self, f, with_soapname=False):
        label =  "{num}  {title}  {meta}".format(
                            num=MenuRow.get_episode_num(self.data),
                            title=self.title(),
                            meta=MenuRow.get_meta_title(f)
                        )
        if with_soapname:
            label = "{soapname}: {label}".format(soapname=self.soapname(), label=label)

        return label

    def soapname(self):
        return self.data['soap'].replace('&#039;', "'").replace("&amp;", "&").replace('&quot;','"')

    def title(self):
        return self.data['title_en'].replace('&#039;', "'").replace("&amp;", "&").replace('&quot;','"')

    def is_watched(self):
        return self.data.get('watched', 0) == 1

    def get_hash(self, eid):
        for f in self.data['files']:
            if int(f['eid']) == eid:
                return f['hash']

    def first_eid(self):
        for f in self.data['files']:
            return f['eid']

    def menu(self, config, with_soapname=False):
        files = config.filter_files(self.data['files'])

        return [
            MenuRow(
                {
                    'page': 'Play',
                    'sid': self.sid,
                    'season': self.season,
                    'epnum': self.epnum,
                    'eid': f['eid']
                },
                self.label(f, with_soapname),
                img=self.img,
                is_folder=False,
                is_watched=self.is_watched(),
                context=self.get_context(f)
            ) for f in files
        ]

    def get_context(self, f):
        param = "E{sid}|{season}|{episode}".format(
            sid=self.sid,
            season=self.season,
            episode=self.epnum
        )
        
        return [
            (l.mark_as_unwatched, 'RunScript(plugin.video.soap4.me, mark_unwatched, {0})'.format(param))
            if self.is_watched() else
            (l.mark_as_watched, 'RunScript(plugin.video.soap4.me, mark_watched, {0})'.format(param))
        ]


class SoapEpisodes(object):
    def __init__(self, sid, data=None):
        self.sid = sid
        self.episodes = defaultdict(dict)

        self.covers = dict(
            (int(cover['season']), cover['big'])
            for cover in data.get('covers', list())
        )

        for row in data['episodes']:
            season = int(row['season'])
            epnum = int(row['episode'])
            self.episodes[season][epnum] = SoapEpisode(row, sid=self.sid, img=self.covers.get(season))

        self.seasons = list(self.episodes.keys())
        self.seasons.sort()

    def count_seasons(self):
        return len(self.episodes)

    def count_unwatched_seasons(self):
        return len(list(filter(self.is_unwatched_season, self.episodes)))

    def first_season(self):
        return self.seasons[0]

    def first_unwatched_season(self):
        return next(s for s in self.seasons if self.is_unwatched_season(s))

    def list_seasons(self):
        return [
            MenuRow(
                {'season': season},
                "Season {season}{new}".format(
                    season=season,
                    new=MenuRow.get_new(sum(not ep.is_watched() for ep in list(self.episodes[season].values())))
                ),
                img=self.covers.get(season),
                is_folder=True,
                is_watched=all(ep.is_watched() for ep in list(self.episodes[season].values())),
                context=self.get_context(season)
            )
            for season in self.seasons
        ]
    
    def get_context(self, season):
        param = 'S{sid}|{season}'.format(
            sid=self.sid,
            season=season
        )
        is_watched=all(ep.is_watched() for ep in list(self.episodes[season].values()))
        
        return [
            (l.mark_as_unwatched, 'RunScript(plugin.video.soap4.me, mark_unwatched, {0})'.format(param))
            if is_watched else
            (l.mark_as_watched, 'RunScript(plugin.video.soap4.me, mark_watched, {0})'.format(param))
        ]

    def list_episodes(self, season, config):
        if season not in self.episodes:
            #TODO show error
            raise Exception

        episodes = list(self.episodes[season].keys())
        episodes.sort()


        rows = list()

        for episode_num in episodes:
            rows.extend(self.episodes[season][episode_num].menu(config))

        return rows

    def get_episode(self, season, epnum, eid):
        season = int(season)
        num = int(epnum)
        eid = int(eid)
        ehash = self.episodes[season][num].get_hash(eid)

        return {
            'sid': self.sid,
            'eid': eid,
            'ehash': ehash
        }, self.covers.get(season)

    def is_unwatched_season(self, season):
        return not all(ep.is_watched() for ep in list(self.episodes[season].values()))


def _movie_text(value):
    """Turn the API's string/list metadata into a safe Kodi label."""
    if isinstance(value, (list, tuple)):
        return ', '.join(_movie_names(value))
    if isinstance(value, dict):
        return value.get('name') if isinstance(value.get('name'), str) else ''
    return value if isinstance(value, str) else ''


def _movie_names(value):
    """Return Soap4me person/genre objects as a clean list of names."""
    if isinstance(value, str):
        return [item.strip() for item in value.split(',') if item.strip()]
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []

    names = []
    for item in value:
        if isinstance(item, str):
            name = item.strip()
        elif isinstance(item, dict) and isinstance(item.get('name'), str):
            name = item['name'].strip()
        else:
            name = ''
        if name:
            names.append(name)
    return names


def _movie_runtime_seconds(value):
    """Convert Soap4me runtime values such as ``2ч 10м`` to seconds."""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value) if 0 < value < 2 ** 31 else 0
    if not isinstance(value, str):
        return 0

    runtime = value.strip().lower()
    if not runtime or len(runtime) > 64:
        return 0
    if runtime.isdecimal():
        return _movie_runtime_seconds(int(runtime))

    hours = re.search(r'(\d+(?:[.,]\d+)?)\s*(?:ч(?:ас(?:а|ов)?)?\.?|h(?:ours?)?)', runtime)
    minutes = re.search(r'(\d+(?:[.,]\d+)?)\s*(?:м(?:ин(?:ут(?:а|ы)?)?)?\.?|min(?:ute)?s?)', runtime)
    if hours or minutes:
        hour_value = float(hours.group(1).replace(',', '.')) if hours else 0
        minute_value = float(minutes.group(1).replace(',', '.')) if minutes else 0
        return _movie_runtime_seconds(hour_value * 3600 + minute_value * 60)

    colon_parts = runtime.split(':')
    if len(colon_parts) in (2, 3) and all(part.isdecimal() for part in colon_parts):
        values = [int(part) for part in colon_parts]
        if len(values) == 2:
            values.insert(0, 0)
        hours_value, minutes_value, seconds_value = values
        return _movie_runtime_seconds(hours_value * 3600 + minutes_value * 60 + seconds_value)

    return 0


def set_movie_info(item, info, ratings):
    """Use writable InfoTagVideo on Kodi 20+ and the Matrix ListItem API on 19."""
    if hasattr(xbmc, 'Actor'):
        tag = item.getVideoInfoTag()
        setters = {
            'mediatype': tag.setMediaType, 'title': tag.setTitle, 'originaltitle': tag.setOriginalTitle,
            'plot': tag.setPlot, 'genre': tag.setGenres, 'country': tag.setCountries,
            'year': tag.setYear, 'duration': tag.setDuration, 'set': tag.setSet,
            'director': tag.setDirectors, 'writer': tag.setWriters, 'playcount': tag.setPlaycount
        }
        for key, setter in setters.items():
            if key in info:
                setter(info[key])
        if info.get('cast'):
            tag.setCast([xbmc.Actor(name) for name in info['cast']])
        for index, (source, (value, votes)) in enumerate(ratings.items()):
            tag.setRating(value, votes, source, index == 0)
    else:
        labels = dict(info)
        actors = labels.pop('cast', [])
        item.setInfo(type='video', infoLabels=labels)
        if actors:
            item.setCast([{'name': name} for name in actors])
        for index, (source, (value, votes)) in enumerate(ratings.items()):
            item.setRating(source, value, votes, index == 0)


class SoapMovie(object):
    def __init__(self, data, russian_titles=False):
        if not isinstance(data, dict):
            raise ValueError('movie is not an object')
        self.data = data
        self.mid = int(data['id'])
        self.russian_titles = russian_titles

    def static_fields(self):
        # A description also carries a signed stream, resume point and user state.
        # Copy only display values, including only names from nested crew objects.
        fields = {}
        for key in ('title', 'title_original', 'title_ru', 'description', 'description_ru'):
            value = self.data.get(key)
            if isinstance(value, str) and value.strip():
                fields[key] = value.strip()
        duration = _movie_runtime_seconds(self.data.get('runtime'))
        if duration:
            fields['runtime'] = duration
        for key in ('genres', 'interests', 'countries', 'actors', 'directors', 'writers'):
            names = _movie_names(self.data.get(key))
            if names:
                fields[key] = names
        if catalog.year(self.data.get('year')):
            fields['year'] = catalog.year(self.data['year'])
        if catalog.franchise(self.data):
            fields['franchise'] = catalog.franchise(self.data)
        if self.poster() != icon:
            fields['covers'] = {'big': self.poster()}
        for source, (rating, votes) in self.ratings().items():
            fields[source + '_rating'] = rating
            if votes:
                fields[source + '_votes'] = votes
        return fields

    def enrich(self, fields):
        # Keep catalog titles, filter keys and current ratings consistent across pages.
        for key, value in fields.items():
            if not self.data.get(key) or key in ('description', 'description_ru', 'actors', 'directors', 'writers'):
                self.data[key] = value

    def title(self):
        order = ('title_ru', 'title', 'title_original') if self.russian_titles else ('title', 'title_original', 'title_ru')
        for field in order:
            value = self.data.get(field)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return str(self.mid)

    def ratings(self):
        values = {}
        for source in ('imdb', 'kinopoisk', 'soap'):
            rating = catalog.rating(self.data.get(source + '_rating'))
            if rating:
                votes = str(self.data.get(source + '_votes', ''))
                values[source] = (rating, int(votes) if re.fullmatch('[0-9]{1,9}', votes) else 0)
        return values

    def plot(self):
        return _movie_text(self.data.get('description_ru')) or _movie_text(self.data.get('description'))

    def poster(self):
        covers = self.data.get('covers') if isinstance(self.data.get('covers'), dict) else {}
        return _movie_text(covers.get('big')) or _movie_text(covers.get('small')) or icon

    def metadata(self):
        title = self.title()
        original = _movie_text(self.data.get('title_original')) or _movie_text(self.data.get('title'))
        metadata = {
            'mediatype': 'movie',
            'title': title,
            'plot': self.plot(),
            'genre': catalog.topics(self.data),
            'country': _movie_names(self.data.get('countries'))
        }
        watched = catalog.flag(self.data.get('watched'))
        if watched is not None:
            metadata['playcount'] = int(watched)

        optional = {
            'originaltitle': original if original != title else '',
            'year': catalog.year(self.data.get('year')),
            'duration': _movie_runtime_seconds(self.data.get('runtime')),
            'cast': _movie_names(self.data.get('actors')),
            'director': _movie_names(self.data.get('directors')),
            'writer': _movie_names(self.data.get('writers')),
            'set': catalog.franchise(self.data)
        }
        metadata.update((key, value) for key, value in optional.items() if value not in (None, '', [], 0))
        return metadata

    def playback_item(self):
        poster = self.poster()
        li = xbmcgui.ListItem(label=self.title())
        li.setArt({'icon': str(poster), 'thumb': str(poster), 'poster': str(poster)})
        set_movie_info(li, self.metadata(), self.ratings())
        li.setProperty('IsPlayable', 'true')
        return li

    def context(self):
        favorite_action = 'movie_unlike' if self.data.get('liked') else 'movie_like'
        favorite_label = l.remove_from_favorite_movies if self.data.get('liked') else l.add_to_favorite_movies
        watched_action = 'movie_unwatch' if self.data.get('watched') else 'movie_watch'
        watched_label = l.mark_as_unwatched if self.data.get('watched') else l.mark_as_watched
        return [
            (favorite_label, 'RunScript(plugin.video.soap4.me, {0}, {1})'.format(favorite_action, self.mid)),
            (watched_label, 'RunScript(plugin.video.soap4.me, {0}, {1})'.format(watched_action, self.mid)),
            (l.movie_info, 'RunScript(plugin.video.soap4.me, movie_info, {0})'.format(self.mid))
        ]

    def menu(self):
        title = self.title()
        return MenuRow(
            {'page': 'PlayMovie', 'mid': str(self.mid)}, title,
            self.plot(), img=self.poster(),
            is_folder=False, is_watched=catalog.flag(self.data.get('watched')),
            meta=self.metadata(), context=self.context(), ratings=self.ratings()
        )


class ProfileError(SoapException):
    pass


def profile_id(value):
    text = str(value).strip()
    if not re.fullmatch(r'[0-9]{1,18}', text) or int(text) == 0:
        raise ProfileError('Invalid profile identifier')
    return str(int(text))


def parse_family(data):
    if (not isinstance(data, dict) or not isinstance(data.get('family'), list)
            or 'selected' not in data or data.get('ok') in (0, '0')):
        raise ProfileError('Invalid profile list')
    names = {}
    for item in data['family']:
        if not isinstance(item, dict) or not isinstance(item.get('name'), str):
            continue
        name = item['name'].strip()[:60]
        if name:
            with suppress(ProfileError):
                names.setdefault(profile_id(item.get('fid')), name)
    if data['family'] and not names:
        raise ProfileError('Unrecognized profile list')
    selected = data['selected']
    if selected is None:
        return names, '0'
    if not isinstance(selected, dict):
        raise ProfileError('Invalid selected profile')
    fid = profile_id(selected.get('fid'))
    if fid not in names:
        raise ProfileError('Unknown selected profile')
    return names, fid


class Family:
    """Bind one Kodi invocation to a confirmed account session and profile."""
    URL = '/family/'
    TTL = 600

    def __init__(self, client):
        self.client = client
        self.account = client.account
        self.state = None
        self.just_checked = False

    def _session(self):
        session = self.account.get('session')
        if (not isinstance(session, dict) or not self.client.token
                or self.client.token != session.get('token')
                or self.client.generation != session.get('generation', '')
                or self.client.login != __addon__.getSetting('username')):
            raise ProfileError('Session changed')
        return self.client.generation or hashlib.sha256(self.client.token.encode()).hexdigest()

    def check_scope(self):
        state = self.account.get('family')
        pending = self.account.get('family_pending')
        if (not isinstance(state, dict) or (pending and not (pending == 'check' and self.client.offline))
                or (state.get('ordinary') and __addon__.getSetting('family_profiles') == 'true')
                or state.get('session') != self._session() or state.get('scope') != self.state['scope']):
            raise ProfileError('Profile changed')
        return state

    def _pending(self, reason='unknown'):
        # Only 'check' allows cached reads. Older True markers may be lost switches.
        self.account.set('family_pending', reason)
        if self.account.get('family_pending') != reason:
            raise ProfileError('Cannot protect profile change')

    def _fetch(self, previous, expected=None):
        if previous.get('supported') and not self.account.get('family_pending'):
            self._pending('check')
        try:
            data = self.client._request(self.URL)
        except TemporaryError:
            raise
        except SoapException as err:
            if (err.code not in (404, 405) or previous.get('supported') or expected is not None
                    or self.account.get('family_pending')):
                raise ProfileError('Profile check failed') from None
            names, fid, supported = {}, '0', False
        else:
            names, fid = parse_family(data)
            supported = True
        if expected is not None and fid != expected:
            self._pending()
            raise ProfileError('Profile not confirmed')
        return self._store(previous, names, fid, supported)

    def _store(self, previous, names, fid, supported, ordinary=False):
        session = self._session()
        same = (previous.get('session') == session and previous.get('fid') == fid
                and previous.get('supported') == supported and previous.get('ordinary', False) == ordinary)
        state = dict(names=names, fid=fid, supported=supported, ordinary=ordinary, checked=time.time(),
                     session=session, scope=previous['scope'] if same else uuid.uuid4().hex)
        self.account.set('family', state)
        if self.account.get('family') != state:
            raise ProfileError('Profile state not saved')
        self.account.rm('family_pending')
        return state

    def _expired(self, state):
        return state['supported'] and not 0 <= time.time() - state['checked'] < self.TTL

    def bind(self, refresh=False):
        with self.account.lock():
            session = self._session()
            state = self.account.get('family')
            if (not isinstance(state, dict) or not isinstance(state.get('names'), dict)
                    or not isinstance(state.get('checked'), (float, int))
                    or not isinstance(state.get('supported'), bool)
                    or not isinstance(state.get('scope'), str) or not re.fullmatch(r'[0-9a-f]{32}', state['scope'])
                    or not isinstance(state.get('fid'), str) or not re.fullmatch(r'[0-9]{1,18}', state['fid'])
                    or state['fid'] not in ('0', *state['names'])):
                state = {}
            pending = self.account.get('family_pending')
            same_session = state.get('session') == session
            # Opt out of discovery only. Never bypass known profiles or a pending switch.
            if __addon__.getSetting('family_profiles') != 'true' and not state.get('names') and not pending:
                if refresh:
                    raise ProfileError('Family profiles disabled')
                if not same_session or not state.get('ordinary'):
                    state = self._store(state, {}, '0', False, ordinary=True)
            elif refresh or not same_session or pending or state.get('ordinary') or self._expired(state):
                try:
                    state = self._fetch(state)
                    self.just_checked = True
                except TemporaryError:
                    if (refresh or not same_session or not state.get('supported')
                            or (pending and pending != 'check')):
                        raise ProfileError('Profile check unavailable') from None
                    # Preserve the last confirmation and its timestamp for local reads only.
                    self.client.offline = True
            self._activate(state)

    def _activate(self, state):
        self.state = state
        fid = state['fid']
        if not state['supported']:
            fid = 'ordinary' if state.get('ordinary') else 'unsupported'
        self.client.cache = SoapCache(self.client.login, fid)
        self.client.family = self

    def request(self, url, params):
        # Serialize the check and operation with profile switches in other Kodi instances.
        if self.client.offline:
            raise TemporaryError()
        with self.account.lock():
            state = self.check_scope()
            # A fresh bind already checked the first read. Always verify family writes.
            if self._expired(state) or (state['names'] and (params is not None or not self.just_checked)):
                self._fetch(state, expected=state['fid'])
            self.just_checked = False
            return self.client._request(url, params)

    def switch(self, fid):
        if self.client.offline:
            raise ProfileError('Profile check unavailable')
        if fid == self.state['fid']:
            return
        if fid != '0' and fid not in self.state['names']:
            raise ProfileError('Unknown profile')
        with self.account.lock():
            self.check_scope()
            if xbmc.Player().isPlaying():
                raise ProfileError('Playback active')
            self._pending()
            path = '/family/unset' if fid == '0' else '/family/set/{}/'.format(fid)
            data = self.client._request(path, {} if fid == '0' else {'fid': fid})
            if not isinstance(data, dict) or data.get('ok') not in (1, '1'):
                raise ProfileError('Profile change rejected')
            self._activate(self._fetch(self.state, expected=fid))
            self.just_checked = True

    def choose(self):
        if xbmc.Player().isPlaying():
            message_error(l.profile_playing)
            return
        names = {'0': l.no_profile, **self.state['names']}
        ids = list(names)
        index = xbmcgui.Dialog().select(l.choose_profile, list(names.values()),
                                        preselect=ids.index(self.state['fid']))
        if index >= 0 and ids[index] != self.state['fid']:
            self.switch(ids[index])
            return True
        return False


class SoapApi(object):
    EPISODES_URL = '/episodes/{0}/'

    LISTS_URL = {
        'all': '/soap/',
        'my': '/soap/my/',
        'all_last': '/episodes/new/',
        'my_last': '/episodes/new/my/',
        'continue': '/episodes/continue/',
        'alive_for_me': '/soap/top/alive/?exclude=my'
    }

    PLAY_EPISODES_URL = '/play/episode/{eid}/'
    SAVE_POSITION_URL = '/play/episode/{eid}/savets/'

    MOVIES_URL = '/movies/'
    POPULAR_MOVIES_URL = '/movies/popular/'
    MOVIE_DESCRIPTION_URL = '/movies/description/{mid}/'
    MOVIE_LIKE_URL = '/movies/like/{mid}/'
    MOVIE_WATCH_URL = '/movies/watch/{mid}/'
    MOVIE_UNWATCH_URL = '/movies/unwatch/{mid}/'
    MOVIE_SAVE_POSITION_URL = '/movies/savets/{mid}/'

    MARKER_URL = {
        'watch': '/soap/watch/{sid}/',
        'unwatch': '/soap/unwatch/{sid}/',
    }
    

    WATCHING_URL = {
        'serial': {
            'watch': '/episodes/watch/full/{sid}/',
            'unwatch': '/episodes/unwatch/full/{sid}/'
        },
        'season': {
            'watch': '/episodes/watch/full/{sid}/{season}/',
            'unwatch': '/episodes/unwatch/full/{sid}/{season}/'
        },
        'episode': {
            'watch': '/episodes/watch/{sid}/{season}/{episode}/',
            'unwatch': '/episodes/unwatch/{sid}/{season}/{episode}/'
        }
        
    }

    def __init__(self):
        credentials = KodiConfig.kodi_get_auth()
        self.client = SoapHttpClient(credentials['login'])
        self.auth = SoapAuth(self.client)
        self.config = SoapConfig()
        self._forbidden_saves = set()
        self.family = Family(self.client)
        with self.client.account.lock():
            self.auth.auth(credentials)

    @property
    def is_auth(self):
        return bool(self.client.token)

    def main(self):
        self.auth.message_till_days()

        rows = [
            MenuRow({'page': 'My', 'param': 'my'}, l.my_shows, is_folder=True),
            MenuRow({'page': 'All', 'param': 'my'}, l.all_shows, is_folder=True),
            MenuRow({'page': 'Continue', 'param': 'my'}, l.unfinished, is_folder=True),
            MenuRow({'page': 'AliveForMe', 'param': 'my'}, l.recommended, is_folder=True),
            MenuRow({'page': 'Movies'}, l.movies, is_folder=True),
        ]

        state = self.family.state
        if state and state['supported']:
            active = state['names'].get(state['fid'], l.no_profile)
            rows.append(MenuRow({'page': 'Family'}, l.current_profile.format(active), is_folder=True))
        return rows

    def movies_menu(self):
        return [MenuRow({'page': 'MovieList', 'param': kind, 'options': '{}'}, title, is_folder=True)
                for kind, title in [('latest', l.latest_movies), ('popular', l.popular_movies),
                                    ('favorite', l.favorite_movies), ('all', l.all_movies)]]

    MOVIE_TTL = 3600
    MOVIE_STALE_TTL = 86400
    DETAIL_TTL = 86400
    DETAIL_LIMIT = 100
    PAGE_SIZE = 100

    def _movie_changes(self):
        # Each field expires independently. A later fetch of either list wins for that list.
        changes = self.client.cache.get('movie_changes')
        cutoff = time.time() - self.MOVIE_STALE_TTL
        if not isinstance(changes, dict):
            return {}
        return {key: change for key, change in changes.items()
                if isinstance(change, list) and len(change) == 2
                and isinstance(change[0], (float, int)) and change[0] >= cutoff}

    def _movie_details(self):
        # One small profile-local file per listing, not a file lookup per movie.
        saved = self.client.cache.get('movie_details')
        if not isinstance(saved, dict):
            return {}
        now = time.time()
        return {key: entry for key, entry in saved.items()
                if isinstance(entry, dict) and isinstance(entry.get('data'), dict)
                and isinstance(entry.get('at'), (float, int)) and 0 <= now - entry['at'] < self.DETAIL_TTL}

    def _movies(self, kind):
        url = self.POPULAR_MOVIES_URL if kind == 'popular' else self.MOVIES_URL
        try:
            snapshot = self.client.catalog(url, self.MOVIE_TTL, self.MOVIE_STALE_TTL)
        except SoapException:
            message_error(l.movie_catalog_error)
            return []

        changes = self._movie_changes()
        details = self._movie_details()
        movies = []
        for row in snapshot['data']:
            try:
                movie = SoapMovie(row, self.config.russian_titles)
            except (ValueError, KeyError, TypeError, OverflowError):
                xbmc.log('Soap4.me skipped malformed movie', xbmc.LOGWARNING)
                continue
            detail = details.get(str(movie.mid))
            if detail:
                movie.enrich(detail['data'])
            for field in ('liked', 'watched'):
                change = changes.get('{}_{}'.format(movie.mid, field))
                if change and change[0] >= snapshot['at']:
                    row[field] = change[1]
                else:
                    row[field] = catalog.flag(row.get(field))
            if kind != 'favorite' or row.get('liked'):
                movies.append(movie)

        return movies

    def get_movies(self, kind, offset=0, options=None):
        movies = catalog.select(self._movies(kind), kind, options or {})
        offset = max(0, offset)
        end = offset + self.PAGE_SIZE
        rows = []
        state = {}
        if options is not None:
            state['options'] = catalog.encode(options)
            label = l.movie_options if movies else l.no_movies + ' · ' + l.movie_options
            if options:
                label += ' · ' + catalog.summary(options)
            rows.append(MenuRow(dict(state, page='MovieOptions', param=kind), label, is_folder=True))
        rows.extend(movie.menu() for movie in movies[offset:end])
        if end < len(movies):
            rows.append(MenuRow(dict(state, page='MovieList', param=kind, offset=str(end)),
                                l.next_page, is_folder=True))
        return rows

    def edit_movies(self, parts):
        current = catalog.decode(parts.options)
        options = catalog.edit(self._movies(parts.param), current)
        # Keep the editor out of the Back stack and store the selection in the directory URL.
        xbmcplugin.endOfDirectory(h, succeeded=False)
        if current != options:
            url = parts.uri({'page': 'MovieList', 'offset': '0', 'options': catalog.encode(options)})
            xbmc.executebuiltin('Container.Update({},replace)'.format(url))

    def movie_action(self, mid, action):
        urls = {
            'like': (self.MOVIE_LIKE_URL, {'do': 'like'}),
            'unlike': (self.MOVIE_LIKE_URL, {'do': 'unlike'}),
            'watch': (self.MOVIE_WATCH_URL, {}),
            'unwatch': (self.MOVIE_UNWATCH_URL, {})
        }
        url, params = urls[action]
        try:
            data = self.client.request(url.format(mid=mid), params)
        except SoapException:
            return False
        if not isinstance(data, dict) or data.get('ok') != 1:
            return False

        changes = self._movie_changes()
        field = 'liked' if action in ('like', 'unlike') else 'watched'
        changes['{}_{}'.format(mid, field)] = [time.time(), action in ('like', 'watch')]
        self.client.cache.set('movie_changes', changes)
        if action == 'watch':
            self.client.cache.rm('pos_movie_{}'.format(mid))
        return True

    def _save_position(self, url, params):
        # A 403 applies only to this item's savets endpoint for this invocation.
        if url in self._forbidden_saves:
            return False
        try:
            data = self.client.request(url, params)
        except SoapException as err:
            if err.code == 403:
                self._forbidden_saves.add(url)
            return False
        return isinstance(data, dict) and data.get('ok') == 1

    def save_movie_position(self, mid, position):
        return self._save_position(self.MOVIE_SAVE_POSITION_URL.format(mid=mid), {'time': int(position)})

    def _movie_detail(self, mid, playback=False):
        details = self._movie_details()
        key = str(mid)
        fields = details.get(key, {}).get('data', {})
        data = {}
        if playback or not fields:
            data = self.client.request(self.MOVIE_DESCRIPTION_URL.format(mid=mid))
            if (not isinstance(data, dict) or data.get('ok') in (0, '0')
                    or str(data.get('id', mid)) != key):
                raise SoapException('Invalid description')
            fresh = SoapMovie(dict(data, id=mid)).static_fields()
            if fresh:
                fields.update(fresh)
                details.pop(key, None)
                details[key] = {'at': time.time(), 'data': fields}
                if len(details) > self.DETAIL_LIMIT:
                    del details[next(iter(details))]
                self.client.cache.set('movie_details', details)
            elif not playback:
                raise SoapException('Empty description')

        # Preserve list-only fields when the description is sparse. Never fetch a list here.
        card = {}
        for url in (self.MOVIES_URL, self.POPULAR_MOVIES_URL):
            snapshot = self.client.cache.get(url)
            if not isinstance(snapshot, dict) or not isinstance(snapshot.get('data'), list):
                continue
            card = next((row for row in snapshot['data'] if isinstance(row, dict)
                         and str(row.get('id')) == key), {})
            if card:
                break
        if card:
            change = self._movie_changes().get('watched_' + key)
            if change and isinstance(snapshot.get('at'), (float, int)) and change[0] >= snapshot['at']:
                card['watched'] = change[1]
        if 'watched' in data:
            card['watched'] = data['watched']
        movie = SoapMovie(dict(card, id=mid), self.config.russian_titles)
        movie.enrich(fields)
        return movie, data

    def show_movie_info(self, mid):
        try:
            movie, _ = self._movie_detail(mid)
            state = self.family.check_scope()
            item = movie.playback_item()
            item.setPath('plugin://plugin.video.soap4.me/?page=PlayMovie&mid={}&scope={}'.format(mid, state['scope']))
            if not xbmcgui.Dialog().info(item):
                message_error(l.movie_info_error)
        except ProfileError:
            raise
        except (SoapException, RuntimeError):
            message_error(l.movie_info_error)

    def play_movie(self, mid):
        started = time.monotonic()
        try:
            movie, data = self._movie_detail(mid, playback=True)
            if not isinstance(data.get('stream_url'), str) or not data['stream_url']:
                raise SoapException('stream_url is missing')
            try:
                start_from = float(data.get('start_from') or 0)
                start_from = max(0, start_from)
            except (TypeError, ValueError):
                start_from = 0
            li = movie.playback_item()
            configure_movie_stream(li, data['stream_url'], self.config.movie_limit)
            xbmc.log('Soap4.me movie prepared {} ms'.format(int((time.monotonic() - started) * 1000)), xbmc.LOGDEBUG)
            SoapVideo('movie_{0}'.format(mid), data['stream_url'], start_from, li,
                      lambda: data.get('watched') in (1, '1') or self.movie_action(mid, 'watch'),
                      lambda pos: self.save_movie_position(mid, pos), self.client.cache, movie=True).play()
            return True
        except Exception as err:
            xbmc.log('Soap4.me play movie failed: ' + type(err).__name__, xbmc.LOGERROR)
            message_error(l.movie_playback_error)
            xbmcplugin.setResolvedUrl(h, False, xbmcgui.ListItem())
            return False

    def my_menu(self):
        return [
            MenuRow({'page': 'MyLast'}, _color('FFFFFFAA', l.last_20), is_folder=True,
                    meta={
                        'Date': (dt.datetime.now() + dt.timedelta(days=365)).strftime('%d-%m-%Y')
                    }),
        ]

    def my_new_menu(self):
        return [
            MenuRow({'page': 'MyNew'}, _color('FFEEEEAA', l.with_unwatched), is_folder=True,
                    meta={
                    'Date': (dt.datetime.now() + dt.timedelta(days=365)).strftime('%d-%m-%Y')
                })
        ]

    def all_menu(self):
        return [
            MenuRow({'page': 'AllLast'}, _color('FFFFFFAA', l.last_20), is_folder=True,
                    meta={
                        'Date': (dt.datetime.now() + dt.timedelta(days=365)).strftime('%d-%m-%Y')
                    })
        ]

    def get_list(self, sid, use_cache=True):
        url = self.LISTS_URL.get(sid, self.EPISODES_URL.format(sid))
        return self.client.catalog(url, 300 if use_cache else 0, episodes=sid not in self.LISTS_URL)['data']

    def get_serials(self, type, filters=None):
        if filters is None:
            filters = {}
            
        result = [
            SoapSerial(int(row['sid']), row).menu()
            for row in self.get_list(type)
        ]

        if filters.get('unwatched'):
            result = [s for s in result if not s.is_watched]

        if filters.get('hide_watched_finished'):
            result = [s for s in result if not (s.is_watched and s.is_finished)]

        return result

    def get_all_episodes(self, sid):
        return SoapEpisodes(sid, self.get_list(sid))


    def get_last_episodes(self, type):
        rows = list()
        config = SoapConfig()

        for data in self.get_list(type + "_last"):
            rows.extend(SoapEpisode(data).menu(config, True))

        return rows

    def get_continue_episodes(self):
        rows = list()
        config = SoapConfig()

        for data in self.get_list('continue', use_cache=False):
            rows.extend(SoapEpisode(data).menu(config, True))

        return rows


    def _get_video(self, sid, eid, ehash):
        myhash = (
            str(self.client.token) + \
            str(eid) + \
            str(sid) + \
            str(ehash)
        ).encode('utf-8')
        myhash = hashlib.md5(myhash).hexdigest()
        # myhash = hashlib.md5(
        #     str(self.client.token) + \
        #     str(eid) + \
        #     str(sid) + \
        #     str(ehash)
        # ).hexdigest()

        data = {
            "eid": eid,
            "hash": myhash
        }
        result = self.client.request(self.PLAY_EPISODES_URL.format(eid=eid), data)

        if not isinstance(result, dict) or result.get("ok", 0) == 0:
            raise SoapException("Bad getting videolink")

        return result

    def mark(self, kind, params, action, refresh=False):
        data = self.client.request(self.WATCHING_URL[kind][action].format(**params), params)
        if not isinstance(data, dict) or data.get('ok') != 1:
            return False
        self.client.cache.rm(self.EPISODES_URL.format(params['sid']))
        for key in ('all', 'my', 'all_last', 'my_last', 'alive_for_me'):
            self.client.cache.rm(self.LISTS_URL[key])
        if refresh:
            xbmc.executebuiltin('Container.Refresh')
        return True

    def save_position(self, eid, position):
        params = {
            'eid': eid,
            'time': int(position)
        }
        if not self._save_position(self.SAVE_POSITION_URL.format(eid=eid), params):
            return False
        xbmc.executebuiltin('Container.Refresh')
        return True

    def get_play(self, all_episodes, season, epnum, eid):
        ep_data, img = all_episodes.get_episode(season, epnum, eid)
        data = self._get_video(**ep_data)
        #li = xbmcgui.ListItem(data['title'], iconImage=img, thumbnailImage=img)
        li = xbmcgui.ListItem(data['title'])
        li.setArt({'icon':str(img)})
        li.setArt({'thumb':str(img)})
        sv = SoapVideo(
            ep_data['eid'],
            data['stream'],
            data['start_from'] or 0,
            li,
            lambda: self.mark('episode', {'sid': ep_data['sid'], 'season': season, 'episode': epnum},
                              'watch', refresh=True),
            lambda pos: self.save_position(ep_data['eid'], pos), self.client.cache
        )
        sv.play()

        return True

    def set_marker(self, sid, event):
        data = self.client.request(self.MARKER_URL[event].format(sid=sid), {'sid': sid})
        if not isinstance(data, dict) or data.get('ok') != 1:
            return False
        for key in ('all', 'my', 'my_last', 'alive_for_me'):
            self.client.cache.rm(self.LISTS_URL[key])
        return True

    def prepare_profile(self, parts, scope):
        choosing = parts is not None and parts.page == 'Family'
        self.family.bind(refresh=choosing)
        state = self.family.state
        if scope and scope != state['scope']:
            raise ProfileError('Stale listing')
        if not scope and state['names'] and (parts is None or parts.page in ('Play', 'PlayMovie')):
            raise ProfileError('Missing playback profile')
        if parts is not None:
            parts.scope = state['scope']

    def process(self, parts):
        if parts.page == 'Main' or parts.page is None:
            return self.main()
        elif parts.page == 'My':
            return self.my_menu() + \
                   self.my_new_menu() + \
                   self.get_serials('my', {'hide_watched_finished': self.config.hide_watched_finished})
        elif parts.page == 'MyNew':
            return self.my_menu() + \
                   self.get_serials('my', {'unwatched': True})
        elif parts.page == 'MyLast':
            return self.get_last_episodes('my')
        elif parts.page == 'All':
            return self.all_menu() + \
                   self.get_serials('all')
        elif parts.page == 'AliveForMe':
            return self.get_serials('alive_for_me')

        elif parts.page == 'AllLast':
            return self.get_last_episodes('all')
        elif parts.page == 'Continue':
            return self.get_continue_episodes()
        elif parts.page == 'Movies':
            return self.movies_menu()
        elif parts.page == 'MovieList':
            options = catalog.decode(parts.options) if parts.options is not None else None
            return self.get_movies(parts.param, int(parts.offset or 0), options)
        elif parts.page == 'MovieOptions':
            return self.edit_movies(parts)
        elif parts.page == 'PlayMovie':
            self.play_movie(to_int(parts.mid))
            return None

        elif parts.page == 'Serial':
            return self.get_serials(parts.sid)
        elif parts.page == 'Episodes':
            all_episodes = self.get_all_episodes(parts.sid)
            if not all_episodes.count_seasons():
                return []

            if parts.season is None:
                if self.config.list_unwatched_season and all_episodes.count_unwatched_seasons() >= 1:
                    try:
                        parts.season = str(all_episodes.first_unwatched_season())
                    except StopIteration:
                        pass

            if parts.season is None:
                if  all_episodes.count_seasons() > 1:
                    rows = all_episodes.list_seasons()
                    if self.config.reverse:
                        rows = rows[::-1]
                    return rows
                parts.season = all_episodes.first_season()

            rows = all_episodes.list_episodes(int(parts.season), self.config)
            if self.config.reverse:
                rows = rows[::-1]
            return rows
        elif parts.page == 'Play':
            all_episodes = self.get_all_episodes(parts.sid)

            if not self.get_play(all_episodes, parts.season, parts.epnum, parts.eid):
                 parts.page = 'Episodes'

                 rows = all_episodes.list_episodes(int(parts.season), self.config)
                 if self.config.reverse:
                     rows = rows[::-1]
                 return rows

        parts.clear()
        return self.main()


def kodi_draw_list(parts, rows):
    for row in rows:
        xbmcplugin.addDirectoryItem(*row.item(parts))

    xbmcplugin.addSortMethod(h, xbmcplugin.SORT_METHOD_UNSORTED)
    # Kodi sort methods only see this page and could move the navigation item.
    if parts.page != 'MovieList' or not (parts.offset or any(row.is_folder for row in rows)):
        xbmcplugin.addSortMethod(h, xbmcplugin.SORT_METHOD_LABEL)
        xbmcplugin.addSortMethod(h, xbmcplugin.SORT_METHOD_VIDEO_RATING)
        xbmcplugin.addSortMethod(h, xbmcplugin.SORT_METHOD_VIDEO_YEAR)
        xbmcplugin.addSortMethod(h, xbmcplugin.SORT_METHOD_DATE)
    xbmcplugin.setContent(h, 'movies' if parts.page == 'MovieList' else 'files')
    xbmcplugin.endOfDirectory(h, cacheToDisc=False)

class KodiUrl(object):
    __slots__ = ('page', 'param', 'sid', 'season', 'epnum', 'eid', 'mid', 'offset', 'options', 'scope')

    def __init__(self, params):
        for key in self.__slots__:
            setattr(self, key, params.get(key))

    @classmethod
    def init(cls):
        return cls(dict(urllib.parse.parse_qsl(sys.argv[2][1:], keep_blank_values=True)))

    def uri(self, link):
        params = dict([
            (key, link.get(key, getattr(self, key)))
            for key in self.__slots__
            if getattr(self, key) is not None or link.get(key) is not None
        ])

        return sys.argv[0] + "?{0}".format(urllib.parse.urlencode(params))

    def clear(self):
        for key in self.__slots__:
            setattr(self, key, None)

def kodi_parse_uri():
    #print "Soap: " + sys.argv[2] + ' $$$$$$'
    return [(a,urllib.parse.unquote(b)) for (a, b) in [p.split('=', 1) for p in sss.split('&')]]
    return urllib.parse.unquote(sys.argv[2])[6:].split("/")

def debug(func):
    if not DEBUG:
        return func

    def wrapper(*args, **kwargs):
        import pydevd
        pydevd.settrace('localhost', port=4242, stdoutToServer=True, stderrToServer=True)

        try:
            func(*args, **kwargs)
        except Exception as e:
            pydevd.stoptrace()
            raise

        pydevd.stoptrace()

    return wrapper


def run_action(api, action, param):
    if action in ('watch', 'unwatch'):
        return api.set_marker(int(param), action)
    if action in ('mark_watched', 'mark_unwatched'):
        params = dict(zip(('sid', 'season', 'episode'), map(to_int, param[1:].split('|'))))
        kind = {'A': 'serial', 'S': 'season'}.get(param[0], 'episode')
        return api.mark(kind, params, 'watch' if action == 'mark_watched' else 'unwatch')
    return api.movie_action(int(param), action[len('movie_'):])


@debug
def addon_main():
    action = sys.argv[1]
    if action == 'clearcache':
        try:
            clean_cache()
            message_ok(l.done)
        except (SoapException, OSError):
            message_error(l.error)
        return

    parts = None if action in ACTIONS else KodiUrl.init()
    try:
        api = SoapApi()
        if not api.is_auth:
            message_error(l.error_auth)
        else:
            scope = parts.scope if parts is not None else (sys.argv[3] if len(sys.argv) > 3 else None)
            api.prepare_profile(parts, scope)
        if api.is_auth and parts is None:
            if action == 'movie_info':
                api.show_movie_info(int(sys.argv[2]))
                return
            if run_action(api, action, sys.argv[2]):
                xbmc.executebuiltin('Container.Refresh')
                message_ok(l.done)
            else:
                message_error(l.error)
            return
        elif api.is_auth and parts.page == 'Family':
            changed = api.family.choose()
            xbmcplugin.endOfDirectory(h, succeeded=False)
            if changed:
                xbmc.executebuiltin('Container.Refresh')
            return
        elif api.is_auth:
            rows = api.process(parts)
            if rows is not None:
                api.family.check_scope()
                kodi_draw_list(parts, rows)
            return
    except (SoapException, OSError, ValueError) as err:
        xbmc.log('Soap4.me operation failed: ' + type(err).__name__, xbmc.LOGERROR)
        message_error(l.profile_error if isinstance(err, ProfileError) else l.error)

    if parts is not None:
        if parts.page in ('Play', 'PlayMovie'):
            xbmcplugin.setResolvedUrl(h, False, xbmcgui.ListItem())
        else:
            xbmcplugin.endOfDirectory(h, succeeded=False)


if __name__ == '__main__':
    addon_main()
