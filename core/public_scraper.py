"""Unauthenticated public Google Drive folder & file resolver (fallback when OAuth/API key is not set)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from core.config import FOLDER_MIME

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}


@dataclass
class PublicEntry:
    item_id: str
    name: str
    mime_type: str
    size: int = 0


def probe_public_item(item_id: str, session: Optional[requests.Session] = None) -> tuple[str, str]:
    """Detect whether a public Drive ID is a folder or file and get its title."""
    sess = session or requests.Session()
    url = f"https://drive.google.com/drive/folders/{item_id}"
    resp = sess.get(url, headers=_HEADERS, timeout=20, allow_redirects=True)
    if resp.status_code == 200 and "/folders/" in resp.url:
        soup = BeautifulSoup(resp.text, "html.parser")
        title = soup.title.string.strip() if soup.title and soup.title.string else f"Drive_Folder_{item_id[:8]}"
        title = re.sub(r"\s*-\s*Google Drive\s*$", "", title).strip() or f"Drive_Folder_{item_id[:8]}"
        return FOLDER_MIME, title

    # Try file view page
    file_url = f"https://drive.google.com/file/d/{item_id}/view"
    f_resp = sess.get(file_url, headers=_HEADERS, timeout=20, allow_redirects=True)
    soup = BeautifulSoup(f_resp.text, "html.parser")
    title = soup.title.string.strip() if soup.title and soup.title.string else f"file_{item_id[:8]}"
    title = re.sub(r"\s*-\s*Google Drive\s*$", "", title).strip() or f"file_{item_id[:8]}"
    return "application/octet-stream", title


def list_public_folder(folder_id: str, session: Optional[requests.Session] = None) -> list[PublicEntry]:
    """List items in a public Google Drive folder using embeddedfolderview."""
    sess = session or requests.Session()
    url = f"https://drive.google.com/embeddedfolderview?id={folder_id}#list"
    resp = sess.get(url, headers=_HEADERS, timeout=25)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    entries: list[PublicEntry] = []
    seen_ids: set[str] = set()

    for row in soup.select(".flip-entry"):
        entry_id = row.get("id", "")
        if entry_id.startswith("entry-"):
            entry_id = entry_id[len("entry-"):]
        link = row.select_one("a")
        href = link.get("href", "") if link else ""
        title_el = row.select_one(".flip-entry-title")
        name = title_el.get_text(strip=True) if title_el else ""

        if not entry_id and href:
            m = re.search(r"/folders/([a-zA-Z0-9_-]{10,})", href) or re.search(
                r"/file/d/([a-zA-Z0-9_-]{10,})", href
            )
            if m:
                entry_id = m.group(1)

        if not entry_id or entry_id in seen_ids:
            continue
        seen_ids.add(entry_id)

        is_folder = "/folders/" in href or "folder" in (row.get("class") or [])
        icon_img = row.select_one("img")
        if icon_img and "folder" in (icon_img.get("src") or "").lower():
            is_folder = True

        entries.append(
            PublicEntry(
                item_id=entry_id,
                name=name or entry_id,
                mime_type=FOLDER_MIME if is_folder else "application/octet-stream",
            )
        )

    return entries


class PublicDownloadBlockedError(RuntimeError):
    """Raised when Google Drive returns an HTML error/quota/login page instead of the file."""


def _is_html_without_attachment(resp: requests.Response) -> bool:
    content_type = (resp.headers.get("Content-Type") or "").lower()
    if "text/html" not in content_type:
        return False
    return "content-disposition" not in (k.lower() for k in resp.headers.keys())


def _extract_html_error_message(html: str, final_url: str = "") -> str:
    soup = BeautifulSoup(html, "html.parser")
    caption_el = soup.select_one(".uc-error-caption, .uc-warning-caption")
    sub_el = soup.select_one(".uc-error-subcaption")
    caption = caption_el.get_text(" ", strip=True) if caption_el else ""
    sub = sub_el.get_text(" ", strip=True) if sub_el else ""
    title = soup.title.string.strip() if soup.title and soup.title.string else ""
    haystack = f"{caption} {sub} {title} {final_url}".lower()

    if "too many users" in haystack or "quota" in haystack or "24 hours" in haystack:
        return (
            "Google Drive tạm khoá tải file này do quá nhiều lượt tải gần đây (giới hạn 24h). "
            "Hãy đăng nhập tài khoản Google trong app hoặc thử lại sau."
        )
    if "accounts.google.com" in haystack or "sign in" in haystack or "request access" in haystack:
        return (
            "File yêu cầu đăng nhập tài khoản Google có quyền truy cập. "
            "Hãy kết nối Google Drive trong app rồi tải lại."
        )
    detail = caption or title or "Trang cảnh báo HTML"
    return (
        f"Google Drive chặn tải công khai ({detail}). "
        "Hãy đăng nhập tài khoản Google trong app để tải ổn định hơn."
    )


def _submit_confirm_form_if_present(
    html: str, base_url: str, session: requests.Session, timeout: int
) -> Optional[requests.Response]:
    soup = BeautifulSoup(html, "html.parser")
    form = soup.find("form", id="download-form")
    if form and form.get("action"):
        action = urljoin(base_url, form["action"])
        params = {}
        for inp in form.find_all("input"):
            name = inp.get("name")
            if name:
                params[name] = inp.get("value", "")
        return session.get(
            action, params=params, headers=_HEADERS, stream=True, timeout=timeout, allow_redirects=True
        )
    link = soup.find("a", id="uc-download-link")
    if link and link.get("href"):
        next_url = urljoin(base_url, link["href"])
        return session.get(
            next_url, headers=_HEADERS, stream=True, timeout=timeout, allow_redirects=True
        )
    return None


def resolve_public_download_response(
    file_id: str, session: requests.Session, timeout: int = 30
) -> requests.Response:
    """Open a streaming response for a public Drive file, bypassing large-file virus scan warning."""
    candidate_urls = [
        f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t",
        f"https://drive.google.com/uc?export=download&confirm=t&id={file_id}",
    ]
    last_html = ""
    last_url = candidate_urls[0]

    for url in candidate_urls:
        resp = session.get(url, headers=_HEADERS, stream=True, timeout=timeout, allow_redirects=True)
        if not _is_html_without_attachment(resp):
            return resp

        html = resp.text
        final_url = resp.url
        resp.close()
        last_html, last_url = html, final_url

        confirmed = _submit_confirm_form_if_present(html, final_url or url, session, timeout)
        if confirmed is not None:
            if not _is_html_without_attachment(confirmed):
                return confirmed
            last_html = confirmed.text
            last_url = confirmed.url
            confirmed.close()

        # If Google explicitly returned a quota/access error page, stop immediately without redundant fallback
        lower_html = last_html.lower()
        if "too many users" in lower_html or "uc-error-caption" in lower_html or "accounts.google.com" in (last_url or "").lower():
            break

    raise PublicDownloadBlockedError(_extract_html_error_message(last_html, last_url))


def extract_filename_from_headers(headers: dict[str, str], default_name: str) -> str:
    """Extract filename from Content-Disposition if available."""
    cd = headers.get("Content-Disposition") or headers.get("content-disposition") or ""
    if not cd:
        return default_name
    m_utf8 = re.search(r"filename\*=UTF-8''([^;]+)", cd, re.IGNORECASE)
    if m_utf8:
        from urllib.parse import unquote
        return unquote(m_utf8.group(1)).strip().strip('"')
    m_plain = re.search(r'filename="?([^";]+)"?', cd, re.IGNORECASE)
    if m_plain:
        return m_plain.group(1).strip()
    return default_name
