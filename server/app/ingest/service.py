from __future__ import annotations

import ipaddress
import re
import socket
import unicodedata
import uuid
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import pdfplumber
from bs4 import BeautifulSoup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utc_now
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import sha256_bytes
from app.db.models import Job, Segment, Source

PARSER_VERSION = "v1"

ALLOWED_UPLOAD_MIMES = {
    "application/pdf",
    "text/html",
    "text/plain",
    "application/xhtml+xml",
}


def normalize_source_text(raw: str) -> str:
    """Normalize line endings and Unicode (NFC) once so codepoint offsets are reproducible."""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = unicodedata.normalize("NFC", text)
    # Collapse repeated spaces inside lines while preserving paragraph structure
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    return "\n".join(lines).strip()


def _is_forbidden_ip(ip_str: str, *, allow_loopback: bool) -> bool:
    ip = ipaddress.ip_address(ip_str)
    if allow_loopback and ip.is_loopback:
        return False
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_origin_url(url: str) -> tuple[str, int, list[str]]:
    """Validate HTTPS scheme, allowlisted host, port, and resolved IPs (SSRF protection)."""
    settings = get_settings()
    parsed = urlparse(url)
    is_local_test = settings.allow_loopback_fetch and parsed.hostname in {"127.0.0.1", "localhost"}

    if parsed.scheme not in (("https", "http") if is_local_test else ("https",)):
        raise AppError(
            status_code=400,
            code="URL_SCHEME_FORBIDDEN",
            message="仅允许公开 HTTPS 原文链接。",
            retryable=False,
        )

    host = (parsed.hostname or "").lower()
    if not host:
        raise AppError(status_code=400, code="URL_INVALID", message="无效的来源网址。")

    if host not in settings.allowlist_hosts:
        raise AppError(
            status_code=403,
            code="SOURCE_HOST_NOT_ALLOWED",
            message=f"来源域名不在官方白名单内：{host}",
            retryable=False,
        )

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not is_local_test and port != 443:
        raise AppError(
            status_code=400,
            code="URL_PORT_FORBIDDEN",
            message="仅允许标准 HTTPS 443 端口。",
            retryable=False,
        )

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise AppError(
            status_code=400,
            code="DNS_RESOLUTION_FAILED",
            message=f"无法解析来源域名：{host}",
            retryable=False,
        ) from exc

    ips = sorted({str(info[4][0]) for info in infos})
    if not ips:
        raise AppError(status_code=400, code="DNS_EMPTY", message="域名解析结果为空。")

    for ip_str in ips:
        if _is_forbidden_ip(ip_str, allow_loopback=is_local_test):
            raise AppError(
                status_code=403,
                code="SSRF_BLOCKED",
                message="目标地址属于私网、回环或受限网段，已拒绝访问。",
                retryable=False,
            )

    return host, port, ips


def detect_media_type(data: bytes, declared_mime: str | None, filename: str | None) -> str:
    """Validate file signature + content type jointly."""
    head = data[:16]
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    stripped = data.lstrip()[:64].lower()
    if (
        stripped.startswith(b"<!doctype html")
        or stripped.startswith(b"<html")
        or b"<body" in data[:1024].lower()
        or b"<p" in data[:1024].lower()
    ):
        return "text/html"

    # Accept clean UTF-8 plain text (used for S1-S4 fixtures and plain policy copies)
    if declared_mime in ("text/plain", "text/html", None) or (
        filename and filename.lower().endswith((".txt", ".html", ".htm"))
    ):
        try:
            decoded = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AppError(
                status_code=415,
                code="UNSUPPORTED_MEDIA_TYPE",
                message="仅支持文本型 PDF、静态 HTML 或 UTF-8 纯文本文件。",
                retryable=False,
            ) from exc
        if "\x00" in decoded:
            raise AppError(
                status_code=415,
                code="UNSUPPORTED_MEDIA_TYPE",
                message="检测到二进制非法内容，请上传文本型 PDF 或公开 HTML。",
                retryable=False,
            )
        return "text/plain"

    raise AppError(
        status_code=415,
        code="UNSUPPORTED_MEDIA_TYPE",
        message="不支持的文件类型，请上传文本型 PDF 或静态 HTML。",
        retryable=False,
    )


def store_blob(data: bytes, sha256: str) -> str:
    settings = get_settings()
    blob_key = f"{sha256[:2]}/{sha256}"
    target: Path = settings.blob_dir / blob_key
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.write_bytes(data)
    return blob_key


def read_blob(blob_key: str) -> bytes:
    settings = get_settings()
    target = (settings.blob_dir / blob_key).resolve()
    root = settings.blob_dir.resolve()
    if not str(target).startswith(str(root)):
        raise AppError(status_code=403, code="INVALID_BLOB_KEY", message="非法存储路径。")
    if not target.exists():
        raise AppError(status_code=404, code="BLOB_NOT_FOUND", message="原始快照不存在。")
    return target.read_bytes()


@dataclass
class ParsedSegmentData:
    ordinal: int
    page: int | None
    section: str | None
    paragraph: int | None
    text: str
    bbox_map: dict[str, Any] | None = None


@dataclass
class ParseResult:
    ok: bool
    title: str | None
    segments: list[ParsedSegmentData]
    error_reason: str | None = None


def parse_html_bytes(data: bytes) -> ParseResult:
    try:
        html_text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        try:
            html_text = data.decode("gb18030", errors="strict")
        except UnicodeDecodeError:
            return ParseResult(ok=False, title=None, segments=[], error_reason="HTML 编码无法识别，请补充可读原文。")

    soup = BeautifulSoup(html_text, "lxml")
    for tag in soup(["script", "style", "noscript", "iframe", "nav", "footer"]):
        tag.decompose()

    title_tag = soup.find("title")
    h1_tag = soup.find("h1")
    title = (h1_tag.get_text(" ", strip=True) if h1_tag else None) or (
        title_tag.get_text(" ", strip=True) if title_tag else None
    )

    body = soup.find("main") or soup.find("article") or soup.body or soup
    segments: list[ParsedSegmentData] = []
    current_section: str | None = None
    ordinal = 0
    para_num = 0

    for el in body.find_all(["h1", "h2", "h3", "h4", "p", "li"]):
        txt = normalize_source_text(el.get_text(" ", strip=True))
        if not txt:
            continue
        if el.name in ("h1", "h2", "h3", "h4"):
            current_section = txt[:200]
            continue
        ordinal += 1
        para_num += 1
        segments.append(
            ParsedSegmentData(
                ordinal=ordinal,
                page=1,
                section=current_section or "正文",
                paragraph=para_num,
                text=txt,
            )
        )

    if not segments:
        raw_txt = normalize_source_text(body.get_text("\n"))
        for idx, line in enumerate([ln.strip() for ln in raw_txt.split("\n") if ln.strip()], start=1):
            segments.append(
                ParsedSegmentData(ordinal=idx, page=1, section="正文", paragraph=idx, text=line)
            )

    if not segments:
        return ParseResult(
            ok=False,
            title=title,
            segments=[],
            error_reason="未能从静态网页提取有效正文（可能为动态脚本渲染页或登录墙），请补充原文。",
        )
    return ParseResult(ok=True, title=title, segments=segments)


def parse_plain_text_bytes(data: bytes) -> ParseResult:
    try:
        text = normalize_source_text(data.decode("utf-8"))
    except UnicodeDecodeError:
        return ParseResult(ok=False, title=None, segments=[], error_reason="文本编码无法识别。")
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    if not lines:
        return ParseResult(ok=False, title=None, segments=[], error_reason="文件内容为空。")
    segments = [
        ParsedSegmentData(ordinal=idx, page=1, section="正文", paragraph=idx, text=line)
        for idx, line in enumerate(lines, start=1)
    ]
    return ParseResult(ok=True, title=lines[0][:80], segments=segments)


def _looks_garbled(text: str) -> bool:
    if not text:
        return True
    replacement_ratio = text.count("\ufffd") / max(len(text), 1)
    if replacement_ratio > 0.05:
        return True
    cid_count = len(re.findall(r"\(cid:\d+\)", text))
    return cid_count > 3


def parse_pdf_bytes(data: bytes) -> ParseResult:
    settings = get_settings()
    try:
        with pdfplumber.open(BytesIO(data)) as pdf:
            if len(pdf.pages) > settings.source_max_pages:
                return ParseResult(
                    ok=False,
                    title=None,
                    segments=[],
                    error_reason=f"PDF 页数超过上限（{settings.source_max_pages} 页）。",
                )
            segments: list[ParsedSegmentData] = []
            ordinal = 0
            total_chars = 0
            title: str | None = None
            for page_idx, page in enumerate(pdf.pages, start=1):
                raw_page = page.extract_text() or ""
                normalized = normalize_source_text(raw_page)
                if not normalized:
                    continue
                if _looks_garbled(normalized):
                    return ParseResult(
                        ok=False,
                        title=title,
                        segments=[],
                        error_reason="PDF 存在乱码或编码损坏，请补充可核实文本版本。",
                    )
                total_chars += len(normalized)
                paragraphs = [p.strip() for p in re.split(r"\n+", normalized) if p.strip()]
                if title is None and paragraphs:
                    title = paragraphs[0][:120]
                for p_idx, p_text in enumerate(paragraphs, start=1):
                    ordinal += 1
                    segments.append(
                        ParsedSegmentData(
                            ordinal=ordinal,
                            page=page_idx,
                            section=f"第 {page_idx} 页",
                            paragraph=p_idx,
                            text=p_text,
                        )
                    )
            if total_chars < 8 or not segments:
                return ParseResult(
                    ok=False,
                    title=title,
                    segments=[],
                    error_reason="PDF 未提取到可读正文（可能为扫描件或纯图片），请补充文本型原文。",
                )
            return ParseResult(ok=True, title=title, segments=segments)
    except Exception as exc:
        return ParseResult(
            ok=False,
            title=None,
            segments=[],
            error_reason=f"PDF 解析失败（可能加密或损坏）：{type(exc).__name__}",
        )


def parse_source_bytes(media_type: str, data: bytes) -> ParseResult:
    if media_type == "application/pdf":
        return parse_pdf_bytes(data)
    if media_type in ("text/html", "application/xhtml+xml"):
        return parse_html_bytes(data)
    if media_type == "text/plain":
        return parse_plain_text_bytes(data)
    return ParseResult(ok=False, title=None, segments=[], error_reason=f"不支持的媒体类型：{media_type}")


async def fetch_remote_url(url: str) -> tuple[bytes, str]:
    settings = get_settings()
    validate_origin_url(url)
    chunks: list[bytes] = []
    total = 0

    timeout = httpx.Timeout(settings.source_fetch_timeout_sec, connect=settings.upstream_connect_timeout_sec)
    try:
        async with (
            httpx.AsyncClient(follow_redirects=False, timeout=timeout) as client,
            client.stream("GET", url, headers={"User-Agent": "PolicyTong-I1/1.0"}) as resp,
        ):
                if resp.status_code in (301, 302, 303, 307, 308):
                    raise AppError(
                        status_code=400,
                        code="REDIRECT_FORBIDDEN",
                        message="来源链接发生重定向，请提交最终公开原文链接。",
                        retryable=False,
                    )
                if resp.status_code >= 400:
                    raise AppError(
                        status_code=400,
                        code="SOURCE_FETCH_FAILED",
                        message=f"无法获取来源链接（HTTP {resp.status_code}），请核对或补充原文文件。",
                        retryable=False,
                    )
                ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > settings.source_max_bytes:
                        raise AppError(
                            status_code=413,
                            code="PAYLOAD_TOO_LARGE",
                            message="来源文件超过大小上限（10 MiB）。",
                            retryable=False,
                        )
                    chunks.append(chunk)
    except AppError:
        raise
    except httpx.TimeoutException as exc:
        raise AppError(
            status_code=504,
            code="SOURCE_FETCH_TIMEOUT",
            message="抓取公开链接超时，请稍后重试或改传原文文件。",
            retryable=True,
        ) from exc
    except httpx.HTTPError as exc:
        raise AppError(
            status_code=502,
            code="SOURCE_FETCH_ERROR",
            message=f"抓取公开链接失败：{type(exc).__name__}",
            retryable=True,
        ) from exc

    data = b"".join(chunks)
    media_type = detect_media_type(data, ctype or None, None)
    return data, media_type


async def create_source_from_upload_or_url(
    db: AsyncSession,
    *,
    origin_url: str,
    region_code: str,
    matter_code: str,
    publisher: str | None = None,
    title: str | None = None,
    file_bytes: bytes | None = None,
    declared_mime: str | None = None,
    filename: str | None = None,
    fetch_url: str | None = None,
) -> tuple[Source, Job | None, bool]:
    """Create source + ingest job atomically. Returns (source, job_or_none, is_duplicate)."""
    settings = get_settings()

    if file_bytes is not None:
        if len(file_bytes) > settings.source_max_bytes:
            raise AppError(
                status_code=413,
                code="PAYLOAD_TOO_LARGE",
                message="上传文件超过大小上限（10 MiB）。",
                retryable=False,
            )
        media_type = detect_media_type(file_bytes, declared_mime, filename)
        digest = sha256_bytes(file_bytes)

        # Deduplicate check: same sha256 returns existing source record for confirmation
        dup_res = await db.execute(select(Source).where(Source.sha256 == digest))
        existing = dup_res.scalars().first()
        if existing is not None:
            return existing, None, True

        blob_key = store_blob(file_bytes, digest)
        source = Source(
            origin_url=origin_url,
            publisher=publisher,
            title=title,
            fetched_at=utc_now(),
            sha256=digest,
            media_type=media_type,
            blob_key=blob_key,
            region_code=region_code,
            matter_code=matter_code,
            verification="pending",
            parser_status="queued",
        )
        db.add(source)
        await db.flush()

        job = Job(
            type="ingest_source",
            source_id=source.id,
            input_hash=digest,
            state="queued",
            stage="parse",
            available_at=utc_now(),
            payload={"mode": "upload"},
        )
        db.add(job)
        await db.commit()
        await db.refresh(source)
        await db.refresh(job)
        return source, job, False

    if fetch_url:
        # Validate URL upfront before enqueueing fetch
        validate_origin_url(fetch_url)
        # Check if same origin_url already ingested and parsed
        dup_res = await db.execute(
            select(Source).where(Source.origin_url == fetch_url, Source.parser_status == "parsed")
        )
        existing = dup_res.scalars().first()
        if existing is not None:
            return existing, None, True

        placeholder_hash = sha256_bytes(f"pending:{fetch_url}:{uuid.uuid4()}".encode())
        source = Source(
            origin_url=fetch_url,
            publisher=publisher,
            title=title,
            fetched_at=utc_now(),
            sha256=placeholder_hash,
            media_type="text/html",
            blob_key="",
            region_code=region_code,
            matter_code=matter_code,
            verification="pending",
            parser_status="queued",
        )
        db.add(source)
        await db.flush()

        job = Job(
            type="ingest_source",
            source_id=source.id,
            input_hash=placeholder_hash,
            state="queued",
            stage="fetch",
            available_at=utc_now(),
            payload={"mode": "url", "url": fetch_url},
        )
        db.add(job)
        await db.commit()
        await db.refresh(source)
        await db.refresh(job)
        return source, job, False

    raise AppError(
        status_code=400,
        code="MISSING_SOURCE_INPUT",
        message="请提供公开链接或上传原文文件。",
        retryable=False,
    )


async def execute_ingest_job(
    db: AsyncSession,
    job: Job,
    *,
    expected_lease_token: uuid.UUID | None = None,
) -> None:
    """Worker execution for ingest_source: fetch (if url) -> parse -> save segments.
    Verifies lease ownership before and after IO so a stale worker never overwrites state.
    """
    assert job.source_id is not None
    job_id = job.id
    source_id = job.source_id

    if expected_lease_token is not None:
        fresh_check = (
            await db.execute(select(Job).where(Job.id == job_id).with_for_update())
        ).scalar_one_or_none()
        if (
            fresh_check is None
            or fresh_check.state != "running"
            or fresh_check.lease_token != expected_lease_token
        ):
            await db.rollback()
            return
        job = fresh_check

    source = await db.get(Source, source_id)
    if source is None:
        job.state = "failed"
        job.last_error = "Source record missing"
        await db.commit()
        return

    payload = job.payload or {}
    if payload.get("mode") == "url":
        job.stage = "fetch"
        await db.commit()
        try:
            data, media_type = await fetch_remote_url(str(payload["url"]))
        except AppError as err:
            if expected_lease_token is not None:
                locked = (
                    await db.execute(select(Job).where(Job.id == job_id).with_for_update())
                ).scalar_one_or_none()
                if locked is None or locked.lease_token != expected_lease_token:
                    await db.rollback()
                    return
                job = locked
            source.verification = "needs_source"
            source.parser_status = "failed"
            source.notes = err.message
            job.state = "needs_source"
            job.last_error = err.message
            job.lease_until = None
            job.lease_token = None
            await db.commit()
            return

        digest = sha256_bytes(data)
        # Check duplicate content against other already-parsed sources
        dup_q = await db.execute(
            select(Source).where(Source.sha256 == digest, Source.id != source.id)
        )
        dup_src = dup_q.scalars().first()
        blob_key = store_blob(data, digest)
        source.sha256 = digest
        source.media_type = media_type
        source.blob_key = blob_key
        source.fetched_at = utc_now()
        if dup_src is not None:
            source.notes = f"与已有快照 {dup_src.id} 内容一致，请核对是否重复录入。"
    else:
        data = read_blob(source.blob_key)

    job.stage = "parse"
    await db.commit()
    parsed = parse_source_bytes(source.media_type, data)

    # Re-verify lease before writing segments & final job state
    if expected_lease_token is not None:
        locked = (
            await db.execute(select(Job).where(Job.id == job_id).with_for_update())
        ).scalar_one_or_none()
        if (
            locked is None
            or locked.state != "running"
            or locked.lease_token != expected_lease_token
        ):
            await db.rollback()
            return
        job = locked

    if not parsed.ok:
        source.verification = "needs_source"
        source.parser_status = "failed"
        source.notes = parsed.error_reason
        job.state = "needs_source"
        job.last_error = parsed.error_reason
        job.lease_until = None
        job.lease_token = None
        await db.commit()
        return

    if not source.title and parsed.title:
        source.title = parsed.title

    # Replace segments if re-parsed on fresh source
    existing_segs = (
        await db.execute(select(Segment).where(Segment.source_id == source.id))
    ).scalars().all()
    if not existing_segs:
        for seg in parsed.segments:
            db.add(
                Segment(
                    source_id=source.id,
                    ordinal=seg.ordinal,
                    page=seg.page,
                    section=seg.section,
                    paragraph=seg.paragraph,
                    text=seg.text,
                    bbox_map=seg.bbox_map,
                    parser_version=PARSER_VERSION,
                )
            )

    source.parser_status = "parsed"
    job.state = "succeeded"
    job.stage = "completed"
    job.last_error = None
    job.lease_until = None
    job.lease_token = None
    await db.commit()


def locate_quote_in_segment(segment_text: str, quote: str) -> tuple[int, int] | None:
    """Locate exact codepoint span [start_cp, end_cp) in segment_text.
    Returns None if not found or if ambiguous (multiple matches - never guess first).
    """
    if not quote:
        return None
    first = segment_text.find(quote)
    if first == -1:
        return None
    second = segment_text.find(quote, first + 1)
    if second != -1:
        # Ambiguous repeated match -> require context or manual disambiguation
        return None
    return first, first + len(quote)


def slice_evidence_context(
    segment_text: str, start_cp: int, end_cp: int
) -> tuple[str, str, str]:
    """Return (before, match, after) using exact Python Unicode codepoint slices."""
    before = segment_text[:start_cp]
    match = segment_text[start_cp:end_cp]
    after = segment_text[end_cp:]
    return before, match, after
