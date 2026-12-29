"""Приёмник только в закрытой сети CI, без журналов и пересылки."""
import email
import email.policy
import re
import socket
import ssl
from pathlib import Path

context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/tls/cert.pem", "/tls/key.pem")
server = socket.create_server(("0.0.0.0", 2465))
number = 0
while True:
    peer, _ = server.accept()
    with context.wrap_socket(peer, server_side=True) as conn, conn.makefile("rb") as stream:
        conn.sendall(b"220 CI\r\n")
        for line in stream:
            verb = line.split()[0].upper()
            if verb == b"EHLO":
                conn.sendall(b"250-CI\r\n250 AUTH PLAIN\r\n")
            elif verb == b"AUTH":
                conn.sendall(b"235 OK\r\n")
            elif verb == b"DATA":
                conn.sendall(b"354 go\r\n")
                raw = bytearray()
                for part in stream:
                    if part == b".\r\n":
                        break
                    raw.extend(part)
                else:
                    break
                body = email.message_from_bytes(bytes(raw), policy=email.policy.default).get_content()
                match = re.search(r"#\w+=([^\s]+)|Код подтверждения: (\d+)", body)
                number += 1
                path = Path("/tmp/next")
                path.write_text((match[1] or match[2]) if match else "notice")
                path.rename(f"/tmp/mail{number}")
                conn.sendall(b"250 OK\r\n")
            elif verb == b"QUIT":
                break
            else:
                conn.sendall(b"250 OK\r\n")
