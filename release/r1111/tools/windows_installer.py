"""Standalone Windows setup wizard for Interpresona."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, ttk
import webbrowser

import install_verified_candidate as installer
from restore_release import restore
from bundle_io import directory_lock
from game_paths import discover
from launcher_language import activate_french, restore_language


BUILD = "2026.11.03.0000.0000"
PAYLOAD = Path(__file__).resolve().parent / "payload"
DATA = Path(os.environ["LOCALAPPDATA"]) / "Interpresona" / "R1111"
SUPPORT = "https://ffxiv.paolozzi.me/support"
GUIDE = "https://ffxiv.paolozzi.me/guida"
POLICY = (
    "https://na.finalfantasyxiv.com/lodestone/topics/detail/"
    "36c4d699763603fadd2e61482b0c5d56cb2e4547"
)
WALNUT, PANEL, CARD = "#231713", "#30211c", "#3e2c24"
IVORY, MUTED, COPPER = "#fff0db", "#d8bca7", "#efab74"
STEPS = ("Benvenuto", "Avvertenze", "Opzioni", "Riepilogo", "Operazione", "Conclusione")


def run_operation(mode, path):
    DATA.mkdir(parents=True, exist_ok=True)
    with directory_lock(DATA, wait=0):
        installer.PROJECT = DATA
        if mode == "restore":
            backup = Path(path)
            manifest = json.loads((backup / "restore.json").read_text(encoding="utf-8"))
            originals = json.loads((PAYLOAD / "originali.json").read_text(encoding="utf-8-sig"))
            before = manifest["before"]
            if (manifest["build"] != originals["build"] or not before
                    or any(originals["sha256"].get(name) != digest for name, digest in before.items())):
                raise RuntimeError("Questo backup non contiene archivi originali verificati. "
                                   "Scegli un altro backup o usa la riparazione del launcher.")
            count = restore(backup)
            game_root = Path(manifest["sqpack"]).parents[2]
            return {"restored": count, "languages": restore_language(game_root, backup, installer.check_closed)}
        args = [
            str(PAYLOAD / "Interpresona-v1.0-2026.11.03-exd.zip"),
            "--game-root", path, "--build", BUILD, "--castbar-axis",
            "--originals", str(PAYLOAD / "originali.json"),
            "--level-glyph", str(PAYLOAD / "ffxiv-r1111-glifo-livello-axis-20261128.zip"),
        ]
        if mode == "check":
            args.append("--preflight-only")
        report = installer.main(args)
        if mode == "install":
            report["french_enabled_for"] = activate_french(path, Path(report["backup"]), installer.check_closed)
        return report


class Wizard:
    def __init__(self, root):
        self.root = root
        self.page = 0
        self.task = None
        self.result = None
        self.error = ""
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.accepted = tk.BooleanVar()
        self.mode = tk.StringVar(value="install")
        self.game = tk.StringVar()
        self.installations = None
        self.backup = tk.StringVar()
        backups = DATA / "backups"
        valid = sorted(backups.glob("*/restore.json"), reverse=True)
        if valid:
            self.backup.set(str(valid[0].parent))

        root.title("Interpresona v1.0 · Anteprima Windows")
        root.geometry("900x620")
        root.minsize(790, 565)
        root.configure(bg=WALNUT)
        root.protocol("WM_DELETE_WINDOW", self.close)
        icon_path = PAYLOAD / "interpresona.png"
        self.icon = tk.PhotoImage(file=icon_path) if icon_path.is_file() else None
        if self.icon:
            root.iconphoto(True, self.icon)

        style = ttk.Style()
        style.theme_use("clam")
        style.configure("Warm.Horizontal.TProgressbar", troughcolor=CARD, background=COPPER,
                        bordercolor=CARD, lightcolor=COPPER, darkcolor=COPPER)

        aside = tk.Frame(root, bg=WALNUT, width=218)
        aside.pack(side="left", fill="y")
        aside.pack_propagate(False)
        if self.icon:
            tk.Label(aside, image=self.icon, bg=WALNUT).pack(anchor="w", padx=22, pady=(25, 5))
        self.label(aside, "Interpresona", 22, bold=True, bg=WALNUT).pack(anchor="w", padx=22)
        self.label(aside, "Anteprima Windows v1.0", 10, color=MUTED, bg=WALNUT).pack(anchor="w", padx=22)
        self.steps = tk.Frame(aside, bg=WALNUT)
        self.steps.pack(fill="x", padx=22, pady=24)

        panel = tk.Frame(root, bg=PANEL)
        panel.pack(side="left", fill="both", expand=True)
        self.footer = tk.Frame(panel, bg=PANEL)
        self.footer.pack(side="bottom", fill="x", padx=30, pady=22)
        self.body = tk.Frame(panel, bg=PANEL)
        self.body.pack(fill="both", expand=True, padx=30, pady=(28, 0))
        self.body.bind("<Configure>", self.reflow)
        self.render()

    @staticmethod
    def label(parent, text, size=11, bold=False, color=IVORY, bg=PANEL, wrap=0):
        return tk.Label(parent, text=text, bg=bg, fg=color, anchor="w", justify="left",
                        wraplength=wrap, font=("Segoe UI", size, "bold" if bold else "normal"))

    @staticmethod
    def button(parent, text, command, primary=False):
        return tk.Button(parent, text=text, command=command, relief="flat", bd=0,
                         bg=COPPER if primary else CARD, fg=WALNUT if primary else IVORY,
                         activebackground="#ffd0a4" if primary else "#594035",
                         activeforeground=WALNUT if primary else IVORY,
                         disabledforeground="#826f64", highlightthickness=1,
                         highlightbackground=CARD, highlightcolor=COPPER,
                         font=("Segoe UI", 11, "bold"), padx=14, pady=7)

    def paragraph(self, text, color=IVORY):
        label = self.label(self.body, text, color=color, wrap=max(400, self.body.winfo_width()))
        label.pack(fill="x", pady=(0, 12))
        self.wrapped.append(label)

    def reflow(self, event):
        for label in self.wrapped:
            label.configure(wraplength=max(300, event.width - 6))

    def render(self):
        for container in (self.steps, self.body, self.footer):
            for child in container.winfo_children():
                child.destroy()
        self.wrapped = []
        for index, name in enumerate(STEPS):
            self.label(self.steps, f"{index + 1:02d}   {name}", 11, bold=index == self.page,
                       color=COPPER if index == self.page else MUTED, bg=WALNUT).pack(fill="x", pady=5)

        titles = ("Benvenuto in Interpresona", "Prima di continuare", "Scegli cosa fare",
                  "Controlla le impostazioni", "Operazione in corso", "Grazie per esserci")
        self.label(self.body, titles[self.page], 24, bold=True).pack(anchor="w", pady=(0, 14))
        (self.welcome, self.notice, self.options, self.review, self.progress, self.finish)[self.page]()

        if self.page in (1, 2, 3):
            self.button(self.footer, "Indietro", self.back).pack(side="left")
        if self.page != 4:
            actions = ("Avanti", "Avanti", "Avanti", "Conferma e avvia", "", "Chiudi")
            self.forward = self.button(self.footer, actions[self.page], self.advance, primary=True)
            self.forward.pack(side="right")
            if self.page == 1 and not self.accepted.get():
                self.forward.configure(state="disabled")
            if self.page == 5 and self.error:
                self.button(self.footer, "Torna alle opzioni", self.retry).pack(side="left")

    def welcome(self):
        self.paragraph("Grazie per aver scaricato la traduzione italiana di FINAL FANTASY XIV.")
        self.paragraph("Questa procedura ti guida nella verifica, nell’installazione e nel ripristino dei file originali.")
        self.paragraph(f"Build richiesta del gioco · {BUILD}", COPPER)
        self.button(self.body, "Leggi la guida online", lambda: webbrowser.open(GUIDE)).pack(anchor="w")

    def notice(self):
        self.paragraph("Interpresona è un progetto gratuito e non ufficiale, indipendente da Square Enix.")
        self.paragraph("Square Enix vieta l’uso di strumenti di terze parti. L’uso può comportare provvedimenti sull’account.")
        self.paragraph("La traduzione modifica file locali del gioco ed è fornita così com’è. La usi a tuo rischio. "
                       "Nei limiti di legge, il progetto declina la responsabilità per danni, perdita di dati o sanzioni. "
                       "Conserva il backup e ricontrolla la compatibilità dopo ogni patch.")
        self.button(self.body, "Leggi le regole di Square Enix", lambda: webbrowser.open(POLICY)).pack(anchor="w")
        tk.Checkbutton(
            self.body, text="Ho letto le avvertenze e accetto di procedere a mio rischio.",
            variable=self.accepted, command=self.update_acceptance, bg=PANEL, fg=IVORY,
            selectcolor=WALNUT, activebackground=PANEL, activeforeground=COPPER,
            font=("Segoe UI", 11), highlightcolor=COPPER, anchor="w",
        ).pack(fill="x", pady=(12, 0))

    def update_acceptance(self):
        self.forward.configure(state="normal" if self.accepted.get() else "disabled")

    def options(self):
        for title, value in (("Installa la traduzione e crea un backup", "install"),
                             ("Verifica la compatibilità su copie temporanee", "check"),
                             ("Ripristina i file originali da un backup", "restore")):
            tk.Radiobutton(self.body, text=title, value=value, variable=self.mode,
                           command=self.render, bg=PANEL, fg=IVORY, selectcolor=WALNUT,
                           activebackground=PANEL, activeforeground=COPPER, highlightcolor=COPPER,
                           font=("Segoe UI", 11), anchor="w").pack(fill="x", pady=3)
        restore_mode = self.mode.get() == "restore"
        if not restore_mode:
            self.detected_games()
        variable = self.backup if restore_mode else self.game
        title = "Cartella del backup" if restore_mode else "Cartella del gioco che contiene “game”"
        self.label(self.body, title, bold=True).pack(anchor="w", pady=(18, 6))
        row = tk.Frame(self.body, bg=PANEL)
        row.pack(fill="x")
        tk.Entry(row, textvariable=variable, bg=WALNUT, fg=IVORY, insertbackground=IVORY,
                 relief="flat", font=("Segoe UI", 11)).pack(side="left", fill="x", expand=True, ipady=8)

        def browse():
            initial = variable.get() or (DATA / "backups" if restore_mode else Path.home())
            path = filedialog.askdirectory(title=title, initialdir=initial, parent=self.root)
            if path:
                variable.set(path)

        self.button(row, "Sfoglia…", browse).pack(side="right", padx=(8, 0))
        tip = "Scegli il backup della stessa build." if restore_mode else "L’installazione usa lo slot Français e include le immagini inglesi disponibili."
        self.paragraph(tip, MUTED)

    def detected_games(self):
        if self.installations is None:
            self.installations = discover()
            if len(self.installations) == 1:
                self.game.set(str(self.installations[0][1]))
        if not self.installations:
            return
        paths = {f"{launcher} · {build} · {path}": str(path)
                 for launcher, path, build in self.installations}
        self.label(self.body, "Installazioni trovate", bold=True).pack(anchor="w", pady=(8, 4))
        choices = ttk.Combobox(self.body, values=list(paths), state="readonly")
        choices.set(next((label for label, path in paths.items() if path == self.game.get()), ""))
        choices.bind("<<ComboboxSelected>>", lambda _: self.game.set(paths[choices.get()]))
        choices.pack(fill="x")

    def selection(self):
        return (self.backup if self.mode.get() == "restore" else self.game).get().strip()

    def review(self):
        operation = {"install": "Installazione con backup", "check": "Verifica di compatibilità",
                     "restore": "Ripristino dei file originali"}[self.mode.get()]
        self.paragraph(operation, COPPER)
        self.paragraph(self.selection())
        self.paragraph("Chiudi FINAL FANTASY XIV e il launcher prima di avviare l’operazione.")
        if self.mode.get() == "install":
            self.paragraph("Il backup resta sul PC. Per le copie temporanee possono servire oltre 10 GB liberi.", MUTED)

    def progress(self):
        self.paragraph("Verifica dei file in corso. L’operazione può richiedere alcuni minuti.")
        self.bar = ttk.Progressbar(self.body, style="Warm.Horizontal.TProgressbar", mode="indeterminate")
        self.bar.pack(fill="x", pady=10)
        self.bar.start(12)

    def finish(self):
        if self.error:
            self.paragraph("L’operazione si è interrotta. Controlla il messaggio e riprova.", COPPER)
            self.paragraph(self.error)
        elif self.mode.get() == "install":
            self.paragraph("Grazie per aver installato Interpresona!")
            enabled = self.result.get("french_enabled_for", [])
            launchers = [label for label in enabled if label != "client FFXIV"]
            if launchers:
                self.paragraph("Italiano attivato tramite lo slot Français in " + " e ".join(launchers) + ".")
            else:
                self.paragraph("La lingua del launcher richiede un passaggio manuale. "
                               "Seleziona Français la prima volta che avvii il gioco.")
            self.paragraph("Backup salvato in\n" + self.result["backup"], COPPER)
        elif self.mode.get() == "restore":
            count = self.result["restored"]
            self.paragraph(f"Grazie per aver usato Interpresona. Ripristinati e verificati {count} archivi.")
            if self.result["languages"]:
                self.paragraph("Lingua precedente ripristinata in " + " e ".join(self.result["languages"]) + ".")
        else:
            self.paragraph("Grazie per aver verificato la compatibilità. Puoi riaprire l’installer e scegliere Installa.")
        self.paragraph("Per ripristinare, chiudi gioco e launcher, riapri questo installer e scegli "
                       "Ripristina i file originali. Seleziona il backup della stessa build. "
                       "Dopo una patch, usa la riparazione del launcher o la verifica dei file di Steam.")
        self.paragraph("Hai trovato un bug o un refuso? Segnalalo indicando la build e dove compare. "
                       "Grazie per aiutarci a migliorare la traduzione.", MUTED)
        self.button(self.body, "Apri una segnalazione", lambda: webbrowser.open(SUPPORT)).pack(anchor="w")

    def advance(self):
        if self.page == 1 and not self.accepted.get():
            return
        if self.page == 2:
            selected = self.selection()
            expected = "restore.json" if self.mode.get() == "restore" else "game/ffxivgame.ver"
            if not selected or not (Path(selected) / expected).is_file():
                from tkinter import messagebox
                messagebox.showwarning("Controlla la cartella", f"File richiesto: {expected}", parent=self.root)
                return
        if self.page == 5:
            self.close()
            return
        self.page += 1
        self.render()
        if self.page == 4:
            self.task = self.executor.submit(run_operation, self.mode.get(), self.selection())
            self.root.after(200, self.poll)

    def poll(self):
        if not self.task.done():
            self.root.after(200, self.poll)
            return
        try:
            self.result = self.task.result()
        except Exception as error:
            self.error = str(error) or type(error).__name__
        self.task = None
        self.bar.stop()
        self.page = 5
        self.render()

    def back(self):
        self.page -= 1
        self.render()

    def retry(self):
        self.error = ""
        self.page = 2
        self.render()

    def close(self):
        if self.task is None:
            self.executor.shutdown()
            self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    Wizard(root)
    root.mainloop()
