import sys
import tkinter as tk
from tkinter import filedialog, messagebox
import threading
import logging
from pathlib import Path
import time

import pandas as pd

from extractor import UBSDataExtractor  # Sicherstellen, dass diese Datei im selben Ordner liegt
import shutil

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)


class TextHandler(logging.Handler):
    def __init__(self, text_widget):
        super().__init__()
        self.text_widget = text_widget

        # HIER KORRIGIERT: 'foreground' statt 'fg' für Text-Tags verwenden!
        self.text_widget.tag_config("info", foreground="#2b2b2b")  # Dunkelgrau für Standard
        self.text_widget.tag_config("success", foreground="#28a745")  # Grün für Erfolge
        self.text_widget.tag_config("warning", foreground="#fd7e14")  # Orange für Warnungen
        self.text_widget.tag_config("error", foreground="#dc3545")  # Rot für kritische Fehler

    def emit(self, record):
        msg = self.format(record)

        def append():
            self.text_widget.config(state='normal')

            msg_upper = msg.upper()
            if "FEHLER" in msg_upper or "ERROR" in msg_upper or "❌" in msg:
                tag = "error"
            elif "WARNUNG" in msg_upper or "WARNING" in msg_upper or "⚠️" in msg:
                tag = "warning"
            elif "ERFOLG" in msg_upper or "✅" in msg:
                tag = "success"
            else:
                tag = "info"

            self.text_widget.insert(tk.END, msg + "\n", tag)
            self.text_widget.see(tk.END)
            self.text_widget.config(state='disabled')

        self.text_widget.after(0, append)


class UBSDataExtractorGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("PDF Data Extractor")
        self.root.geometry("850x700")

        self.extractor = UBSDataExtractor()
        self.is_watching = False
        self.watch_path = Path.home() / "Downloads"
        self.processed_files = set()

        self._setup_ui()
        self._setup_logging()

    def _setup_ui(self):
        # Status Bar (Unten)
        self.status_var = tk.StringVar(value="Bereit")
        self.status_bar = tk.Label(self.root, textvariable=self.status_var, bd=1, relief=tk.SUNKEN, anchor=tk.W,
                                   bg="#f0f0f0")
        self.status_bar.pack(side=tk.BOTTOM, fill=tk.X)

        # Modus Auswahl
        mode_frame = tk.LabelFrame(self.root, text="Betriebsmodus", padx=10, pady=10)
        mode_frame.pack(fill="x", padx=20, pady=5)

        self.mode_var = tk.StringVar(value="manual")
        tk.Radiobutton(mode_frame, text="Manueller Modus (Einzelauswahl)", variable=self.mode_var,
                       value="manual", command=self.toggle_mode).pack(anchor="w")
        tk.Radiobutton(mode_frame, text="Watchfolder Modus (Automatischer Scan)", variable=self.mode_var,
                       value="watch", command=self.toggle_mode).pack(anchor="w")

        path_frame = tk.Frame(self.root)
        path_frame.pack(fill="x", padx=20, pady=5)
        self.lbl_path = tk.Label(path_frame, text=f"Ordner: {self.watch_path}", font=("Arial", 9, "italic"))
        self.lbl_path.pack(side="left")

        tk.Button(path_frame, text="Ordner ändern", command=self.change_folder, width=15).pack(side="right")
        btn_frame = tk.Frame(self.root)
        btn_frame.pack(pady=10)

        self.btn_action = tk.Button(btn_frame, text="Start", command=self.handle_action,
                                    bg="#28a745", fg="white", font=("Arial", 10, "bold"), width=25)
        self.btn_action.pack(side="left", padx=5)

        self.btn_stop = tk.Button(btn_frame, text="Stopp / Reset", command=self.stop_all,
                                  bg="#dc3545", fg="white", font=("Arial", 10, "bold"), state="disabled", width=15)
        self.btn_stop.pack(side="left", padx=5)

        tk.Label(self.root, text="Aktivitäts-Log:").pack(anchor="w", padx=20)
        self.log_area = tk.Text(self.root, height=20, width=100, state='disabled', font=("Consolas", 9))
        self.log_area.pack(pady=5, padx=20)

    def _setup_logging(self):
        self.logger = logging.getLogger("DataExtractor")
        self.logger.setLevel(logging.INFO)
        if self.logger.hasHandlers():
            self.logger.handlers.clear()
        handler = TextHandler(self.log_area)
        handler.setFormatter(logging.Formatter('%(asctime)s - %(message)s', '%H:%M:%S'))
        self.logger.addHandler(handler)

    def toggle_mode(self):
        self.stop_all()
        if self.mode_var.get() == "manual":
            self.btn_action.config(text="PDF(s) wählen & starten", bg="#28a745")
        else:
            self.btn_action.config(text="Watchfolder aktivieren", bg="#007bff")

    def change_folder(self):
        new_path = filedialog.askdirectory()
        if new_path:
            self.watch_path = Path(new_path)
            self.lbl_path.config(text=f"Ordner: {self.watch_path}")
            self.logger.info(f"Pfad geändert auf: {new_path}")

    def handle_action(self):
        if self.mode_var.get() == "manual":
            files = filedialog.askopenfilenames(filetypes=[("PDF", "*.pdf")])
            if files:
                self.btn_action.config(state="disabled")
                self.btn_stop.config(state="normal")
                threading.Thread(target=self.process_manual_list, args=(files,), daemon=True).start()
        else:
            self.is_watching = True
            self.btn_action.config(state="disabled")
            self.btn_stop.config(state="normal")
            threading.Thread(target=self.watch_loop, daemon=True).start()

    def stop_all(self):
        self.is_watching = False
        self.status_var.set("Wird gestoppt...")
        self.btn_action.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.logger.info("Benutzer hat den Vorgang gestoppt.")

    def process_manual_list(self, files):
        total = len(files)
        for i, f in enumerate(files, 1):
            if not self.is_watching and self.mode_var.get() == "watch": break  # Check für Watchfolder
            # Im manuellen Modus erlauben wir den Durchlauf, außer Stop wurde gedrückt
            if self.btn_action['state'] == 'normal' and i > 1: break

            self.status_var.set(f"Verarbeite {i}/{total}: {Path(f).name}")
            self.run_extraction_safe(Path(f))

        self.status_var.set("Bereit")
        self.btn_action.config(state="normal")
        self.btn_stop.config(state="disabled")

    def is_file_ready(self, path):
        """Prüft, ob die Datei vollständig geschrieben wurde und nicht mehr gesperrt ist."""
        try:
            # Versuche die Datei exklusiv zu öffnen
            with open(path, 'rb'):
                return True
        except OSError:
            return False

    def watch_loop(self):
        self.logger.info(f"--- Watchfolder aktiv (Ordner: {self.watch_path}) ---")

        while self.is_watching:
            self.status_var.set("Suche nach neuen PDFs...")
            try:
                # Wir filtern hier nur PDFs direkt im Hauptordner
                # Unterordner wie "Verarbeitet" werden automatisch ignoriert
                pdf_files = [f for f in self.watch_path.glob("*.pdf")
                             if f.is_file() and "_Extraktion" not in f.name]

                for file in pdf_files:
                    if not self.is_watching:
                        break

                    if self.is_file_ready(file):
                        self.run_extraction_safe(file)

            except Exception as e:
                self.logger.error(f"Fehler im Scan-Loop: {e}")

            for _ in range(10):
                if not self.is_watching:
                    break
                time.sleep(1)

    def run_extraction_safe(self, file_path):
        try:
            # 1. Ordnerstruktur vorbereiten
            processed_dir = file_path.parent / "Verarbeitet"
            results_dir = file_path.parent / "Ergebnisse"
            processed_dir.mkdir(exist_ok=True)
            results_dir.mkdir(exist_ok=True)

            self.logger.info(f"Starte Extraktion für: {file_path.name}")

            # 2. Extraktion ausführen
            # Wir speichern das Resultat direkt im Ergebnisse-Ordner
            excel_path = self.extractor.run(file_path)

            # 3. Excel-Datei in den Ergebnisse-Ordner verschieben
            if excel_path and excel_path.exists():
                final_excel_dest = results_dir / excel_path.name
                shutil.move(str(excel_path), str(final_excel_dest))

                # NEU: Prüfen, ob die geschriebene Excel-Datei Daten enthält
                try:
                    df_check = pd.read_excel(final_excel_dest)
                    if df_check.empty:
                        self.logger.warning(
                            f"⚠️ HINWEIS: {file_path.name} wurde verarbeitet, aber das Ergebnis ist LEER (keine passenden Daten gefunden).")
                    else:
                        self.logger.info(
                            f"✅ ERFOLG: Tabelle gespeichert in /Ergebnisse/{final_excel_dest.name} ({len(df_check)} Zeilen gefunden).")
                except Exception as e_check:
                    # Falls das Excel nicht lesbar ist oder beim Prüfen ein Fehler auftritt
                    self.logger.warning(f"⚠️ Tabelle verschoben, Inhalt konnte nicht validiert werden: {e_check}")

                # 4. Original-PDF in den Verarbeitet-Ordner verschieben
                final_pdf_dest = processed_dir / file_path.name
                shutil.move(str(file_path), str(final_pdf_dest))
                self.logger.info(f"DATEI VERSCHOBEN: {file_path.name} -> /Verarbeitet/")
            else:
                self.logger.error(f"❌ FEHLER: Keine Excel-Datei für {file_path.name} erstellt.")

        except Exception as e:
            self.logger.error(f"❌ ABBRUCH bei {file_path.name}: {str(e)}")


if __name__ == "__main__":
    root = tk.Tk()
    app = UBSDataExtractorGUI(root)
    root.mainloop()