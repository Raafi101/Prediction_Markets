"""Open the browser only after the local engine starts listening."""
import http.client
from pathlib import Path
import sys
import threading
import time
import webbrowser

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine.app import main

port = int(sys.argv[sys.argv.index('--port') + 1]) if '--port' in sys.argv else 8787


def open_ready():
    for _ in range(50):
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
        try:
            connection.request('GET', '/health')
            if connection.getresponse().status == 200:
                webbrowser.open(f'http://127.0.0.1:{port}')
                return
        except OSError:
            time.sleep(.2)
        finally:
            connection.close()


if __name__ == '__main__':
    if '--no-browser' in sys.argv:
        sys.argv.remove('--no-browser')
    else:
        threading.Thread(target=open_ready, daemon=True).start()
    main()
