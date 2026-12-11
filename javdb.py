import io
import os
import re
import random
import logging
import math
import shutil
import subprocess
import tempfile
import time
from collections import deque
from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
from itertools import islice
from threading import Lock
from urllib.parse import urljoin, urlsplit
from curl_cffi import requests
from dotenv import load_dotenv, set_key
from bs4 import BeautifulSoup, Comment
from PIL import Image
from http_utils import fetch_response


_JAVDB_ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
load_dotenv(_JAVDB_ENV_PATH)
logger = logging.getLogger(__name__)
_JAVDB_BASE_URL = 'https://javdb.com'
_PREVIEW_WORKERS = 3
_MAX_IMAGE_PIXELS = 20_000_000
_PREVIEW_DOWNLOAD_POOL = ThreadPoolExecutor(max_workers=_PREVIEW_WORKERS, thread_name_prefix="javdb-preview")
_REVIEW_COOKIE_LOCK = Lock()
# Decimal bytes leave room below the cloud Bot API's 50 MB upload limit.
_MAX_PREVIEW_UPLOAD_BYTES = 49_000_000
_PREVIEW_ESTIMATED_BYTES = 45_000_000
_LAST_REVIEW_HREF = '/v/8w7Da'


class JavdbLoginRequiredError(ValueError):
    pass


class JavdbPreviewUnavailableError(ValueError):
    pass


class JavdbPreviewTooLargeError(JavdbPreviewUnavailableError):
    pass


@dataclass(frozen=True)
class _HlsVariant:
    url: str
    bandwidth: int
    average_bandwidth: int
    audio_url: str | None


def _fetch(url, *, error_message, timeout=(3, 30), cancel_event=None, **kwargs):
    def cancellable_request(**options):
        _check_download_cancelled(cancel_event)
        try:
            return requests.get(**options)
        except Exception:
            _check_download_cancelled(cancel_event)
            raise

    return fetch_response(
        requests.get if cancel_event is None else cancellable_request,
        url=url,
        attempts=4,
        timeout=timeout,
        error_message=error_message,
        impersonate='chrome',
        **kwargs,
    )


def _get_review_cookies():
    cookies = requests.Cookies()
    cookie_header = os.getenv('JAVDB_COOKIE', '').strip()
    if not cookie_header:
        return cookies
    parsed = SimpleCookie()
    try:
        parsed.load(cookie_header)
    except CookieError:
        raise ValueError('JAVDB_COOKIE 格式无效，请填写浏览器请求中的 Cookie 值。') from None
    if not parsed:
        raise ValueError('JAVDB_COOKIE 格式无效，请填写浏览器请求中的 Cookie 值。')
    for name, morsel in parsed.items():
        cookies.set(name, morsel.value, domain='javdb.com', path='/', secure=True)
    return cookies


def _save_refreshed_review_cookie(response, request_cookies):
    response_url = urlsplit(response.url)
    if response_url.scheme != 'https' or response_url.hostname != 'javdb.com':
        return
    headers = getattr(response, 'headers', None)
    if headers is None:
        return
    # curl_cffi 0.14's response.cookies omits expiry and leaves host-only domains
    # empty. Read Set-Cookie directly to preserve those attributes.
    for header in headers.get_list('set-cookie'):
        parsed = SimpleCookie()
        try:
            parsed.load(header)
        except CookieError:
            continue
        cookie = parsed.get('_jdb_session')
        if cookie is None or not cookie.value:
            continue
        domain = (cookie['domain'] or response_url.hostname).lstrip('.').lower()
        if domain != 'javdb.com' or cookie['path'] != '/':
            continue
        try:
            if cookie['max-age']:
                if int(cookie['max-age']) <= 0:
                    continue
            elif cookie['expires'] and parsedate_to_datetime(cookie['expires']).timestamp() <= time.time():
                continue
        except (TypeError, ValueError, OverflowError):
            continue
        if cookie.value == request_cookies.get('_jdb_session'):
            return
        updated = SimpleCookie({item.name: item.value for item in request_cookies.jar})
        updated['_jdb_session'] = cookie.value
        cookie_header = '; '.join(item.OutputString() for item in updated.values())
        os.environ['JAVDB_COOKIE'] = cookie_header
        try:
            set_key(_JAVDB_ENV_PATH, 'JAVDB_COOKIE', cookie_header)
        except OSError:
            logger.warning('Could not save refreshed JavDB cookie to .env; keeping it in memory')
            return
        try:
            os.chmod(_JAVDB_ENV_PATH, 0o600)
        except OSError:
            logger.warning('JavDB cookie saved, but could not restrict .env permissions to owner-only')
            return
        logger.info('JavDB login cookie refreshed and saved')
        return


def refresh_javdb_session():
    if os.getenv('JAVDB_COOKIE', '').strip():
        get_javdb_reviews(_LAST_REVIEW_HREF)


def download_javdb_img(url):
    logger.info("Downloading JavDB image...")
    name = url.split("/")[-1]
    response = _fetch(
        url,
        error_message=f'Failed to download javdb image {name}',
        retry_delay=2,
    )
    try:
        with Image.open(io.BytesIO(response.content)) as image:
            if image.width * image.height > _MAX_IMAGE_PIXELS:
                raise Image.DecompressionBombError('JavDB image exceeds the decode limit')
            image.load()
    except Image.DecompressionBombError:
        raise ValueError('JavDB image is too large to decode safely') from None
    except (OSError, ValueError, SyntaxError):
        raise ValueError('JavDB image response is not a valid image') from None
    return response.content


def _check_download_cancelled(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError('JavDB preview download cancelled')


def _ordered_downloads(download, items, *, cancel_event=None):
    # Bound queued work and memory as well as active requests, preserving order.
    items = iter(items)
    pending = deque()
    try:
        for item in islice(items, _PREVIEW_WORKERS):
            _check_download_cancelled(cancel_event)
            pending.append(_PREVIEW_DOWNLOAD_POOL.submit(download, item))
        while pending:
            _check_download_cancelled(cancel_event)
            result = pending.popleft().result()
            _check_download_cancelled(cancel_event)
            yield result
            for item in islice(items, 1):
                _check_download_cancelled(cancel_event)
                pending.append(_PREVIEW_DOWNLOAD_POOL.submit(download, item))
    finally:
        for future in pending:
            future.cancel()


def download_javdb_imgs(urls):
    def download_preview_image(url):
        try:
            return download_javdb_img(url)
        except ValueError as exc:
            logger.warning('Skipping unavailable JavDB preview image %s: %s', url, exc)
            return None

    # Keep one result per URL so skipping a failed image preserves their order.
    return list(_ordered_downloads(download_preview_image, urls))


def _movie_id(href):
    url = urlsplit(href)
    if (url.scheme or url.netloc) and (url.scheme != 'https' or url.netloc.lower() != 'javdb.com'):
        raise ValueError('Invalid JavDB movie URL')
    movie_match = re.fullmatch(r'/v/([A-Za-z0-9]+)', url.path.rstrip('/'))
    if not movie_match:
        raise ValueError('Invalid JavDB movie URL')
    return movie_match.group(1)


def _media_url(base_url, href, *, same_origin=False):
    if not isinstance(href, str) or not href.strip():
        raise ValueError('Invalid JavDB media URL')
    url = urljoin(base_url, href.strip())
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Invalid JavDB media URL')
    if same_origin and parsed.netloc.lower() != 'javdb.com':
        raise ValueError('Unexpected JavDB media host')
    return url


def _is_login_url(url):
    return urlsplit(url).path.rstrip('/') in ('/login', '/sign_in', '/users/sign_in')


def _parse_movie_page(response):
    if _is_login_url(response.url):
        raise JavdbLoginRequiredError('JavDB 未接受当前登录状态，请更新 Cookie 后重试。')
    soup = BeautifulSoup(response.text, 'html.parser')
    if soup.select_one('#challenge-form, #challenge-running') or (
        soup.title and 'Just a moment' in soup.title.get_text()
    ):
        raise ValueError('Failed to fetch JavDB page: Cloudflare verification required')
    return soup


def get_javdb_movie_page(href):
    movie_url = _JAVDB_BASE_URL + '/v/' + _movie_id(href)
    with _REVIEW_COOKIE_LOCK:
        try:
            cookies = _get_review_cookies()
        except ValueError:
            logger.warning('Invalid JavDB cookie configuration; fetching public movie page')
            cookies = requests.Cookies()
        response = _fetch(
            movie_url,
            error_message='Failed to fetch JavDB movie',
            headers={'Referer': _JAVDB_BASE_URL + '/'},
            cookies=cookies,
        )
        try:
            page = _parse_movie_page(response)
        except JavdbLoginRequiredError:
            if not cookies:
                raise
            logger.warning('JavDB rejected login; fetching public movie previews without cookies')
            cookies = requests.Cookies()
            response = _fetch(
                movie_url,
                error_message='Failed to fetch public JavDB movie',
                headers={'Referer': _JAVDB_BASE_URL + '/'},
                cookies=cookies,
            )
            page = _parse_movie_page(response)
        # A playable preview confirms login; a public or empty page does not.
        if cookies and page.select_one('video[data-url]'):
            _save_refreshed_review_cookie(response, cookies)
        return page


def _hls_attributes(line):
    # Consume entire quoted values so commas in a URI cannot become attributes.
    source = line.partition(':')[2]
    attributes = {}
    position = 0
    while position < len(source):
        match = re.match(r'\s*([A-Z0-9-]+)=(?:"([^"]*)"|([^",]*))(?:,|$)', source[position:])
        if match is None or match.group(1) in attributes:
            raise ValueError('JavDB preview playlist has invalid attributes')
        attributes[match.group(1)] = match.group(2) if match.group(2) is not None else match.group(3).strip()
        position += match.end()
    return attributes


def _hls_lines(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or lines[0] != '#EXTM3U':
        raise ValueError('JavDB preview playlist uses an unsupported format')
    return lines[1:]


def _hls_variants(text, playlist_url):
    lines = _hls_lines(text)
    if not any(line.startswith('#EXT-X-STREAM-INF:') for line in lines):
        return []
    variants = []
    audio_tracks = []
    pending = None
    for line in lines:
        if line.startswith('#EXT-X-MEDIA:'):
            attributes = _hls_attributes(line)
            if attributes.get('TYPE') == 'AUDIO':
                audio_tracks.append(attributes)
        elif line.startswith('#EXT-X-STREAM-INF:'):
            if pending is not None:
                raise ValueError('JavDB preview variant is missing its playlist URL')
            pending = _hls_attributes(line)
            bandwidth = pending.get('BANDWIDTH', '')
            if not re.fullmatch(r'[0-9]+', bandwidth) or int(bandwidth) <= 0:
                raise ValueError('JavDB preview variant has missing or invalid BANDWIDTH')
        elif not line.startswith('#'):
            if pending is None:
                raise ValueError('JavDB preview master playlist has an unexpected URL')
            variants.append((_media_url(playlist_url, line), pending))
            pending = None
    if pending is not None:
        raise ValueError('JavDB preview variant is missing its playlist URL')
    result = []
    for variant_url, attributes in variants:
        bandwidth = int(attributes['BANDWIDTH'])
        average = attributes.get('AVERAGE-BANDWIDTH', '')
        average = int(average) if re.fullmatch(r'[0-9]+', average) else bandwidth
        if not 0 < average <= bandwidth:
            average = bandwidth
        audio_url = None
        audio_group = attributes.get('AUDIO')
        if audio_group is not None:
            tracks = [track for track in audio_tracks if track.get('GROUP-ID') == audio_group]
            if not tracks:
                raise ValueError('JavDB preview variant is missing its audio group')
            track = max(tracks, key=lambda track: (track.get('DEFAULT') == 'YES', track.get('AUTOSELECT') == 'YES'))
            if 'URI' in track:
                audio_url = _media_url(playlist_url, track['URI'])
        result.append(_HlsVariant(variant_url, bandwidth, average, audio_url))
    return sorted(result, key=lambda variant: variant.bandwidth, reverse=True)


def _hls_duration(text):
    durations = []
    segments = 0
    for line in _hls_lines(text):
        if line.startswith('#EXTINF:'):
            try:
                duration = float(line.partition(':')[2].partition(',')[0])
            except ValueError:
                raise ValueError('JavDB preview playlist has an invalid duration') from None
            if not math.isfinite(duration) or duration <= 0:
                raise ValueError('JavDB preview playlist has an invalid duration')
            durations.append(duration)
        elif not line.startswith('#'):
            segments += 1
    if not durations:
        return None
    if len(durations) != segments:
        raise ValueError('JavDB preview playlist has incomplete segment durations')
    duration = sum(durations)
    if not math.isfinite(duration):
        raise ValueError('JavDB preview playlist has an invalid duration')
    return duration


def _iter_hls_media_playlists(playlist_url, referer, cookies, *, cancel_event=None, cache=None,
                            visited=frozenset(), variant=None, estimate_size=True, depth=0):
    _check_download_cancelled(cancel_event)
    if playlist_url in visited:
        raise ValueError('JavDB preview playlists contain a cycle')
    if depth >= 5:
        raise ValueError('JavDB preview playlists are nested too deeply')
    if cache is None:
        cache = {}
    if playlist_url not in cache:
        playlist = _fetch(
            playlist_url,
            error_message='Failed to fetch JavDB preview playlist',
            headers={'Referer': referer},
            cookies=cookies,
            cancel_event=cancel_event,
        )
        final_url = _media_url(playlist_url, playlist.url)
        cache[playlist_url] = playlist.text, final_url
    text, final_url = cache[playlist_url]
    if final_url in visited:
        raise ValueError('JavDB preview playlists contain a cycle')
    variants = _hls_variants(text, final_url)
    if variants:
        for candidate in variants:
            yield from _iter_hls_media_playlists(
                candidate.url, final_url, cookies, cancel_event=cancel_event, cache=cache,
                visited=visited | {playlist_url, final_url}, variant=candidate, estimate_size=estimate_size,
                depth=depth + 1,
            )
        return
    if estimate_size and variant is not None:
        duration = _hls_duration(text)
        if duration is not None:
            # HLS variant bandwidth already includes the selected audio rendition.
            estimated_bytes = variant.average_bandwidth * duration / 8
            if estimated_bytes > _PREVIEW_ESTIMATED_BYTES:
                logger.info('Skipping JavDB preview %s bps: estimated %.1f MB for %.1f seconds',
                            variant.bandwidth, estimated_bytes / 1_000_000, duration)
                return
            logger.info('Selected JavDB preview %s bps: estimated %.1f MB for %.1f seconds',
                        variant.bandwidth, estimated_bytes / 1_000_000, duration)
        else:
            logger.info('Selected JavDB preview %s bps; duration unavailable, enforcing download size limit',
                        variant.bandwidth)
    yield text, final_url, variant.audio_url if variant is not None else None


def _fetch_hls_media_playlist(playlist_url, referer, cookies, *, cancel_event=None, cache=None):
    # Audio groups need only their default/highest track; the combined size is
    # enforced by the caller when downloading the video and audio streams.
    return next(_iter_hls_media_playlists(
        playlist_url, referer, cookies, cancel_event=cancel_event, cache=cache, estimate_size=False,
    ))


def _parse_hls_playlist(text, playlist_url):
    sequence = 0
    key_url = None
    fixed_iv = None
    segments = []
    for line in _hls_lines(text):
        if line.startswith(('#EXT-X-STREAM-INF:', '#EXT-X-BYTERANGE:', '#EXT-X-MAP:')):
            raise ValueError('JavDB preview playlist uses an unsupported format')
        if line.startswith('#EXT-X-MEDIA-SEQUENCE:'):
            value = line.partition(':')[2]
            if not value.isdecimal() or segments:
                raise ValueError('JavDB preview playlist has an invalid media sequence')
            sequence = int(value)
        elif line.startswith('#EXT-X-KEY:'):
            attributes = _hls_attributes(line)
            if attributes.get('METHOD') != 'AES-128' or (
                attributes.get('KEYFORMAT', 'identity') != 'identity'
            ):
                raise ValueError('JavDB preview playlist uses an unsupported format')
            key_url = _media_url(playlist_url, attributes.get('URI'))
            iv = attributes.get('IV', '')
            if iv and not re.fullmatch(r'0[xX][0-9A-Fa-f]{1,32}', iv):
                raise ValueError('JavDB preview playlist has an invalid IV')
            fixed_iv = int(iv, 16) if iv else None
        elif not line.startswith('#'):
            if key_url is None:
                raise ValueError('JavDB preview playlist is missing an encryption key')
            iv = fixed_iv if fixed_iv is not None else sequence
            if iv >= 1 << 128:
                raise ValueError('JavDB preview playlist has an invalid IV')
            segments.append((_media_url(playlist_url, line), key_url, iv))
            sequence += 1
    if not segments:
        raise ValueError('JavDB preview playlist has no segments')
    return segments


def _decrypt_hls_segment(segment, key, iv):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    if not segment or len(segment) % 16 or len(key) != 16 or not 0 <= iv < 1 << 128:
        raise ValueError('JavDB preview segment has an unexpected size or encryption parameters')
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv.to_bytes(16, 'big'))).decryptor()
    decrypted = decryptor.update(segment) + decryptor.finalize()
    padding = decrypted[-1]
    if not 1 <= padding <= 16 or decrypted[-padding:] != bytes([padding]) * padding:
        raise ValueError('JavDB preview video could not be decrypted')
    return decrypted[:-padding]


def _download_hls_media(text, playlist_url, cookies, destination, *, cancel_event=None, max_bytes=None):
    segments = _parse_hls_playlist(text, playlist_url)
    keys = {}
    for _, key_url, _ in segments:
        if key_url not in keys:
            _check_download_cancelled(cancel_event)
            key = _fetch(
                key_url,
                error_message='Failed to fetch JavDB preview key',
                headers={'Referer': playlist_url},
                cookies=cookies,
                cancel_event=cancel_event,
            ).content
            if len(key) != 16:
                raise ValueError('JavDB preview key has an unexpected size')
            keys[key_url] = key

    def download_segment(segment):
        _check_download_cancelled(cancel_event)
        segment_url, key_url, iv = segment
        response = _fetch(
            segment_url,
            timeout=(3, 60),
            error_message='Failed to download JavDB preview segment',
            headers={'Referer': playlist_url},
            cookies=cookies,
            cancel_event=cancel_event,
        )
        _check_download_cancelled(cancel_event)
        return _decrypt_hls_segment(response.content, keys[key_url], iv)

    with open(destination, 'wb') as source_file:
        written = 0
        for segment in _ordered_downloads(download_segment, segments, cancel_event=cancel_event):
            written += len(segment)
            if max_bytes is not None and written > max_bytes:
                raise JavdbPreviewTooLargeError('预告片超过 Telegram 的大小限制。')
            source_file.write(segment)


def download_javdb_preview_video(href, *, page=None, cancel_event=None):
    _check_download_cancelled(cancel_event)
    movie_url = _JAVDB_BASE_URL + '/v/' + _movie_id(href)
    if not _get_review_cookies():
        raise JavdbLoginRequiredError('JavDB 预告片需要登录，尚未配置登录状态。')
    if page is None:
        page = get_javdb_movie_page(href)
    preview_video = page.select_one('video[data-url]')
    if preview_video is None:
        if page.select_one('a.preview-video-container[href="/login"]') or (
            'This content requires login to view' in page.get_text(' ', strip=True)
        ):
            raise JavdbLoginRequiredError('JavDB 未接受当前登录状态，请更新 Cookie 后重试。')
        raise JavdbPreviewUnavailableError('这部影片没有预告片。')
    token = page.select_one('meta[name="csrf-token"][content]')
    if token is None or not token['content']:
        raise ValueError('Failed to fetch JavDB preview video: missing CSRF token')
    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg is None:
        raise ValueError('FFmpeg is required for JavDB preview videos; install it on the bot server')
    preview_url = _media_url(movie_url, preview_video['data-url'], same_origin=True)
    with _REVIEW_COOKIE_LOCK:
        _check_download_cancelled(cancel_event)
        cookies = _get_review_cookies()
        if not cookies:
            raise JavdbLoginRequiredError('JavDB 预告片需要登录，尚未配置登录状态。')
        preview = _fetch(
            preview_url,
            error_message='Failed to fetch JavDB preview video',
            headers={
                'Referer': movie_url,
                'X-CSRF-Token': token['content'],
                'Accept': 'application/json',
            },
            cookies=cookies,
            allow_redirects=False,
            cancel_event=cancel_event,
        )
        if _is_login_url(preview.url) or (
            300 <= getattr(preview, 'status_code', 200) < 400
            and _is_login_url(urljoin(preview_url, preview.headers.get('Location', '')))
        ):
            raise JavdbLoginRequiredError('JavDB 未接受当前登录状态，请更新 Cookie 后重试。')
        try:
            playlist_url = _media_url(movie_url, preview.json()['url'], same_origin=True)
        except (ValueError, KeyError, TypeError):
            raise ValueError('Failed to fetch JavDB preview video: invalid preview response') from None
        _save_refreshed_review_cookie(preview, cookies)
        cookies = _get_review_cookies()
    cache = {}
    for playlist_text, media_url, audio_url in _iter_hls_media_playlists(
        playlist_url, movie_url, cookies, cancel_event=cancel_event, cache=cache,
    ):
        try:
            with tempfile.TemporaryDirectory() as directory:
                source = os.path.join(directory, 'preview.ts')
                output = os.path.join(directory, 'preview.mp4')
                _download_hls_media(
                    playlist_text, media_url, cookies, source,
                    cancel_event=cancel_event, max_bytes=_MAX_PREVIEW_UPLOAD_BYTES,
                )
                command = [ffmpeg, '-nostdin', '-y', '-loglevel', 'error', '-i', source]
                if audio_url is not None:
                    audio_text, audio_url, nested_audio = _fetch_hls_media_playlist(
                        audio_url, media_url, cookies, cancel_event=cancel_event, cache=cache,
                    )
                    if nested_audio is not None:
                        raise ValueError('JavDB preview audio playlist has an unsupported audio group')
                    audio_source = os.path.join(directory, 'audio.ts')
                    remaining = _MAX_PREVIEW_UPLOAD_BYTES - os.path.getsize(source)
                    _download_hls_media(
                        audio_text, audio_url, cookies, audio_source,
                        cancel_event=cancel_event, max_bytes=remaining,
                    )
                    command.extend(['-i', audio_source, '-map', '0:v:0', '-map', '1:a:0'])
                command.extend(['-c', 'copy', '-movflags', '+faststart', output])
                _check_download_cancelled(cancel_event)
                result = subprocess.run(command, capture_output=True, text=True, timeout=120)
                if result.returncode != 0:
                    logger.warning('ffmpeg could not remux JavDB preview: %s', result.stderr.strip()[-300:])
                    raise ValueError('Failed to prepare JavDB preview video')
                _check_download_cancelled(cancel_event)
                size = os.path.getsize(output)
                if not size:
                    raise ValueError('JavDB preview video is empty')
                if size > _MAX_PREVIEW_UPLOAD_BYTES:
                    raise JavdbPreviewTooLargeError('预告片超过 Telegram 的大小限制。')
                with open(output, 'rb') as output_file:
                    video = output_file.read(_MAX_PREVIEW_UPLOAD_BYTES + 1)
                if len(video) > _MAX_PREVIEW_UPLOAD_BYTES:
                    raise JavdbPreviewTooLargeError('预告片超过 Telegram 的大小限制。')
                logger.info('JavDB preview prepared for upload: %.1f MB', len(video) / 1_000_000)
                return video
        except JavdbPreviewTooLargeError:
            logger.info('JavDB preview exceeded the upload limit; trying the next lower bitrate')
    raise JavdbPreviewTooLargeError('这部预告片没有符合 Telegram 大小限制的版本，暂时无法发送。')


def get_javdb_ranking(filtered):
    filtered = set(filtered)
    res = _fetch(
        _JAVDB_BASE_URL + '/rankings/movies?p=daily&t=censored',
        error_message='Failed to fetch JavDB ranking',
    )
    soup = _parse_movie_page(res)
    movie_container = soup.select_one('div.movie-list')
    if movie_container is None:
        raise ValueError('HTML parsing failed, target element not found.')
    movie_list = []
    valid_count = 0
    for movie in movie_container.select('div.item'):
        link = movie.select_one('a[href][title]')
        image = movie.select_one('div.cover img')
        code = movie.select_one('div.video-title strong')
        score = movie.select_one('div.score span.value')
        if any(node is None for node in (link, image, code, score)):
            continue
        code = code.get_text(strip=True)
        score_raw = score.get_text(' ', strip=True).replace('\xa0', ' ')
        score_match = re.match(r'^(\d+(?:\.\d+)?)', score_raw)
        if not code or not link['title'].strip() or score_match is None:
            continue
        try:
            href = '/v/' + _movie_id(link['href'])
            img_src = _media_url(_JAVDB_BASE_URL, image.get('data-src') or image.get('src'))
        except ValueError:
            continue
        valid_count += 1
        if code not in filtered:
            score_stars = int(float(score_match.group(1)) + 0.5) * '⭐'
            movie_list.append({
                'href': href,
                'title': link['title'].strip(),
                'img_src': img_src,
                'code': code,
                'score': score_stars + ' ' + score_raw,
            })
    if movie_list:
        return random.choice(movie_list)
    if valid_count:
        raise ValueError('没有了，歇会儿吧')
    raise ValueError('HTML parsing failed, no valid JavDB movies found.')


def get_javdb_preview(href, *, page=None):
    movie_url = _JAVDB_BASE_URL + '/v/' + _movie_id(href)
    if page is None:
        page = get_javdb_movie_page(href)
    preview_container = page.select_one('div.tile-images.preview-images')
    if preview_container is None:
        return []
    image_urls = []
    seen = set()
    for image in preview_container.select('a.tile-item[href]'):
        if image.find_parent('div', class_='tile-images') is not preview_container:
            continue
        try:
            image_url = _media_url(movie_url, image['href'])
        except ValueError:
            continue
        parsed_url = urlsplit(image_url)
        if parsed_url.hostname == 'javdb.com' and re.fullmatch(r'/v/[A-Za-z0-9]+/?', parsed_url.path):
            continue
        if image_url not in seen:
            seen.add(image_url)
            image_urls.append(image_url)
    # Keep the cover at the end, including when there are no preview images.
    return image_urls[1:] + image_urls[:1]


def get_javdb_reviews(href):
    # Serialize reads and cookie rotation so parallel commands cannot save stale cookies.
    with _REVIEW_COOKIE_LOCK:
        return _get_javdb_reviews(href)


def _review_author(item):
    title = item.select_one('.review-title')
    if title is None:
        return ''
    for link in title.select('a[href]'):
        try:
            url = urlsplit(link.get('href') or '')
        except ValueError:
            continue
        if not url.path.startswith('/users/') or _is_login_url(url.path):
            continue
        if url.netloc and url.hostname != 'javdb.com':
            continue
        name = link.get_text(' ', strip=True)
        if name:
            return name
    name = title.select_one('.user-name, .username')
    if name is not None and name.get_text(strip=True):
        return name.get_text(' ', strip=True)
    # Current review fragments put the author in a direct text node, with
    # ratings, badges and dates in child elements. Do not mix their text in.
    return ' '.join(
        str(text).strip() for text in title.find_all(string=True, recursive=False)
        if not isinstance(text, Comment) and str(text).strip()
    )


def _get_javdb_reviews(href):
    global _LAST_REVIEW_HREF
    movie_id = _movie_id(href)
    movie_url = _JAVDB_BASE_URL + '/v/' + movie_id
    cookies = _get_review_cookies()
    if not cookies:
        raise JavdbLoginRequiredError('JavDB 评论需要登录，尚未配置登录状态。')
    res = _fetch(
        movie_url + '/reviews/lastest',
        error_message='Failed to fetch JavDB reviews',
        headers={
            'Referer': movie_url,
        },
        cookies=cookies,
    )
    soup = _parse_movie_page(res)
    # Review fragments may omit ids; the "more reviews" row shares this class.
    items = soup.select('dt.review-item:not(.more)')
    results = []
    for item in items:
        content = item.select_one('.content')
        if content is None:
            continue
        comment = content.get_text('\n', strip=True)
        if not comment:
            continue
        stars = len(item.select('.score-stars .icon-star:not(.gray)')) * '❤'
        time_element = item.select_one('.time')
        time_text = time_element.get_text(strip=True) if time_element else ''
        review = {
            "stars": stars,
            "time": time_text,
            "comment": comment
        }
        author = _review_author(item)
        if author:
            review['author'] = author
        results.append(review)
    if not results:
        if soup.select_one('form[action*="/login"], form[action*="/sign_in"]') or (
            'This content requires login to view' in soup.get_text(' ', strip=True)
        ):
            raise JavdbLoginRequiredError('JavDB 未接受当前登录状态，请更新 Cookie 后重试。')
    if results:
        _save_refreshed_review_cookie(res, cookies)
        _LAST_REVIEW_HREF = '/v/' + movie_id
    return results
