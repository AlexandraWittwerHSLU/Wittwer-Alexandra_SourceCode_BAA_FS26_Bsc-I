import re
import logging
import time

import pandas as pd
from pathlib import Path
import os
from pypdf import PdfReader, PdfWriter

# Docling Imports
from docling.document_converter import DocumentConverter, PdfFormatOption
from docling.datamodel.pipeline_options import PdfPipelineOptions
from docling.datamodel.base_models import InputFormat


class UBSDataExtractor:
    def __init__(self):
        self.logger = logging.getLogger("DataExtractor")

        self.isin_pattern = re.compile(r'\b[A-Z]{2}[A-Z0-9]{10}\b')
        self.ter_row_pattern = re.compile(r'(.+?)\s+(\d{1,2}[.,]\d{2})\s*%')
        self.duration_pattern = re.compile(r'(?:Duration|Laufzeit|Modified Duration)[:\s]+([-+]?\d{1,2}[.,]\d{2})',
                                           re.IGNORECASE)
        self.yield_pattern = re.compile(r'(?:Yield to Maturity|Rendite bis Verfall|YTM)[:\s]+(\d{1,2}[.,]\d{2})\s*%',
                                        re.IGNORECASE)
        self.date_regex = re.compile(
            r"(\d{1,2}\.?\s+(Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember|January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{4})",
            re.IGNORECASE)
        self.umbrella_name = ""

        self.months_map = {
            "januar": "01", "january": "01",
            "februar": "02", "february": "02",
            "märz": "03", "march": "03",
            "april": "04",
            "mai": "05", "may": "05",
            "juni": "06", "june": "06",
            "juli": "07", "july": "07",
            "august": "08",
            "september": "09",
            "oktober": "10", "october": "10",
            "november": "11",
            "dezember": "12", "december": "12"
        }

        pipeline_options = PdfPipelineOptions()
        pipeline_options.do_ocr = False
        pipeline_options.do_table_structure = True

        self.converter = DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options)
            }
        )

    def identify_document_type(self, pdf_path: Path) -> str:
        """
        Prüft die erste Seite auf Schlüsselwörter, um den Typ zu bestimmen.
        """
        reader = PdfReader(pdf_path)
        first_page_text = reader.pages[0].extract_text().upper()

        if "FACTSHEET" in first_page_text or "MARKETINGANZEIGE" in first_page_text:
            return "FACTSHEET"
        elif "JAHRESBERICHT" in first_page_text or "ANNUAL REPORT" in first_page_text:
            return "ANNUAL_REPORT"
        else:
            return "ANNUAL_REPORT"

    def extract_factsheet_data(self, doc, pdf_name):
        self.logger.info(f"--- Deep-Scan Extraktion: {pdf_name} ---")
        data = {
            "Fondsname": "N/A",
            "ISIN": "N/A",
            "Stichtag": "N/A",
            "Duration": "N/A",
            "Yield to Maturity": "N/A"
        }

        found_dates = []

        for element, _ in doc.iterate_items():
            if not hasattr(element, "text") or not element.text:
                continue

            text = element.text.strip()
            text_upper = text.upper()

            date_match = self.date_regex.search(text)
            if date_match:
                raw_date = date_match.group(1)
                temp_numeric = self._format_date_to_numeric(raw_date)

                if "FACTSHEET" in text_upper:
                    data["Stichtag"] = temp_numeric
                    self.logger.info(f"Stichtag im Factsheet-Block gefunden: {temp_numeric}")
                else:
                    found_dates.append(temp_numeric)

            if "CLASS:" in text_upper and data["Fondsname"] == "N/A":
                name_parts = text.split(":", 1)
                if len(name_parts) > 1:
                    data["Fondsname"] = name_parts[1].strip()

            # ISIN
            if data["ISIN"] == "N/A":
                isin_match = self.isin_pattern.search(text)
                if isin_match:
                    data["ISIN"] = isin_match.group(0)

        if not data["Stichtag"] and found_dates:
            data["Stichtag"] = found_dates[0]
            self.logger.info(f"Nutze erstes gefundenes Text-Datum: {data['Stichtag']}")

        if not data["Stichtag"]:
            file_date_match = re.search(r'\[(\d{1,2}[._]\d{1,2}[._]\d{4})\]', pdf_name)
            if file_date_match:
                raw_file_date = file_date_match.group(1).replace('_', '.')
                data["Stichtag"] = self._format_date_to_numeric(raw_file_date)
                self.logger.info(f"Fallback: Datum aus Dateiname genutzt: {data['Stichtag']}")

        return pd.DataFrame([data])

    def merge_extractions(self, isindf, terdf):
        if isindf.empty:
            return isindf

        def create_fuzzy_key(text):
            if not text: return ""
            t = str(text).upper()
            for word in ["KLASSE", "SHARECLASS", "CLASS", "ANTEILSKLASSE", "UBS", "(CH)", "EQUITY", "FUND"]:
                t = t.replace(word, "")
            return re.sub(r'[^A-Z0-9]', '', t)

        isindf["join_key"] = (isindf["FundName"] + isindf["ShareClass Name"]).apply(create_fuzzy_key)
        terdf["join_key"] = terdf["Full_Description"].apply(create_fuzzy_key)
        isindf["sc_only_key"] = isindf["ShareClass Name"].apply(create_fuzzy_key)

        merged_df = pd.merge(
            isindf,
            terdf[["join_key", "TER[%]", "TER_Confidence"]],
            on="join_key",
            how="left"
        )

        nan_mask = merged_df["TER[%]"].isna()
        if nan_mask.any() and not terdf.empty:
            backup_map = terdf.set_index("join_key")["TER[%]"].to_dict()
            merged_df.loc[nan_mask, "TER[%]"] = merged_df.loc[nan_mask, "sc_only_key"].map(backup_map)

        merged_df["Final_Confidence"] = merged_df[["Confidence", "TER_Confidence"]].mean(axis=1).fillna(
            merged_df["Confidence"])

        return merged_df.drop(columns=["join_key", "sc_only_key", "TER_Confidence"])

    def extract_from_text_stream(self, doc, page_groups):
        extracted_data = []
        current_fund_name = "STAMMDATEN_UNBEKANNT"
        seen_isins = set()

        footnote_keywords = [
            "EHEMALS", "LIQUIDIERT AM", "SIEHE ERLÄUTERUNGEN", "FUSSNOTEN",
            "FORMERLY", "LIQUIDATED ON", "SEE NOTES", "FOOTNOTES", "WAS NOMINATED"
        ]
        header_keywords = [
            "ANLAGEKATEGORIE", "SEITE", "ASSET CLASS", "PAGE", "SHARE CLASS", "ISIN", "CURRENCY"
        ]

        rel_isin_indices = [i + 1 for i, p in enumerate(page_groups['all_pages']) if p in page_groups['isin_pages']]

        for element, _ in doc.iterate_items():
            confidence = getattr(element, "confidence", 1.0)
            page_no = element.prov[0].page_no if element.prov else None
            if page_no not in rel_isin_indices:
                continue

            if hasattr(element, "text") and element.text:
                text = element.text.strip()
                text_upper = text.upper()

                if any(key in text_upper for key in footnote_keywords) or re.match(r'^\d+\s+[a-z]', text):
                    continue

                is_potential_fund = (
                        not self.isin_pattern.search(text) and
                        10 < len(text) < 130 and
                        not any(hk in text_upper for hk in header_keywords)
                )

                if is_potential_fund:
                    clean_name = re.sub(r'\s+\d+$', '', text)
                    clean_name = re.sub(r'^[–—\-]\s*', '', clean_name)

                    if len(clean_name) > 5:
                        current_fund_name = clean_name

                found_isins = self.isin_pattern.findall(text)
                if found_isins and "TOTAL EXPENSE RATIO" not in text_upper:
                    last_pos = 0
                    for isin in found_isins:
                        if isin not in seen_isins:
                            current_pos = text.find(isin, last_pos)
                            raw_segment = text[last_pos:current_pos].strip()

                            lines = [l.strip() for l in raw_segment.split('\n') if l.strip()]
                            if lines:
                                sc_candidate = lines[-1]
                                sc_candidate = re.sub(r'\s+\d+$', '', sc_candidate)
                                shareclass_clean = sc_candidate
                            else:
                                shareclass_clean = ""

                            extracted_data.append({
                                "FDUmbrella": self.umbrella_name,
                                "FundName": current_fund_name,
                                "ShareClass Name": shareclass_clean,
                                "ISIN": isin,
                                "Confidence": confidence
                            })
                            if confidence < 0.8:
                                self.logger.warning(f"Niedrige Confidence ({confidence:.2f}) bei ISIN {isin}")

                            seen_isins.add(isin)
                            last_pos = current_pos + len(isin)

        return pd.DataFrame(extracted_data)

    def extract_ter_data(self, doc, page_groups):
        ter_data = []
        rel_ter_indices = [
            i + 1 for i, p in enumerate(page_groups['all_pages'])
            if p in page_groups['ter_pages']
        ]

        for table in doc.tables:
            table_confidence = getattr(table, "confidence", 1.0)
            page_no = table.prov[0].page_no if table.prov else None
            if page_no not in rel_ter_indices:
                continue

            try:
                df_table = table.export_to_dataframe(doc)

                table_content = df_table.to_string().upper()
                if "TURNOVER" in table_content or "PTR" in table_content:
                    if "EXPENSE" not in table_content:
                        continue

                for _, row in df_table.iterrows():
                    raw_name = str(row.iloc[0]).strip()
                    row_str = " ".join(row.astype(str).values)

                    match = re.search(r'(\d{1,2}[.,]\d{2})\s*%', row_str)
                    if not match:
                        continue

                    val = float(match.group(1).replace(',', '.'))

                    if val > 10.0:
                        continue

                    if " - " in raw_name:
                        parts = re.split(r'\s+-\s+', raw_name)
                    else:
                        parts = [raw_name]

                    for part in parts:
                        clean_name = part.strip()
                        clean_name = re.sub(r'\)\s+\d+\s+', ') ', clean_name)
                        clean_name = re.sub(r'\s+\d+$', '', clean_name)
                        clean_name = re.sub(r'\s+', ' ', clean_name)

                        if len(clean_name) > 5:
                            ter_data.append({
                                "FDUmbrella": self.umbrella_name,
                                "Full_Description": clean_name,
                                "TER[%]": val,
                                "TER_Confidence": table_confidence
                            })

            except Exception as e:
                print(f"Fehler in Tabelle Seite {page_no}: {e}")

        return pd.DataFrame(ter_data).drop_duplicates()

    def extract_ter_from_text(self, doc, page_groups):
        ter_data = []
        list_ter_pattern = re.compile(r'(?:Klasse|Class)\s+([^:]+):\s*(\d{1,2}[.,]\d{2})\s*%', re.IGNORECASE)
        wildcard_pattern = re.compile(r'([A-Za-z0-9\-\s\(\)\/]+?)\s*[:\-\.]*\s*(\d{1,2}[.,]\d{2})\s*%')

        rel_ter_indices = [i + 1 for i, p in enumerate(page_groups['all_pages']) if p in page_groups['ter_pages']]

        for element, _ in doc.iterate_items():
            page_no = element.prov[0].page_no if element.prov else None
            if page_no not in rel_ter_indices:
                continue

            if hasattr(element, "text") and element.text:
                text_block = element.text.strip()
                list_matches = list(list_ter_pattern.finditer(text_block))

                if list_matches:
                    for m in list_matches:
                        share_class = m.group(1).strip()
                        val = float(m.group(2).replace(',', '.'))

                        ter_data.append({
                            "FDUmbrella": self.umbrella_name,
                            "Full_Description": share_class,
                            "TER[%]": val,
                            "TER_Confidence": getattr(element, "confidence", 1.0)
                        })
                else:
                    matches = wildcard_pattern.findall(text_block)
                    for name_part, val_part in matches:
                        clean_name = name_part.strip()

                        if len(clean_name) < 2 or "SEITE" in clean_name.upper():
                            continue

                        clean_name = re.sub(r'^(Klasse|Share Class|Class|Anteilsklasse)\s+', '', clean_name,
                                            flags=re.IGNORECASE)

                        ter_data.append({
                            "FDUmbrella": self.umbrella_name,
                            "Full_Description": clean_name,
                            "TER[%]": float(val_part.replace(',', '.')),
                            "TER_Confidence": getattr(element, "confidence", 0.5)
                        })

        df_res = pd.DataFrame(ter_data).drop_duplicates()
        self.logger.info(f"Text-Extraktion abgeschlossen: {len(df_res)} Treffer gefunden.")
        return df_res

    def extract_umbrella_name(self, doc):
        blacklist = [
            "Jahresbericht", "Halbjahresbericht", "geprüft", "ungeprüft",
            "Investmentgesellschaft", "Rechts", "R.C.S.", "Luxemburg",
            "Aufstellung des Wertpapierbestands", "Bericht des Verwaltungsrates",
            "Annual report", "Semi-annual report", "audited", "unaudited",
            "Investment Company", "Law", "Luxembourg", "Statement of Investments", "formerly"
        ]

        for element, _ in doc.iterate_items():
            if element.prov and element.prov[0].page_no > 1:
                break

            if hasattr(element, "text") and element.text:
                text = element.text.strip()
                text_upper = text.upper()

                if len(text) < 5 or len(text) > 150:
                    continue

                if any(word.upper() in text_upper for word in blacklist):
                    continue

                clean_name = re.split(r'[–—\-]', text)[0].strip()

                self.umbrella_name = clean_name

    def _format_date_to_numeric(self, date_str: str) -> str:
        if not date_str:
            return ""

        clean_str = date_str.replace(".", "").lower().strip()
        parts = clean_str.split()

        if len(parts) >= 3:
            day = parts[0].zfill(2)
            month_name = parts[1]
            year = parts[2]
            month = self.months_map.get(month_name, "00")
            return f"{year}{month}{day}"
        return ""

    def extract_data_date(self, doc) -> str:
        for element, _ in doc.iterate_items():
            if hasattr(element, "text") and element.text:
                match = self.date_regex.search(element.text)
                if match:
                    raw_date = match.group(1)
                    return self._format_date_to_numeric(raw_date)
        return ""

    def filter_relevant_pages(self, input_path: Path, output_path: Path) -> dict:
        reader = PdfReader(input_path)
        writer = PdfWriter()

        isin_indices = []
        ter_indices = []

        collecting_isin_block = False

        for i, page in enumerate(reader.pages):
            text = (page.extract_text() or "")
            text_upper = text.upper()
            page_no = i + 1

            if "ANLAGEKATEGORIE UND ISIN" in text_upper or "ASSET CLASS AND ISIN" in text_upper:
                collecting_isin_block = True

            if ("MANAGEMENT UND VERWALTUNG" in text_upper or "MANAGEMENT AND ADMINISTRATION" in text_upper
                    or "ORGANISATION" in text_upper):
                collecting_isin_block = False

            if collecting_isin_block or "ANLAGEKATEGORIE" in text_upper:
                if self.isin_pattern.search(text):
                    if "AUFSTELLUNG DES WERTPAPIERBESTANDS" not in text_upper and "STATEMENT OF INVESTMENTS" not in text_upper:
                        if page_no not in isin_indices:
                            isin_indices.append(page_no)

            if "TOTAL EXPENSE RATIO" in text_upper and re.search(r'\d[.,]\d{2}%', text, re.MULTILINE):
                if page_no not in ter_indices:
                    ter_indices.append(page_no)

        all_indices = sorted(list(set(isin_indices + ter_indices)))

        if 1 not in all_indices:
            all_indices = [1] + all_indices

        for idx in all_indices:
            writer.add_page(reader.pages[idx - 1])

        with open(output_path, "wb") as f:
            writer.write(f)

        self.logger.info(f"Gefilterte Seiten (ISIN/TER): {all_indices}")

        return {
            "isin_pages": isin_indices,
            "ter_pages": ter_indices,
            "all_pages": all_indices
        }

    def run_annual_report_process(self, input_file_path, filtered_pdf):
        """Der ursprüngliche TER-Prozess."""
        page_groups = self.filter_relevant_pages(input_file_path, filtered_pdf)

        self.logger.info(f"Prozessierung für {input_file_path.name}:")
        self.logger.info(f" -> ISIN-Seiten identifiziert: {page_groups['isin_pages']}")
        self.logger.info(f" -> TER-Seiten identifiziert: {page_groups['ter_pages']}")
        self.logger.info(f" -> Gesamte gefilterte Seitenanzahl: {len(page_groups['all_pages'])}")

        result = self.converter.convert(filtered_pdf)

        self.extract_umbrella_name(result.document)
        isindf = self.extract_from_text_stream(result.document, page_groups)

        terdf_table = self.extract_ter_data(result.document, page_groups)
        terdf_text = self.extract_ter_from_text(result.document, page_groups)
        terdf = pd.concat([terdf_table, terdf_text]).drop_duplicates(subset=["Full_Description"])

        final_df = self.merge_extractions(isindf, terdf)
        final_df["ReportDate"] = self.extract_data_date(result.document)
        return final_df

    def run(self, input_file_path: Path):
        pdf_name = input_file_path.name
        doc_type = self.identify_document_type(input_file_path)
        abs_input_path = input_file_path.resolve()

        project_temp_dir = Path(__file__).parent / "temp_work"
        project_temp_dir.mkdir(exist_ok=True)

        temp_pdf_path = project_temp_dir / f"filter_{abs_input_path.stem}_{int(time.time())}.pdf"

        try:
            if doc_type == "FACTSHEET":
                result = self.converter.convert(abs_input_path)
                final_df = self.extract_factsheet_data(result.document, pdf_name)
            else:
                final_df = self.run_annual_report_process(abs_input_path, temp_pdf_path)

            if final_df is None or final_df.empty:
                self.logger.warning(
                    f"WARNUNG: Keine Daten oder Informationen in {pdf_name} gefunden! Das Excel wird leer sein.")
            else:
                self.logger.info(f"Erfolgreich {len(final_df)} Datensätze für {pdf_name} extrahiert.")

                # Export-Logik (Speichert erst lokal im Projekt)
            export_name = pdf_name.replace(".pdf", f"_{doc_type}_Extraktion.xlsx")
            local_excel_output = project_temp_dir / export_name

            final_df["SourceFile"] = pdf_name
            final_df.to_excel(local_excel_output, index=False)

            return local_excel_output

        finally:
            if temp_pdf_path.exists():
                try:
                    temp_pdf_path.unlink()
                    self.logger.info(f"Temporäre Arbeitsdatei gelöscht: {temp_pdf_path.name}")
                except Exception as e:
                    self.logger.error(f"Fehler beim Löschen der tmp Datei: {e}")

