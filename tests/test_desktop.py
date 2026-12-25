"""Exercise the same port handshake and parent lifetime as Gloss.exe."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.request import Request, urlopen


class DesktopServer(unittest.TestCase):
    def test_private_port_writable_database_and_exit_on_parent_eof(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp) / 'my papers'
            for run in range(2):
                with subprocess.Popen(
                    [sys.executable, '-B', '-m', 'gloss.desktop'],
                    env={**os.environ, 'GLOSS_DATA_DIR': str(data), 'GLOSS_DB_PATH': ''},
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                ) as child:
                    try:
                        # Bound startup even on Windows, where select() can't wait for pipes.
                        output = []
                        reader = threading.Thread(target=lambda: output.append(child.stdout.readline()))
                        reader.start()
                        reader.join(10)
                        self.assertTrue(output, 'No readiness message')
                        self.assertRegex(output[0], r'^[1-9][0-9]{0,4}\n$')
                        url = f'http://127.0.0.1:{int(output[0])}'
                        with urlopen(url, timeout=5) as response:
                            self.assertIn(b'gloss-menu-btn', response.read())
                        with urlopen(url + '/api/papers', timeout=5) as response:
                            paper = json.load(response)['papers'][0]
                        if run == 0:
                            req = Request(url + '/api/papers/' + str(paper['id']),
                                          data=json.dumps({'title': 'From the desktop'}).encode(),
                                          method='PATCH', headers={'Content-Type': 'application/json', 'Origin': url})
                            with urlopen(req, timeout=5) as response:
                                self.assertEqual(response.status, 200)
                        else:
                            self.assertEqual(paper['title'], 'From the desktop')
                        child.stdin.close()
                        self.assertEqual(child.wait(timeout=8), 0)
                        self.assertTrue((data / 'gloss.db').is_file())
                    finally:
                        if child.poll() is None:
                            child.kill()
                        reader.join(2)
