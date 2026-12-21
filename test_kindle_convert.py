import errno
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import kindle
from kindle_convert import (
    CONVERTER_ENV,
    CONVERTIBLE_EXTENSIONS,
    DEFAULT_CONVERT_TIMEOUT,
    DEFAULT_TARGET_SUFFIX,
    MAX_CONVERT_TIMEOUT,
    TARGET_SUFFIXES,
    ConversionFailed,
    ConversionTooLarge,
    ConverterNotFound,
    convert_for_kindle,
    find_ebook_converter,
    target_suffix_for,
)


class ConvertTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.source = self.tmp / "book.mobi"
        self.source.write_bytes(b"mobi source bytes")

    def executable(self, name="ebook-convert"):
        path = self.tmp / name
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(path, 0o755)
        return path

    @contextmanager
    def fake_run(
        self,
        *,
        payload=b"%PDF-1.4\nconverted\n",
        write=True,
        returncode=0,
        stderr=b"",
        side_effect=None,
        create=None,
    ):
        """Mock find_ebook_converter and subprocess.run; no real conversion."""
        observed = []

        def fake(args, **kwargs):
            output = Path(args[2])
            observed.append({"args": args, "kwargs": kwargs, "output": output})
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

        with patch(
            "kindle_convert.find_ebook_converter",
            return_value="/fake/calibre/ebook-convert",
        ), patch("kindle_convert.subprocess.run") as run:
            run.side_effect = fake
            yield run, observed


class TargetMappingTests(unittest.TestCase):
    def test_targets_are_kindle_email_formats(self):
        for suffix in CONVERTIBLE_EXTENSIONS:
            with self.subTest(suffix=suffix):
                target = target_suffix_for(suffix)
                self.assertIn(target, TARGET_SUFFIXES)
                self.assertIn(target, kindle.SUPPORTED_EXTENSIONS)

    def test_epub_is_default_and_djvu_becomes_pdf(self):
        self.assertEqual(DEFAULT_TARGET_SUFFIX, ".epub")
        for suffix in (".djvu", ".djv"):
            self.assertEqual(target_suffix_for(suffix), ".pdf")
        for suffix in (".mobi", ".azw", ".azw3", ".azw4", ".fb2", ".lit", ".zip"):
            self.assertEqual(target_suffix_for(suffix), ".epub")

    def test_suffix_argument_is_case_insensitive_and_dot_optional(self):
        self.assertEqual(target_suffix_for("MOBI"), ".epub")
        self.assertEqual(target_suffix_for(".DJVU"), ".pdf")
        self.assertEqual(target_suffix_for(" cbz "), ".epub")

    def test_non_convertible_suffix_raises_value_error(self):
        for suffix in (".pdf", ".epub", ".docx", ".exe", "", "mobi.exe", "noext"):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                target_suffix_for(suffix)

    def test_convertible_formats_are_not_directly_supported(self):
        # Supported formats are sent directly and never go through Calibre.
        self.assertFalse(CONVERTIBLE_EXTENSIONS & kindle.SUPPORTED_EXTENSIONS)
        kinds = (
            ".mobi",
            ".azw",
            ".azw3",
            ".fb2",
            ".djvu",
            ".lit",
            ".zip",
            ".cbz",
            ".cbr",
        )
        for suffix in kinds:
            self.assertIn(suffix, CONVERTIBLE_EXTENSIONS)
            self.assertNotIn(suffix, kindle.SUPPORTED_EXTENSIONS)

    def test_constants_are_bounded(self):
        self.assertGreater(DEFAULT_CONVERT_TIMEOUT, 0)
        self.assertLessEqual(DEFAULT_CONVERT_TIMEOUT, MAX_CONVERT_TIMEOUT)
        self.assertEqual(TARGET_SUFFIXES, frozenset({".epub", ".pdf"}))


class FindConverterTests(ConvertTestCase):
    def test_env_override_executable_is_used(self):
        fake = self.executable("my-ebook-convert")
        with patch("kindle_convert.shutil.which") as which:
            found = find_ebook_converter({CONVERTER_ENV: str(fake)})
        self.assertEqual(found, str(fake))
        which.assert_not_called()

    def test_bad_env_override_does_not_silently_fall_back(self):
        missing = self.tmp / "missing-ebook-convert"
        plain = self.tmp / "not-executable"
        plain.write_text("no shebang", encoding="utf-8")
        os.chmod(plain, 0o644)
        for override in (str(missing), str(plain), str(self.tmp)):
            with self.subTest(override=override):
                with patch(
                    "kindle_convert.shutil.which",
                    return_value=self.executable("path-converter"),
                ) as which:
                    found = find_ebook_converter({CONVERTER_ENV: override})
                self.assertIsNone(found)
                which.assert_not_called()

    def test_blank_override_falls_back_to_path(self):
        fake = self.executable("path-converter")
        with patch("kindle_convert.shutil.which", return_value=str(fake)) as which:
            self.assertEqual(find_ebook_converter({CONVERTER_ENV: "   "}), str(fake))
        which.assert_called_once_with("ebook-convert")

    def test_path_lookup_is_used_when_no_override(self):
        fake = self.executable("path-ebook-convert")
        with patch("kindle_convert.shutil.which", return_value=str(fake)) as which:
            self.assertEqual(find_ebook_converter({}), str(fake))
        which.assert_called_once_with("ebook-convert")

    def test_macos_bundle_is_the_last_fallback(self):
        fake = self.executable("bundle-ebook-convert")
        with patch("kindle_convert.shutil.which", return_value=None), patch(
            "kindle_convert.MACOS_APP_CONVERTER", str(fake)
        ):
            self.assertEqual(find_ebook_converter({}), str(fake))

    def test_absent_everywhere_returns_none(self):
        with patch("kindle_convert.shutil.which", return_value=None), patch(
            "kindle_convert.MACOS_APP_CONVERTER", str(self.tmp / "absent")
        ):
            self.assertIsNone(find_ebook_converter({}))

    def test_env_none_reads_process_environment(self):
        fake = self.executable("process-env-ebook-convert")
        with patch.dict(os.environ, {CONVERTER_ENV: str(fake)}, clear=True):
            self.assertEqual(find_ebook_converter(), str(fake))


class ConvertForKindleTests(ConvertTestCase):
    def test_success_yields_private_temp_output_and_cleans_up(self):
        payload = b"%PDF-1.4\nconverted epub\n"
        with self.fake_run(payload=payload) as (run, observed):
            with convert_for_kindle(self.source, timeout=5) as result:
                self.assertEqual(result.source_path, self.source)
                self.assertEqual(result.source_suffix, ".mobi")
                self.assertEqual(result.output_suffix, ".epub")
                self.assertEqual(result.output_path, observed[0]["output"])
                self.assertEqual(result.output_path.suffix, ".epub")
                self.assertEqual(result.size_bytes, len(payload))
                self.assertEqual(result.converter, "/fake/calibre/ebook-convert")
                self.assertEqual(result.timeout, 5)
                self.assertEqual(result.attachment_format, "epub")
                self.assertEqual(result.output_path.read_bytes(), payload)
                self.assertTrue(result.output_path.is_file())
                self.assertFalse(result.output_path.is_symlink())
                self.assertEqual(
                    os.stat(result.output_path.parent).st_mode & 0o777, 0o700
                )
                self.assertTrue(
                    result.output_path.parent.name.startswith(
                        "swarmholler-kindle-"
                    )
                )
                self.assertNotEqual(result.output_path.parent, self.tmp)
                output = result.output_path
            self.assertFalse(output.exists())
            self.assertFalse(output.parent.exists())
        self.assertEqual(self.source.read_bytes(), b"mobi source bytes")
        args, kwargs = run.call_args
        self.assertEqual(
            args[0],
            ["/fake/calibre/ebook-convert", str(self.source), str(output)],
        )
        self.assertEqual(kwargs["timeout"], 5)
        self.assertTrue(kwargs["capture_output"])
        self.assertFalse(kwargs["check"])
        self.assertFalse(kwargs.get("shell", False))

    def test_defaults_use_epub_and_default_timeout(self):
        with self.fake_run() as (run, observed):
            with convert_for_kindle(self.source) as result:
                self.assertEqual(result.output_suffix, ".epub")
                self.assertEqual(result.timeout, DEFAULT_CONVERT_TIMEOUT)
        self.assertEqual(run.call_args.kwargs["timeout"], DEFAULT_CONVERT_TIMEOUT)

    def test_djvu_defaults_to_pdf(self):
        source = self.tmp / "scan.djvu"
        source.write_bytes(b"djvu bytes")
        with self.fake_run(payload=b"%PDF-1.4\n") as (run, observed):
            with convert_for_kindle(source) as result:
                self.assertEqual(result.output_suffix, ".pdf")
                self.assertEqual(result.attachment_format, "pdf")
                self.assertEqual(result.output_path.suffix, ".pdf")
        self.assertTrue(run.call_args.args[0][2].endswith(".pdf"))

    def test_explicit_pdf_target(self):
        with self.fake_run(payload=b"%PDF-1.4\n") as (run, observed):
            with convert_for_kindle(self.source, target_suffix="pdf") as result:
                self.assertEqual(result.output_suffix, ".pdf")
                self.assertEqual(result.attachment_format, "pdf")
                self.assertTrue(result.output_path.name.endswith(".pdf"))
        self.assertTrue(run.call_args.args[0][2].endswith(".pdf"))

    def test_max_timeout_is_allowed(self):
        with self.fake_run() as (run, observed):
            with convert_for_kindle(
                self.source, timeout=MAX_CONVERT_TIMEOUT
            ) as result:
                self.assertEqual(result.timeout, MAX_CONVERT_TIMEOUT)
        self.assertEqual(run.call_args.kwargs["timeout"], MAX_CONVERT_TIMEOUT)

    def test_source_at_max_bytes_is_allowed(self):
        with self.fake_run(payload=b"%PDF\n") as (run, observed):
            with convert_for_kindle(
                self.source, max_bytes=self.source.stat().st_size
            ) as result:
                self.assertEqual(result.size_bytes, len(b"%PDF\n"))

    def test_temp_dir_is_removed_when_body_raises(self):
        with self.fake_run() as (run, observed):
            with self.assertRaises(RuntimeError):
                with convert_for_kindle(self.source) as result:
                    output = result.output_path
                    self.assertTrue(output.exists())
                    raise RuntimeError("caller failed")
        self.assertFalse(output.exists())
        self.assertFalse(output.parent.exists())

    def test_missing_converter_raises_converter_not_found(self):
        with patch(
            "kindle_convert.find_ebook_converter", return_value=None
        ), patch("kindle_convert.subprocess.run") as run:
            with self.assertRaises(ConverterNotFound) as ctx:
                with convert_for_kindle(self.source):
                    self.fail("should not yield without a converter")
            run.assert_not_called()
        message = str(ctx.exception)
        self.assertIn("ebook-convert", message)
        self.assertIn("Install Calibre", message)
        self.assertIn("SWARMHOLLER_KINDLE_EBOOK_CONVERT", message)
        self.assertIn("supported format", message)

    def test_env_override_converter_is_used(self):
        fake = self.executable("env-ebook-convert")

        def fake_run(args, **kwargs):
            Path(args[2]).write_bytes(b"%PDF-1.4\n")
            return MagicMock(returncode=0, stdout=b"", stderr=b"")

        with patch("kindle_convert.shutil.which", return_value=None), patch(
            "kindle_convert.MACOS_APP_CONVERTER", str(self.tmp / "absent")
        ), patch("kindle_convert.subprocess.run") as run:
            run.side_effect = fake_run
            with convert_for_kindle(
                self.source, timeout=3, env={CONVERTER_ENV: str(fake)}
            ) as result:
                self.assertEqual(result.converter, str(fake))
        self.assertEqual(run.call_args.args[0][0], str(fake))

    def test_nonzero_exit_raises_and_cleans_up_partial_output(self):
        with self.fake_run(
            payload=b"partial output", returncode=2, stderr=b"boom\nmore"
        ) as (run, observed):
            with self.assertRaises(ConversionFailed) as ctx:
                with convert_for_kindle(self.source):
                    self.fail("a failed conversion must not yield")
        message = str(ctx.exception)
        self.assertIn("status 2", message)
        self.assertIn("ebook-convert", message)
        self.assertIn("DRM", message)
        self.assertIn("boom more", message)
        self.assertFalse(observed[0]["output"].parent.exists())

    def test_failure_detail_is_sanitized_and_bounded(self):
        stderr = b"\x1b[31mERROR\x1b[0m bad\r\n" + b"y" * 1000
        with self.fake_run(returncode=1, stderr=stderr) as (run, observed):
            with self.assertRaises(ConversionFailed) as ctx:
                with convert_for_kindle(self.source):
                    self.fail("a failed conversion must not yield")
        message = str(ctx.exception)
        self.assertNotIn("\x1b", message)
        self.assertNotIn("\n", message)
        self.assertNotIn("\r", message)
        self.assertNotIn("ERROR", message)
        self.assertLess(len(message), 800)
        self.assertTrue(message.endswith("y" * 300))

    def test_timeout_raises_and_cleans_up(self):
        expired = subprocess.TimeoutExpired(["ebook-convert"], 7)
        with self.fake_run(side_effect=expired) as (run, observed):
            with self.assertRaises(ConversionFailed) as ctx:
                with convert_for_kindle(self.source, timeout=7):
                    self.fail("a timed out conversion must not yield")
        message = str(ctx.exception)
        self.assertIn("timed out", message)
        self.assertIn("7", message)
        self.assertIn("ebook-convert", message)
        self.assertEqual(run.call_args.kwargs["timeout"], 7)
        self.assertFalse(observed[0]["output"].parent.exists())

    def test_oserror_starting_converter_is_typed_and_cleans_up(self):
        error = OSError(errno.EACCES, "Permission denied")
        with self.fake_run(side_effect=error) as (run, observed):
            with self.assertRaises(ConversionFailed) as ctx:
                with convert_for_kindle(self.source):
                    self.fail("an unstartable converter must not yield")
        message = str(ctx.exception)
        self.assertIn("Permission denied", message)
        self.assertIn("ebook-convert", message)
        self.assertIn("Reinstall Calibre", message)
        self.assertFalse(observed[0]["output"].parent.exists())

    def test_missing_output_raises_and_cleans_up(self):
        with self.fake_run(write=False) as (run, observed):
            with self.assertRaises(ConversionFailed) as ctx:
                with convert_for_kindle(self.source):
                    self.fail("missing output must not yield")
        self.assertIn("did not produce", str(ctx.exception))
        self.assertIn("EPUB", str(ctx.exception))
        self.assertFalse(observed[0]["output"].parent.exists())

    def test_empty_output_raises_and_cleans_up(self):
        with self.fake_run(payload=b"") as (run, observed):
            with self.assertRaises(ConversionFailed) as ctx:
                with convert_for_kindle(self.source):
                    self.fail("empty output must not yield")
        self.assertIn("empty", str(ctx.exception))
        self.assertFalse(observed[0]["output"].parent.exists())

    def test_symlink_output_is_rejected_and_cleaned_up(self):
        other = self.tmp / "other.epub"
        other.write_bytes(b"someone else's file")

        def create(output):
            output.symlink_to(other)

        with self.fake_run(create=create) as (run, observed):
            with self.assertRaises(ConversionFailed) as ctx:
                with convert_for_kindle(self.source):
                    self.fail("a symlink output must not yield")
        self.assertIn("regular", str(ctx.exception))
        self.assertFalse(observed[0]["output"].parent.exists())
        self.assertTrue(other.exists())
        self.assertEqual(other.read_bytes(), b"someone else's file")

    def test_directory_output_is_rejected(self):
        def create(output):
            output.mkdir()

        with self.fake_run(create=create) as (run, observed):
            with self.assertRaises(ConversionFailed) as ctx:
                with convert_for_kindle(self.source):
                    self.fail("a directory output must not yield")
        self.assertIn("regular", str(ctx.exception))
        self.assertFalse(observed[0]["output"].parent.exists())

    def test_source_over_max_bytes_raises_before_conversion(self):
        big = self.tmp / "big.mobi"
        big.write_bytes(b"x" * 101)
        with patch("kindle_convert.subprocess.run") as run, patch(
            "kindle_convert.find_ebook_converter"
        ) as finder:
            with self.assertRaises(ConversionTooLarge) as ctx:
                with convert_for_kindle(big, max_bytes=100):
                    self.fail("oversized source must not be converted")
            run.assert_not_called()
            finder.assert_not_called()
        self.assertEqual(ctx.exception.size, 101)
        self.assertEqual(ctx.exception.max_bytes, 100)
        self.assertIn("101", str(ctx.exception))
        self.assertIn("100", str(ctx.exception))

    def test_output_over_max_bytes_raises_and_cleans_up(self):
        with self.fake_run(payload=b"x" * 101) as (run, observed):
            with self.assertRaises(ConversionTooLarge) as ctx:
                with convert_for_kindle(self.source, max_bytes=100):
                    self.fail("oversized output must not yield")
        self.assertEqual(ctx.exception.size, 101)
        self.assertEqual(ctx.exception.max_bytes, 100)
        self.assertFalse(observed[0]["output"].parent.exists())

    def test_invalid_sources_are_rejected_without_running(self):
        missing = self.tmp / "missing.mobi"
        link = self.tmp / "link.mobi"
        link.symlink_to(self.source)
        directory = self.tmp / "directory.mobi"
        directory.mkdir()
        empty = self.tmp / "empty.mobi"
        empty.write_bytes(b"")
        bad_suffix = self.tmp / "book.exe"
        bad_suffix.write_bytes(b"x")
        cases = [
            (missing, "does not exist", ConversionFailed),
            (link, "symlink", ConversionFailed),
            (directory, "regular file", ConversionFailed),
            (empty, "empty", ConversionFailed),
            (bad_suffix, "convertible", ValueError),
        ]
        for path, fragment, expected in cases:
            with self.subTest(path=path.name), patch(
                "kindle_convert.subprocess.run"
            ) as run, patch("kindle_convert.find_ebook_converter") as finder:
                with self.assertRaises(expected) as ctx:
                    with convert_for_kindle(path):
                        self.fail("invalid source must not yield")
                self.assertIn(fragment, str(ctx.exception).lower())
                run.assert_not_called()
                finder.assert_not_called()

    def test_invalid_arguments_raise_value_error_before_running(self):
        cases = [
            {"timeout": 0},
            {"timeout": -5},
            {"timeout": True},
            {"timeout": MAX_CONVERT_TIMEOUT + 1},
            {"timeout": "5"},
            {"max_bytes": 0},
            {"max_bytes": -1},
            {"max_bytes": True},
            {"max_bytes": "10"},
            {"target_suffix": ".mobi"},
            {"target_suffix": "txt"},
            {"target_suffix": 1},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), patch(
                "kindle_convert.subprocess.run"
            ) as run:
                with self.assertRaises(ValueError):
                    with convert_for_kindle(self.source, **kwargs):
                        self.fail("invalid arguments must not convert")
                run.assert_not_called()

    def test_blank_target_suffix_is_rejected(self):
        with self.assertRaises(ValueError):
            with convert_for_kindle(self.source, target_suffix="  "):
                self.fail("blank target must not convert")


if __name__ == "__main__":
    unittest.main()
