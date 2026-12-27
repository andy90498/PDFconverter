from __future__ import annotations

import json
import mimetypes
import math
import shutil
import zipfile
import threading
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

import pymupdf as fitz
import qrcode
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageFilter
from werkzeug.datastructures import FileStorage

import config
_fitz_lock = threading.Lock()

try:
    import magic
except ImportError:  # pragma: no cover - Docker image installs python-magic.
    magic = None

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:  # pragma: no cover - HEIC support is verified in Docker.
    pass


Progress = Callable[[int, str | None], None]


class ProcessingError(Exception):
    pass


class PasswordRequired(ProcessingError):
    def __init__(self, files):
        super().__init__("請輸入上鎖 PDF 的密碼")
        self.files = files


def prepare_pdf_uploads(files: list[StoredFile], passwords: dict) -> None:
    """Authenticate all inputs before replacing encrypted temporary uploads."""
    required = []
    for index, item in enumerate(files):
        if item.path.suffix.lower() != '.pdf':
            continue
        with _fitz_lock, fitz.open(item.path) as doc:
            if doc.needs_pass and not doc.authenticate(passwords.get(str(index), '')):
                required.append({'index': index, 'filename': item.original_name,
                                 'incorrect': str(index) in passwords})
    if required:
        raise PasswordRequired(required)
    for index, item in enumerate(files):
        if item.path.suffix.lower() != '.pdf':
            continue
        temp = item.path.with_suffix('.decrypted.tmp')
        with _fitz_lock, fitz.open(item.path) as doc:
            if not doc.is_encrypted and not doc.needs_pass:
                continue
            if doc.needs_pass and not doc.authenticate(passwords.get(str(index), '')):
                raise PasswordRequired([{'index': index, 'filename': item.original_name}])
            doc.save(temp, encryption=fitz.PDF_ENCRYPT_NONE, garbage=4, deflate=True)
        temp.replace(item.path)


def secure_pdf(source: Path, output: Path, mode: str, password: str = '') -> None:
    if mode not in {'lock', 'unlock'}:
        raise ProcessingError('請選擇上鎖或解鎖')
    if mode == 'lock' and (not password or len(password.encode('utf-8')) > 40):
        raise ProcessingError('新密碼必須為 1 到 40 個 UTF-8 位元組')
    with _fitz_lock, fitz.open(source) as doc:
        options = {'encryption': fitz.PDF_ENCRYPT_NONE}
        if mode == 'lock':
            options = {'encryption': fitz.PDF_ENCRYPT_AES_256, 'user_pw': password,
                       'owner_pw': password}
        doc.save(output, garbage=4, deflate=True, **options)


@dataclass(frozen=True)
class StoredFile:
    original_name: str
    safe_name: str
    path: Path
    mime_type: str


def clean_stem(name: str) -> str:
    return _sanitize_component(Path(_safe_filename(name)).stem)


def _sanitize_component(value: str) -> str:
    forbidden = set('\\/:*?"<>|')
    cleaned = "".join(
        "_" if char in forbidden or unicodedata.category(char).startswith("C") else char
        for char in unicodedata.normalize("NFC", value)
    ).strip(" .")
    if not cleaned:
        return "file"
    if cleaned.upper() in {"CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9", "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"}:
        return f"{cleaned}_"
    return cleaned


def _safe_filename(name: str) -> str:
    basename = unicodedata.normalize("NFC", name).replace("\\", "/").rsplit("/", 1)[-1]
    suffix = Path(basename).suffix
    stem = basename[: -len(suffix)] if suffix else basename
    safe_stem = _sanitize_component(stem)
    safe_suffix = "".join(
        "_" if char in '\\/:*?"<>|' or unicodedata.category(char).startswith("C") else char
        for char in suffix
    )
    return f"{safe_stem}{safe_suffix}"


def unique_path(directory: Path, filename: str) -> Path:
    candidate = directory / _safe_filename(filename)
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    index = 2
    while True:
        next_candidate = directory / f"{stem}_{index}{suffix}"
        if not next_candidate.exists():
            return next_candidate
        index += 1


def detect_mime(path: Path) -> str:
    with path.open("rb") as handle:
        header = handle.read(32)
    if header.startswith(b"%PDF-"):
        return "application/pdf"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if b"ftypheic" in header or b"ftypheix" in header or b"ftypheif" in header:
        return "image/heic"
    if magic is not None:
        detected = magic.from_file(str(path), mime=True)
        if detected:
            return detected
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def validate_uploaded_file(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix not in config.ALLOWED_EXTENSIONS:
        raise ProcessingError(f"不支援的副檔名：{suffix}")
    with path.open("rb") as handle:
        header = handle.read(32)
    if suffix == ".pdf" and not header.startswith(b"%PDF-"):
        raise ProcessingError(f"PDF 檔案驗證失敗：{path.name}")
    if suffix in {".jpg", ".jpeg"} and not header.startswith(b"\xff\xd8\xff"):
        raise ProcessingError(f"JPG 檔案驗證失敗：{path.name}")
    if suffix == ".png" and not header.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ProcessingError(f"PNG 檔案驗證失敗：{path.name}")
    mime_type = detect_mime(path)
    if mime_type not in config.ALLOWED_MIME_TYPES and not mime_type.startswith(config.ALLOWED_MIME_PREFIXES):
        raise ProcessingError(f"檔案格式驗證失敗：{path.name}")
    return mime_type


def save_uploads(files: Iterable[FileStorage], job_upload_dir: Path) -> list[StoredFile]:
    job_upload_dir.mkdir(parents=True, exist_ok=True)
    stored_files: list[StoredFile] = []
    total_size = 0
    for uploaded in files:
        if not uploaded or not uploaded.filename:
            continue
        if len(stored_files) >= config.MAX_FILE_COUNT:
            raise ProcessingError(f"一次最多只能上傳 {config.MAX_FILE_COUNT} 個檔案")

        original_name = _safe_filename(uploaded.filename)
        original_ext = Path(original_name).suffix.lower()
        if original_ext not in config.ALLOWED_EXTENSIONS:
            raise ProcessingError(f"不支援的副檔名：{original_ext}")

        stem = clean_stem(original_name)
        safe_name = f"{stem}{original_ext}"

        target = unique_path(job_upload_dir, safe_name)
        uploaded.save(target)
        file_size = target.stat().st_size
        if file_size > config.MAX_FILE_SIZE_BYTES:
            target.unlink(missing_ok=True)
            raise ProcessingError(f"單檔限制為 {config.MAX_FILE_SIZE_MB} MB：{original_name}")
        total_size += file_size
        if total_size > config.MAX_TOTAL_UPLOAD_SIZE_BYTES:
            target.unlink(missing_ok=True)
            raise ProcessingError(f"單次上傳檔案總和不可超過 {config.MAX_TOTAL_UPLOAD_SIZE_GB} GB")
        mime_type = validate_uploaded_file(target)
        stored_files.append(
            StoredFile(
                original_name=original_name,
                safe_name=target.name,
                path=target,
                mime_type=mime_type,
            )
        )
    if not stored_files:
        raise ProcessingError("沒有收到可處理的檔案")
    return stored_files


def write_manifest(directory: Path, stored_files: list[StoredFile]) -> None:
    payload = [
        {
            "original_name": item.original_name,
            "safe_name": item.safe_name,
            "path": str(item.path),
            "mime_type": item.mime_type,
        }
        for item in stored_files
    ]
    (directory / "manifest.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def load_manifest(directory: Path) -> list[StoredFile]:
    payload = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    return [
        StoredFile(
            original_name=item["original_name"],
            safe_name=item["safe_name"],
            path=Path(item["path"]),
            mime_type=item["mime_type"],
        )
        for item in payload
    ]


def pdf_to_images(
    files: list[StoredFile],
    output_zip: Path,
    image_format: str,
    keep_annotations: bool,
    compression: str | int,
    combine_folders: bool,
    progress: Progress,
) -> None:
    fmt = image_format.lower()
    if fmt not in {"jpg", "png"}:
        raise ProcessingError("圖片格式必須是 JPG 或 PNG")
    if fmt == "png":
        jpeg_quality = 100
    else:
        try:
            compression_value = int(compression)
        except (TypeError, ValueError) as exc:
            raise ProcessingError("JPG 壓縮率必須是 0 到 100 的整數") from exc
        if not 0 <= compression_value <= 100:
            raise ProcessingError("JPG 壓縮率必須介於 0 到 100")
        jpeg_quality = max(1, 100 - compression_value)
    pdf_files = [item for item in files if item.path.suffix.lower() == ".pdf"]
    if not pdf_files:
        raise ProcessingError("請上傳至少一個 PDF")

    total_pages = sum(fitz.open(item.path).page_count for item in pdf_files)
    done = 0
    temp_dir = output_zip.parent / "images"
    temp_dir.mkdir(parents=True, exist_ok=True)

    for item in pdf_files:
        doc = fitz.open(item.path)
        folder_name = Path(item.safe_name).stem  # 改用 safe_name，保證每個檔案唯一
        folder = temp_dir if combine_folders else temp_dir / folder_name
        folder.mkdir(parents=True, exist_ok=True)
        matrix = fitz.Matrix(300 / 72, 300 / 72)
        for index, page in enumerate(doc, start=1):
            pix = page.get_pixmap(matrix=matrix, alpha=False, annots=keep_annotations)
            ext = "jpg" if fmt == "jpg" else "png"
            out_path = folder / f"{folder_name}_page_{index:03d}.{ext}"
            if fmt == "jpg":
                pix.pil_save(str(out_path), format="JPEG", quality=jpeg_quality)
            else:
                pix.save(str(out_path))
            done += 1
            progress(round(done / total_pages * 95), f"正在轉換 {item.original_name} 第 {index} 頁")
        doc.close()

    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(temp_dir.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(temp_dir))
    shutil.rmtree(temp_dir, ignore_errors=True)
    progress(100, "圖片轉換完成")


def image_to_pdf_page(image_path: Path, page_mode: str) -> fitz.Document:
    with Image.open(image_path) as image:
        image = ImageOps.exif_transpose(image).convert("RGB")
        width, height = image.size
        temp_jpg = image_path.with_suffix(image_path.suffix + ".normalized.jpg")
        image.save(temp_jpg, "JPEG", quality=98)

    if page_mode == "a4_portrait":
        page_width, page_height = 595, 842
    elif page_mode == "a4_landscape":
        page_width, page_height = 842, 595
    elif page_mode == "original":
        page_width, page_height = width * 72 / 300, height * 72 / 300
    else:
        temp_jpg.unlink(missing_ok=True)
        raise ProcessingError("頁面尺寸設定無效")

    doc = fitz.open()
    page = doc.new_page(width=page_width, height=page_height)
    scale = min(page_width / width, page_height / height)
    draw_width = width * scale
    draw_height = height * scale
    rect = fitz.Rect(
        (page_width - draw_width) / 2,
        (page_height - draw_height) / 2,
        (page_width + draw_width) / 2,
        (page_height + draw_height) / 2,
    )
    page.insert_image(rect, filename=str(temp_jpg), keep_proportion=True)
    temp_jpg.unlink(missing_ok=True)
    return doc


def merge_files_to_pdf(files: list[StoredFile], order: list[int], output_pdf: Path, page_mode: str, progress: Progress) -> None:
    if sorted(order) != list(range(len(files))):
        raise ProcessingError("合併順序資料不完整")
    ordered_files = [files[index] for index in order]

    merged = fitz.open()
    for index, item in enumerate(ordered_files, start=1):
        suffix = item.path.suffix.lower()
        if suffix == ".pdf":
            source = fitz.open(item.path)
            merged.insert_pdf(source)
            source.close()
        elif suffix in config.ALLOWED_IMAGE_EXTENSIONS:
            source = image_to_pdf_page(item.path, page_mode)
            merged.insert_pdf(source)
            source.close()
        else:
            raise ProcessingError(f"不支援的合併檔案：{item.original_name}")
        progress(round(index / len(ordered_files) * 95), f"正在合併 {item.original_name}")
    merged.save(output_pdf, garbage=4, deflate=True)
    merged.close()
    progress(100, "PDF 合併完成")


def page_count(pdf_path: Path) -> int:
    doc = fitz.open(pdf_path)
    count = doc.page_count
    doc.close()
    return count


def render_thumbnail(pdf_path: Path, page_number: int, output_path: Path) -> None:
    with _fitz_lock:
        doc = fitz.open(pdf_path)
        if page_number < 1 or page_number > doc.page_count:
            doc.close()
            raise ProcessingError("頁碼超出範圍")
        page = doc.load_page(page_number - 1)
        zoom = 180 / 72
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False, annots=True)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        pix.pil_save(str(output_path), format="JPEG", quality=85)
        doc.close()


def normalize_keep_pages(page_total: int, selected_pages: list[int], mode: str) -> list[int]:
    selected = sorted({page for page in selected_pages if 1 <= page <= page_total})
    if mode == "keep":
        keep_pages = selected
    elif mode == "delete":
        delete_set = set(selected)
        keep_pages = [page for page in range(1, page_total + 1) if page not in delete_set]
    else:
        raise ProcessingError("頁面處理模式無效")
    if not keep_pages:
        raise ProcessingError("至少必須保留一頁")
    return keep_pages


def extract_pdf_pages(source_pdf: Path, output_pdf: Path, selected_pages: list[int], mode: str, progress: Progress,
                      page_order: list[int] | None = None, rotations: dict | None = None) -> None:
    with fitz.open(source_pdf) as source, fitz.open() as result:
        original = list(range(1, source.page_count + 1))
        edits = page_order is not None
        order = page_order if edits else original
        if not isinstance(order, list) or any(type(p) is not int for p in order) or sorted(order) != original:
            raise ProcessingError("頁面順序資料不完整")
        if mode not in {'keep', 'delete'}:
            raise ProcessingError("頁面處理模式無效")
        angles = {}
        if rotations is not None and not isinstance(rotations, dict):
            raise ProcessingError("旋轉設定無效")
        for key, angle in (rotations or {}).items():
            try:
                page = int(key)
            except (ValueError, TypeError) as exc:
                raise ProcessingError("旋轉頁碼無效") from exc
            if page not in original or type(angle) is not int or angle % 90:
                raise ProcessingError("旋轉設定必須使用有效頁碼與 90 度的倍數")
            angles[page] = angle % 360
        keep = set(original if edits and not selected_pages else normalize_keep_pages(source.page_count, selected_pages, mode))
        keep_pages = [page for page in order if page in keep]
        if edits and keep_pages == original and not any(angles.get(p, 0) for p in keep_pages):
            raise ProcessingError("請先調整頁面順序、旋轉或刪減頁面")
        for index, page_number in enumerate(keep_pages, start=1):
            result.insert_pdf(source, from_page=page_number - 1, to_page=page_number - 1)
            page = result[-1]
            page.set_rotation((page.rotation + angles.get(page_number, 0)) % 360)
            progress(round(index / len(keep_pages) * 95), f"正在整理第 {page_number} 頁")
        result.save(output_pdf, garbage=4, deflate=True)
    progress(100, "PDF 頁面整理完成")


def remove_original_uploads(job_upload_dir: Path) -> None:
    for path in job_upload_dir.iterdir():
        if path.is_file() and path.name != "manifest.json":
            path.unlink(missing_ok=True)


def create_qr_code(download_url: str, output_path: Path) -> None:
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=3)
    qr.add_data(download_url)
    qr.make(fit=True)
    image = qr.make_image(fill_color="#18202d", back_color="white").convert("RGB")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    image.save(output_path)


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "C:/Windows/Fonts/msjh.ttc",
        "C:/Windows/Fonts/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def create_download_info_image(download_url: str, expires_at: datetime, output_path: Path) -> None:
    qr_path = output_path.with_name("download_qr.png")
    if not qr_path.exists():
        create_qr_code(download_url, qr_path)
    qr_size = 360
    qr_x = 500
    qr_y = 125
    qr_image = Image.open(qr_path).resize((qr_size, qr_size))
    expires_local = expires_at.astimezone().strftime("%Y-%m-%d %H:%M")

    canvas = Image.new("RGB", (920, 560), "#f6fbff")
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((24, 24, 896, 536), radius=34, fill="#ffffff", outline="#d9e6ef", width=2)
    draw.text((64, 58), "PDF 轉換器下載資訊", fill="#18202d", font=_font(42))
    draw.text((64, 125), f"有效下載時間：{expires_local}", fill="#617084", font=_font(28))
    draw.text((64, 178), "掃描右側 QR CODE，或使用下方連結下載。", fill="#617084", font=_font(24))

    link_font = _font(21)
    text_start_x = 64
    max_text_width = qr_x - text_start_x - 20  # 保留 20px 間距，避免蓋到 QR CODE
    wrapped = []
    current = ""
    for char in download_url:
        trial = current + char
        if draw.textlength(trial, font=link_font) > max_text_width:
            wrapped.append(current)
            current = char
        else:
            current = trial
    if current:
        wrapped.append(current)

    y = 245
    max_lines = 6  # 寬度變窄，多留幾行避免網址被截斷
    for line in wrapped[:max_lines]:
        draw.text((text_start_x, y), line, fill="#0f8bff", font=link_font)
        y += 30

    canvas.paste(qr_image, (qr_x, qr_y))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path)


def pdf_image_targets(doc: fitz.Document, quality: int) -> dict[int, tuple[float, float]]:
    """Keep enough pixels for the largest placement of each shared image."""
    dpi = 180 + (quality - 10) * 120 / 85
    targets = {}
    for page in doc:
        for xref in {image[0] for image in page.get_images(full=True) if image[0] > 0}:
            for _rect, transform in page.get_image_rects(xref, transform=True):
                width = math.hypot(transform.a, transform.b) * dpi / 72
                height = math.hypot(transform.c, transform.d) * dpi / 72
                previous = targets.get(xref, (0, 0))
                targets[xref] = (max(previous[0], width), max(previous[1], height))
    return targets


def compress_file(source: Path, output: Path, quality: int) -> str:
    """Compress a temporary copy while retaining PDF text and image transparency."""
    import io
    quality_applies = source.suffix.lower() != '.pdf'
    try:
        if source.suffix.lower() == '.pdf':
            with _fitz_lock, fitz.open(source) as doc:
                targets = pdf_image_targets(doc, quality)
                seen = set()
                for page in doc:
                    for image in page.get_images(full=True):
                        xref, mask = image[:2]
                        if xref in seen or mask or xref <= 0 or image[4] == 1:
                            continue
                        seen.add(xref)
                        data = doc.extract_image(xref)
                        if not data:
                            continue
                        with Image.open(io.BytesIO(data['image'])) as im:
                            if im.width * im.height < 4096:
                                continue
                            quality_applies = True
                            im = im.convert('RGB')
                            target = targets.get(xref, im.size)
                            scale = min(1, max(target[0] / im.width, target[1] / im.height))
                            if 0 < scale < .9:
                                im = im.resize((max(1, math.ceil(im.width * scale)),
                                                max(1, math.ceil(im.height * scale))), Image.Resampling.LANCZOS)
                                im = im.filter(ImageFilter.UnsharpMask(radius=.6, percent=100, threshold=3))
                            buffer = io.BytesIO()
                            # Preserve text edges instead of using very low JPEG quality.
                            im.save(buffer, 'JPEG', quality=max(60, quality), optimize=True, subsampling=0)
                        if len(buffer.getvalue()) < len(data['image']):
                            page.replace_image(xref, stream=buffer.getvalue())
                # Remove unused image references left by replace_image before saving.
                doc.save(output, garbage=4, deflate=True, clean=True, encryption=fitz.PDF_ENCRYPT_NONE)
        else:
            with Image.open(source) as im:
                if getattr(im, 'n_frames', 1) != 1:
                    raise ProcessingError('不支援多影格圖片')
                im = ImageOps.exif_transpose(im)
                if output.suffix.lower() == '.png':
                    im.save(output, 'PNG', optimize=True, compress_level=9)
                else:
                    im.convert('RGB').save(output, 'JPEG', quality=quality, optimize=True)
        quality_note = '' if quality_applies else '；此 PDF 沒有可調整的圖片，品質滑桿不影響大小或文字清晰度'
        if output.stat().st_size >= source.stat().st_size and output.suffix.lower() == source.suffix.lower():
            shutil.copyfile(source, output)
            return '無法進一步縮小，提供原始內容副本' + quality_note
        if output.stat().st_size >= source.stat().st_size:
            return '轉換後未縮小，請保留原檔或調低品質'
        return '已試壓縮' if quality_applies else '已壓縮 PDF 結構' + quality_note
    except ProcessingError:
        raise
    except Exception as exc:
        raise ProcessingError(f'無法壓縮 {source.name}：檔案無效或格式不支援') from exc
