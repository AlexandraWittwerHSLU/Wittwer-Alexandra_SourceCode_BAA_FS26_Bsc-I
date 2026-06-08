import unittest
from unittest import TestCase
from unittest.mock import MagicMock, patch
from pathlib import Path
import re
import pandas as pd
from extractor import UBSDataExtractor


class TestUBSDataExtractor(unittest.TestCase):
    def setUp(self):
        self.extractor = UBSDataExtractor()

    # ==========================================
    # 1. TESTS FÜR FORMATIERUNGEN & REGEX-MUSTER
    # ==========================================

    def test_format_date_to_numeric(self):
        """Prüft die korrekte Normalisierung verschiedener Datumsformate in das Zielformat YYYYMMDD."""
        test_cases = {
            "12. Januar 2024": "20240112",
            "31 December 2023": "20231231",
            "01. Mai 2022": "20220501",
            "5. März 2025": "20250305",
            "  10.  August   2026  ": "20260810",
            "": ""
        }
        for raw, expected in test_cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(self.extractor._format_date_to_numeric(raw), expected)

    def test_isin_pattern(self):
        """Validiert die korrekte Erkennung valider ISINs sowie das Ignorieren von Falschformaten."""
        valid_text = "Der Fonds mit der ISIN CH0002791702 und LU1234567890 hat eine gute Performance."
        matches = self.extractor.isin_pattern.findall(valid_text)
        self.assertEqual(len(matches), 2)
        self.assertEqual(matches[0], "CH0002791702")
        self.assertEqual(matches[1], "LU1234567890")

        invalid_text = "Keine valide ISIN: CH00027917, DE1234567890123, oder 12CH34567890."
        invalid_matches = self.extractor.isin_pattern.findall(invalid_text)
        self.assertEqual(len(invalid_matches), 0)

    def test_ter_regex(self):
        """Prüft, ob TER-Werte als Prozentwertzeilen fehlerfrei gematcht und isoliert werden."""
        sample_row = "UBS (CH) Equity Fund - Swiss High Dividend (CHF) P 1,50 %"
        match = self.extractor.ter_row_pattern.search(sample_row)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(2).replace(',', '.'), "1.50")

        # Test mit Punkt statt Komma
        sample_row_dot = "UBS Share Class Ext 0.85%"
        match_dot = self.extractor.ter_row_pattern.search(sample_row_dot)
        self.assertIsNotNone(match_dot)
        self.assertEqual(match_dot.group(2), "0.85")

    def test_duration_and_yield_patterns(self):
        """Validiert die RegEx-Erkennung von Kennzahlen wie Duration und Yield (Rendite bis Verfall)."""
        text_dur = "Modified Duration: 4,52 Jahre oder Laufzeit: 5.10"
        dur_matches = self.extractor.duration_pattern.findall(text_dur)
        self.assertEqual(dur_matches, ["4,52", "5.10"])

        text_yield = "Rendite bis Verfall: 2,75 % sowie Yield to Maturity 3.40%"
        yield_matches = self.extractor.yield_pattern.findall(text_yield)
        self.assertEqual(yield_matches, ["2,75", "3.40"])

    # ==========================================
    # 2. MOCK-BASIERTE UNIT-TESTS (LOGIK-PRÜFUNG)
    # ==========================================

    @patch('ubs_extractor.PdfReader')
    def test_identify_document_type(self, mock_pdf_reader):
        """Prüft die Erkennungslogik für Dokumententypen anhand von Text-Schlüsselwörtern."""
        # Fall 1: Factsheet Erkennung
        mock_page_factsheet = MagicMock()
        mock_page_factsheet.extract_text.return_value = "Dies ist eine MARKETINGANZEIGE für das UBS Factsheet 2026."

        # Fall 2: Annual Report Erkennung
        mock_page_report = MagicMock()
        mock_page_report.extract_text.return_value = "JAHRESBERICHT / ANNUAL REPORT FÜR DAS GESCHÄFTSJAHR"

        # Ausführung Factsheet-Test
        mock_pdf_reader.return_value.pages = [mock_page_factsheet]
        self.assertEqual(self.extractor.identify_document_type(Path("dummy.pdf")), "FACTSHEET")

        # Ausführung Report-Test
        mock_pdf_reader.return_value.pages = [mock_page_report]
        self.assertEqual(self.extractor.identify_document_type(Path("dummy.pdf")), "ANNUAL_REPORT")

    def test_merge_extractions_fuzzy(self):
        """Prüft das Zusammenführen von Stammdaten (ISIN) und TER-Tabellen über Fuzzy-Matching-Keys."""
        isindf = pd.DataFrame([
            {"FDUmbrella": "UBS (CH)", "FundName": "Equity Fund", "ShareClass Name": "Klasse P", "ISIN": "CH01",
             "Confidence": 1.0},
            {"FDUmbrella": "UBS (CH)", "FundName": "Bond Fund", "ShareClass Name": "Class I-X", "ISIN": "CH02",
             "Confidence": 0.9}
        ])
        terdf = pd.DataFrame([
            {"FDUmbrella": "UBS (CH)", "Full_Description": "UBS (CH) Equity Fund Klasse P", "TER_Value": 1.50,
             "TER_Confidence": 1.0},
            {"FDUmbrella": "UBS (CH)", "Full_Description": "I-X", "TER_Value": 0.45, "TER_Confidence": 0.8}
            # Backup-Zuweisung über Shareclass-Only
        ])

        merged = self.extractor.merge_extractions(isindf, terdf)

        self.assertEqual(len(merged), 2)
        # Erstes Asset exakt gematcht
        self.assertEqual(merged.loc[merged["ISIN"] == "CH01", "TER_Value"].values[0], 1.50)
        # Zweites Asset über ShareClass-Fallback gematcht
        self.assertEqual(merged.loc[merged["ISIN"] == "CH02", "TER_Value"].values[0], 0.45)
        self.assertIn("Final_Confidence", merged.columns)

    def test_extract_factsheet_data_structure(self):
        """Simuliert Docling-Dokumentenstrukturen und prüft die Factsheet-Extraktionslogik."""
        # Mocking der verschachtelten Docling-Elemente, die über iterate_items() laufen
        mock_element_1 = MagicMock()
        mock_element_1.text = "UBS Factsheet - Stichtag 31. März 2026"

        mock_element_2 = MagicMock()
        mock_element_2.text = "Class: UBS (CH) Equity - Swiss High Dividend P"

        mock_element_3 = MagicMock()
        mock_element_3.text = "Die ISIN lautet CH0002791702."

        mock_doc = MagicMock()
        mock_doc.iterate_items.return_value = [(mock_element_1, None), (mock_element_2, None), (mock_element_3, None)]

        df_result = self.extractor.extract_factsheet_data(mock_doc, "test_file.pdf")

        self.assertIsInstance(df_result, pd.DataFrame)
        self.assertEqual(df_result.iloc[0]["ISIN"], "CH0002791702")
        self.assertEqual(df_result.iloc[0]["Stichtag"], "20260331")
        self.assertEqual(df_result.iloc[0]["Fondsname"], "UBS (CH) Equity - Swiss High Dividend P")

    # ==========================================
    # 3. INTEGRATIONSTESTS (END-TO-END WORKFLOW)
    # ==========================================

    @patch('ubs_extractor.DocumentConverter')
    @patch('ubs_extractor.UBSDataExtractor.identify_document_type')
    @patch('ubs_extractor.UBSDataExtractor.run_annual_report_process')
    def test_full_run_workflow_annual_report(self, mock_report_process, mock_ident_type, mock_converter):
        """Testet die vollständige `run`-Pipeline für einen Annual Report von der Erkennung bis zum Excel-Export."""
        # Setup der Mocks
        mock_ident_type.return_value = "ANNUAL_REPORT"

        dummy_output_df = pd.DataFrame([{"FDUmbrella": "Test", "ISIN": "CH123", "TER_Value": 1.2}])
        mock_report_process.return_value = dummy_output_df

        input_path = Path("test_annual_report.pdf")

        # Patching von pandas to_excel, um keine echten Dateien im Filesystem zu erzwingen
        with patch.object(pd.DataFrame, 'to_excel') as mock_to_excel:
            returned_excel_path = self.extractor.run(input_path)

            # Überprüfen, ob temporäre Pfade korrekt generiert und verwendet wurden
            self.assertIn("temp_work", str(returned_excel_path))
            self.assertTrue(returned_excel_path.name.endswith("_ANNUAL_REPORT_Extraktion.xlsx"))
            mock_to_excel.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class TestUBSDataExtractor(TestCase):
    pass
