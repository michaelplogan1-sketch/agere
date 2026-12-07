"""Bounded ZIP extraction for native clinical deliveries."""

from pathlib import Path
import zipfile


def safe_unzip(zip_path, dest, *, max_bytes=40 * 1024 ** 3, max_files=500_000):
    """Extract a zip without path traversal, absolute paths, links or decompression bombs. -> (files, bytes)."""
    dest = Path(dest).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    total = count = 0
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            name = info.filename
            if info.is_dir():
                continue
            if name.startswith(('/', '\\')) or '..' in Path(name).parts or ':' in Path(name).parts[0]:
                raise ValueError(f'unsafe path in archive: {name[:120]}')
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError(f'links are not allowed in archives: {name[:120]}')
            count += 1
            total += info.file_size
            if count > max_files or total > max_bytes:
                raise ValueError('archive expands beyond the allowed size or file count')
            target = (dest / name).resolve()
            if dest not in target.parents:
                raise ValueError(f'unsafe path in archive: {name[:120]}')
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(target, 'wb') as out:
                written = 0
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > info.file_size + 1024:
                        raise ValueError('archive member larger than declared')
                    out.write(chunk)
    return count, total
