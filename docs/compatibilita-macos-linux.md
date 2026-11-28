# Interpresona v1.0 su macOS e Linux

Verifica del 28 novembre 2026 sul candidato pubblico `r1111.1`, per la
build FFXIV `2026.11.03.0000.0000`. Gli installer macOS e Linux già
presenti sul portale appartengono al canale storico della traduzione 6.2.

| Configurazione | Evidenza disponibile | Verifica ancora necessaria |
| --- | --- | --- |
| macOS Apple Silicon, launcher ufficiale | Analisi statica. Square Enix documenta il client Mac e il requisito Rosetta. La documentazione ufficiale consultata non specifica il percorso corrente degli SqPack né i loro hash. | Individuare gli archivi della build e verificare i processi effettivi del launcher e del gioco. |
| macOS Apple Silicon, XIV on Mac | Analisi statica. Il launcher consente di individuare l'installazione con **Open Install Folder** e di controllare il percorso con **Select Game Path**. | Verificare layout, file di build, hash e nomi dei processi del wrapper Wine su macOS. |
| Linux desktop x86_64, XIVLauncher Flatpak | L'upstream documenta `~/.xlcore/ffxiv` come percorso predefinito e permette percorsi personalizzati. | Provare su client reale il percorso effettivo, i permessi e il rilevamento del processo Wine. |
| Steam Deck, Steam e XIVLauncher | L'upstream raccomanda il percorso con lo strumento di compatibilità Steam. La directory del gioco dipende dalla libreria e dalla configurazione. | Provare su SteamOS con una libreria realmente configurata e controllare i processi avviati da Steam. |

[Client Mac ufficiale](https://na.finalfantasyxiv.com/mac/download/) ·
[Requisiti ufficiali](https://na.finalfantasyxiv.com/system_requirements/) ·
[XIV on Mac](https://www.xivmac.com/frequently-asked-questions) ·
[XIVLauncher Linux e Steam Deck](https://goatcorp.github.io/faq/steamdeck.html)

## Risultati su Ubuntu in WSL

Il motore del download pubblico è stato eseguito con Python 3.12.3 su
Ubuntu 24.04, su copie di nove archivi Windows nel filesystem Linux.
Preflight e installazione hanno verificato 7.253 pagine EXD,
9.867 riferimenti alle immagini inglesi, cinque tabelle di glifi e il
layout CastBar. Il preflight ha conservato gli hash degli archivi di prova.
Il ripristino ha riportato tutti e nove gli archivi agli SHA-256 iniziali.
Il programma ha rifiutato una build errata, una directory non leggibile
e un processo simulato con nome `ffxiv_dx11.exe`.

La prova riguarda il motore su Linux con archivi Windows di riferimento.
Linux desktop e Steam Deck richiedono ancora una verifica con i rispettivi
launcher e un avvio in gioco.

## Verifica di un'installazione reale

Identificare la radice che contiene `game/ffxivgame.ver` e
`game/sqpack/ffxiv`. Su Linux usare il percorso configurato dal launcher.
Per il client Mac ufficiale ricavare la posizione dal client installato.
Il candidato corrente si aspetta indici e DAT `*.win32.*` per EXD, UI e
font. Usare il preflight per verificare la lettura di `root.exl` e
`addon.exh`, gli hash attesi delle pagine e dei glifi, i riferimenti alle
immagini e il layout della barra di lancio. Se la build o i contenuti
differiscono, serve un payload ricompilato e verificato per quella build.

Il motore usa Python e operazioni POSIX su Unix. Verificare permessi,
spazio e sostituzione dei file sul volume scelto. Su macOS l'attuale
controllo con `ps -A -o comm=` confronta i nomi con una lista di eseguibili
FFXIV e XIVLauncher. Prima del rilascio, raccogliere il nome e gli argomenti
dei processi del launcher e del gioco su ciascun profilo Mac e provare
che la protezione blocchi le scritture quando uno dei due è aperto.

## Pacchetto Unix proposto

Una volta verificato un profilo reale, usare gli stessi payload davanti
allo stesso motore Python 3.11 o successivo se il preflight passa.
Usare due entrypoint shell per lo sviluppo e la diagnosi. `installa.sh GAME_ROOT
[--verifica]` passa la radice esplicita, la build, il payload EXD e le
opzioni CastBar e glifo all'installer Python. `ripristina.sh BACKUP`
passa al ripristino Python il percorso riportato dopo l'installazione.
Entrambi risolvono le risorse dalla directory dello script, preservano
percorsi con spazi e propagano l'exit code. Il README indica launcher e
build provati. Per il download principale, offrire un'app grafica con runtime
incluso e due azioni, installazione e ripristino. Su macOS usare un
pacchetto apribile dal Finder e su Linux un eseguibile avviabile dal desktop.
Verificare l'avvio grafico su ciascuna piattaforma prima della pubblicazione.
Test e strumenti di pubblicazione restano su GitHub.

## Prototipo Windows a file singolo

Il prototipo include Python, interfaccia grafica, licenza e payload.
La procedura guidata richiede di leggere e accettare le avvertenze.
Le opzioni permettono di installare, eseguire il preflight o ripristinare.
L'installer cerca il gioco nelle librerie Steam e nella configurazione
di XIVLauncher. Se trova più copie, chiede di scegliere la cartella.
Al termine dell'installazione imposta lo slot Français nelle preferenze
esistenti riconosciute. Verifica la scrittura e indica nella schermata finale
i launcher confermati. Per XIVLauncher la cartella configurata deve
corrispondere a quella scelta. La verifica del pacchetto non riscrive la
lingua. Dopo il ripristino, l'installer recupera la preferenza precedente
registrata nel backup se lo slot Français è ancora attivo.
La pagina conclusiva indica dove segnalare problemi e come ripristinare.
I backup sono salvati sotto `%LOCALAPPDATA%\Interpresona\R1111`.

Per ricompilare dalla radice del repository con PyInstaller 6.22.3, impostare
`$exd` e `$glyphs` ai percorsi assoluti dei due payload verificati e
`$originals` al percorso del manifest fidato `originali.json`. Usare una
cartella di output assoluta e scrivibile per `$out`.

```powershell
$license = (Resolve-Path LICENSE).Path
$icon = (Resolve-Path release/r1111/assets/interpresona.ico).Path
$logo = (Resolve-Path release/r1111/assets/interpresona.png).Path
python -m PyInstaller --onefile --windowed --name Interpresona-v1.0-Windows `
  --icon $icon --paths release/r1111/app --distpath "$out/dist" --workpath "$out/build" --specpath $out `
  --add-data "${exd}:payload" --add-data "${glyphs}:payload" --add-data "${license}:payload" `
  --add-data "${logo}:payload" --add-data "${originals}:payload" `
  release/r1111/tools/windows_installer.py
```

Prima di sostituire lo ZIP pubblico, provare installazione e ripristino
attraverso i pulsanti dell'EXE su copie isolate, verificare l'avvio su
Windows senza Python installato e ricontrollare la build dopo la
manutenzione. Il payload dell'EXE mostra **v1.0** nella Guida in gioco.

L'avviso Dalamud è un componente opzionale separato. Alla pubblicazione
il portale deve esporre il pacchetto in `installer_packages` con chiave
`windows-v1.0` e campo `version` uguale a `v1.0`. Per un aggiornamento
si applica lo stesso formato, per esempio `windows-v1.0.1`. La prova della
notifica nel client è indipendente dal rilascio dell'installer.

Prima di dichiarare supportata una configurazione, provare su hardware reale
installazione, avvio con **Français**, Guida v1.0, immagini inglesi,
ritorno a **English** e ripristino byte per byte. La comunicazione pubblica
della v1.0 continua a indicare Windows come piattaforma verificata.
