"""Real HTTP compression checks. Uses only generated files and loopback networking."""
from __future__ import annotations
import argparse
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pymupdf as fitz
from PIL import Image
import pillow_heif
pillow_heif.register_heif_opener()


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def upload(url, path, quality):
    target = urlsplit(url)
    connection = http.client.HTTPConnection(target.hostname, target.port, timeout=300)
    boundary = 'compression-verification-boundary'
    prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="quality"\r\n\r\n{quality}\r\n'
              f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{path.name}"\r\n'
              'Content-Type: application/octet-stream\r\n\r\n').encode()
    suffix = f'\r\n--{boundary}--\r\n'.encode()
    connection.putrequest('POST', '/api/compress')
    connection.putheader('Content-Type', f'multipart/form-data; boundary={boundary}')
    connection.putheader('Content-Length', str(len(prefix) + path.stat().st_size + len(suffix)))
    connection.endheaders()
    connection.send(prefix)
    with path.open('rb') as source:
        while chunk := source.read(1024 * 1024):
            connection.send(chunk)
    connection.send(suffix)
    response = connection.getresponse()
    payload = json.loads(response.read())
    status = response.status
    connection.close()
    return status, payload


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--gunicorn', action='store_true')
    parser.add_argument('--in-process', action='store_true')
    parser.add_argument('--report', default='data/compression-verification.json')
    args = parser.parse_args()
    process = None
    report = {'python': sys.version, 'transport': 'Flask test client' if args.in_process else 'HTTP', 'versions': {}, 'checks': [], 'passed': False}
    from importlib.metadata import version
    for package in ['Flask', 'PyMuPDF', 'Pillow', 'pillow-heif']:
        report['versions'][package] = version(package)
    try:
        with tempfile.TemporaryDirectory(prefix='compression-check-', ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            os.environ['STORAGE_DIR'] = str(root / 'storage')
            os.environ['PUBLIC_BASE_URL'] = ''
            port = 0
            local_client = None
            if args.in_process:
                import app
                local_client = app.app.test_client()
            else:
                import socket
                with socket.socket() as sock:
                    sock.bind(('127.0.0.1', 0))
                    port = sock.getsockname()[1]
                if args.gunicorn:
                    command = [sys.executable, '-m', 'gunicorn', '--bind', f'127.0.0.1:{port}',
                               '--workers', '2', '--threads', '2', '--timeout', '300', 'app:app']
                else:
                    command = [sys.executable, '-c', f"import app; app.app.run(host='127.0.0.1', port={port}, debug=False)"]
                process = subprocess.Popen(command)
                for _ in range(100):
                    try:
                        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
                        connection.request('GET', '/')
                        assert connection.getresponse().status == 200
                        connection.close()
                        break
                    except OSError:
                        time.sleep(.1)
                else:
                    raise RuntimeError('Test server did not become ready')
            url = f'http://127.0.0.1:{port}'

            def check(path, quality=30, expected=200):
                before = digest(path)
                started = time.perf_counter()
                if local_client:
                    with path.open('rb') as source:
                        response = local_client.post('/api/compress', data={'quality': str(quality), 'files': (source, path.name)})
                    status, result = response.status_code, response.get_json()
                else:
                    status, result = upload(url, path, quality)
                assert status == expected, (path.name, status, result)
                row = {'file': path.name, 'quality': quality, 'input_bytes': path.stat().st_size,
                       'http_status': status, 'seconds': round(time.perf_counter() - started, 3)}
                if status == 200:
                    if local_client:
                        output = local_client.get(urlsplit(result['download_url']).path).data
                    else:
                        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=300)
                        connection.request('GET', urlsplit(result['download_url']).path)
                        response = connection.getresponse()
                        assert response.status == 200
                        output = response.read()
                        connection.close()
                    assert len(output) == result['compression_rows'][0]['size']
                    if path.suffix == '.pdf':
                        with fitz.open(stream=output, filetype='pdf') as doc:
                            assert doc.page_count == 4
                            assert all('Large page' in page.get_text() for page in doc)
                            for page in doc:
                                page.get_pixmap(matrix=fitz.Matrix(.25, .25))
                    else:
                        with Image.open(io.BytesIO(output)) as image, Image.open(path) as original:
                            assert image.size == original.size
                            image.load()
                    row.update(output_bytes=len(output), message=result['compression_rows'][0]['message'])
                else:
                    row['error'] = result['error']
                assert digest(path) == before
                report['checks'].append(row)
                print(json.dumps(row, ensure_ascii=False), flush=True)
                return row

            sample = Image.frombytes('RGB', (1024, 768), os.urandom(1024 * 768 * 3))
            for extension in ['heic', 'heif']:
                path = root / f'sample.{extension}'
                sample.save(path, format='HEIF', quality=90)
                low = check(path, 20)
                high = check(path, 90)
                assert low['output_bytes'] < high['output_bytes']
            sequence = root / 'sequence.heic'
            sample.save(sequence, format='HEIF', save_all=True, append_images=[sample], quality=60)
            check(sequence, expected=400)
            invalid = root / 'broken.heif'
            invalid.write_bytes(b'not a heif image')
            check(invalid, expected=400)
            # 103 MiB of real RGB pixels; no padding or fabricated file size.
            large = Image.frombytes('RGB', (6000, 6000), os.urandom(6000 * 6000 * 3))
            png = root / 'large.png'
            large.save(png, compress_level=0)
            check(png)
            jpg = root / 'large.jpg'
            large.save(jpg, quality=100, subsampling=0)
            check(jpg)
            large.close()
            pdf = root / 'large.pdf'
            with fitz.open() as doc:
                for number in range(4):
                    page = doc.new_page()
                    page.insert_text((20, 30), f'Large page {number}')
                    image = Image.frombytes('RGB', (3072, 3072), os.urandom(3072 * 3072 * 3))
                    buffer = io.BytesIO()
                    image.save(buffer, 'PNG', compress_level=0)
                    page.insert_image(fitz.Rect(20, 50, 570, 600), stream=buffer.getvalue())
                    image.close()
                doc.save(pdf)
            row = check(pdf)
            assert row['output_bytes'] < row['input_bytes']
            report['passed'] = True
    finally:
        if process:
            process.terminate()
            process.wait(timeout=15)
        destination = Path(args.report)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()

