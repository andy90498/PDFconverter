from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading, http.client
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        data = b'x' * 1048576
        self.send_response(200)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
    conn.request('GET', '/')
    data = conn.getresponse().read()
    print('received', len(data))
finally:
    server.shutdown()
