import asyncio
import base64
import mimetypes
import posixpath
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import aiofiles
from lxml import etree

NS_OPF = "http://www.idpf.org/2007/opf"
NS_DC = "http://purl.org/dc/elements/1.1/"
NS_XHTML = "http://www.w3.org/1999/xhtml"
NS_EPUB = "http://www.idpf.org/2007/ops"
NS_SVG = "http://www.w3.org/2000/svg"
NS_XLINK = "http://www.w3.org/1999/xlink"
NS_XML = "http://www.w3.org/XML/1998/namespace"

MIME_MAP = {
    ".xhtml": "application/xhtml+xml",
    ".css": "text/css",
    ".otf": "font/otf",
    ".ttf": "font/ttf",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}

_EXTERNAL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_CSS_RULE_RE = re.compile(r"([^{};@]+)\{([^{}]*)\}")
_DATA_URI_RE = re.compile(r"^data:[^;]+;base64,(.+)$", re.DOTALL)


def get_mimetype(filename: str) -> str:
    ext = posixpath.splitext(filename)[1].lower()
    return MIME_MAP.get(ext, mimetypes.guess_type(filename)[0] or "application/octet-stream")


def _safe_rel_posix(path: str) -> str:
    cleaned = posixpath.normpath(path.replace("\\", "/").lstrip("/"))
    if cleaned in ("", ".") or cleaned.startswith("..") or "/../" in cleaned:
        raise ValueError(f"Unsafe relative path in EPUB data: {path!r}")
    return cleaned


def _rel_href(from_file: str, to_file: str) -> str:
    base_dir = posixpath.dirname(from_file) or "."
    return posixpath.relpath(to_file, base_dir)


def _make_xml_id(prefix: str, raw: str, used: set[str]) -> str:
    sanitized = re.sub(r"[^A-Za-z0-9._-]", "_", raw)
    if not sanitized or not re.match(r"^[A-Za-z_]", sanitized):
        sanitized = f"{prefix}_{sanitized}"
    candidate = sanitized
    suffix = 1
    while candidate in used:
        suffix += 1
        candidate = f"{sanitized}_{suffix}"
    used.add(candidate)
    return candidate


def unscope_css(css_text: str) -> str:
    """Restore standard EPUB CSS selectors from Renta v2 `.epub-root` scoping."""
    if not css_text:
        return ""

    def _rewrite_rule(match: re.Match[str]) -> str:
        raw_selectors = match.group(1)
        body = match.group(2)
        if ".epub-root" not in raw_selectors:
            return match.group(0)

        has_writing_mode = bool(re.search(r"\bwriting-mode\s*:", body, re.IGNORECASE))
        lead_ws_match = re.match(r"^(\s*)", raw_selectors)
        lead_ws = lead_ws_match.group(1) if lead_ws_match else ""

        rewritten: list[str] = []
        seen: set[str] = set()

        def _add(sel: str) -> None:
            if sel not in seen:
                seen.add(sel)
                rewritten.append(sel)

        for part in raw_selectors.split(","):
            s = re.sub(r"/\*[\s\S]*?\*/", "", part).strip()
            if not s:
                continue
            if s == ".epub-root":
                # Keep writing-mode on `html` only so `body` still inherits `<html class="vrtl">`.
                _add("html")
                if not has_writing_mode:
                    _add("body")
            elif re.match(r"^\.epub-root(?=[.#:\[])", s):
                _add("body" + s[len(".epub-root"):])
            elif re.match(r"^\.epub-root\s*[>+~]", s):
                _add("body" + s[len(".epub-root"):])
            elif re.match(r"^\.epub-root\s+", s):
                _add(re.sub(r"^\.epub-root\s+", "", s, count=1))
            else:
                _add(s)

        return f"{lead_ws}{', '.join(rewritten)}{{{body}}}"

    return _CSS_RULE_RE.sub(_rewrite_rule, css_text)


def _rewrite_ref(
    raw_ref: str,
    section_filepath: str,
    key_to_filepath: dict[str, str],
    image_map: dict[str, str],
) -> str:
    if not raw_ref or raw_ref.startswith("#") or _EXTERNAL_SCHEME_RE.match(raw_ref):
        return raw_ref

    path_part, sep, frag = raw_ref.partition("#")
    decoded = unquote(path_part)

    if decoded in key_to_filepath:
        return f"{_rel_href(section_filepath, key_to_filepath[decoded])}{sep}{frag}"

    img_name = decoded.removeprefix("images/") if decoded.startswith("images/") else decoded
    if img_name in image_map:
        return f"{_rel_href(section_filepath, image_map[img_name])}{sep}{frag}"

    return raw_ref


def rewrite_section_xhtml(
    section: dict[str, Any],
    section_filepath: str,
    key_to_filepath: dict[str, str],
    style_map: dict[str, str],
    image_map: dict[str, str],
) -> tuple[str, bool]:
    """Re-inject `<link>` stylesheets and rewrite relative links/image paths in a section XHTML."""
    root = etree.fromstring(section["xhtml"].encode("utf-8"))

    head = root.find(f"{{{NS_XHTML}}}head")
    if head is None:
        head = etree.Element(f"{{{NS_XHTML}}}head")
        root.insert(0, head)

    for link_info in section.get("css_links", []):
        css_key = link_info["key"]
        if css_key not in style_map:
            raise KeyError(f"Section {section['key']!r} references missing stylesheet {css_key!r}")

        attrs: dict[str, str] = {
            "rel": link_info.get("rel") or "stylesheet",
            "type": "text/css",
            "href": _rel_href(section_filepath, style_map[css_key]),
        }
        for opt_attr in ("class", "title", "media"):
            val = link_info.get(opt_attr)
            if val:
                attrs[opt_attr] = val

        link_el = etree.SubElement(head, f"{{{NS_XHTML}}}link", **attrs)
        link_el.tail = "\n"

    has_svg = False
    xlink_href_attr = f"{{{NS_XLINK}}}href"

    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        if el.tag == f"{{{NS_SVG}}}svg":
            has_svg = True

        for attr_name in ("href", "src", xlink_href_attr):
            if attr_name in el.attrib:
                old_val = el.attrib[attr_name]
                new_val = _rewrite_ref(old_val, section_filepath, key_to_filepath, image_map)
                if new_val != old_val:
                    el.attrib[attr_name] = new_val

    xml_bytes = etree.tostring(
        root,
        encoding="utf-8",
        method="xml",
        doctype="<!DOCTYPE html>",
        xml_declaration=True,
    )
    return xml_bytes.decode("utf-8"), has_svg


class ViewNovelEpubBuilder:
    @staticmethod
    def _resolve_target_href(
        target: dict[str, Any] | None,
        nav_filepath: str,
        key_to_filepath: dict[str, str],
    ) -> str | None:
        if not target:
            return None
        sec_key = target.get("section")
        if not sec_key:
            return None
        if sec_key not in key_to_filepath:
            raise KeyError(f"Navigation target references unknown section {sec_key!r}")
        href = _rel_href(nav_filepath, key_to_filepath[sec_key])
        anchor = target.get("anchor")
        return f"{href}#{anchor}" if anchor else href

    @staticmethod
    def generate_nav(
        metadata: dict[str, Any],
        sections: list[dict[str, Any]],
        key_to_filepath: dict[str, str],
        nav_filepath: str = "nav.xhtml",
    ) -> str:
        language = metadata.get("language") or "ja"
        title = metadata.get("title") or (metadata.get("titles") or [""])[0]

        root = etree.Element(
            f"{{{NS_XHTML}}}html",
            nsmap={None: NS_XHTML, "epub": NS_EPUB},
            **{f"{{{NS_XML}}}lang": language},
        )
        head = etree.SubElement(root, f"{{{NS_XHTML}}}head")
        etree.SubElement(head, f"{{{NS_XHTML}}}meta", charset="UTF-8")
        etree.SubElement(head, f"{{{NS_XHTML}}}title").text = title

        body = etree.SubElement(root, f"{{{NS_XHTML}}}body")

        toc_nav = etree.SubElement(
            body,
            f"{{{NS_XHTML}}}nav",
            id="toc",
            **{f"{{{NS_EPUB}}}type": "toc"},
        )
        toc_heading = "目次" if language.lower().startswith("ja") else "Table of Contents"
        etree.SubElement(toc_nav, f"{{{NS_XHTML}}}h1").text = toc_heading

        def _append_nav_list(parent: etree._Element, items: list[dict[str, Any]]) -> None:
            ol = etree.SubElement(parent, f"{{{NS_XHTML}}}ol")
            for item in items:
                li = etree.SubElement(ol, f"{{{NS_XHTML}}}li")
                href = ViewNovelEpubBuilder._resolve_target_href(
                    item.get("target"), nav_filepath, key_to_filepath
                )
                label = item.get("label") or ""
                if href:
                    a = etree.SubElement(li, f"{{{NS_XHTML}}}a", href=href)
                    a.text = label
                else:
                    span = etree.SubElement(li, f"{{{NS_XHTML}}}span")
                    span.text = label

                children = item.get("children") or []
                if children:
                    _append_nav_list(li, children)

        nav_items = metadata.get("nav") or []
        if not nav_items and sections:
            nav_items = [
                {
                    "label": title or sections[0]["key"],
                    "target": {"section": sections[0]["key"], "anchor": ""},
                    "children": [],
                }
            ]
        _append_nav_list(toc_nav, nav_items)

        landmarks = metadata.get("landmarks") or []
        if landmarks:
            lm_nav = etree.SubElement(
                body,
                f"{{{NS_XHTML}}}nav",
                id="landmarks",
                **{f"{{{NS_EPUB}}}type": "landmarks"},
            )
            etree.SubElement(lm_nav, f"{{{NS_XHTML}}}h1").text = "Guide"
            lm_ol = etree.SubElement(lm_nav, f"{{{NS_XHTML}}}ol")
            for lm in landmarks:
                href = ViewNovelEpubBuilder._resolve_target_href(
                    lm.get("target"), nav_filepath, key_to_filepath
                )
                if not href or not lm.get("type"):
                    continue
                li = etree.SubElement(lm_ol, f"{{{NS_XHTML}}}li")
                a = etree.SubElement(
                    li,
                    f"{{{NS_XHTML}}}a",
                    href=href,
                    **{f"{{{NS_EPUB}}}type": lm["type"]},
                )
                a.text = lm.get("label") or lm["type"]

        return etree.tostring(
            root,
            pretty_print=True,
            encoding="utf-8",
            method="xml",
            doctype="<!DOCTYPE html>",
            xml_declaration=True,
        ).decode("utf-8")

    @staticmethod
    def generate_opf(
        metadata: dict[str, Any],
        sections: list[dict[str, Any]],
        key_to_filepath: dict[str, str],
        section_svg_flags: dict[str, bool],
        style_map: dict[str, str],
        image_map: dict[str, str],
        nav_filepath: str = "nav.xhtml",
    ) -> str:
        epub_version = metadata.get("epub_version") or "3.0"
        root = etree.Element(
            f"{{{NS_OPF}}}package",
            nsmap={None: NS_OPF, "dc": NS_DC},
            version=epub_version,
            prefix="rendition: http://www.idpf.org/vocab/rendition/#",
            **{"unique-identifier": "pub-id"},
        )

        # 1. Metadata
        meta_el = etree.SubElement(root, f"{{{NS_OPF}}}metadata")

        dc_id = etree.SubElement(meta_el, f"{{{NS_DC}}}identifier", id="pub-id")
        dc_id.text = metadata["id"]

        titles = [t for t in (metadata.get("titles") or []) if t]
        if not titles and metadata.get("title"):
            titles = [metadata["title"]]
        for idx, t in enumerate(titles, start=1):
            dc_title = etree.SubElement(meta_el, f"{{{NS_DC}}}title", id=f"title{idx:02d}")
            dc_title.text = t

        for idx, creator in enumerate(metadata.get("creators") or [], start=1):
            if creator:
                dc_creator = etree.SubElement(meta_el, f"{{{NS_DC}}}creator", id=f"creator{idx:02d}")
                dc_creator.text = creator

        dc_lang = etree.SubElement(meta_el, f"{{{NS_DC}}}language")
        dc_lang.text = metadata.get("language") or "ja"

        if metadata.get("publisher"):
            etree.SubElement(meta_el, f"{{{NS_DC}}}publisher").text = metadata["publisher"]

        if metadata.get("date"):
            etree.SubElement(meta_el, f"{{{NS_DC}}}date").text = metadata["date"]

        modified = etree.SubElement(meta_el, f"{{{NS_OPF}}}meta", property="dcterms:modified")
        modified.text = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        book_layout = metadata.get("layout")
        if book_layout in ("reflowable", "pre-paginated"):
            etree.SubElement(meta_el, f"{{{NS_OPF}}}meta", property="rendition:layout").text = book_layout

        book_spread = metadata.get("spread")
        if book_spread in ("none", "landscape", "portrait", "both", "auto"):
            etree.SubElement(meta_el, f"{{{NS_OPF}}}meta", property="rendition:spread").text = book_spread

        # 2. Manifest
        manifest = etree.SubElement(root, f"{{{NS_OPF}}}manifest")
        used_ids: set[str] = {"nav"}

        etree.SubElement(
            manifest,
            f"{{{NS_OPF}}}item",
            id="nav",
            href=nav_filepath,
            properties="nav",
            **{"media-type": "application/xhtml+xml"},
        )

        for css_key, css_href in style_map.items():
            etree.SubElement(
                manifest,
                f"{{{NS_OPF}}}item",
                id=_make_xml_id("css", css_key, used_ids),
                href=css_href,
                **{"media-type": "text/css"},
            )

        cover_image = metadata.get("cover_image")
        cover_item_id: str | None = None
        for img_name, img_href in image_map.items():
            attrs: dict[str, str] = {"media-type": get_mimetype(img_name)}
            if cover_image and img_name == cover_image:
                img_id = _make_xml_id("cover", "cover-image", used_ids)
                attrs["properties"] = "cover-image"
                cover_item_id = img_id
            else:
                img_id = _make_xml_id("img", img_name, used_ids)
            etree.SubElement(manifest, f"{{{NS_OPF}}}item", id=img_id, href=img_href, **attrs)

        if cover_item_id:
            etree.SubElement(meta_el, f"{{{NS_OPF}}}meta", name="cover", content=cover_item_id)

        filepath_to_id: dict[str, str] = {}
        for section in sections:
            sec_key = section["key"]
            sec_href = key_to_filepath[sec_key]
            if sec_href in filepath_to_id:
                continue
            item_id = _make_xml_id("sec", sec_href, used_ids)
            filepath_to_id[sec_href] = item_id
            attrs = {"media-type": "application/xhtml+xml"}
            if section_svg_flags.get(sec_key):
                attrs["properties"] = "svg"
            etree.SubElement(manifest, f"{{{NS_OPF}}}item", id=item_id, href=sec_href, **attrs)

        # 3. Spine
        spine_attrs: dict[str, str] = {}
        direction = metadata.get("direction")
        if direction in ("rtl", "ltr", "default"):
            spine_attrs["page-progression-direction"] = direction
        spine = etree.SubElement(root, f"{{{NS_OPF}}}spine", **spine_attrs)

        for section in sections:
            sec_href = key_to_filepath[section["key"]]
            ref_attrs: dict[str, str] = {"idref": filepath_to_id[sec_href]}
            if section.get("linear") is False:
                ref_attrs["linear"] = "no"

            props: list[str] = []
            forced_side = section.get("forced_side")
            if forced_side == "left":
                props.append("page-spread-left")
            elif forced_side == "right":
                props.append("page-spread-right")
            elif forced_side == "center":
                props.append("rendition:page-spread-center")

            sec_layout = section.get("layout")
            if sec_layout in ("reflowable", "pre-paginated") and sec_layout != book_layout:
                props.append(f"rendition:layout-{sec_layout}")

            sec_spread = section.get("spread_policy")
            if sec_spread in ("none", "landscape", "portrait", "both", "auto") and sec_spread != book_spread:
                props.append(f"rendition:spread-{sec_spread}")

            if props:
                ref_attrs["properties"] = " ".join(props)

            etree.SubElement(spine, f"{{{NS_OPF}}}itemref", **ref_attrs)

        return etree.tostring(
            root,
            pretty_print=True,
            encoding="utf-8",
            method="xml",
            xml_declaration=True,
        ).decode("utf-8")

    @staticmethod
    async def build(
        metadata_json: dict[str, Any],
        contents_json: dict[str, Any],
        target_dir: Path,
    ) -> dict[str, Path]:
        """
        Build an EPUB 3 directory tree under `target_dir / 'build'` from Renta v2 JSON data.

        Returns a mapping `{image_filename: local_save_path}` for remote images to be downloaded.
        """
        meta_ver = metadata_json.get("version")
        cont_ver = contents_json.get("version")
        if meta_ver != 2 or cont_ver != 2:
            raise ValueError(f"Unsupported novel JSON version: metadata={meta_ver}, contents={cont_ver}")

        build_dir = target_dir / "build"
        if build_dir.exists():
            shutil.rmtree(build_dir)

        oebps_dir = build_dir / "OEBPS"
        images_dir = oebps_dir / "images"
        style_dir = oebps_dir / "style"
        meta_inf_dir = build_dir / "META-INF"
        for d in (oebps_dir, images_dir, style_dir, meta_inf_dir):
            d.mkdir(parents=True, exist_ok=True)

        sections: list[dict[str, Any]] = contents_json["sections"]
        key_to_filepath: dict[str, str] = {}
        for section in sections:
            raw_fp = section.get("filepath") or section["key"]
            key_to_filepath[section["key"]] = _safe_rel_posix(raw_fp)

        stylesheets: dict[str, str] = contents_json.get("stylesheets") or {}
        style_map: dict[str, str] = {
            css_key: _safe_rel_posix(f"style/{css_key}")
            for css_key in stylesheets
        }

        # Collect inline images (PHP encodes empty assoc arrays as `[]`, non-empty as `{name: data_uri}`)
        raw_inline = contents_json.get("inline_images")
        inline_images: dict[str, str] = raw_inline if isinstance(raw_inline, dict) else {}

        image_map: dict[str, str] = {}
        remote_images: dict[str, Path] = {}
        for img_name in metadata_json.get("images") or []:
            safe_img = _safe_rel_posix(f"images/{img_name}")
            image_map[img_name] = safe_img
            if img_name not in inline_images:
                remote_images[img_name] = oebps_dir / safe_img

        for img_name in inline_images:
            if img_name not in image_map:
                image_map[img_name] = _safe_rel_posix(f"images/{img_name}")

        async def _write_text(filepath: Path, text: str) -> None:
            filepath.parent.mkdir(parents=True, exist_ok=True)
            async with aiofiles.open(filepath, mode="w", encoding="utf-8", newline="\n") as f:
                await f.write(text.replace("\r\n", "\n"))

        async def _write_bytes(filepath: Path, payload: bytes) -> None:
            filepath.parent.mkdir(parents=True, exist_ok=True)
            async with aiofiles.open(filepath, mode="wb") as f:
                await f.write(payload)

        tasks: list[asyncio.Task[Any]] = []

        # Write inline images directly if present
        for img_name, data_uri in inline_images.items():
            m = _DATA_URI_RE.match(data_uri)
            if not m:
                raise ValueError(f"Unsupported inline_images entry format for {img_name!r}")
            img_bytes = base64.b64decode(m.group(1))
            tasks.append(asyncio.create_task(_write_bytes(oebps_dir / image_map[img_name], img_bytes)))

        # Write unscoped stylesheets
        for css_key, css_text in stylesheets.items():
            tasks.append(
                asyncio.create_task(_write_text(oebps_dir / style_map[css_key], unscope_css(css_text)))
            )

        # Rewrite and write section XHTML files
        section_svg_flags: dict[str, bool] = {}
        for section in sections:
            sec_key = section["key"]
            sec_fp = key_to_filepath[sec_key]
            xhtml_text, has_svg = rewrite_section_xhtml(
                section, sec_fp, key_to_filepath, style_map, image_map
            )
            section_svg_flags[sec_key] = has_svg
            tasks.append(asyncio.create_task(_write_text(oebps_dir / sec_fp, xhtml_text)))

        # Generate and write NAV, OPF, and container.xml
        nav_xhtml = ViewNovelEpubBuilder.generate_nav(metadata_json, sections, key_to_filepath)
        opf_xml = ViewNovelEpubBuilder.generate_opf(
            metadata_json,
            sections,
            key_to_filepath,
            section_svg_flags,
            style_map,
            image_map,
        )
        container_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
            '  <rootfiles>\n'
            '    <rootfile full-path="OEBPS/standard.opf" media-type="application/oebps-package+xml"/>\n'
            '  </rootfiles>\n'
            '</container>\n'
        )

        tasks.append(asyncio.create_task(_write_text(oebps_dir / "nav.xhtml", nav_xhtml)))
        tasks.append(asyncio.create_task(_write_text(oebps_dir / "standard.opf", opf_xml)))
        tasks.append(asyncio.create_task(_write_text(meta_inf_dir / "container.xml", container_xml)))

        await asyncio.gather(*tasks)

        return remote_images
