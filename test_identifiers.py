import unittest

import identifiers


class IsbnTest(unittest.TestCase):
    def test_equivalent_forms(self):
        pairs = [
            ("0306406152", "0306406152", "9780306406157"),
            ("9780306406157", "0306406152", "9780306406157"),
            ("0201896834", "0201896834", "9780201896831"),
            ("9780201896831", "0201896834", "9780201896831"),
            ("0262033844", "0262033844", "9780262033848"),
            ("9780262033848", "0262033844", "9780262033848"),
            ("0262510871", "0262510871", "9780262510875"),
            ("9780262510875", "0262510871", "9780262510875"),
            ("0201633612", "0201633612", "9780201633610"),
            ("9780201633610", "0201633612", "9780201633610"),
        ]
        for value, isbn10, isbn13 in pairs:
            with self.subTest(value=value):
                self.assertEqual(identifiers.isbn_forms(value), (isbn13, isbn10))
                self.assertEqual(identifiers.parse_isbn(value), (isbn13, isbn10))

    def test_hyphens_spaces_and_prefixes(self):
        expected = ("9780306406157", "0306406152")
        for value in [
            "0-306-40615-2",
            "0 306 40615 2",
            "978-0-306-40615-7",
            "978 0 306 40615 7",
            "isbn:978-0-306-40615-7",
            "ISBN: 0306406152",
            "isbn-10: 0-306-40615-2",
            "ISBN-13: 978-0-306-40615-7",
            "  isbn:  978 0 306 40615 7  ",
        ]:
            with self.subTest(value=value):
                self.assertEqual(identifiers.isbn_forms(value), expected)

    def test_x_check_digit(self):
        expected = ("9780804429573", "080442957X")
        for value in ["080442957X", "0-8044-2957-x", "978-0-8044-2957-3"]:
            with self.subTest(value=value):
                self.assertEqual(identifiers.isbn_forms(value), expected)
                self.assertEqual(identifiers.parse_isbn(value), expected)

    def test_979_has_no_isbn10(self):
        self.assertEqual(identifiers.isbn_forms("979-10-323-0569-0"), ("9791032305690",))
        self.assertEqual(identifiers.parse_isbn("9791032305690"), ("9791032305690", None))

    def test_invalid_checksums(self):
        for value in [
            "0-306-40615-1",
            "978-0-306-40615-8",
            "0-8044-2957-0",
            "9780804429574",
            "9791032305691",
            "0306406153",
            "9780306406156",
        ]:
            with self.subTest(value=value):
                self.assertEqual(identifiers.isbn_forms(value), ())
                self.assertIsNone(identifiers.parse_isbn(value))

    def test_not_an_isbn(self):
        for value in [
            "",
            "   ",
            "030640615",
            "03064061521",
            "978030640615",
            "97803064061577",
            "030640615A",
            "978030640615A",
            "0306406152 extra",
            "10.1145/359340.359342",
            "10.1234/example",
            "isbn:",
            "isbn:not-a-number",
            "category theory",
            None,
            1234567890,
        ]:
            with self.subTest(value=value):
                self.assertEqual(identifiers.isbn_forms(value), ())
                self.assertIsNone(identifiers.parse_isbn(value))

    def test_doi_is_not_an_isbn(self):
        doi = "10.1145/359340.359342"
        self.assertEqual(identifiers.isbn_forms(doi), ())
        self.assertIsNone(identifiers.parse_isbn(doi))


class IsbnFormsInTest(unittest.TestCase):
    def test_single_and_multi_value_strings(self):
        self.assertEqual(
            identifiers.isbn_forms_in("0-306-40615-2"),
            ("9780306406157", "0306406152"),
        )
        self.assertEqual(
            identifiers.isbn_forms_in("9780306406157, 0-201-89683-4"),
            ("9780306406157", "0306406152", "9780201896831", "0201896834"),
        )
        self.assertEqual(
            identifiers.isbn_forms_in("979-10-323-0569-0; 0306406152"),
            ("9791032305690", "9780306406157", "0306406152"),
        )
        # A whole value that is already a space-separated ISBN wins over
        # splitting it into words.
        self.assertEqual(
            identifiers.isbn_forms_in("0 306 40615 2"),
            ("9780306406157", "0306406152"),
        )
        self.assertEqual(
            identifiers.isbn_forms_in("0306406152 9780201896831"),
            ("9780306406157", "0306406152", "9780201896831", "0201896834"),
        )

    def test_nested_metadata_shapes(self):
        value = {
            "isbn13": "9780262033848",
            "isbn10": ["0-262-51087-1"],
            "other": {"isbn": "978-0-306-40615-7"},
            "list": ["not an isbn", 123, None, ["0-201-63361-2"]],
        }
        self.assertEqual(
            identifiers.isbn_forms_in(value),
            (
                "9780262033848",
                "0262033844",
                "9780262510875",
                "0262510871",
                "9780306406157",
                "0306406152",
                "9780201633610",
                "0201633612",
            ),
        )
        self.assertEqual(
            identifiers.isbn_forms_in([["0-8044-2957-x"]]),
            ("9780804429573", "080442957X"),
        )

    def test_deduplicates_in_first_seen_order(self):
        self.assertEqual(
            identifiers.isbn_forms_in(
                ["0306406152", "9780306406157", "0-306-40615-2"]
            ),
            ("9780306406157", "0306406152"),
        )

    def test_invalid_and_non_isbn_values_are_ignored(self):
        for value in (
            None,
            123,
            {},
            [],
            "",
            "not an isbn",
            "9780306406156",
            "9780306406157 trailing words",
            ["9780306406156", "0306406153", "nope"],
        ):
            with self.subTest(value=value):
                self.assertEqual(
                    identifiers.isbn_forms_in(value),
                    ("9780306406157", "0306406152")
                    if value == "9780306406157 trailing words"
                    else (),
                )
