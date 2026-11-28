# Interpresona v1.0 per Windows

Questa anteprima pubblica usa lo slot francese di FINAL FANTASY XIV.
L'archivio è associato al tag `r1111.1` e la guida in gioco mostra `R1111`.
Richiede la build del client `2026.11.03.0000.0000` e Python 3.11 o
successivo. Prima di installare o ripristinare, chiudi FFXIV e il launcher.
Conserva il backup creato dall'installer. La copia del DAT delle immagini
può richiedere oltre 10 GB di spazio temporaneo.

## Installazione

Estrai tutto lo ZIP dell'installer in una cartella scrivibile. Da PowerShell,
esegui questo comando sostituendo il percorso con la directory di FFXIV
che contiene la cartella `game`.

```powershell
.\Installa.ps1 -GameRoot 'D:\Giochi\FINAL FANTASY XIV Online'
```

Aggiungi `-Verifica` per provare l'installazione su copie temporanee.
Al termine, seleziona la lingua **Français** nel launcher. Le immagini
localizzate con controparte inglese, la barra di lancio e il glifo `Lv`
vengono applicati insieme ai testi italiani.
Puoi selezionare **English** lasciando installata la traduzione.

## Ripristino

L'installer stampa il percorso del backup nel campo `backup`. Sostituisci
il percorso nell'esempio con quello del tuo backup.

```powershell
.\Ripristina.ps1 -Backup 'C:\Interpresona\backups\client-inject-...'
```

Il ripristino controlla la versione del gioco e gli hash degli archivi.
Se il client è stato aggiornato, usa la funzione di riparazione del launcher
o la verifica dei file di Steam.

Interpresona è un progetto gratuito e non ufficiale della comunità.
[Stato e compatibilità](https://ffxiv.paolozzi.me/status) ·
[Segnalazioni](https://ffxiv.paolozzi.me/support)
