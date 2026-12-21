import json
import os
import smtplib
import ssl
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import kindle
from kindle import (
    CONVERTIBLE_EXTENSIONS,
    ENV_VARS,
    MAX_CONVERT_TIMEOUT,
    SMTP_PROVIDER_LIMITS,
    SUPPORTED_EXTENSIONS,
    KindleConfig,
    KindleConfigError,
    KindleConversionError,
    KindleConversionUnavailable,
    KindleError,
    KindleFileTooLarge,
    KindleInvalidFile,
    KindleNotConfigured,
    KindleSMTPError,
    KindleUnsupportedFormat,
    kindle_status,
    load_config,
    send_to_kindle,
)

PASSWORD = "s3cret-app-password"
TITLE = "Attention Is All You Need"

EMAIL_ENV = {
    "SWARMHOLLER_KINDLE_TO": "reader@kindle.com",
    "SWARMHOLLER_KINDLE_FROM": "sender@example.com",
    "SWARMHOLLER_SMTP_HOST": "smtp.example.com",
    "SWARMHOLLER_SMTP_PORT": "587",
    "SWARMHOLLER_SMTP_SECURITY": "starttls",
    "SWARMHOLLER_SMTP_USERNAME": "sender@example.com",
    "SWARMHOLLER_SMTP_PASSWORD": PASSWORD,
    "SWARMHOLLER_KINDLE_MAX_MB": "50",
}


def make_env(base=EMAIL_ENV, **overrides):
    """Copy an env mapping; a value of None removes that variable."""
    env = dict(base)
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


class KindleTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.absent = self.tmp / "absent.toml"
        # Converter discovery is mocked as "Calibre is not installed" for every
        # test so no test can accidentally run ebook-convert on a real file.
        # Conversion tests opt in explicitly by setting return_value.
        finder = patch("kindle_convert.find_ebook_converter", return_value=None)
        self.find_converter = finder.start()
        self.addCleanup(finder.stop)

    def make_file(self, name="paper.pdf", data=b"%PDF-1.4\nbody\n"):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    @contextmanager
    def smtp_mock(self):
        """Mock both SMTP constructors so no test can touch the network."""
        with patch("kindle.smtplib.SMTP") as smtp_cls, patch(
            "kindle.smtplib.SMTP_SSL"
        ) as ssl_cls:
            server = MagicMock()
            smtp_cls.return_value = server
            ssl_cls.return_value = server
            yield smtp_cls, ssl_cls, server

    def capture_send(self, path, title, **kwargs):
        kwargs.setdefault("env", EMAIL_ENV)
        kwargs.setdefault("config_path", self.absent)
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            result = send_to_kindle(path, title, **kwargs)
            message = server.send_message.call_args.args[0]
            return result, message


class KindleConfigTests(KindleTestCase):
    def test_env_config_resolves_and_status_masks_everything(self):
        config = load_config(env=EMAIL_ENV, config_path=self.absent)
        self.assertEqual(config.to, "reader@kindle.com")
        self.assertEqual(config.sender, "sender@example.com")
        self.assertEqual(config.smtp_host, "smtp.example.com")
        self.assertEqual(config.smtp_port, 587)
        self.assertEqual(config.smtp_security, "starttls")
        self.assertEqual(config.smtp_username, "sender@example.com")
        self.assertEqual(config.smtp_password, PASSWORD)
        self.assertEqual(config.max_mb, 50)
        self.assertEqual(config.max_bytes, 50_000_000)
        self.assertTrue(config.configured)

        status = kindle_status(env=EMAIL_ENV, config_path=self.absent)
        self.assertTrue(status["configured"])
        self.assertEqual(status["missing"], [])
        self.assertEqual(status["problems"], [])
        self.assertEqual(status["warnings"], [])
        self.assertEqual(status["destination"], "r***@kindle.com")
        self.assertEqual(status["sender"], "s***@example.com")
        self.assertEqual(status["smtp_username"], "s***@example.com")
        self.assertTrue(status["password_set"])
        self.assertEqual(status["smtp_host"], "smtp.example.com")
        self.assertEqual(status["smtp_port"], 587)
        self.assertEqual(status["smtp_security"], "starttls")
        self.assertEqual(status["max_mb"], 50)
        self.assertEqual(status["max_bytes"], 50_000_000)
        self.assertEqual(status["supported_formats"], sorted(SUPPORTED_EXTENSIONS))
        self.assertEqual(status["config_path"], str(self.absent))
        self.assertFalse(status["config_loaded"])

        encoded = json.dumps(status)
        self.assertNotIn(PASSWORD, encoded)
        self.assertNotIn("reader@kindle.com", encoded)
        self.assertNotIn("sender@example.com", encoded)

    def test_defaults_without_optional_settings(self):
        env = {
            "SWARMHOLLER_KINDLE_TO": "reader@kindle.com",
            "SWARMHOLLER_KINDLE_FROM": "sender@example.com",
            "SWARMHOLLER_SMTP_HOST": "smtp.example.com",
        }
        config = load_config(env=env, config_path=self.absent)
        self.assertEqual(config.smtp_security, "starttls")
        self.assertEqual(config.smtp_port, 587)
        self.assertEqual(config.max_mb, 50)
        self.assertEqual(config.max_bytes, 50_000_000)
        self.assertIsNone(config.smtp_username)
        self.assertIsNone(config.smtp_password)
        self.assertTrue(config.configured)

        status = kindle_status(env=env, config_path=self.absent)
        self.assertTrue(status["configured"])
        self.assertFalse(status["password_set"])
        self.assertIsNone(status["smtp_username"])
        self.assertEqual(status["warnings"], [])

    def test_default_port_follows_security_mode(self):
        for security, port in (("ssl", 465), ("none", 25), ("STARTTLS", 587)):
            with self.subTest(security=security):
                env = make_env(
                    SWARMHOLLER_SMTP_PORT=None,
                    SWARMHOLLER_SMTP_SECURITY=security,
                )
                config = load_config(env=env, config_path=self.absent)
                self.assertEqual(config.smtp_port, port)
                self.assertEqual(config.smtp_security, security.lower())

    def test_env_overrides_toml_and_empty_env_is_unset(self):
        toml = self.tmp / "config.toml"
        toml.write_text(
            "[kindle]\n"
            'to = "toml-reader@kindle.com"\n'
            'from = "toml-sender@example.com"\n'
            "max_mb = 10\n"
            "[smtp]\n"
            'host = "toml.smtp.example"\n'
            "port = 2525\n"
            'security = "ssl"\n'
            'username = "toml-user@example.com"\n'
            'password = "toml-password"\n',
            encoding="utf-8",
        )
        env = {
            "SWARMHOLLER_CONFIG": str(toml),
            "SWARMHOLLER_KINDLE_TO": "env-reader@kindle.com",
            "SWARMHOLLER_SMTP_PORT": "2526",
            "SWARMHOLLER_SMTP_PASSWORD": "env-password",
            "SWARMHOLLER_KINDLE_MAX_MB": "20",
            "SWARMHOLLER_SMTP_USERNAME": "",  # empty must not clear TOML
        }
        config = load_config(env=env)
        self.assertEqual(config.to, "env-reader@kindle.com")
        self.assertEqual(config.sender, "toml-sender@example.com")
        self.assertEqual(config.smtp_host, "toml.smtp.example")
        self.assertEqual(config.smtp_port, 2526)
        self.assertEqual(config.smtp_security, "ssl")
        self.assertEqual(config.smtp_username, "toml-user@example.com")
        self.assertEqual(config.smtp_password, "env-password")
        self.assertEqual(config.max_mb, 20)

        status = kindle_status(env=env)
        self.assertTrue(status["configured"])
        self.assertEqual(status["config_path"], str(toml))
        self.assertTrue(status["config_loaded"])
        self.assertEqual(status["destination"], "e***@kindle.com")
        self.assertEqual(status["smtp_username"], "t***@example.com")
        encoded = json.dumps(status)
        self.assertNotIn("toml-password", encoded)
        self.assertNotIn("env-password", encoded)
        self.assertNotIn("toml-sender@example.com", encoded)

    def test_toml_only_config_and_password_not_in_repr(self):
        toml = self.tmp / "config.toml"
        toml.write_text(
            "[kindle]\n"
            'to = "toml-reader@kindle.com"\n'
            'from = "toml-sender@example.com"\n'
            "max_mb = 25\n"
            "[smtp]\n"
            'host = "smtp.toml.example"\n'
            'username = "toml-user@example.com"\n'
            'password = "toml-password"\n',
            encoding="utf-8",
        )
        config = load_config(env={}, config_path=toml)
        self.assertEqual(config.to, "toml-reader@kindle.com")
        self.assertEqual(config.smtp_security, "starttls")
        self.assertEqual(config.smtp_port, 587)
        self.assertEqual(config.max_mb, 25)
        self.assertEqual(config.smtp_password, "toml-password")
        self.assertNotIn("toml-password", repr(config))
        self.assertNotIn("toml-password", str(config))
        status = kindle_status(env={}, config_path=toml)
        self.assertTrue(status["configured"])
        self.assertNotIn("toml-password", json.dumps(status))

    def test_explicit_config_path_beats_environment(self):
        other = self.tmp / "other.toml"
        other.write_text(
            "[kindle]\n"
            'to = "other@kindle.com"\n'
            'from = "other@example.com"\n'
            "[smtp]\n"
            'host = "smtp.other.example"\n',
            encoding="utf-8",
        )
        env = {"SWARMHOLLER_CONFIG": str(self.tmp / "does-not-exist.toml")}
        config = load_config(env=env, config_path=other)
        self.assertEqual(config.to, "other@kindle.com")
        status = kindle_status(env=env, config_path=other)
        self.assertTrue(status["configured"])
        self.assertEqual(status["config_path"], str(other))
        self.assertTrue(status["config_loaded"])

    def test_default_config_path_and_swarmholler_config_override(self):
        default = self.tmp / "default.toml"
        default.write_text(
            "[kindle]\n"
            'to = "default@kindle.com"\n'
            'from = "default@example.com"\n'
            "[smtp]\n"
            'host = "smtp.default.example"\n',
            encoding="utf-8",
        )
        with patch.object(kindle, "DEFAULT_CONFIG_PATH", default):
            status = kindle_status(env={})
            self.assertTrue(status["configured"])
            self.assertEqual(status["config_path"], str(default))
            self.assertTrue(status["config_loaded"])

            alt = self.tmp / "alt.toml"
            alt.write_text(
                "[kindle]\n"
                'to = "alt@kindle.com"\n'
                'from = "alt@example.com"\n'
                "[smtp]\n"
                'host = "smtp.alt.example"\n',
                encoding="utf-8",
            )
            status = kindle_status(env={"SWARMHOLLER_CONFIG": str(alt)})
            self.assertEqual(status["config_path"], str(alt))
            self.assertEqual(status["destination"], "a***@kindle.com")

    def test_env_none_reads_process_environment(self):
        with patch.object(kindle, "DEFAULT_CONFIG_PATH", self.absent):
            with patch.dict(os.environ, EMAIL_ENV, clear=True):
                status = kindle_status()
        self.assertTrue(status["configured"])
        self.assertEqual(status["destination"], "r***@kindle.com")

    def test_not_configured_status_and_send(self):
        status = kindle_status(env={}, config_path=self.absent)
        self.assertFalse(status["configured"])
        self.assertEqual(
            status["missing"],
            [
                "SWARMHOLLER_KINDLE_TO",
                "SWARMHOLLER_KINDLE_FROM",
                "SWARMHOLLER_SMTP_HOST",
            ],
        )
        self.assertEqual(status["problems"], [])
        self.assertIsNone(status["destination"])
        self.assertIsNone(status["sender"])
        self.assertIsNone(status["smtp_username"])
        self.assertFalse(status["password_set"])

        path = self.make_file()
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            with self.assertRaises(KindleNotConfigured) as ctx:
                send_to_kindle(path, "Title", env={}, config_path=self.absent)
            smtp_cls.assert_not_called()
            ssl_cls.assert_not_called()
        self.assertIsInstance(ctx.exception, KindleError)
        for name in (
            "SWARMHOLLER_KINDLE_TO",
            "SWARMHOLLER_KINDLE_FROM",
            "SWARMHOLLER_SMTP_HOST",
        ):
            self.assertIn(name, str(ctx.exception))

    def test_partial_config_reports_only_missing_required(self):
        env = {
            "SWARMHOLLER_KINDLE_TO": "reader@kindle.com",
            "SWARMHOLLER_KINDLE_FROM": "sender@example.com",
        }
        status = kindle_status(env=env, config_path=self.absent)
        self.assertFalse(status["configured"])
        self.assertEqual(status["missing"], ["SWARMHOLLER_SMTP_HOST"])
        self.assertEqual(status["problems"], [])

    def test_invalid_values_are_problems_not_crashes(self):
        cases = [
            ("SWARMHOLLER_KINDLE_TO", "reader@example.com"),
            ("SWARMHOLLER_KINDLE_TO", "reader@kindle.com.evil.example"),
            (
                "SWARMHOLLER_KINDLE_TO",
                "reader@kindle.com\r\nBcc: evil@example.com",
            ),
            ("SWARMHOLLER_KINDLE_TO", "Reader <reader@kindle.com>"),
            ("SWARMHOLLER_KINDLE_TO", "reader@kindle.com, other@kindle.com"),
            ("SWARMHOLLER_KINDLE_FROM", "not-an-email"),
            (
                "SWARMHOLLER_KINDLE_FROM",
                "a@example.com\r\nBcc: evil@example.com",
            ),
            ("SWARMHOLLER_SMTP_HOST", "smtp example.com"),
            ("SWARMHOLLER_SMTP_HOST", "smtp\texample.com"),
            ("SWARMHOLLER_SMTP_SECURITY", "tls"),
            ("SWARMHOLLER_SMTP_PORT", "70000"),
            ("SWARMHOLLER_SMTP_PORT", "0"),
            ("SWARMHOLLER_SMTP_PORT", "abc"),
            ("SWARMHOLLER_KINDLE_MAX_MB", "51"),
            ("SWARMHOLLER_KINDLE_MAX_MB", "0"),
            ("SWARMHOLLER_KINDLE_MAX_MB", "abc"),
        ]
        path = self.make_file()
        for key, value in cases:
            with self.subTest(key=key, value=value):
                env = make_env(**{key: value})
                status = kindle_status(env=env, config_path=self.absent)
                self.assertFalse(status["configured"])
                self.assertTrue(
                    any(key in problem for problem in status["problems"]),
                    status["problems"],
                )
                self.assertNotIn(PASSWORD, json.dumps(status))
                self.assertNotIn("\r", " ".join(status["problems"]))
                with self.smtp_mock() as (smtp_cls, ssl_cls, server):
                    with self.assertRaises(KindleConfigError) as ctx:
                        send_to_kindle(
                            path, "Title", env=env, config_path=self.absent
                        )
                    smtp_cls.assert_not_called()
                    ssl_cls.assert_not_called()
                self.assertNotIn(PASSWORD, str(ctx.exception))

    def test_header_injection_in_addresses_is_rejected_without_echo(self):
        for key in ("SWARMHOLLER_KINDLE_TO", "SWARMHOLLER_KINDLE_FROM"):
            with self.subTest(key=key):
                env = make_env(
                    **{key: "reader@kindle.com\r\nBcc: evil@example.com"}
                )
                status = kindle_status(env=env, config_path=self.absent)
                self.assertFalse(status["configured"])
                encoded = json.dumps(status)
                self.assertNotIn("evil@example.com", encoded)
                self.assertNotIn("\r", " ".join(status["problems"]))
                with self.smtp_mock() as (smtp_cls, ssl_cls, server):
                    with self.assertRaises(KindleConfigError) as ctx:
                        send_to_kindle(
                            self.make_file(),
                            "Title",
                            env=env,
                            config_path=self.absent,
                        )
                    smtp_cls.assert_not_called()
                    ssl_cls.assert_not_called()
                self.assertNotIn("evil@example.com", str(ctx.exception))

    def test_username_and_password_must_be_set_together(self):
        for overrides in (
            {"SWARMHOLLER_SMTP_USERNAME": None},
            {"SWARMHOLLER_SMTP_PASSWORD": None},
        ):
            with self.subTest(overrides=overrides):
                env = make_env(**overrides)
                status = kindle_status(env=env, config_path=self.absent)
                self.assertFalse(status["configured"])
                self.assertTrue(
                    any("set together" in p for p in status["problems"]),
                    status["problems"],
                )
                with self.smtp_mock() as (smtp_cls, ssl_cls, server):
                    with self.assertRaises(KindleConfigError):
                        send_to_kindle(
                            self.make_file(),
                            "Title",
                            env=env,
                            config_path=self.absent,
                        )
                    smtp_cls.assert_not_called()

    def test_regional_kindle_domains_are_accepted(self):
        for address in (
            "r@kindle.com",
            "r@kindle.co.uk",
            "r@kindle.de",
            "r@kindle.fr",
            "r@kindle.jp",
            "r@kindle.ca",
            "r@kindle.com.br",
            "r@kindle.com.au",
            "r@kindle.com.mx",
        ):
            with self.subTest(address=address):
                env = make_env(SWARMHOLLER_KINDLE_TO=address)
                status = kindle_status(env=env, config_path=self.absent)
                self.assertTrue(status["configured"], status["problems"])
                self.assertEqual(
                    status["destination"], "r***@" + address.split("@", 1)[1]
                )

    def test_non_kindle_and_lookalike_domains_are_rejected(self):
        for address in (
            "r@example.com",
            "r@kindle.com.evil.example",
            "r@kindle.evil.example",
            "r@free.kindle.com",
            "r@notkindle.com",
            "r@kindle.io.evil.example",
        ):
            with self.subTest(address=address):
                env = make_env(SWARMHOLLER_KINDLE_TO=address)
                status = kindle_status(env=env, config_path=self.absent)
                self.assertFalse(status["configured"])
                self.assertTrue(
                    any("SWARMHOLLER_KINDLE_TO" in p for p in status["problems"])
                )

    def test_address_whitespace_is_trimmed(self):
        env = make_env(
            SWARMHOLLER_KINDLE_TO=" reader@kindle.com ",
            SWARMHOLLER_KINDLE_FROM=" sender@example.com\n",
        )
        status = kindle_status(env=env, config_path=self.absent)
        self.assertTrue(status["configured"], status["problems"])
        self.assertEqual(status["destination"], "r***@kindle.com")

    def test_toml_parse_and_type_errors_are_safe(self):
        bad_toml = self.tmp / "bad.toml"
        bad_toml.write_text(
            '[kindle\npassword = "super-secret"\n', encoding="utf-8"
        )
        status = kindle_status(env={}, config_path=bad_toml)
        self.assertFalse(status["configured"])
        self.assertTrue(status["problems"])
        self.assertTrue(status["config_loaded"])
        self.assertNotIn("super-secret", json.dumps(status))
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            with self.assertRaises(KindleConfigError) as ctx:
                send_to_kindle(
                    self.make_file(), "Title", env={}, config_path=bad_toml
                )
            smtp_cls.assert_not_called()
        self.assertNotIn("super-secret", str(ctx.exception))

        type_errors = [
            (
                '[kindle]\nto = 123\nfrom = "a@example.com"\n'
                '[smtp]\nhost = "h"\n',
                "kindle.to",
            ),
            (
                '[kindle]\nto = "r@kindle.com"\nfrom = "a@example.com"\n'
                '[smtp]\nhost = "h"\nport = "abc"\n',
                "smtp.port",
            ),
            (
                '[kindle]\nto = "r@kindle.com"\nfrom = "a@example.com"\n'
                '[smtp]\nhost = "h"\npassword = 123\n',
                "smtp.password",
            ),
            ('kindle = "not a table"\n', "[kindle] must be a table"),
            ('smtp = 1\n', "[smtp] must be a table"),
        ]
        for index, (text, fragment) in enumerate(type_errors):
            with self.subTest(index=index, fragment=fragment):
                toml = self.tmp / f"types-{index}.toml"
                toml.write_text(text, encoding="utf-8")
                status = kindle_status(env={}, config_path=toml)
                self.assertFalse(status["configured"])
                self.assertTrue(
                    any(fragment in p for p in status["problems"]),
                    status["problems"],
                )

    def test_nul_config_path_does_not_break_status(self):
        env = {"SWARMHOLLER_CONFIG": str(self.tmp / "bad\x00name.toml")}
        status = kindle_status(env=env)
        self.assertFalse(status["configured"])
        self.assertTrue(status["problems"])
        with self.assertRaises(KindleConfigError):
            load_config(env=env)

    def test_direct_config_validation(self):
        good = KindleConfig(
            to="reader@kindle.com",
            sender="sender@example.com",
            smtp_host="smtp.example.com",
        )
        self.assertTrue(good.configured)
        good.validate()
        self.assertEqual(good.max_bytes, 50_000_000)

        with self.assertRaises(KindleNotConfigured):
            KindleConfig().validate()

        too_big = KindleConfig(
            to="reader@kindle.com",
            sender="sender@example.com",
            smtp_host="smtp.example.com",
            max_mb=51,
        )
        self.assertFalse(too_big.configured)
        with self.assertRaises(KindleConfigError) as ctx:
            too_big.validate()
        self.assertIn("50", str(ctx.exception))

        bad_mode = KindleConfig(
            to="reader@kindle.com",
            sender="sender@example.com",
            smtp_host="smtp.example.com",
            smtp_security="bogus",
        )
        self.assertFalse(bad_mode.configured)
        with self.assertRaises(KindleConfigError):
            bad_mode.validate()

    def test_password_not_in_problem_messages(self):
        config = KindleConfig(
            to="reader@example.com",
            sender="sender@example.com",
            smtp_host="smtp.example.com",
            smtp_username="user@example.com",
            smtp_password=PASSWORD,
        )
        problems = " ".join(config.problems())
        self.assertNotIn(PASSWORD, problems)
        self.assertNotIn(PASSWORD, repr(config))
        self.assertNotIn(PASSWORD, str(config))


class KindleSendTests(KindleTestCase):
    def test_send_starttls_default(self):
        payload = b"%PDF-1.4\nbody\n"
        path = self.make_file("paper.pdf", payload)
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            result = send_to_kindle(
                path, TITLE, env=EMAIL_ENV, config_path=self.absent
            )
            smtp_cls.assert_called_once_with(
                "smtp.example.com", 587, timeout=60
            )
            ssl_cls.assert_not_called()
            self.assertEqual(server.ehlo.call_count, 2)
            server.starttls.assert_called_once()
            context = server.starttls.call_args.kwargs["context"]
            self.assertIsInstance(context, ssl.SSLContext)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)
            self.assertEqual(
                server.method_calls[0][0], "ehlo"
            )  # EHLO before STARTTLS
            server.login.assert_called_once_with("sender@example.com", PASSWORD)
            server.send_message.assert_called_once()
            server.quit.assert_called_once_with()

        args, kwargs = server.send_message.call_args
        message = args[0]
        self.assertEqual(kwargs["from_addr"], "sender@example.com")
        self.assertEqual(kwargs["to_addrs"], ["reader@kindle.com"])
        self.assertEqual(message["From"], "sender@example.com")
        self.assertEqual(message["To"], "reader@kindle.com")
        self.assertEqual(message["Subject"], TITLE)
        self.assertIn("Date", message)
        self.assertIn("Message-ID", message)
        self.assertIsNone(message["Bcc"])
        self.assertIsNone(message["Cc"])
        attachments = list(message.iter_attachments())
        self.assertEqual(len(attachments), 1)
        attachment = attachments[0]
        self.assertEqual(attachment.get_filename(), TITLE + ".pdf")
        self.assertEqual(attachment.get_content_type(), "application/pdf")
        self.assertEqual(attachment.get_content_disposition(), "attachment")
        self.assertEqual(attachment.get_payload(decode=True), payload)
        body = message.get_body(preferencelist=("plain",)).get_content()
        self.assertIn("Swarmholler", body)
        self.assertIn(TITLE + ".pdf", body)

        self.assertEqual(
            result,
            {
                "sent": True,
                "destination": "r***@kindle.com",
                "sender": "s***@example.com",
                "filename": TITLE + ".pdf",
                "size_bytes": len(payload),
                "smtp_host": "smtp.example.com",
                "smtp_security": "starttls",
            },
        )
        encoded = json.dumps(result)
        self.assertNotIn(PASSWORD, encoded)
        self.assertNotIn("reader@kindle.com", encoded)

    def test_send_ssl_uses_smtp_ssl_and_implicit_tls(self):
        path = self.make_file()
        env = make_env(
            SWARMHOLLER_SMTP_SECURITY="ssl", SWARMHOLLER_SMTP_PORT=None
        )
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            result = send_to_kindle(
                path, "Book", env=env, config_path=self.absent
            )
            smtp_cls.assert_not_called()
            ssl_cls.assert_called_once()
            args, kwargs = ssl_cls.call_args
            self.assertEqual(args, ("smtp.example.com", 465))
            self.assertEqual(kwargs["timeout"], 60)
            context = kwargs["context"]
            self.assertIsInstance(context, ssl.SSLContext)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)
            server.starttls.assert_not_called()
            server.login.assert_called_once_with("sender@example.com", PASSWORD)
            server.send_message.assert_called_once()
            server.quit.assert_called_once()
        self.assertEqual(result["smtp_security"], "ssl")

    def test_send_none_security_without_auth_uses_port_25(self):
        path = self.make_file()
        env = make_env(
            SWARMHOLLER_SMTP_SECURITY="none",
            SWARMHOLLER_SMTP_PORT=None,
            SWARMHOLLER_SMTP_USERNAME=None,
            SWARMHOLLER_SMTP_PASSWORD=None,
        )
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            result = send_to_kindle(
                path, "Book", env=env, config_path=self.absent
            )
            smtp_cls.assert_called_once_with(
                "smtp.example.com", 25, timeout=60
            )
            ssl_cls.assert_not_called()
            server.starttls.assert_not_called()
            server.login.assert_not_called()
            server.send_message.assert_called_once()
            server.quit.assert_called_once()
        self.assertEqual(result["smtp_security"], "none")
        status = kindle_status(env=env, config_path=self.absent)
        self.assertTrue(status["configured"])
        self.assertTrue(status["warnings"])
        self.assertIn("unencrypted", " ".join(status["warnings"]))

    def test_send_accepts_explicit_kindle_config(self):
        payload = b"hello"
        path = self.make_file("book.txt", payload)
        config = KindleConfig(
            to="reader@kindle.com",
            sender="sender@example.com",
            smtp_host="smtp.example.com",
            smtp_port=2465,
            smtp_security="ssl",
            max_mb=1,
        )
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            result = send_to_kindle(
                path, "Book", config=config, env={}, config_path=self.absent
            )
            ssl_cls.assert_called_once()
            self.assertEqual(ssl_cls.call_args.args, ("smtp.example.com", 2465))
            server.login.assert_not_called()
            server.send_message.assert_called_once()
        self.assertEqual(result["size_bytes"], len(payload))
        self.assertEqual(result["smtp_security"], "ssl")

        with self.assertRaises(TypeError):
            send_to_kindle(path, "Book", config="not a config")
        with self.assertRaises(ValueError):
            send_to_kindle(
                path,
                "Book",
                config=config,
                env={},
                config_path=self.absent,
                timeout=0,
            )

    def test_send_with_explicit_config_still_validates(self):
        path = self.make_file()
        config = KindleConfig(
            to="reader@example.com",
            sender="sender@example.com",
            smtp_host="smtp.example.com",
        )
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            with self.assertRaises(KindleConfigError):
                send_to_kindle(path, "Book", config=config)
            smtp_cls.assert_not_called()

    def test_all_supported_formats_are_attached_with_correct_mime(self):
        expected = {
            ".pdf": "application/pdf",
            ".epub": "application/epub+zip",
            ".doc": "application/msword",
            ".docx": (
                "application/vnd.openxmlformats-officedocument."
                "wordprocessingml.document"
            ),
            ".txt": "text/plain",
            ".rtf": "application/rtf",
            ".htm": "text/html",
            ".html": "text/html",
            ".png": "image/png",
            ".gif": "image/gif",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".bmp": "image/bmp",
        }
        self.assertEqual(set(expected), set(SUPPORTED_EXTENSIONS))
        payload = b"sample content"
        for suffix, mime in expected.items():
            with self.subTest(suffix=suffix):
                path = self.make_file("book" + suffix, payload)
                result, message = self.capture_send(path, "Book Title")
                attachment = next(message.iter_attachments())
                self.assertEqual(attachment.get_content_type(), mime)
                self.assertEqual(attachment.get_payload(decode=True), payload)
                self.assertEqual(
                    attachment.get_filename(), "Book Title" + suffix
                )
                self.assertEqual(result["filename"], "Book Title" + suffix)

    def test_uppercase_extension_is_accepted_and_normalised(self):
        path = self.make_file("Book.PDF")
        result, message = self.capture_send(path, "")
        self.assertEqual(result["filename"], "Book.pdf")
        attachment = next(message.iter_attachments())
        self.assertEqual(attachment.get_filename(), "Book.pdf")
        self.assertEqual(message["Subject"], "Book")

    def test_unsupported_formats_are_rejected_before_smtp(self):
        for name in (
            "book.mobi",
            "book.azw",
            "book.azw3",
            "book.zip",
            "book.cbz",
            "book.exe",
            "book.pdf.exe",
            "noextension",
        ):
            with self.subTest(name=name):
                path = self.make_file(name, b"data")
                with self.smtp_mock() as (smtp_cls, ssl_cls, server):
                    with self.assertRaises(KindleUnsupportedFormat) as ctx:
                        send_to_kindle(
                            path,
                            "Title",
                            env=EMAIL_ENV,
                            config_path=self.absent,
                        )
                    smtp_cls.assert_not_called()
                    ssl_cls.assert_not_called()
                self.assertIsInstance(ctx.exception, KindleError)
                self.assertNotIn(PASSWORD, str(ctx.exception))
                if name.endswith(".mobi"):
                    self.assertIn(".mobi", str(ctx.exception))
                if name == "noextension":
                    self.assertIn("without an extension", str(ctx.exception))

    def test_relative_missing_and_dotdot_paths_are_rejected(self):
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            with self.assertRaises(KindleInvalidFile) as ctx:
                send_to_kindle(
                    "relative.pdf",
                    "Title",
                    env=EMAIL_ENV,
                    config_path=self.absent,
                )
            self.assertIn("absolute", str(ctx.exception))

            with self.assertRaises(KindleInvalidFile) as ctx:
                send_to_kindle(
                    self.tmp / "missing.pdf",
                    "Title",
                    env=EMAIL_ENV,
                    config_path=self.absent,
                )
            self.assertIn("does not exist", str(ctx.exception))

            dotdot = self.tmp / "sub" / ".." / "paper.pdf"
            with self.assertRaises(KindleInvalidFile) as ctx:
                send_to_kindle(
                    dotdot, "Title", env=EMAIL_ENV, config_path=self.absent
                )
            self.assertIn("..", str(ctx.exception))

            with self.assertRaises(KindleInvalidFile):
                send_to_kindle(
                    None, "Title", env=EMAIL_ENV, config_path=self.absent
                )
            with self.assertRaises(KindleInvalidFile):
                send_to_kindle(
                    self.make_file("nul.pdf").as_posix() + "\x00",
                    "Title",
                    env=EMAIL_ENV,
                    config_path=self.absent,
                )
            smtp_cls.assert_not_called()
            ssl_cls.assert_not_called()

    def test_symlink_directory_and_empty_files_are_rejected(self):
        target = self.make_file("target.pdf", b"%PDF-1.4\nsecret\n")
        link = self.tmp / "link.pdf"
        link.symlink_to(target)
        directory = self.tmp / "directory.pdf"
        directory.mkdir()
        empty = self.make_file("empty.pdf", b"")
        cases = [
            (link, "symlink"),
            (directory, "regular"),
            (empty, "empty"),
        ]
        fifo = self.tmp / "fifo.pdf"
        if hasattr(os, "mkfifo"):
            os.mkfifo(fifo)
            cases.append((fifo, "regular"))
        for path, fragment in cases:
            with self.subTest(path=path.name):
                with self.smtp_mock() as (smtp_cls, ssl_cls, server):
                    with self.assertRaises(KindleInvalidFile) as ctx:
                        send_to_kindle(
                            path,
                            "Title",
                            env=EMAIL_ENV,
                            config_path=self.absent,
                        )
                    smtp_cls.assert_not_called()
                    ssl_cls.assert_not_called()
                self.assertIn(fragment, str(ctx.exception))
                self.assertNotIn(PASSWORD, str(ctx.exception))

    def test_size_cap_boundary(self):
        env = make_env(SWARMHOLLER_KINDLE_MAX_MB="1")
        at_cap = self.make_file("at-cap.pdf", b"x" * 1_000_000)
        over = self.make_file("over-cap.pdf", b"x" * 1_000_001)
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            result = send_to_kindle(
                at_cap,
                "At Cap",
                env=env,
                config_path=self.absent,
            )
            self.assertEqual(result["size_bytes"], 1_000_000)
            server.send_message.assert_called_once()
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            with self.assertRaises(KindleFileTooLarge) as ctx:
                send_to_kindle(
                    over, "Over Cap", env=env, config_path=self.absent
                )
            smtp_cls.assert_not_called()
            ssl_cls.assert_not_called()
            server.send_message.assert_not_called()
        self.assertIsInstance(ctx.exception, KindleError)
        self.assertIn("1,000,001", str(ctx.exception))
        self.assertIn("1,000,000", str(ctx.exception))
        self.assertNotIn(PASSWORD, str(ctx.exception))

    def test_default_cap_is_50_000_000_bytes(self):
        env = make_env(SWARMHOLLER_KINDLE_MAX_MB=None)
        config = load_config(env=env, config_path=self.absent)
        self.assertEqual(config.max_mb, 50)
        self.assertEqual(config.max_bytes, 50_000_000)
        path = self.tmp / "huge.pdf"
        with path.open("wb") as stream:
            stream.truncate(50_000_001)
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            with self.assertRaises(KindleFileTooLarge) as ctx:
                send_to_kindle(
                    path, "Huge", env=env, config_path=self.absent
                )
            smtp_cls.assert_not_called()
            ssl_cls.assert_not_called()
        self.assertIn("50,000,001", str(ctx.exception))
        self.assertIn("50,000,000", str(ctx.exception))

    def test_mobi_is_not_reported_as_supported(self):
        self.assertNotIn(".mobi", SUPPORTED_EXTENSIONS)
        self.assertNotIn(".azw3", SUPPORTED_EXTENSIONS)
        self.assertNotIn(".zip", SUPPORTED_EXTENSIONS)

    def test_auth_failure_is_typed_and_safe(self):
        path = self.make_file()
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            server.login.side_effect = smtplib.SMTPAuthenticationError(
                535, b"5.7.8 rejected password " + PASSWORD.encode()
            )
            with self.assertRaises(KindleSMTPError) as ctx:
                send_to_kindle(
                    path, "Title", env=EMAIL_ENV, config_path=self.absent
                )
            smtp_cls.assert_called_once()
            server.send_message.assert_not_called()
            server.quit.assert_called_once()
        self.assertIsInstance(ctx.exception, KindleError)
        message = str(ctx.exception)
        self.assertIn("authentication", message.lower())
        self.assertNotIn(PASSWORD, message)
        self.assertNotIn("535", message)

    def test_connect_failure_is_typed_and_safe(self):
        path = self.make_file()
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            smtp_cls.side_effect = OSError("Connection refused")
            with self.assertRaises(KindleSMTPError) as ctx:
                send_to_kindle(
                    path, "Title", env=EMAIL_ENV, config_path=self.absent
                )
            ssl_cls.assert_not_called()
            server.quit.assert_not_called()
        message = str(ctx.exception)
        self.assertIn("smtp.example.com:587", message)
        self.assertIn("SWARMHOLLER_SMTP_HOST", message)
        self.assertNotIn(PASSWORD, message)

    def test_smtp_failures_map_to_safe_kindle_smtp_error(self):
        path = self.make_file()
        cases = [
            (
                "auth",
                lambda server, smtp_cls: setattr(
                    server.login,
                    "side_effect",
                    smtplib.SMTPAuthenticationError(
                        535, b"bad password " + PASSWORD.encode()
                    ),
                ),
                "authentication",
            ),
            (
                "recipient",
                lambda server, smtp_cls: setattr(
                    server.send_message,
                    "side_effect",
                    smtplib.SMTPRecipientsRefused(
                        {"reader@kindle.com": (550, b"no such user")}
                    ),
                ),
                "SWARMHOLLER_KINDLE_TO",
            ),
            (
                "starttls",
                lambda server, smtp_cls: setattr(
                    server.starttls,
                    "side_effect",
                    smtplib.SMTPNotSupportedError("STARTTLS not supported"),
                ),
                "SWARMHOLLER_SMTP_SECURITY",
            ),
            (
                "disconnected",
                lambda server, smtp_cls: setattr(
                    server.send_message,
                    "side_effect",
                    smtplib.SMTPServerDisconnected("gone"),
                ),
                "disconnected",
            ),
            (
                "tls",
                lambda server, smtp_cls: setattr(
                    server.starttls,
                    "side_effect",
                    ssl.SSLError("certificate verify failed"),
                ),
                "TLS",
            ),
            (
                "generic",
                lambda server, smtp_cls: setattr(
                    server.send_message,
                    "side_effect",
                    smtplib.SMTPException("something odd"),
                ),
                "SMTP error",
            ),
        ]
        for label, arm, fragment in cases:
            with self.subTest(label=label):
                with self.smtp_mock() as (smtp_cls, ssl_cls, server):
                    arm(server, smtp_cls)
                    with self.assertRaises(KindleSMTPError) as ctx:
                        send_to_kindle(
                            path,
                            "Title",
                            env=EMAIL_ENV,
                            config_path=self.absent,
                        )
                    server.quit.assert_called_once()
                message = str(ctx.exception)
                self.assertIn(fragment, message)
                self.assertNotIn(PASSWORD, message)

    def test_quit_failure_after_success_still_reports_sent(self):
        path = self.make_file()
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            server.quit.side_effect = smtplib.SMTPServerDisconnected("bye")
            result = send_to_kindle(
                path, "Title", env=EMAIL_ENV, config_path=self.absent
            )
            server.send_message.assert_called_once()
            server.quit.assert_called_once()
        self.assertTrue(result["sent"])

    def test_no_credentials_are_logged(self):
        path = self.make_file()
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            with self.assertNoLogs(level="DEBUG"):
                send_to_kindle(
                    path, "Title", env=EMAIL_ENV, config_path=self.absent
                )


class KindleFilenameTests(KindleTestCase):
    def test_unsafe_filename_characters_are_removed(self):
        path = self.make_file("source.pdf", b"%PDF-1.4\n")
        result, message = self.capture_send(
            path, "  ../A/B: C? *evil* <tag> | pipe  "
        )
        self.assertEqual(result["filename"], "A B C evil tag pipe.pdf")
        attachment = next(message.iter_attachments())
        self.assertEqual(attachment.get_filename(), "A B C evil tag pipe.pdf")
        for bad in ("/", "\\", ":", "?", "*", "<", ">", "|", ".."):
            self.assertNotIn(bad, result["filename"])

    def test_newlines_in_title_cannot_create_headers(self):
        path = self.make_file("source.pdf", b"%PDF-1.4\n")
        title = "Good Title\r\nBcc: attacker@example.com\r\nX-Injected: yes"
        result, message = self.capture_send(path, title)
        self.assertIsNone(message["Bcc"])
        self.assertIsNone(message["X-Injected"])
        self.assertEqual(message.get_all("Bcc"), None)
        self.assertEqual(message.get_all("X-Injected"), None)
        self.assertEqual(message.get_all("To"), ["reader@kindle.com"])
        self.assertEqual(message.get_all("From"), ["sender@example.com"])
        self.assertEqual(len(message.get_all("Subject")), 1)
        self.assertNotIn("\r", message["Subject"])
        self.assertNotIn("\n", message["Subject"])
        self.assertEqual(
            message["Subject"],
            "Good Title Bcc: attacker@example.com X-Injected: yes",
        )
        self.assertEqual(
            result["filename"],
            "Good Title Bcc attacker@example.com X-Injected yes.pdf",
        )
        self.assertNotIn("\r", result["filename"])
        self.assertNotIn("\n", result["filename"])
        # The Bcc text is inert in the Subject/filename; it is not a header.
        self.assertNotIn("Bcc", list(message.keys()))
        serialized = message.as_bytes()
        self.assertNotIn(b"\r\nBcc:", serialized)
        self.assertNotIn(b"\nBcc:", serialized)
        attachment = next(message.iter_attachments())
        disposition = attachment["Content-Disposition"]
        self.assertEqual(disposition.split(";")[0].strip(), "attachment")
        self.assertEqual(attachment.get_filename(), result["filename"])

    def test_title_with_semicolon_and_quotes_is_safe(self):
        path = self.make_file("source.pdf", b"%PDF-1.4\n")
        title = 'A "quoted"; title = evil()'
        result, message = self.capture_send(path, title)
        self.assertEqual(result["filename"], "A quoted title = evil().pdf")
        attachment = next(message.iter_attachments())
        self.assertEqual(attachment.get_filename(), result["filename"])

    def test_empty_or_missing_title_falls_back_to_source_name(self):
        path = self.make_file("source-file.pdf", b"%PDF-1.4\n")
        for title in ("", "  \r\n\t ", None, "///"):
            with self.subTest(title=title):
                result, message = self.capture_send(path, title)
                self.assertEqual(result["filename"], "source-file.pdf")
                self.assertEqual(message["Subject"], "source-file")
                attachment = next(message.iter_attachments())
                self.assertEqual(attachment.get_filename(), "source-file.pdf")

    def test_unicode_title_is_preserved(self):
        path = self.make_file("source.pdf", b"%PDF-1.4\n")
        result, message = self.capture_send(path, "Café ☕")
        self.assertEqual(result["filename"], "Café ☕.pdf")
        self.assertEqual(message["Subject"], "Café ☕")
        attachment = next(message.iter_attachments())
        self.assertEqual(attachment.get_filename(), "Café ☕.pdf")

    def test_long_title_is_truncated_for_filename_and_subject(self):
        path = self.make_file("source.pdf", b"%PDF-1.4\n")
        result, message = self.capture_send(path, "A" * 300)
        self.assertLessEqual(len(result["filename"]), 120)
        self.assertTrue(result["filename"].endswith(".pdf"))
        self.assertLessEqual(len(message["Subject"]), 200)
        attachment = next(message.iter_attachments())
        self.assertEqual(attachment.get_filename(), result["filename"])

    def test_long_unicode_title_stays_within_filename_byte_limit(self):
        path = self.make_file("source.pdf", b"%PDF-1.4\n")
        result, message = self.capture_send(path, "é" * 300)
        self.assertLessEqual(len(result["filename"].encode("utf-8")), 200)
        self.assertTrue(result["filename"].endswith(".pdf"))
        attachment = next(message.iter_attachments())
        self.assertEqual(attachment.get_filename(), result["filename"])

    def test_supported_extension_in_title_is_not_doubled(self):
        path = self.make_file("source.pdf", b"%PDF-1.4\n")
        result, message = self.capture_send(path, "My Book.epub")
        self.assertEqual(result["filename"], "My Book.pdf")
        result, message = self.capture_send(path, "Vol. 2")
        self.assertEqual(result["filename"], "Vol. 2.pdf")

    def test_windows_reserved_name_is_prefixed(self):
        path = self.make_file("source.pdf", b"%PDF-1.4\n")
        result, message = self.capture_send(path, "NUL")
        self.assertEqual(result["filename"], "_NUL.pdf")
        attachment = next(message.iter_attachments())
        self.assertEqual(attachment.get_filename(), "_NUL.pdf")


class KindleConversionConfigTests(KindleTestCase):
    def test_status_reports_conversion_defaults_and_formats(self):
        status = kindle_status(env=EMAIL_ENV, config_path=self.absent)
        self.assertTrue(status["configured"])
        self.assertTrue(status["convert"])
        self.assertEqual(status["convert_timeout"], 120)
        self.assertEqual(
            status["convertible_formats"], sorted(CONVERTIBLE_EXTENSIONS)
        )
        self.assertEqual(
            set(status["conversion_targets"]), set(CONVERTIBLE_EXTENSIONS)
        )
        self.assertEqual(status["conversion_targets"][".mobi"], ".epub")
        self.assertEqual(status["conversion_targets"][".azw3"], ".epub")
        self.assertEqual(status["conversion_targets"][".djvu"], ".pdf")
        self.assertEqual(status["conversion_targets"][".djv"], ".pdf")
        self.assertFalse(status["converter_available"])
        self.assertIsNone(status["converter_path"])
        self.assertFalse(CONVERTIBLE_EXTENSIONS & SUPPORTED_EXTENSIONS)
        self.assertIn(".mobi", status["convertible_formats"])
        self.assertNotIn(".mobi", status["supported_formats"])
        json.dumps(status)

    def test_status_reports_available_converter_path(self):
        self.find_converter.return_value = "/opt/calibre/ebook-convert"
        status = kindle_status(env=EMAIL_ENV, config_path=self.absent)
        self.assertTrue(status["converter_available"])
        self.assertEqual(status["converter_path"], "/opt/calibre/ebook-convert")
        self.find_converter.assert_called_once()

    def test_status_never_raises_if_converter_lookup_breaks(self):
        self.find_converter.side_effect = RuntimeError("lookup exploded")
        status = kindle_status(env=EMAIL_ENV, config_path=self.absent)
        self.assertTrue(status["configured"])
        self.assertFalse(status["converter_available"])
        self.assertIsNone(status["converter_path"])

    def test_env_can_disable_conversion_and_set_timeout(self):
        env = make_env(
            SWARMHOLLER_KINDLE_CONVERT="0",
            SWARMHOLLER_KINDLE_CONVERT_TIMEOUT="45",
        )
        config = load_config(env=env, config_path=self.absent)
        self.assertFalse(config.convert)
        self.assertEqual(config.convert_timeout, 45)
        status = kindle_status(env=env, config_path=self.absent)
        self.assertTrue(status["configured"])
        self.assertFalse(status["convert"])
        self.assertEqual(status["convert_timeout"], 45)

    def test_status_has_conversion_keys_when_config_is_unreadable(self):
        bad = self.tmp / "bad.toml"
        bad.write_text("[kindle\n", encoding="utf-8")
        status = kindle_status(env={}, config_path=bad)
        self.assertFalse(status["configured"])
        for key in (
            "smtp_provider",
            "provider_message_limit_mb",
            "recommended_max_mb",
            "convert",
            "convert_timeout",
            "convertible_formats",
            "conversion_targets",
            "converter_available",
            "converter_path",
        ):
            self.assertIn(key, status)
        self.assertIsNone(status["convert"])
        self.assertIsNone(status["convert_timeout"])
        self.assertEqual(
            status["convertible_formats"], sorted(CONVERTIBLE_EXTENSIONS)
        )
        self.assertEqual(status["conversion_targets"][".mobi"], ".epub")
        json.dumps(status)

    def test_convert_env_boolean_values(self):
        for value in ("auto", "true", "TRUE", "1", "yes", "on"):
            with self.subTest(value=value):
                config = load_config(
                    env=make_env(SWARMHOLLER_KINDLE_CONVERT=value),
                    config_path=self.absent,
                )
                self.assertTrue(config.convert)
        for value in ("false", "FALSE", "0", "no", "off"):
            with self.subTest(value=value):
                config = load_config(
                    env=make_env(SWARMHOLLER_KINDLE_CONVERT=value),
                    config_path=self.absent,
                )
                self.assertFalse(config.convert)

    def test_toml_convert_settings_and_env_override(self):
        toml = self.tmp / "config.toml"
        toml.write_text(
            "[kindle]\n"
            'to = "reader@kindle.com"\n'
            'from = "sender@example.com"\n'
            "convert = false\n"
            "convert_timeout = 30\n"
            "[smtp]\n"
            'host = "smtp.example.com"\n',
            encoding="utf-8",
        )
        config = load_config(env={}, config_path=toml)
        self.assertFalse(config.convert)
        self.assertEqual(config.convert_timeout, 30)
        status = kindle_status(env={}, config_path=toml)
        self.assertTrue(status["configured"])
        self.assertFalse(status["convert"])
        self.assertEqual(status["convert_timeout"], 30)

        env = {
            "SWARMHOLLER_KINDLE_CONVERT": "yes",
            "SWARMHOLLER_KINDLE_CONVERT_TIMEOUT": "75",
        }
        config = load_config(env=env, config_path=toml)
        self.assertTrue(config.convert)
        self.assertEqual(config.convert_timeout, 75)

    def test_invalid_conversion_settings_are_config_problems(self):
        path = self.make_file()
        cases = [
            ("SWARMHOLLER_KINDLE_CONVERT", "maybe"),
            ("SWARMHOLLER_KINDLE_CONVERT_TIMEOUT", "0"),
            ("SWARMHOLLER_KINDLE_CONVERT_TIMEOUT", "601"),
            ("SWARMHOLLER_KINDLE_CONVERT_TIMEOUT", "abc"),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                env = make_env(**{key: value})
                status = kindle_status(env=env, config_path=self.absent)
                self.assertFalse(status["configured"])
                self.assertTrue(
                    any(key in problem for problem in status["problems"]),
                    status["problems"],
                )
                self.assertNotIn(PASSWORD, json.dumps(status))
                with self.smtp_mock() as (smtp_cls, ssl_cls, server):
                    with self.assertRaises(KindleConfigError) as ctx:
                        send_to_kindle(
                            path, "Title", env=env, config_path=self.absent
                        )
                    smtp_cls.assert_not_called()
                    ssl_cls.assert_not_called()
                self.assertIn(key, str(ctx.exception))
                self.assertNotIn(PASSWORD, str(ctx.exception))

    def test_direct_config_conversion_fields_and_bounds(self):
        base = {
            "to": "reader@kindle.com",
            "sender": "sender@example.com",
            "smtp_host": "smtp.example.com",
        }
        default = KindleConfig(**base)
        self.assertTrue(default.convert)
        self.assertEqual(default.convert_timeout, 120)
        self.assertTrue(default.configured)

        disabled = KindleConfig(**base, convert=False)
        self.assertFalse(disabled.convert)
        self.assertTrue(disabled.configured)

        for value in (1, MAX_CONVERT_TIMEOUT):
            self.assertTrue(
                KindleConfig(**base, convert_timeout=value).configured
            )
        for value in (0, -1, MAX_CONVERT_TIMEOUT + 1, "120", True):
            with self.subTest(value=value):
                config = KindleConfig(**base, convert_timeout=value)
                self.assertFalse(config.configured)
                self.assertTrue(
                    any(
                        ENV_VARS["convert_timeout"] in p
                        for p in config.problems()
                    ),
                    config.problems(),
                )
        bad = KindleConfig(**base, convert="yes")
        self.assertFalse(bad.configured)
        self.assertTrue(
            any(ENV_VARS["convert"] in p for p in bad.problems()),
            bad.problems(),
        )


class KindleProviderWarningTests(KindleTestCase):
    def gmail_env(self, **overrides):
        return make_env(SWARMHOLLER_SMTP_HOST="smtp.gmail.com", **overrides)

    def test_gmail_default_cap_warns_but_stays_configured(self):
        status = kindle_status(env=self.gmail_env(), config_path=self.absent)
        self.assertTrue(status["configured"])
        self.assertEqual(status["missing"], [])
        self.assertEqual(status["problems"], [])
        self.assertEqual(status["smtp_provider"], "Gmail")
        self.assertEqual(status["provider_message_limit_mb"], 25)
        self.assertEqual(status["recommended_max_mb"], 18)
        self.assertEqual(len(status["warnings"]), 1)
        warning = status["warnings"][0]
        self.assertIn("Gmail", warning)
        self.assertIn("25 MB", warning)
        self.assertIn("18", warning)
        self.assertIn("33%", warning)
        self.assertIn("base64", warning)
        self.assertIn("raw attachment cap", warning)
        self.assertIn("message-size limit", warning)
        self.assertIn(
            f"{ENV_VARS['max_mb']}={EMAIL_ENV['SWARMHOLLER_KINDLE_MAX_MB']}",
            warning,
        )
        self.assertIn("warning only", warning)
        self.assertNotIn(PASSWORD, json.dumps(status))
        self.assertNotIn("reader@kindle.com", json.dumps(status))

    def test_gmail_at_or_below_safe_cap_has_no_warning(self):
        for max_mb in ("18", "10", "1"):
            with self.subTest(max_mb=max_mb):
                status = kindle_status(
                    env=self.gmail_env(SWARMHOLLER_KINDLE_MAX_MB=max_mb),
                    config_path=self.absent,
                )
                self.assertTrue(status["configured"])
                self.assertEqual(status["warnings"], [])
                self.assertEqual(status["smtp_provider"], "Gmail")
                self.assertEqual(status["recommended_max_mb"], 18)

    def test_gmail_just_over_safe_cap_warns(self):
        status = kindle_status(
            env=self.gmail_env(SWARMHOLLER_KINDLE_MAX_MB="19"),
            config_path=self.absent,
        )
        self.assertTrue(status["configured"])
        self.assertTrue(
            any("Gmail" in warning for warning in status["warnings"]),
            status["warnings"],
        )

    def test_googlemail_alias_warns_as_gmail(self):
        env = make_env(SWARMHOLLER_SMTP_HOST="smtp.googlemail.com")
        status = kindle_status(env=env, config_path=self.absent)
        self.assertTrue(status["configured"])
        self.assertEqual(status["smtp_provider"], "Gmail")
        self.assertTrue(status["warnings"])

    def test_custom_and_lookalike_hosts_do_not_warn(self):
        for host in (
            "smtp.example.com",
            "mail.example.com",
            "smtp.gmail.com.evil.example",
            "smtp.gmail.com.attacker.test",
            "my-smtp.gmail.com",
            "smtp.gmail.co",
            "localhost",
        ):
            with self.subTest(host=host):
                env = make_env(SWARMHOLLER_SMTP_HOST=host)
                status = kindle_status(env=env, config_path=self.absent)
                self.assertTrue(status["configured"])
                self.assertEqual(status["warnings"], [])
                self.assertIsNone(status["smtp_provider"])
                self.assertIsNone(status["provider_message_limit_mb"])
                self.assertIsNone(status["recommended_max_mb"])

    def test_provider_host_match_ignores_case_and_trailing_dot(self):
        for host in ("SMTP.GMAIL.COM", "smtp.gmail.com.", "Smtp.Gmail.Com."):
            with self.subTest(host=host):
                env = make_env(SWARMHOLLER_SMTP_HOST=host)
                status = kindle_status(env=env, config_path=self.absent)
                self.assertTrue(status["configured"])
                self.assertEqual(status["smtp_provider"], "Gmail")
                self.assertTrue(status["warnings"])

    def test_other_known_providers_and_their_safe_caps(self):
        cases = {
            "smtp-mail.outlook.com": ("Outlook.com", 25, 18),
            "smtp.live.com": ("Outlook.com", 25, 18),
            "smtp.mail.yahoo.com": ("Yahoo Mail", 25, 18),
            "smtp.mail.me.com": ("iCloud Mail", 20, 14),
        }
        for host, (name, limit, safe) in cases.items():
            with self.subTest(host=host):
                noisy = kindle_status(
                    env=make_env(
                        SWARMHOLLER_SMTP_HOST=host,
                        SWARMHOLLER_KINDLE_MAX_MB="50",
                    ),
                    config_path=self.absent,
                )
                self.assertTrue(noisy["configured"])
                self.assertEqual(noisy["smtp_provider"], name)
                self.assertEqual(noisy["provider_message_limit_mb"], limit)
                self.assertEqual(noisy["recommended_max_mb"], safe)
                joined = " ".join(noisy["warnings"])
                self.assertIn(name, joined)
                self.assertIn(f"Set {ENV_VARS['max_mb']} to {safe} or lower", joined)
                self.assertIn(f"{limit} MB", joined)

                quiet = kindle_status(
                    env=make_env(
                        SWARMHOLLER_SMTP_HOST=host,
                        SWARMHOLLER_KINDLE_MAX_MB=str(safe),
                    ),
                    config_path=self.absent,
                )
                self.assertTrue(quiet["configured"])
                self.assertEqual(quiet["warnings"], [])

    def test_provider_table_values_are_consistent(self):
        self.assertIn("smtp.gmail.com", SMTP_PROVIDER_LIMITS)
        gmail = SMTP_PROVIDER_LIMITS["smtp.gmail.com"]
        self.assertEqual(
            (gmail.name, gmail.message_limit_mb, gmail.recommended_max_mb),
            ("Gmail", 25, 18),
        )
        for host, provider in SMTP_PROVIDER_LIMITS.items():
            with self.subTest(host=host):
                self.assertEqual(
                    provider.recommended_max_mb,
                    int((provider.message_limit_mb - 1) * 0.75),
                )
                self.assertLess(
                    provider.recommended_max_mb, provider.message_limit_mb
                )
                env = make_env(SWARMHOLLER_SMTP_HOST=host)
                self.assertEqual(
                    kindle_status(env=env, config_path=self.absent)[
                        "recommended_max_mb"
                    ],
                    provider.recommended_max_mb,
                )

    def test_provider_warning_combines_with_unencrypted_warning(self):
        env = make_env(
            SWARMHOLLER_SMTP_HOST="smtp.gmail.com",
            SWARMHOLLER_SMTP_SECURITY="none",
            SWARMHOLLER_SMTP_PORT=None,
            SWARMHOLLER_SMTP_USERNAME=None,
            SWARMHOLLER_SMTP_PASSWORD=None,
        )
        status = kindle_status(env=env, config_path=self.absent)
        self.assertTrue(status["configured"])
        self.assertEqual(len(status["warnings"]), 2)
        joined = " ".join(status["warnings"])
        self.assertIn("unencrypted", joined)
        self.assertIn("Gmail", joined)

    def test_too_large_guidance_mentions_web_upload_and_provider_cap(self):
        env = make_env(SWARMHOLLER_KINDLE_MAX_MB="1")
        over = self.make_file("over.pdf", b"x" * 1_000_001)
        with self.smtp_mock() as (smtp_cls, ssl_cls, server):
            with self.assertRaises(KindleFileTooLarge) as ctx:
                send_to_kindle(
                    over, "Over", env=env, config_path=self.absent
                )
            smtp_cls.assert_not_called()
        message = str(ctx.exception)
        self.assertIn("1,000,001", message)
        self.assertIn("1,000,000", message)
        self.assertIn("raw-attachment limit", message)
        self.assertIn("provider's message-size limit", message)
        self.assertIn("25 MB", message)
        self.assertIn("Send to Kindle for Web", message)
        self.assertIn("200 MB", message)
        self.assertNotIn(PASSWORD, message)


class KindleConversionTests(KindleTestCase):
    CONVERTER = "/fake/calibre/ebook-convert"
    EPUB_PAYLOAD = b"PK\x03\x04converted-epub"
    PDF_PAYLOAD = b"%PDF-1.4\nconverted-pdf\n"

    @contextmanager
    def fake_conversion(
        self,
        payload=EPUB_PAYLOAD,
        *,
        write=True,
        returncode=0,
        stderr=b"",
        side_effect=None,
        create=None,
    ):
        """Pretend Calibre is installed and fake subprocess.run (no conversion)."""
        observed = []
        previous = self.find_converter.return_value

        def fake_run(args, **kwargs):
            output = Path(args[2])
            observed.append(
                {
                    "args": args,
                    "kwargs": kwargs,
                    "output": output,
                    "dir_mode": (
                        os.stat(output.parent).st_mode & 0o777
                        if output.parent.exists()
                        else None
                    ),
                }
            )
            if side_effect is not None:
                raise side_effect
            if create is not None:
                create(output)
            elif write:
                output.write_bytes(payload)
            completed = MagicMock()
            completed.returncode = returncode
            completed.stdout = b""
            completed.stderr = stderr
            return completed

        self.find_converter.return_value = self.CONVERTER
        try:
            with patch("kindle_convert.subprocess.run") as run:
                run.side_effect = fake_run
                run.observed = observed
                yield run
        finally:
            self.find_converter.return_value = previous

    def test_mobi_is_converted_to_epub_and_original_untouched(self):
        original = b"not-a-real-mobi " * 5
        source = self.make_file("novel.mobi", original)
        before = source.stat()
        converted = self.EPUB_PAYLOAD + b"-" + b"x" * 64
        with self.fake_conversion(payload=converted) as run:
            result, message = self.capture_send(source, "My Novel")
            self.assertEqual(run.call_count, 1)
            observed = run.observed[0]
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(source.stat().st_size, before.st_size)
        self.assertEqual(source.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(
            sorted(p.name for p in self.tmp.iterdir()), ["novel.mobi"]
        )

        attachment = next(message.iter_attachments())
        self.assertEqual(attachment.get_filename(), "My Novel.epub")
        self.assertEqual(attachment.get_content_type(), "application/epub+zip")
        self.assertEqual(attachment.get_payload(decode=True), converted)
        self.assertEqual(result["filename"], "My Novel.epub")
        self.assertEqual(result["size_bytes"], len(converted))
        self.assertTrue(result["converted"])
        self.assertEqual(result["converted_from"], ".mobi")
        self.assertEqual(result["attachment_format"], "epub")
        self.assertEqual(
            result,
            {
                "sent": True,
                "destination": "r***@kindle.com",
                "sender": "s***@example.com",
                "filename": "My Novel.epub",
                "size_bytes": len(converted),
                "smtp_host": "smtp.example.com",
                "smtp_security": "starttls",
                "converted": True,
                "converted_from": ".mobi",
                "attachment_format": "epub",
            },
        )
        encoded = json.dumps(result)
        self.assertNotIn(PASSWORD, encoded)
        self.assertNotIn("reader@kindle.com", encoded)

        output = observed["output"]
        self.assertEqual(observed["args"][0], self.CONVERTER)
        self.assertEqual(observed["args"][1], str(source))
        self.assertEqual(observed["args"][2], str(output))
        self.assertEqual(output.suffix, ".epub")
        self.assertTrue(output.parent.name.startswith("swarmholler-kindle-"))
        self.assertNotEqual(output.parent, self.tmp)
        self.assertEqual(observed["dir_mode"], 0o700)
        self.assertEqual(observed["kwargs"]["timeout"], 120)
        self.assertTrue(observed["kwargs"]["capture_output"])
        self.assertFalse(observed["kwargs"].get("shell", False))
        self.assertFalse(output.exists())
        self.assertFalse(output.parent.exists())

    def test_representative_convertible_formats_become_epub(self):
        cases = (
            ".azw",
            ".azw3",
            ".azw4",
            ".fb2",
            ".lit",
            ".odt",
            ".chm",
            ".pdb",
            ".md",
            ".docm",
            ".zip",
            ".cbz",
            ".cbr",
        )
        for suffix in cases:
            with self.subTest(suffix=suffix):
                source = self.make_file("book" + suffix, b"source " + suffix.encode())
                payload = b"converted-" + suffix.encode()
                with self.fake_conversion(payload=payload) as run:
                    result, message = self.capture_send(source, "Title")
                self.assertEqual(result["attachment_format"], "epub")
                self.assertEqual(result["converted_from"], suffix)
                self.assertEqual(result["filename"], "Title.epub")
                attachment = next(message.iter_attachments())
                self.assertEqual(attachment.get_payload(decode=True), payload)
                self.assertEqual(attachment.get_filename(), "Title.epub")
                self.assertTrue(
                    run.observed[0]["args"][2].endswith(".epub")
                )

    def test_djvu_is_converted_to_pdf(self):
        source = self.make_file("scan.djvu", b"djvu bytes")
        with self.fake_conversion(payload=self.PDF_PAYLOAD) as run:
            result, message = self.capture_send(source, "Scanned Book")
        attachment = next(message.iter_attachments())
        self.assertEqual(result["attachment_format"], "pdf")
        self.assertEqual(result["converted_from"], ".djvu")
        self.assertEqual(result["filename"], "Scanned Book.pdf")
        self.assertEqual(attachment.get_content_type(), "application/pdf")
        self.assertEqual(attachment.get_payload(decode=True), self.PDF_PAYLOAD)
        self.assertTrue(run.observed[0]["args"][2].endswith(".pdf"))

        djv = self.make_file("scan2.djv", b"djvu bytes")
        with self.fake_conversion(payload=self.PDF_PAYLOAD) as run:
            result, _ = self.capture_send(djv, "Scan Two")
        self.assertEqual(result["attachment_format"], "pdf")
        self.assertEqual(result["converted_from"], ".djv")
        self.assertEqual(result["filename"], "Scan Two.pdf")

    def test_uppercase_convertible_extension_is_converted(self):
        source = self.make_file("NOVEL.MOBI", b"mobi bytes")
        converted = b"converted-upper-epub"
        with self.fake_conversion(payload=converted) as run:
            result, message = self.capture_send(source, "Upper")
        self.assertTrue(result["converted"])
        self.assertEqual(result["converted_from"], ".mobi")
        self.assertEqual(result["attachment_format"], "epub")
        self.assertEqual(result["filename"], "Upper.epub")
        self.assertEqual(
            next(message.iter_attachments()).get_payload(decode=True), converted
        )
        self.assertTrue(run.observed[0]["args"][2].endswith(".epub"))

    def test_conversion_falls_back_to_source_stem_for_title(self):
        source = self.make_file("novel.mobi", b"mobi")
        with self.fake_conversion() as run:
            result, message = self.capture_send(source, "")
        self.assertEqual(result["filename"], "novel.epub")
        self.assertEqual(message["Subject"], "novel")

    def test_title_with_old_extension_is_not_doubled(self):
        source = self.make_file("novel.mobi", b"mobi")
        with self.fake_conversion() as run:
            result, _ = self.capture_send(source, "My Book.mobi")
        self.assertEqual(result["filename"], "My Book.epub")

    def test_supported_formats_are_never_converted(self):
        cases = (
            ("paper.pdf", "application/pdf"),
            ("book.epub", "application/epub+zip"),
            ("notes.txt", "text/plain"),
        )
        for name, expected_mime in cases:
            with self.subTest(name=name):
                source = self.make_file(name, b"direct payload")
                with self.fake_conversion() as run:
                    result, message = self.capture_send(source, "Direct")
                run.assert_not_called()
                self.assertNotIn("converted", result)
                self.assertNotIn("converted_from", result)
                self.assertNotIn("attachment_format", result)
                self.assertEqual(
                    set(result),
                    {
                        "sent",
                        "destination",
                        "sender",
                        "filename",
                        "size_bytes",
                        "smtp_host",
                        "smtp_security",
                    },
                )
                self.assertEqual(
                    result["filename"], "Direct" + Path(name).suffix
                )
                attachment = next(message.iter_attachments())
                self.assertEqual(attachment.get_content_type(), expected_mime)
                self.assertEqual(
                    attachment.get_payload(decode=True), b"direct payload"
                )
        self.find_converter.assert_not_called()

    def test_missing_calibre_raises_actionable_error(self):
        for name, target in (
            ("book.mobi", "EPUB"),
            ("scan.djvu", "PDF"),
            ("book.cbz", "EPUB"),
        ):
            with self.subTest(name=name):
                source = self.make_file(name, b"data")
                with patch("kindle_convert.subprocess.run") as run:
                    with self.smtp_mock() as (smtp_cls, ssl_cls, server):
                        with self.assertRaises(KindleConversionUnavailable) as ctx:
                            send_to_kindle(
                                source,
                                "Title",
                                env=EMAIL_ENV,
                                config_path=self.absent,
                            )
                        run.assert_not_called()
                        smtp_cls.assert_not_called()
                        ssl_cls.assert_not_called()
                        server.send_message.assert_not_called()
                exc = ctx.exception
                self.assertIsInstance(exc, KindleUnsupportedFormat)
                self.assertIsInstance(exc, KindleError)
                text = str(exc)
                self.assertIn(f"'{Path(name).suffix}'", text)
                self.assertIn("ebook-convert", text)
                self.assertIn("Install Calibre", text)
                self.assertIn("SWARMHOLLER_KINDLE_EBOOK_CONVERT", text)
                self.assertIn("supported format", text)
                self.assertIn(target, text)
                self.assertIn("200 MB", text)
                self.assertNotIn(PASSWORD, text)
                self.assertNotIn("\r", text)
                self.assertNotIn("\n", text)

    def test_conversion_failure_is_typed_safe_and_cleans_up(self):
        source = self.make_file("book.mobi", b"mobi")
        stderr = b"\x1b[31mERROR\x1b[0m bad book\r\n" + b"z" * 900
        with self.fake_conversion(returncode=1, stderr=stderr) as run:
            with self.smtp_mock() as (smtp_cls, ssl_cls, server):
                with self.assertRaises(KindleConversionError) as ctx:
                    send_to_kindle(
                        source,
                        "Title",
                        env=EMAIL_ENV,
                        config_path=self.absent,
                    )
                smtp_cls.assert_not_called()
                ssl_cls.assert_not_called()
                server.send_message.assert_not_called()
            output = run.observed[0]["output"]
        message = str(ctx.exception)
        self.assertIsInstance(ctx.exception, KindleError)
        self.assertNotIsInstance(ctx.exception, KindleUnsupportedFormat)
        self.assertIn("ebook-convert", message)
        self.assertIn("status 1", message)
        self.assertIn("DRM", message)
        self.assertNotIn("\x1b", message)
        self.assertNotIn("\n", message)
        self.assertNotIn("\r", message)
        self.assertLess(len(message), 800)
        self.assertNotIn(PASSWORD, message)
        self.assertFalse(output.exists())
        self.assertFalse(output.parent.exists())
        self.assertEqual(source.read_bytes(), b"mobi")

    def test_conversion_timeout_is_typed_safe_and_cleans_up(self):
        source = self.make_file("book.mobi", b"mobi")
        expired = subprocess.TimeoutExpired(["ebook-convert"], 120)
        with self.fake_conversion(side_effect=expired) as run:
            with self.smtp_mock() as (smtp_cls, ssl_cls, server):
                with self.assertRaises(KindleConversionError) as ctx:
                    send_to_kindle(
                        source,
                        "Title",
                        env=EMAIL_ENV,
                        config_path=self.absent,
                    )
                smtp_cls.assert_not_called()
                server.send_message.assert_not_called()
            output = run.observed[0]["output"]
        message = str(ctx.exception)
        self.assertIn("timed out", message)
        self.assertIn("120", message)
        self.assertIn("ebook-convert", message)
        self.assertEqual(run.observed[0]["kwargs"]["timeout"], 120)
        self.assertFalse(output.exists())
        self.assertFalse(output.parent.exists())

    def test_conversion_timeout_is_configurable_and_overridable(self):
        source = self.make_file("book.mobi", b"mobi")
        env = make_env(SWARMHOLLER_KINDLE_CONVERT_TIMEOUT="30")
        with self.fake_conversion() as run:
            self.capture_send(source, "Title", env=env)
        self.assertEqual(run.observed[0]["kwargs"]["timeout"], 30)

        with self.fake_conversion() as run:
            self.capture_send(source, "Title", env=env, convert_timeout=7.5)
        self.assertEqual(run.observed[0]["kwargs"]["timeout"], 7.5)

        for bad in (0, -1, MAX_CONVERT_TIMEOUT + 1, True, "5"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                send_to_kindle(
                    source,
                    "Title",
                    env=env,
                    config_path=self.absent,
                    convert_timeout=bad,
                )

    def test_convert_opt_out_param_and_env(self):
        source = self.make_file("book.mobi", b"mobi")
        with self.fake_conversion() as run, self.smtp_mock() as (
            smtp_cls,
            ssl_cls,
            server,
        ):
            with self.assertRaises(KindleUnsupportedFormat) as ctx:
                send_to_kindle(
                    source,
                    "Title",
                    env=EMAIL_ENV,
                    config_path=self.absent,
                    convert=False,
                )
            run.assert_not_called()
            smtp_cls.assert_not_called()
            ssl_cls.assert_not_called()
            self.find_converter.assert_not_called()
        text = str(ctx.exception)
        self.assertIsInstance(ctx.exception, KindleError)
        self.assertNotIsInstance(ctx.exception, KindleConversionUnavailable)
        self.assertIn(".mobi", text)
        self.assertIn("SWARMHOLLER_KINDLE_CONVERT", text)
        self.assertIn("convert=True", text)
        self.assertIn("ebook-convert", text)
        self.assertIn("EPUB", text)

        env = make_env(SWARMHOLLER_KINDLE_CONVERT="0")
        with self.fake_conversion() as run, self.smtp_mock() as (
            smtp_cls,
            ssl_cls,
            server,
        ):
            with self.assertRaises(KindleUnsupportedFormat) as ctx:
                send_to_kindle(
                    source, "Title", env=env, config_path=self.absent
                )
            run.assert_not_called()
            smtp_cls.assert_not_called()
            self.find_converter.assert_not_called()
        self.assertNotIsInstance(ctx.exception, KindleConversionUnavailable)
        self.assertIn("SWARMHOLLER_KINDLE_CONVERT", str(ctx.exception))

    def test_explicit_convert_true_overrides_env_opt_out(self):
        source = self.make_file("book.mobi", b"mobi")
        env = make_env(SWARMHOLLER_KINDLE_CONVERT="0")
        with self.fake_conversion() as run:
            result, message = self.capture_send(
                source, "Title", env=env, convert=True
            )
        self.assertTrue(result["converted"])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(
            next(message.iter_attachments()).get_filename(), "Title.epub"
        )

    def test_non_convertible_formats_never_run_calibre(self):
        for name in ("book.exe", "book.pdf.exe", "noextension", "book.unknown"):
            with self.subTest(name=name):
                source = self.make_file(name, b"data")
                with self.fake_conversion() as run, self.smtp_mock() as (
                    smtp_cls,
                    ssl_cls,
                    server,
                ):
                    with self.assertRaises(KindleUnsupportedFormat) as ctx:
                        send_to_kindle(
                            source,
                            "Title",
                            env=EMAIL_ENV,
                            config_path=self.absent,
                        )
                    run.assert_not_called()
                    smtp_cls.assert_not_called()
                self.assertNotIsInstance(
                    ctx.exception, KindleConversionUnavailable
                )
                self.assertIn("Supported formats", str(ctx.exception))
        self.find_converter.assert_not_called()

    def test_output_missing_or_empty_is_a_conversion_error(self):
        for label, kwargs in (
            ("missing", {"write": False}),
            ("empty", {"payload": b""}),
        ):
            with self.subTest(label=label):
                source = self.make_file("book-" + label + ".mobi", b"mobi")
                with self.fake_conversion(**kwargs) as run:
                    with self.smtp_mock() as (smtp_cls, ssl_cls, server):
                        with self.assertRaises(KindleConversionError) as ctx:
                            send_to_kindle(
                                source,
                                "Title",
                                env=EMAIL_ENV,
                                config_path=self.absent,
                            )
                        smtp_cls.assert_not_called()
                        server.send_message.assert_not_called()
                    output = run.observed[0]["output"]
                message = str(ctx.exception)
                self.assertIn("EPUB", message)
                self.assertTrue(
                    "did not produce" in message or "empty" in message, message
                )
                self.assertFalse(output.exists())
                self.assertFalse(output.parent.exists())

    def test_source_over_cap_is_rejected_before_conversion(self):
        env = make_env(SWARMHOLLER_KINDLE_MAX_MB="1")
        source = self.make_file("big.mobi", b"x" * 1_000_001)
        with self.fake_conversion() as run, self.smtp_mock() as (
            smtp_cls,
            ssl_cls,
            server,
        ):
            with self.assertRaises(KindleFileTooLarge) as ctx:
                send_to_kindle(
                    source, "Big", env=env, config_path=self.absent
                )
            run.assert_not_called()
            smtp_cls.assert_not_called()
            server.send_message.assert_not_called()
        message = str(ctx.exception)
        self.assertIn("1,000,001", message)
        self.assertIn("1,000,000", message)
        self.assertIn("raw-attachment limit", message)
        self.assertIn("Send to Kindle for Web", message)
        self.assertIn("200 MB", message)
        self.assertNotIn(PASSWORD, message)

    def test_converted_output_over_cap_is_rejected_and_cleaned_up(self):
        env = make_env(SWARMHOLLER_KINDLE_MAX_MB="1")
        source = self.make_file("book.mobi", b"small mobi")
        payload = b"x" * 1_000_001
        with self.fake_conversion(payload=payload) as run:
            with self.smtp_mock() as (smtp_cls, ssl_cls, server):
                with self.assertRaises(KindleFileTooLarge) as ctx:
                    send_to_kindle(
                        source, "Book", env=env, config_path=self.absent
                    )
                smtp_cls.assert_not_called()
                ssl_cls.assert_not_called()
                server.send_message.assert_not_called()
            output = run.observed[0]["output"]
        self.assertIn("1,000,001", str(ctx.exception))
        self.assertIn("1,000,000", str(ctx.exception))
        self.assertIn("200 MB", str(ctx.exception))
        self.assertNotIn(PASSWORD, str(ctx.exception))
        self.assertFalse(output.exists())
        self.assertFalse(output.parent.exists())
        self.assertEqual(source.read_bytes(), b"small mobi")

    def test_explicit_config_controls_conversion(self):
        source = self.make_file("book.mobi", b"mobi")
        base = {
            "to": "reader@kindle.com",
            "sender": "sender@example.com",
            "smtp_host": "smtp.example.com",
        }
        disabled = KindleConfig(**base, convert=False)
        with self.fake_conversion() as run, self.smtp_mock() as (
            smtp_cls,
            ssl_cls,
            server,
        ):
            with self.assertRaises(KindleUnsupportedFormat) as ctx:
                send_to_kindle(source, "Title", config=disabled)
            run.assert_not_called()
            smtp_cls.assert_not_called()
        self.assertNotIsInstance(ctx.exception, KindleConversionUnavailable)
        self.assertIn("SWARMHOLLER_KINDLE_CONVERT", str(ctx.exception))

        enabled = KindleConfig(**base, convert=True, convert_timeout=42)
        with self.fake_conversion() as run, self.smtp_mock() as (
            smtp_cls,
            ssl_cls,
            server,
        ):
            result = send_to_kindle(source, "Title", config=enabled)
            self.assertEqual(run.observed[0]["kwargs"]["timeout"], 42)
            server.send_message.assert_called_once()
        self.assertTrue(result["converted"])
        self.assertEqual(result["attachment_format"], "epub")

    def test_wrong_convert_argument_type_is_type_error(self):
        source = self.make_file("book.mobi", b"mobi")
        for bad in ("yes", 1, 0):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                send_to_kindle(
                    source,
                    "Title",
                    env=EMAIL_ENV,
                    config_path=self.absent,
                    convert=bad,
                )

    def test_temp_dir_is_cleaned_up_when_smtp_fails(self):
        source = self.make_file("book.mobi", b"mobi")
        with self.fake_conversion() as run:
            with self.smtp_mock() as (smtp_cls, ssl_cls, server):
                server.login.side_effect = smtplib.SMTPAuthenticationError(
                    535, b"bad password " + PASSWORD.encode()
                )
                with self.assertRaises(KindleSMTPError) as ctx:
                    send_to_kindle(
                        source,
                        "Title",
                        env=EMAIL_ENV,
                        config_path=self.absent,
                    )
            output = run.observed[0]["output"]
        self.assertFalse(output.exists())
        self.assertFalse(output.parent.exists())
        self.assertNotIn(PASSWORD, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
