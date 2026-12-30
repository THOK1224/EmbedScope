"""只接收回环地址的已认证 JSON 请求，不开放审批和脚本接口。"""
import json
import secrets
import socketserver
import threading
from core import uid


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        core = self.server.core
        client = uid()
        try:
            self.connection.settimeout(5)
            if not secrets.compare_digest(self.rfile.readline(100).strip(), self.server.token.encode()):
                return
            self.connection.settimeout(None)
            core.clients.add(client)
            core.log('MCP open','AI',client=client)
            self.wfile.write(b'ok\n')
            while line := self.rfile.readline(1024*1024):
                if not line.endswith(b'\n'):
                    break
                req = json.loads(line)
                if not isinstance(req.get('params'),dict) or not isinstance(req.get('op'),str):
                    break
                result = core.call(req['op'],req['params'],client)
                self.wfile.write(json.dumps(result,allow_nan=False).encode()+b'\n')
        except (OSError,ValueError,TypeError,AttributeError) as exc:
            core.log('MCP','AI','error',client=client,error=str(exc))
        finally:
            if client in core.clients:
                core.clients.discard(client)
                core.revoke(client,'MCP 离线')
                core.log('MCP close','AI',client=client)


class Service(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, core):
        super().__init__(('127.0.0.1',0), Handler)
        self.core = core
        self.token = secrets.token_hex(32)
        path = core.home/'endpoint.json'
        path.write_text(json.dumps(dict(port=self.server_address[1],token=self.token)),encoding='utf8')
        threading.Thread(target=self.serve_forever,args=(.1,),daemon=True).start()

    def close(self):
        self.shutdown()
        self.server_close()
