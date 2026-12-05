"""Bounded MarkdownV2 cards for scraped movie information and comments."""

import logging
from dataclasses import dataclass

from telegram.error import BadRequest
from telegram.helpers import escape_markdown


logger = logging.getLogger(__name__)
MESSAGE_LIMIT = 4096


@dataclass(frozen=True)
class FormattedMessage:
    markdown: str
    plain: str


def _units(text):
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def _clip(text, limit):
    if _units(text) <= limit:
        return text
    if limit <= 0:
        return ''
    used = 0
    for index, char in enumerate(text):
        used += 2 if ord(char) > 0xFFFF else 1
        if used > limit - 1:
            return text[:index].rstrip() + '…'
    return text


def _join(parts, separator='\n\n'):
    parts = list(parts)
    return FormattedMessage(separator.join(part.markdown for part in parts), separator.join(part.plain for part in parts))


def _text(value):
    value = str(value or '')
    return FormattedMessage(escape_markdown(value, version=2), value)


def _bold(value):
    text = _text(value)
    return FormattedMessage(f'*{text.markdown}*', text.plain)


def _italic(value):
    text = _text(value)
    return FormattedMessage(f'_{text.markdown}_', text.plain)


def _code(value):
    return FormattedMessage(f'`{escape_markdown(value, version=2, entity_type="code")}`', value)


def _quote(text):
    return FormattedMessage('\n'.join('>' + line for line in text.markdown.split('\n')), text.plain)


def _render_card(header, items, total, label, source, notices, shortened):
    sections = [header] if header is not None else []
    if notices:
        sections.append(_join((_italic(notice) for notice in notices), '\n'))
    for metadata, body in items:
        sections.append(_join([metadata, _quote(_text(body))], '\n'))
    omitted = total - len(items)
    notes = []
    if shortened:
        notes.append('长评已节选')
    if omitted:
        notes.append(f'另有 {omitted} 条{label}')
    if notes:
        sections.append(_italic('，'.join(notes) + '，完整内容见原页。'))
    if source is not None:
        sections.append(source)
    return _join(sections)


def _pack_reviews(header, items, label, source, notices=(), limit=MESSAGE_LIMIT):
    # Reserve the source link and omission notice before fitting any review.
    total = len(items)

    def render(selected, shortened):
        return _render_card(header, selected, total, label, source, notices, shortened)

    if _units(render([], False).plain) > limit:
        raise ValueError('Comment card metadata exceeds the Telegram message limit')
    selected = []
    shortened = False
    for metadata, original_body in items:
        body = _clip(original_body, limit + 1)
        candidate = render(selected + [(metadata, body)], shortened)
        if _units(candidate.plain) <= limit:
            selected.append((metadata, body))
            continue
        # Truncate plain text only, then rebuild whole Markdown entities.
        low, high = 1, min(_units(original_body), limit)
        best = ''
        while low <= high:
            middle = (low + high) // 2
            body = _clip(original_body, middle)
            candidate = render(selected + [(metadata, body)], True)
            if _units(candidate.plain) <= limit:
                best = body
                low = middle + 1
            else:
                high = middle - 1
        if _units(best) >= min(80, _units(original_body)):
            selected.append((metadata, best))
            shortened = True
        break
    return render(selected, shortened)


def _body(review):
    return str(review.get('comment') or '').replace('\r\n', '\n').replace('\r', '\n').strip()


def _author(review):
    name = review.get('author')
    return _clip(' '.join(name.split()), 80) if isinstance(name, str) else ''


def format_javdb_message(movie, reviews, *, notices=()):
    title = _clip(' '.join(str(movie['title']).split()), 400)
    code = _clip(' '.join(str(movie['code']).split()), 80)
    score = _clip(' '.join(str(movie['score']).split()), 120)
    url = 'https://javdb.com' + movie['href']
    header = _join([_join([_code(code), _bold(title)], '  '), _text(score), _text(url)], '\n')
    items = []
    for review in reviews:
        body = _body(review)
        if not body:
            continue
        metadata = [_bold(f'{len(items) + 1:02d}')]
        author = _author(review)
        if author:
            metadata.append(_bold(author))
        if review.get('stars'):
            metadata.append(_text(_clip(str(review['stars']), 20)))
        if review.get('time'):
            metadata.append(_italic(_clip(' '.join(str(review['time']).split()), 80)))
        items.append((_join(metadata, '  ·  '), body))
    notices = [_clip(str(notice), 300) for notice in notices if notice]
    return _pack_reviews(header, items, '短评', None, notices)


def format_jandan_message(reviews, source_url):
    items = []
    for review in reviews:
        body = _body(review)
        if not body:
            continue
        votes = f'⭕⭕[{review["positive"]}]  ·  ❌❌[{review["negative"]}]'
        metadata = [_bold(f'{len(items) + 1:02d}')]
        author = _author(review)
        if author:
            metadata.append(_bold(author))
        metadata.append(_text(votes))
        items.append((_join(metadata, '  ·  '), body))
    notices = () if items else ('暂无吐槽',)
    return _pack_reviews(None, items, '吐槽', _text(source_url), notices)


async def send_formatted_message(send, message, **kwargs):
    try:
        return await send(text=message.markdown, parse_mode='MarkdownV2', disable_web_page_preview=False, **kwargs)
    except BadRequest as exc:
        if "can't parse entities" not in str(exc).lower():
            raise
        logger.warning('Telegram rejected comment formatting; sending the plain-text card')
        return await send(text=message.plain, parse_mode=None, disable_web_page_preview=False, **kwargs)
