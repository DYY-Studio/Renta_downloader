import httpx
import asyncio
import aiofiles
import json
import re
import io
import zipfile
import shutil
import secrets
import gzip

from http import cookiejar
from datetime import datetime
from enum import Enum
from urllib.parse import parse_qs, urlsplit, urlunsplit
from bs4 import BeautifulSoup, Tag, ResultSet
from pathlib import Path
from dataclasses import dataclass, field, fields
import warnings
from typing import Literal, Any, AsyncGenerator, Callable, Union, Optional
from Crypto.Cipher import AES

from enovel2epub import ENovelEpubBuilder
from comicinfo import ComicInfoMetadata
from viewnovel2epub import ViewNovelEpubBuilder

def getLegalPath(rawPath: str) -> str:

    replacedPath = rawPath

    def getFullwidth(char: str) -> str:
        if len(char) != 1: return char
        if not ord(char) in range(0x20, 0x80):
            return char
        else:
            return chr(ord(char) - 0x20 + 0xFF00)
        
    for m in re.finditer(r'[\\/:*?"<>|\r\n]', rawPath):
        replacedPath = replacedPath[:m.start()] + getFullwidth(m.group()) + replacedPath[m.end():]
    
    return replacedPath

def unescapeJS(s):
    escapes = {
        'n': '\n', 'r': '\r', 't': '\t', 'b': '\b',
        'f': '\f', 'v': '\v', '0': '\0',
        '\\': '\\', '"': '"', "'": "'", '/': '/'
    }

    def replace(m):
        v = m.group(1)
        if v.startswith(('x', 'u')):
            return chr(int(v[1:].strip('{}'), 16))
        return escapes.get(v, v)

    return re.sub(r'\\(x[\da-fA-F]{2}|u[\da-fA-F]{4}|u\{[\da-fA-F]+\}|.)', replace, s)

def parse_ser(raw: str) -> str:
    s = raw.strip()
    if s.isdigit():
        return s
    if m := re.fullmatch(r'\d+-(\d+)(?:-\d+)?', s):
        return m.group(1)
    parsed = urlsplit(s)
    if ser_vals := parse_qs(parsed.query).get('ser'):
        ser = ser_vals[0].strip()
        if ser.isdigit():
            return ser
    if m := re.search(r'/item/\d+/title/(\d+)/?', parsed.path):
        return m.group(1)
    raise ValueError(f"Cannot parse book ser from: {raw!r}")


class DownloadMode(str, Enum):
    auto = "auto"
    native = "native"
    web = "web"


@dataclass
class Book:
    title: str
    is_owned: bool  # purchased or rented (data-read="1")
    is_free: bool   # public or member-only free
    read_url: str

_JS_COMMENT_OR_STRING = re.compile(
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|/\*[\s\S]*?\*/|//[^\n]*'
)
JS_EXTRACT = re.compile(
    r'\b(?:var|let|const)\s+([a-zA-Z_$][\w$]*)\s*=\s*(?:parseInt\(\s*)?'
    r'(?:"((?:\\.|[^"\\])*)"|\'((?:\\.|[^\'\\])*)\'|([^\s;,\)]+))'
    r'(?:\s*\))?\s*;'
)


def extract_js_vars(script: str) -> dict[str, str]:
    stripped = _JS_COMMENT_OR_STRING.sub(
        lambda m: m.group(0) if m.group(0)[0] in ('"', "'") else '',
        script,
    )
    result: dict[str, str] = {}
    for name, dq, sq, bare in JS_EXTRACT.findall(stripped):
        if dq:
            result[name] = unescapeJS(dq)
        elif sq:
            result[name] = unescapeJS(sq)
        else:
            result[name] = bare
    return result

class RentaJapanClient:
    # WEB_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:149.0) Gecko/20100101 Firefox/149.0"
    MOBILE_USER_AGENT = "Mozilla/5.0 (iPhone; CPU iPhone OS 26_0_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) MedusaBookReader/6.0.3 RentaApp-iOS/6.0.3"
    APP_USER_AGENT = "MedusaBookReader/6.0.3 RentaApp-iOS/6.0.3"

    def __init__(self, 
        client: httpx.AsyncClient | None = None, 
        cookies: cookiejar.CookieJar | None = None,
        proxy: str | None = None
    ):
        if not client:
            self.client = httpx.AsyncClient(
                headers={
                    "User-Agent": self.MOBILE_USER_AGENT.replace(
                        '26_0_1', 
                        secrets.choice((
                            '26_0', '26_0_1', '26_1', '26_2', '26_3', '26_4',
                            '18_7', '18_7_1', '18_7_2', '18_7_3', '18_7_4', '18_7_5', '18_7_6'
                        ))
                    )
                },
                transport=httpx.AsyncHTTPTransport(proxy=proxy, retries=3),
                cookies=cookies,
                timeout=20.0
            )
        else:
            self.client = client

    async def check_login(self) -> bool:
        test = await self.client.get(
            'https://renta.papy.co.jp/member/info/'
        )
        if test.status_code != 302:
            test.raise_for_status()
            return True
        else:
            return False

    async def login_mobile(self, email: str, password: str) -> bool:
        res = await self.client.get(
            'https://renta.papy.co.jp/member/login/'
        )
        res = await self.client.post(
            'https://renta.papy.co.jp/member/login/',
            data={
                "mode": "<!--#dt:mode-->",
                "id": email,
                "pw": password
            },
        )
        res.raise_for_status()
        soup = BeautifulSoup(res.text, 'lxml')
        if soup.select_one('input[value="pk_mailcode"]'):
            csrf = soup.select_one('input[name="pk_csrf"]')['value']
            desc = soup.select_one('p.pk_desc_text').text

            tries = 0
            while (tries := tries + 1) <= 3:
                code = console.input(f"{desc}\n").strip()
                if len(code) == 6 and code.isnumeric():
                    res = await self.client.post(
                        'https://renta.papy.co.jp/member/login/',
                        data={
                            "mode": "pk_mailcode",
                            "pk_csrf": csrf,
                            "pk_code": code
                        },
                    )
                    if res.is_redirect:
                        break
                    elif res.is_success:
                        console.print("Wrong Code.")
                    else:
                        res.raise_for_status()
                else:
                    console.print("Bad Format.")


        if res.status_code != 302:
            raise ValueError(res.text)
        elif str(res.next_request.url) == "https://renta.papy.co.jp/":
            return True
        else:
            return False
    
    async def get_title_list(self, series_id: int) -> tuple[str, list[Book]]:
        res = await self.client.get(f'https://renta.papy.co.jp/item/{series_id}')
        res.raise_for_status()
        soup = BeautifulSoup(res.text, 'lxml')
        series_title = soup.select_one('h1.series-header__title').text
        items = soup.select('li.volume-item')
        title_list = list()
        base_url = httpx.URL('https://renta.papy.co.jp')
        if items:
            for item in items:
                title = item.select_one('h3.volume-item__title').text.strip()
                read_btn = item.select_one('div.volume-item__read-actions > a')
                is_owned = read_btn.get('data-read') == '1'
                free_el = item.select_one('div.purchase-option--free[data-free]')
                menfree_el = item.select_one('div.purchase-option--free[data-menfree]')
                is_free = (
                    (free_el is not None and free_el.get('data-free') == '1')
                    or (menfree_el is not None and menfree_el.get('data-menfree') == '1')
                )
                read_url = read_btn['href']
                if not is_owned and not is_free:
                    read_url += '&smpl=1'
                read_url = str(base_url.join(read_url))
                title_list.append(Book(title, is_owned, is_free, read_url))
        return series_title, title_list

    @staticmethod
    def search_parser(html: str):
        soup = BeautifulSoup(html, 'lxml')
        results = soup.select('li.desclist-item')
        if results:
            for result in results:
                result: Tag
                link: Tag = result.select_one('a.desclist-cover_link')
                link.get('href', None)
                title: Tag = result.select_one('h2.desclist-title')
                detail: Tag = result.select_one('ul.desclist-detail_wrap')

    async def download(
        self, 
        viewer_url: httpx.URL, 
        target_dir: Path, 
        max_workers: int = 8, 
        progress: Union['Progress', None] = None,
        mode: Literal['auto', 'native', 'web'] = 'web',
    ) -> AsyncGenerator[tuple[str, int | None], None]:

        if not viewer_url.path.startswith('/read'):
            return
        
        sem = asyncio.Semaphore(max_workers)

        def zip_epub(file_path: Path, root_dir: Path, files: list[Path]):
            with zipfile.ZipFile(file_path, mode='w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
                zf.writestr('mimetype', b'application/epub+zip', compress_type=zipfile.ZIP_STORED)
                for file in files:
                    if file.name != 'mimetype':
                        zf.write(file, file.relative_to(root_dir))
                    file.unlink(missing_ok=True)

        async def simple_download(url: str, fpath: Path, headers: dict[str, str] | None = None):
            async with sem:
                res = await self.client.get(url, headers=headers)
                res.raise_for_status()
                fpath.parent.mkdir(parents=True, exist_ok=True)
                async with aiofiles.open(fpath, mode='wb') as f:
                    await f.write(res.content)

        async def build_and_pack_v2_novel(
            metadata_url: str,
            contents_url: str,
            img_url_builder: Callable[[str], str],
            img_headers: dict[str, str] | None,
            fallback_title: str,
        ) -> AsyncGenerator[tuple[str, int | None], None]:
            yield ("Fetching novel data", None)
            res_metadata, res_contents = await asyncio.gather(
                self.client.get(metadata_url), self.client.get(contents_url)
            )
            res_metadata.raise_for_status()
            res_contents.raise_for_status()

            raw_contents = res_contents.content
            if raw_contents[:2] == b'\x1f\x8b':
                raw_contents = gzip.decompress(raw_contents)
            contents = json.loads(raw_contents)
            metadata = json.loads(res_metadata.text)

            temp_dir = target_dir / 'temp'
            temp_dir.mkdir(parents=True, exist_ok=True)
            yield ("Building EPUB", None)
            images_to_download = await ViewNovelEpubBuilder.build(metadata, contents, temp_dir)

            if images_to_download:
                total_images = len(images_to_download)
                yield ("Downloading images", total_images)
                tasks = [
                    asyncio.create_task(
                        simple_download(img_url_builder(img_name), save_path, headers=img_headers)
                    )
                    for img_name, save_path in images_to_download.items()
                ]
                try:
                    for task in asyncio.as_completed(tasks):
                        await task
                        yield ("Downloading images", total_images)
                except BaseException:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise

            yield ("Packing EPUB", None)
            build_dir = temp_dir / 'build'
            epub_files = sorted(p for p in build_dir.rglob('*') if p.is_file())
            title = metadata.get('title') or (metadata.get('titles') or [fallback_title])[0]
            epub_path = target_dir / f"{getLegalPath(title)}.epub"
            await asyncio.to_thread(zip_epub, epub_path, build_dir, epub_files)
            shutil.rmtree(build_dir, ignore_errors=True)
            yield ("Done", None)

        def detect_image_ext(payload: bytes) -> str:
            if payload[:3] == b'\xff\xd8\xff':
                return 'jpg'
            if payload[:8] == b'\x89PNG\r\n\x1a\n':
                return 'png'
            if payload[:4] == b'RIFF' and payload[8:12] == b'WEBP':
                return 'webp'
            if payload[:6] in (b'GIF87a', b'GIF89a'):
                return 'gif'
            return 'jpg'

        def notify_fallback(msg: str) -> None:
            if progress is not None:
                progress.console.print(f"[yellow]{msg}[/yellow]")
            else:
                warnings.warn(msg, stacklevel=2)

        if mode in ('native', 'auto'):
            ser = viewer_url.params.get('ser')
            if not ser:
                raise ValueError(f"Missing 'ser' query parameter in viewer URL: {viewer_url}")

            yield ("Requesting native download", None)
            res_dl = await self.client.post(
                f"https://renta.papy.co.jp/read/download?ser={ser}&format=epub",
                headers={"User-Agent": self.APP_USER_AGENT},
            )

            dl_info: dict[str, Any] | None = None
            if res_dl.is_success:
                dl_info = res_dl.json()
            elif mode == 'auto' and res_dl.status_code in (400, 401, 403, 404):
                notify_fallback(
                    f"Native download unavailable (HTTP {res_dl.status_code}) for ser={ser}; falling back to web viewer"
                )
            else:
                res_dl.raise_for_status()

            if dl_info is not None:
                fmt = dl_info.get("format")
                files = dl_info.get("files") or {}
                title_info = dl_info.get("title") or {}
                series_info = dl_info.get("series") or {}
                title = title_info.get("name") or dl_info.get("prdId") or ser

                if fmt == "epub" and "epub" in files:
                    target_dir.mkdir(parents=True, exist_ok=True)
                    epub_path = target_dir / f"{getLegalPath(title)}.epub"
                    tmp_epub_path = epub_path.with_suffix(".epub.part")
                    yield ("Downloading native EPUB", None)
                    try:
                        async with self.client.stream("GET", files["epub"]) as stream:
                            stream.raise_for_status()
                            async with aiofiles.open(tmp_epub_path, mode="wb") as f:
                                async for chunk in stream.aiter_bytes():
                                    await f.write(chunk)
                        tmp_epub_path.replace(epub_path)
                    except BaseException:
                        tmp_epub_path.unlink(missing_ok=True)
                        raise
                    yield ("Done", None)
                    return

                if fmt == "comic" and "idx" in files and "res" in files:
                    yield ("Fetching comic index", None)
                    res_idx = await self.client.get(files["idx"])
                    res_idx.raise_for_status()

                    idx_entries: list[tuple[str, int, int]] = []
                    for line in res_idx.text.splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        name, offset_s, size_s = line.split(",")
                        idx_entries.append((name.strip(), int(offset_s), int(size_s)))

                    if not idx_entries:
                        raise ValueError(f"Empty comic index returned for ser={ser}")

                    res_url = files["res"]
                    cbz_lock = asyncio.Lock()

                    async def fetch_pack_page(name: str, start_pos: int, size: int, zf: zipfile.ZipFile):
                        async with sem:
                            res_chunk = await self.client.get(
                                res_url,
                                headers={"Range": f"bytes={start_pos}-{start_pos + size - 1}"},
                            )
                            res_chunk.raise_for_status()
                            if res_chunk.status_code == 206:
                                payload = res_chunk.content
                                if len(payload) != size:
                                    raise ValueError(
                                        f"Truncated range response for {name}: expected {size}B, got {len(payload)}B"
                                    )
                            elif res_chunk.status_code == 200 and len(res_chunk.content) >= start_pos + size:
                                payload = res_chunk.content[start_pos : start_pos + size]
                            else:
                                raise ValueError(f"Unexpected range status {res_chunk.status_code} for {name}")
                            ext = detect_image_ext(payload)
                            async with cbz_lock:
                                zf.writestr(f"{name}.{ext}", payload)

                    target_dir.mkdir(parents=True, exist_ok=True)
                    cbz_path = target_dir / f"{getLegalPath(title)}.cbz"
                    tmp_cbz_path = cbz_path.with_suffix(".cbz.part")

                    raw_vol = title_info.get("volume")
                    volume = int(raw_vol) if isinstance(raw_vol, int) or (isinstance(raw_vol, str) and raw_vol.isdigit()) else None
                    direction = dl_info.get("readingDirection")
                    manga_dir: Literal['Yes', 'No', 'Unknown', 'YesAndRightToLeft'] = (
                        'YesAndRightToLeft' if direction == 'rtl' else ('No' if direction == 'ltr' else 'Unknown')
                    )
                    comic_info = ComicInfoMetadata(
                        Title=title,
                        Series=series_info.get("name"),
                        Volume=volume,
                        Writer=series_info.get("author"),
                        Genre=series_info.get("genre"),
                        LanguageISO='ja',
                        PageCount=len(idx_entries),
                        Manga=manga_dir,
                    ).generate_xml()

                    try:
                        with zipfile.ZipFile(tmp_cbz_path, mode='w', compression=zipfile.ZIP_STORED) as zf:
                            zf.writestr('ComicInfo.xml', comic_info)
                            total_pages = len(idx_entries)
                            yield ("Downloading native comic", total_pages)
                            tasks = [
                                asyncio.create_task(fetch_pack_page(name, offset, size, zf))
                                for name, offset, size in idx_entries
                            ]
                            try:
                                for task in asyncio.as_completed(tasks):
                                    await task
                                    yield ("Downloading native comic", total_pages)
                            except BaseException:
                                for task in tasks:
                                    task.cancel()
                                await asyncio.gather(*tasks, return_exceptions=True)
                                raise
                        tmp_cbz_path.replace(cbz_path)
                    except BaseException:
                        tmp_cbz_path.unlink(missing_ok=True)
                        raise
                    yield ("Done", None)
                    return

                if fmt == "novel" and "metadata" in files and "contents" in files:
                    notify_fallback(f"No native EPUB for {title}; falling back to v2 JSON rebuild")

                    images_base = (files.get("imagesBase") or "").rstrip("/")
                    images_query = (files.get("imagesQuery") or "").lstrip("?")

                    def build_signed_img_url(img_name: str) -> str:
                        base = f"{images_base}/{img_name}"
                        return f"{base}?{images_query}" if images_query else base

                    async for step in build_and_pack_v2_novel(
                        files["metadata"],
                        files["contents"],
                        build_signed_img_url,
                        img_headers=None,
                        fallback_title=title,
                    ):
                        yield step
                    return

                if mode == 'auto' and not fmt:
                    notify_fallback(
                        f"Native download returned no format for ser={ser}; falling back to web viewer"
                    )
                else:
                    raise ValueError(f"Unsupported native download format: {fmt!r}")

        res = await self.client.get(viewer_url)
        res.raise_for_status()

        viewer = BeautifulSoup(res.text, 'lxml')
        script_tag = viewer.select_one('script')
        if not script_tag or not script_tag.text:
            return

        jsvars = extract_js_vars(script_tag.text)
        if jsvars.get('isSample') == 'true' or jsvars.get('flg_smpl') == 'true':
            raise PermissionError(
                f"Book ser={viewer_url.params.get('ser')} only returned a sample view (not owned/rented/free)"
            )

        if 'CDN_URL' in jsvars and 'CDN_DATA_URL' in jsvars and 'CDN_CONTENTS_URL' in jsvars:
            # NOVEL (web viewer v2 JSON)
            cdn_base = jsvars['CDN_URL'].rstrip('/')
            async for step in build_and_pack_v2_novel(
                jsvars['CDN_DATA_URL'],
                jsvars['CDN_CONTENTS_URL'],
                lambda img_name: f"{cdn_base}/images/{img_name}?date=renta",
                img_headers={"Referer": "https://renta.papy.co.jp/"},
                fallback_title=jsvars.get('PRD_ID', 'novel'),
            ):
                yield step
            

        elif 'url_base' in jsvars and 'eKey' in jsvars and 'ext' in jsvars and 'max_page' in jsvars:
            # COMIC
            url_base = jsvars['url_base'].rstrip('/')
            ekey = bytes.fromhex(jsvars['eKey'])
            ext = jsvars['ext'].lstrip('.') or 'jpg'
            max_page = int(jsvars['max_page'])
            open_lr = jsvars.get('openLR')
            title = (
                viewer.title.text.strip()
                if viewer.title and viewer.title.text and viewer.title.text.strip()
                else jsvars.get('prd_id', 'comic')
            )

            def decrypt_page(raw: bytes) -> bytes:
                if len(raw) < 28:
                    raise ValueError(f"Encrypted page payload too short: {len(raw)} bytes")
                cipher = AES.new(key=ekey, mode=AES.MODE_GCM, nonce=raw[:12])
                return cipher.decrypt_and_verify(raw[28:], raw[12:28])

            cbz_lock = asyncio.Lock()
            page_headers = {"Referer": "https://renta.papy.co.jp/"}

            async def fetch_comic_page(page_num: int, zf: zipfile.ZipFile):
                async with sem:
                    res_page = await self.client.get(
                        f"{url_base}/{page_num:04d}.bin",
                        headers=page_headers,
                    )
                    res_page.raise_for_status()
                    plain = await asyncio.to_thread(decrypt_page, res_page.content)
                    async with cbz_lock:
                        zf.writestr(f"{page_num:04d}.{ext}", plain)

            target_dir.mkdir(parents=True, exist_ok=True)
            cbz_path = target_dir / f"{getLegalPath(title)}.cbz"
            tmp_cbz_path = cbz_path.with_suffix(".cbz.part")

            manga_dir: Literal['Yes', 'No', 'Unknown', 'YesAndRightToLeft'] = (
                'YesAndRightToLeft' if open_lr == '1' else ('No' if open_lr == '0' else 'Unknown')
            )
            comic_info = ComicInfoMetadata(
                Title=title,
                LanguageISO='en' if jsvars.get('en_flag') == '1' else 'ja',
                PageCount=max_page,
                Manga=manga_dir,
            ).generate_xml()

            try:
                with zipfile.ZipFile(tmp_cbz_path, mode='w', compression=zipfile.ZIP_STORED) as zf:
                    zf.writestr('ComicInfo.xml', comic_info)
                    yield ("Downloading comic", max_page)
                    tasks = [
                        asyncio.create_task(fetch_comic_page(page_num, zf))
                        for page_num in range(1, max_page + 1)
                    ]
                    try:
                        for task in asyncio.as_completed(tasks):
                            await task
                            yield ("Downloading comic", max_page)
                    except BaseException:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        raise
                tmp_cbz_path.replace(cbz_path)
            except BaseException:
                tmp_cbz_path.unlink(missing_ok=True)
                raise

            yield ("Done", None)
        
if __name__ == "__main__":
    import typer
    from rich.progress import Progress, BarColumn, MofNCompleteColumn, TextColumn
    from rich.console import Console
    from rich.table import Table, Column

    app = typer.Typer()
    console = Console()

    COOKIE_CACHE_FILE = Path('renta_japan_cookies.lwp')
    COOKIE_CACHE = cookiejar.LWPCookieJar(COOKIE_CACHE_FILE)

    @app.command()
    def login(
        email: str = typer.Option(prompt=True),
        password: str = typer.Option(
            prompt=True, hide_input=True
        )
    ):
        async def _internal():
            client = RentaJapanClient()
            succ = await client.login_mobile(email, password)
            if succ:
                succ = await client.check_login()
                if succ:
                    for cookie in client.client.cookies.jar:
                        COOKIE_CACHE.set_cookie(cookie)
                    COOKIE_CACHE.save()
                    console.print('[green]Login success[/green]')

        asyncio.run(_internal())

    @app.command()
    def logout():
        COOKIE_CACHE_FILE.unlink(missing_ok=True)
        console.print('[yellow]Cookies clean[/yellow]')

    @app.command()
    def login_check():
        async def _internal():
            if COOKIE_CACHE_FILE.exists():
                COOKIE_CACHE.load()
            client = RentaJapanClient(cookies=COOKIE_CACHE)
            succ = await client.check_login()
            if succ:
                console.print('[green]Login success[/green]')
            else:
                console.print('[yellow]You have not login[/yellow]')

        asyncio.run(_internal())

    @app.command(help='List all works in provided series')
    def series(series_id: str = typer.Argument(
        help='renta.papy.co.jp/item/[blue bold]123456[/blue bold], or just full URL'
    )):
        if (result := re.search(r"renta.papy.co.jp/item/([0-9]+)/?", series_id)):
            series_id = result.group(1)
        else:
            series_id = int(series_id)

        async def _internal():
            if COOKIE_CACHE_FILE.exists():
                COOKIE_CACHE.load()
            client = RentaJapanClient(cookies=COOKIE_CACHE)
            succ = await client.check_login()
            if not succ:
                console.print('[yellow]You have not login yet[/yellow]')
            series_name, book_list = await client.get_title_list(series_id)
            # console.print(res.serise, res.title)

            table = Table(
                "No.", "Title", "Access",
                title=series_name,
                show_lines=True,
            )
            num = 0
            for book in book_list:
                status = "Owned/Rented" if book.is_owned else ("Free" if book.is_free else "-")
                table.add_row(
                    str(num := num + 1), book.title, status,
                    style='green' if (book.is_owned or book.is_free) else ''
                )
            console.print(table)
        
        asyncio.run(_internal())

    async def _drive_download(
        client: RentaJapanClient,
        viewer_url: httpx.URL,
        output: Path,
        progress: Progress,
        task_id,
        mode: Literal['auto', 'native', 'web'],
    ) -> bool:
        completed = False
        async for desc, total in client.download(
            viewer_url, output, progress=progress, mode=mode
        ):
            if desc == "Done":
                completed = True
            task = progress._tasks[task_id]
            if total is None:
                task.completed = 0

            if task.description != desc:
                task.description = desc

            if task.total != total:
                task.total = total
            elif task.total is not None:
                progress.advance(task_id)
        return completed

    @app.command(help='Download all works that possible to download (Bought/Rented/Free) in provided series')
    def download_series(
        series_id: str = typer.Argument(
            help='renta.papy.co.jp/item/[blue bold]123456[/blue bold], or just full URL'
        ),
        output: Path = typer.Option(Path.cwd() / 'output', help='Dir for saving files'),
        proxy: str | None = typer.Option(None, help='Proxy for download')
    ):
        if (result := re.search(r"renta.papy.co.jp/item/([0-9]+)/?", series_id)):
            series_id = result.group(1)
        else:
            series_id = int(series_id)
        
        async def _internal():
            if COOKIE_CACHE_FILE.exists():
                COOKIE_CACHE.load()
            client = RentaJapanClient(cookies=COOKIE_CACHE, proxy=proxy)
            succ = await client.check_login()
            if not succ:
                console.print('[yellow]You have not login yet[/yellow]')
            series_name, book_list = await client.get_title_list(series_id)

            console.print(f'[blue bold]Series: {series_name}[/blue bold]')
            with Progress(
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                MofNCompleteColumn(),
                transient=True,
                console=console
            ) as progress:
                total_task = progress.add_task('Products', total=len(book_list))
                for book in book_list:
                    viewer_url = httpx.URL(book.read_url)
                    task_id = progress.add_task('Starting', total=None)
                    if not book.is_owned and not book.is_free:
                        console.print(f'[yellow]SKIP Unbought {book.title}[/yellow]')
                        progress.advance(total_task)
                        progress.remove_task(task_id)
                        continue

                    completed = await _drive_download(
                        client,
                        viewer_url,
                        output,
                        progress,
                        task_id,
                        mode='native' if book.is_owned else 'web',
                    )
                    if completed:
                        console.print(f'[green]Downloaded {book.title}[/green]')
                    else:
                        console.print(f'[yellow]Unsupported View {book.title}[/yellow]')
                    progress.remove_task(task_id)
                    progress.advance(total_task)
        
        asyncio.run(_internal())

    @app.command(help='Download a single book by ser / PRD_ID / viewer URL')
    def download(
        target: str = typer.Argument(
            help='ser (e.g. [blue bold]2947499[/blue bold]), PRD_ID (9-2947499-84), or /read/?ser=... URL'
        ),
        mode: DownloadMode = typer.Option(
            DownloadMode.auto,
            help='Download mode: auto (try native then explicit web fallback), native, or web',
        ),
        output: Path = typer.Option(Path.cwd() / 'output', help='Dir for saving files'),
        proxy: str | None = typer.Option(None, help='Proxy for download'),
    ):
        ser = parse_ser(target)
        viewer_url = httpx.URL(f"https://renta.papy.co.jp/read/?ser={ser}")

        async def _internal():
            if COOKIE_CACHE_FILE.exists():
                COOKIE_CACHE.load()
            client = RentaJapanClient(cookies=COOKIE_CACHE, proxy=proxy)
            succ = await client.check_login()
            if not succ:
                console.print('[yellow]You have not login yet[/yellow]')

            with Progress(
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                MofNCompleteColumn(),
                transient=True,
                console=console,
            ) as progress:
                task_id = progress.add_task('Starting', total=None)
                completed = await _drive_download(
                    client, viewer_url, output, progress, task_id, mode=mode.value
                )
                if completed:
                    console.print(f'[green]Downloaded ser={ser}[/green]')
                else:
                    console.print(f'[yellow]Unsupported View ser={ser}[/yellow]')
                progress.remove_task(task_id)

        asyncio.run(_internal())

    # TODO: Not Now
    # @app.command()
    # def from_search(
    #     search_url: str = typer.Argument(
    #         help='https://renta.papy.co.jp/search'
    #     ),
    #     output: Path = typer.Option(Path.cwd() / 'output', help='Dir for saving files'),
    #     descramble: bool = typer.Option(False, help='Enable descrambling for free mangas\' JSImg5 View (Not recommended)'),
    #     legacy_web: bool = typer.Option(True, help='request legacy viewer for free novels to get accurate ePub file'),
    #     proxy: str | None = typer.Option(None, help='Proxy for download')
    # ):
    #     pass
    
    app()