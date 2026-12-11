from __future__ import annotations

import re
import unittest
from pathlib import Path

from standardsforge.acquisition import (
    DOCUMENT_CLASSES,
    MIL_DTL,
    MIL_PRF,
    MIL_STD,
    _parse_current_components,
    _parse_search_rows,
    _select_specification_components,
    document_class_for_catalog,
    resolve_document_class,
)
from standardsforge.errors import StandardsForgeError

FIXTURES = Path(__file__).parent / "fixtures" / "dla_revision_history"


def _fixture(document_id: str) -> str:
    return (FIXTURES / (re.sub(r"[^A-Za-z0-9]+", "_", document_id).strip("_") + ".html")).read_text(encoding="utf-8")


def _picked(document_id: str) -> list[str]:
    document_class = resolve_document_class(document_id.split("-", 2)[0] + "-" + document_id.split("-", 2)[1])
    components = _parse_current_components(_fixture(document_id), "12345", document_class, document_id)
    return [component["description"] for component in components]


class DocumentClassTests(unittest.TestCase):
    def test_mil_std_identity_is_unchanged(self) -> None:
        # Published library digests and the real-document suites pin these exact strings.
        self.assertEqual("dla-active-mil-std-current", MIL_STD.catalog_id)
        self.assertEqual("MIL-STD-", MIL_STD.search_prefix)
        self.assertEqual(
            "Active MIL-STD records; current public components are leading notices plus the first substantive revision or incorporated change.",
            MIL_STD.scope,
        )

    def test_classes_resolve_by_key_and_catalog(self) -> None:
        self.assertEqual(["MIL-DTL", "MIL-PRF", "MIL-STD"], sorted(DOCUMENT_CLASSES))
        self.assertIs(MIL_PRF, resolve_document_class("mil-prf"))
        self.assertIs(MIL_DTL, document_class_for_catalog("dla-active-mil-dtl-current"))
        self.assertIsNone(document_class_for_catalog("dla-active-mil-hdbk-current"))
        with self.assertRaises(StandardsForgeError) as caught:
            resolve_document_class("MIL-HDBK")
        self.assertEqual("unsupported_document_class", caught.exception.code)

    def test_search_rows_keep_only_the_requested_class(self) -> None:
        row = (
            '<tr><td><a href="qsDocDetails.aspx?ident_number={ident}">x</a></td><td>{doc}</td><td>Active</td>'
            "<td>5960</td><td>20-NOV-2025</td><td>Title</td></tr>"
        )
        page = (
            '<table id="GV">'
            + row.format(ident="150", doc="MIL-PRF-1/299H(1) NOT 1")
            + row.format(ident="2070", doc="MIL-DTL-246B(I5) NOT 2")
            + row.format(ident="35520", doc="MIL-STD-129R(4)")
            + "</table>"
        )
        self.assertEqual(["MIL-PRF-1/299H(1) NOT 1"], [item["document_id"] for item in _parse_search_rows(page, "MIL-PRF-")])
        self.assertEqual(["MIL-STD-129R(4)"], [item["document_id"] for item in _parse_search_rows(page)])


class MilStdSelectionTests(unittest.TestCase):
    def test_incorporated_change_stands_alone(self) -> None:
        self.assertEqual(["Revision R Change 4 (all previous changes incorporated)"], _picked("MIL-STD-129R(4)"))


class SpecificationSelectionTests(unittest.TestCase):
    """Real DLA revision histories (tables saved 2026-12-10), one per rule."""

    def test_incorporated_amendment_is_complete_and_keeps_the_named_notice(self) -> None:
        # Notice 1 predates the 2025 reprint, so it sits below it; the identifier still names it.
        self.assertEqual(
            ["Revision H Amendment 1 (amendment incorporated)", "Revision H Notice 1 - Validation"],
            _picked("MIL-PRF-1/299H(1) NOT 1"),
        )

    def test_page_change_amendment_keeps_its_base_revision(self) -> None:
        self.assertEqual(
            ["Revision G Notice 1 - Validation", "Revision G Amendment 1", "Revision G"],
            _picked("MIL-PRF-8516G(1) NOT 1"),
        )

    def test_page_change_amendments_stack_down_to_the_base(self) -> None:
        self.assertEqual(
            [
                "Revision B Notice 3 - Validation",
                "Revision B Notice 2 - Validation",
                "Revision B Notice 1 - Validation",
                "Revision B Amendment 2",
                "Revision B Amendment 1",
                "Revision B",
            ],
            _picked("MIL-PRF-85336B(2) NOT 3"),
        )

    def test_page_change_stops_at_an_incorporated_reprint(self) -> None:
        self.assertEqual(
            [
                "Revision G Amendment 2",
                "Revision G Notice 1 - Validation",
                "Revision G Amendment 1 (amendment incorporated)",
            ],
            _picked("MIL-PRF-50084G(2) NOT 1"),
        )

    def test_interim_amendments_are_page_changes(self) -> None:
        picked = _picked("MIL-DTL-246B(I5) NOT 2")
        self.assertEqual("Revision B", picked[-1])
        self.assertEqual(
            ["Revision B Interim Amendment 5", "Revision B Interim Amendment 4", "Revision B Interim Amendment 3", "Revision B Interim Amendment 2"],
            [item for item in picked if "Amendment" in item],
        )

    def test_unlettered_base_document_is_a_revision(self) -> None:
        self.assertEqual(
            ["Notice - Administrative", "Amendment 2", "Amendment 1", "Base Document"],
            _picked("MIL-PRF-89038(2) NOT 1"),
        )

    def test_named_supplement_is_kept_beside_the_document(self) -> None:
        self.assertEqual(["Revision L Supplement 1", "Revision L"], _picked("MIL-PRF-14409L SUP 1"))
        self.assertEqual(
            ["Revision E Amendment 3 (all previous amendments incorporated)", "Revision E Supplement 1A"],
            _picked("MIL-PRF-22E(3) SUP 1A"),
        )
        self.assertEqual(
            ["Notice 2 - Validation", "Notice 1 - Validation", "Amendment 1", "Supplement 1", "Base Document"],
            _picked("MIL-PRF-32052(1) SUP 1 NOT 2"),
        )

    def test_cancellation_and_reinstatement_notices_stay_with_the_revision(self) -> None:
        self.assertEqual(
            [
                "Revision D Notice 4 - Validation",
                "Revision D Notice 3 - Validation",
                "Revision D Notice 2 - Reinstatement",
                "Revision D Notice 1 - Cancellation",
                "Revision D",
            ],
            _picked("MIL-PRF-4541D NOT 4"),
        )

    def test_incorporated_slash_sheet_amendment_under_notices(self) -> None:
        self.assertEqual(
            [
                "Notice 4 - Validation",
                "Notice 3 - Validation",
                "Notice 2 - Validation",
                "Amendment 5 (all previous amendments incorporated)",
                "Notice 1 - Validation",
            ],
            _picked("MIL-DTL-17/223(5) NOT 4"),
        )

    def test_a_record_dla_lists_only_notices_for_keeps_its_current_revisions_notices(self) -> None:
        # MIL-DTL-23370H NOT 1, DLA 9 Dec 2026: an administrative notice for every revision and no document row.
        history = [{"description": f"Revision {letter} Notice 1 - Administrative"} for letter in "HGFEDCBA"]
        history.append({"description": "Notice 1 - Administrative"})
        picked = _select_specification_components(history, "MIL-DTL-23370H NOT 1")
        self.assertEqual(["Revision H Notice 1 - Administrative"], [row["description"] for row in picked])
        unlettered = [{"description": "Notice 1 - Administrative"}]
        self.assertEqual(unlettered, _select_specification_components(unlettered, "MIL-DTL-23230 NOT 1"))
        self.assertEqual([], _select_specification_components([], "MIL-DTL-32119"))

    def test_every_selected_component_has_a_download_path_and_status(self) -> None:
        components = _parse_current_components(_fixture("MIL-PRF-8516G(1) NOT 1"), "7006", MIL_PRF, "MIL-PRF-8516G(1) NOT 1")
        for component in components:
            self.assertTrue(component["local_path"].startswith("7006/"))
            self.assertIn(component["acquisition_status"], {"pending", "restricted_distribution", "not_publicly_exposed"})


if __name__ == "__main__":
    unittest.main()
