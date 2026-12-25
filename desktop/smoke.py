"""Smoke-test a built, extracted Windows bundle with no developer Python in the child."""

import json
from pathlib import Path
import os
from queue import Queue
import subprocess
import sys
import tempfile
import threading
from urllib.request import Request, urlopen
from zipfile import ZipFile


def smoke(archive):
    with tempfile.TemporaryDirectory() as tmp:
        with ZipFile(archive) as z:
            z.extractall(tmp)
        root = Path(tmp) / 'Gloss'
        for name in ('Gloss.exe', 'WebView2Loader.dll', 'Microsoft.Web.WebView2.Core.dll',
                     'Microsoft.Web.WebView2.WinForms.dll', 'runtime/python.exe'):
            with (root / name).open('rb') as binary:
                if binary.read(2) != b'MZ':
                    raise RuntimeError(f'Missing executable: {name}')
        data = Path(tmp) / 'Temporary test data'
        args = [str(root / 'runtime/python.exe'), '-I', '-B', '-m', 'gloss.desktop']
        env = dict(os.environ, GLOSS_DATA_DIR=str(data), GLOSS_DB_PATH='')
        if sys.platform != 'win32':
            args.insert(0, os.environ['WINE64'])
            env['GLOSS_DATA_DIR'] = 'Z:' + str(data).replace('/', '\\')
        for run in range(2):
            with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  cwd=tmp, env=env, text=True) as child:
                try:
                    ports = Queue()
                    threading.Thread(target=lambda: ports.put(child.stdout.readline()), daemon=True).start()
                    port = int(ports.get(timeout=30))
                    origin = f'http://127.0.0.1:{port}'
                    for asset in ('/', '/static/js/editor.js', '/static/css/app.css'):
                        with urlopen(origin + asset, timeout=5) as r:
                            if not r.read():
                                raise RuntimeError(f'Empty {asset}')
                    with urlopen(origin + '/api/papers', timeout=5) as r:
                        paper = json.load(r)['papers'][0]
                    if not run:
                        update = Request(origin + '/api/papers/' + str(paper['id']),
                                         method='PATCH', data=b'{"title":"Portable app"}',
                                         headers={'Content-Type': 'application/json', 'Origin': origin})
                        with urlopen(update, timeout=5) as r:
                            r.read()
                    elif paper['title'] != 'Portable app':
                        raise RuntimeError('Change missing after restart')
                    child.stdin.close()
                    if child.wait(timeout=10) != 0 or not (data / 'gloss.db').exists():
                        raise RuntimeError('Unexpected exit or database path')
                finally:
                    if child.poll() is None:
                        child.kill()
        print('Windows runtime: assets, SQLite edit, stop, restart, persistence and exit OK')


if __name__ == '__main__':
    smoke(sys.argv[1])
