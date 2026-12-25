"""进程内共享一次截止时间监视；每个请求只登记自己已连接的套接字。"""
import http.client
import socket
import threading
import time
import urllib.request
from contextlib import contextmanager

_condition = threading.Condition()
_active = {}
_worker = None


def _watch():
    global _worker
    with _condition:
        while _active:
            sock = min(_active, key=_active.get)
            delay = _active[sock] - time.monotonic()
            if delay > 0:
                _condition.wait(delay)
                continue
            del _active[sock]
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        _worker = None


@contextmanager
def deadline(timeout):
    """绝对截止时间覆盖响应头和分段正文；超时导致的 EOF 不可误判为成功。"""
    global _worker
    end = time.monotonic() + timeout
    sockets = []

    def register(sock):
        global _worker
        sockets.append(sock)
        with _condition:
            _active[sock] = end
            if not _worker:
                _worker = threading.Thread(target=_watch, daemon=True)
                _worker.start()
            _condition.notify()

    try:
        yield register
    finally:
        with _condition:
            for sock in sockets:
                _active.pop(sock, None)
            _condition.notify()
        if time.monotonic() >= end:
            raise TimeoutError("请求总预算耗尽")


def opener(register):
    """保留 urllib 的重定向与 HTTPS 校验；每次实际连接都服从同一预算。"""
    class Connected:
        def connect(self):
            super().connect()
            register(self.sock)

    class Plain(Connected, http.client.HTTPConnection):
        pass

    class Secure(Connected, http.client.HTTPSConnection):
        pass

    class HTTP(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(Plain, req)

    class HTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(Secure, req)

    return urllib.request.build_opener(urllib.request.ProxyHandler({}), HTTP(), HTTPS())
