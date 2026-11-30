"""HTTP-транспорт для внешних адресов из каталога и discovery-фидов."""

import ipaddress
import socket

import httpx


class PublicFeedTransport(httpx.HTTPTransport):
    def __init__(self, concurrency: int):
        # Пул видит IP вместо имени. Не переиспользуем TLS-соединение между доменами на одном IP.
        super().__init__(
            limits=httpx.Limits(max_connections=concurrency, max_keepalive_connections=0)
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme not in ("https", "http") or not url.host or url.userinfo:
            raise httpx.UnsupportedProtocol("Недопустимый адрес публичного фида")
        hostname = url.raw_host.decode("ascii")
        try:
            addresses = socket.getaddrinfo(
                host=hostname,
                port=url.port or (443 if url.scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
        except OSError as exc:
            raise httpx.ConnectError("Имя сервера фида недоступно") from exc
        public = []
        for _, _, _, _, address in addresses:
            ip = ipaddress.ip_address(address[0])
            if not ip.is_global or ip.is_multicast or getattr(ip, "ipv4_mapped", None) is not None:
                raise httpx.UnsupportedProtocol("Фид должен использовать публичный сетевой адрес")
            if str(ip) not in public:
                public.append(str(ip))
        if not public:
            raise httpx.ConnectError("У фида нет адресов")
        for i, ip in enumerate(public):
            pinned = httpx.Request(
                method=request.method,
                url=url.copy_with(host=ip),
                headers=request.headers,
                stream=request.stream,
                extensions={**request.extensions, "sni_hostname": hostname},
            )
            try:
                return super().handle_request(request=pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if i == len(public) - 1:
                    raise
        raise httpx.ConnectError("Сервер фида недоступен")
