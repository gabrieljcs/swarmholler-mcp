"""Loopback SMTP integration test: prove Kindle delivery really sends email."""

import email
import email.policy
import os
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import kindle


class _SMTPHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 localhost ESMTP\r\n")
        while True:
            line = self.rfile.readline()
            if not line:
                break
            command = line.decode("utf-8", "replace").strip().upper()
            if command.startswith(("EHLO", "HELO")):
                self.wfile.write(b"250-localhost\r\n250 SIZE 52428800\r\n")
            elif command.startswith(("MAIL FROM", "RCPT TO", "RSET", "NOOP")):
                self.wfile.write(b"250 OK\r\n")
            elif command.startswith("DATA"):
                self.wfile.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                chunks = []
                while True:
                    chunk = self.rfile.readline()
                    if not chunk or chunk in (b".\r\n", b".\n"):
                        break
                    if chunk.startswith(b".."):
                        chunk = chunk[1:]
                    chunks.append(chunk)
                self.server.messages.append(b"".join(chunks))
                self.wfile.write(b"250 OK queued\r\n")
            elif command.startswith("QUIT"):
                self.wfile.write(b"221 Bye\r\n")
                break
            else:
                self.wfile.write(b"250 OK\r\n")


class _LoopbackSMTP(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _SMTPHandler)
        self.messages = []


class KindleSMTPSend(unittest.TestCase):
    def test_send_to_kindle_really_sends_an_email(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder / "book.pdf"
            payload = b"%PDF-1.4\nbook email fixture\n%%EOF\n"
            path.write_bytes(payload)
            config_path = folder / "missing.toml"
            server = _LoopbackSMTP()
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                env = {
                    "SWARMHOLLER_KINDLE_TO": "reader@kindle.com",
                    "SWARMHOLLER_KINDLE_FROM": "sender@example.com",
                    "SWARMHOLLER_SMTP_HOST": "127.0.0.1",
                    "SWARMHOLLER_SMTP_PORT": str(server.server_address[1]),
                    "SWARMHOLLER_SMTP_SECURITY": "none",
                }
                with patch.dict(os.environ, env, clear=False):
                    result = kindle.send_to_kindle(
                        str(path),
                        "A Book: SMTP Test",
                        config_path=config_path,
                        timeout=10,
                    )
                self.assertTrue(result["sent"])
                self.assertEqual(result["size_bytes"], len(payload))
                self.assertEqual(len(server.messages), 1)
                message = email.message_from_bytes(
                    server.messages[0], policy=email.policy.default
                )
                self.assertEqual(message["To"], "reader@kindle.com")
                self.assertEqual(message["From"], "sender@example.com")
                self.assertIn("A Book", message["Subject"])
                attachments = [
                    part
                    for part in message.iter_attachments()
                    if part.get_content_type() == "application/pdf"
                ]
                self.assertEqual(len(attachments), 1)
                self.assertEqual(attachments[0].get_filename(), "A Book SMTP Test.pdf")
                self.assertEqual(attachments[0].get_payload(decode=True), payload)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)


if __name__ == "__main__":
    unittest.main()
