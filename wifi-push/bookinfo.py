"""Title, author and cover for the article list. Reads only the chosen file; covers are cached on this Mac."""
import fcntl
import hashlib
import json
import posixpath
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import kindle_push as kp
import languages
import names

COVERS = kp.DATA / 'covers'
NS = {'opf': 'http://www.idpf.org/2007/opf', 'dc': 'http://purl.org/dc/elements/1.1/',
      'c': 'urn:oasis:names:tc:opendocument:xmlns:container'}
IMAGE = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}
def cache_path(source, suffix):
    stat = source.stat()
    key = hashlib.sha1(f'{source}|{stat.st_mtime_ns}|{stat.st_size}'.encode()).hexdigest()[:20]
    return COVERS / (key + suffix)


def epub_info(source):
    with zipfile.ZipFile(source) as book:
        container = ElementTree.fromstring(book.read('META-INF/container.xml'))
        rootfile = container.find('.//c:rootfile', NS)
        opf_path = rootfile.get('full-path')
        opf = ElementTree.fromstring(book.read(opf_path))
        title = (opf.findtext('.//dc:title', '', NS) or '').strip()
        author = (opf.findtext('.//dc:creator', '', NS) or '').strip()
        items = {i.get('id'): i for i in opf.iterfind('.//opf:manifest/opf:item', NS)}
        cover = next((i for i in items.values() if 'cover-image' in (i.get('properties') or '').split()), None)
        if cover is None:
            meta = opf.find(".//opf:metadata/opf:meta[@name='cover']", NS)
            if meta is not None:
                # Often the item id; in hand-made books sometimes the image's file name instead.
                name = meta.get('content') or ''
                # `is None`, not `or`: an element without children counts as false.
                cover = items.get(name)
                if cover is None:
                    cover = next((i for i in items.values() if posixpath.basename(i.get('href', '')) == name), None)
        if cover is None:
            cover = guide_cover(book, opf, opf_path, items)
        if cover is None:
            cover = next((i for i in items.values() if (i.get('media-type') or '').startswith('image/')
                          and 'cover' in (i.get('id', '') + i.get('href', '')).lower()), None)
        cover_file = None
        if cover is not None and (cover.get('media-type') or '').startswith('image/'):
            href = posixpath.normpath(posixpath.join(posixpath.dirname(opf_path), cover.get('href')))
            suffix = Path(href).suffix.lower()
            if suffix in IMAGE:
                target = cache_path(source, suffix)
                if not target.exists():
                    data = book.read(href)
                    if len(data) <= 8 * 1024 * 1024:
                        COVERS.mkdir(parents=True, exist_ok=True, mode=0o700)
                        target.write_bytes(data)
                cover_file = str(target) if target.exists() else None
        # Size of the text documents, for a rough translation time.
        text_size = sum(i.file_size for i in book.infolist() if i.filename.lower().endswith(('.xhtml', '.html', '.htm')))
    return {'title': title, 'author': author, 'cover': cover_file, 'textSize': text_size}


def guide_cover(book, opf, opf_path, items):
    """The first image on the page the guide marks as the cover."""
    reference = opf.find(".//opf:guide/opf:reference[@type='cover']", NS)
    if reference is None:
        return None
    page = posixpath.normpath(posixpath.join(posixpath.dirname(opf_path), reference.get('href', '').split('#')[0]))
    try:
        html = book.read(page).decode('utf-8', 'replace')
    except KeyError:
        return None
    found = re.search(r'<(?:img[^>]+src|image[^>]+href)\s*=\s*["\']([^"\']+)', html, re.I)
    if not found:
        return None
    target = posixpath.normpath(posixpath.join(posixpath.dirname(page), found.group(1)))
    base = posixpath.dirname(opf_path)
    return next((i for i in items.values()
                 if posixpath.normpath(posixpath.join(base, i.get('href', ''))) == target), None)


def markdown_info(source):
    text = source.read_text(encoding='utf-8', errors='replace')[:4000]
    front = re.match(r'---\n(.*?)\n---', text, re.S)
    fields = dict(re.findall(r'^(title|author):\s*["\']?(.+?)["\']?\s*$', front.group(1), re.M)) if front else {}
    heading = re.search(r'^#\s+(.+)$', text, re.M)
    return {'title': fields.get('title') or (heading.group(1).strip() if heading else ''),
            'author': fields.get('author', ''), 'cover': None}


NAMES_CACHE = kp.DATA / 'book-info-names.json'


def kept_title(source, title):
    """The title to show: a rename should not be undone by the title stored in the book.

    The app rereads a book's info right after renaming it. The same file (same inode) now has
    a different name; remembering what was shown keeps the new name, while a changed file
    starts over from the title inside the book.
    """
    try:
        stat = source.stat()
        key = f'{stat.st_dev}:{stat.st_ino}'
        with open(NAMES_CACHE.with_suffix('.lock'), 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                cache = json.loads(NAMES_CACHE.read_text())
            except (OSError, ValueError):
                cache = {}
            seen = cache.get(key)
            same = bool(seen and seen.get('size') == stat.st_size and seen.get('mtime') == stat.st_mtime_ns)
            if same and seen.get('name') != source.name and seen.get('title') == title:
                shown = source.stem
            elif same:
                shown = seen.get('shown') or title
            else:
                shown = title
            cache[key] = {'name': source.name, 'title': title, 'shown': '' if shown == title else shown,
                          'size': stat.st_size, 'mtime': stat.st_mtime_ns}
            if len(cache) > 2000:
                for old in sorted(cache, key=lambda k: cache[k].get('mtime', 0))[:len(cache) - 2000]:
                    cache.pop(old, None)
            temp = NAMES_CACHE.with_suffix('.tmp')
            temp.write_text(json.dumps(cache, ensure_ascii=False))
            temp.replace(NAMES_CACHE)
        return shown
    except (OSError, ValueError):
        return title


def info(path):
    source = Path(path).expanduser().resolve(strict=True)
    suffix = kp.extension(source)
    result = {'title': '', 'author': '', 'cover': None}
    try:
        if suffix == '.epub':
            result = epub_info(source)
        elif suffix in kp.MARKDOWN:
            result = markdown_info(source)
        elif suffix in IMAGE:
            result['cover'] = str(source)
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError, OSError, AttributeError, TypeError):
        pass  # Fall back to the cleaned file name; a broken book is reported when it is sent.
    stem = source.name[:-len(suffix)] if source.name.lower().endswith(suffix) else source.stem
    result['title'] = result['title'] or names.tidy(stem, smart=False)
    if suffix == '.epub':
        result['title'] = kept_title(source, result['title'])
    # '' means unknown. MOBI/AZW text is only readable through Calibre, so it stays unknown.
    result['language'] = ''
    result['translatable'] = kp.translatable(source)
    if suffix == '.epub':
        result['language'] = languages.detect(source)
    elif result['translatable'] and suffix not in {'.mobi', '.azw', '.azw3'}:
        try:
            text = languages.text_of(source, suffix)
            result['language'] = languages.from_text(text[:languages.SAMPLE])
            # The estimate is calibrated on XHTML bytes, about 1.3 times the UTF-8 text.
            result['textSize'] = int(len(text.encode('utf-8')) * 1.3)
        except (OSError, KeyError, zipfile.BadZipFile, UnicodeError):
            pass
    return {'ok': True, **result}
