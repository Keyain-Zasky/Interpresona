# Interpresona v1.0 per Windows

## Note di rilascio pronte per la pubblicazione

Interpresona porta in italiano menu, dialoghi, missioni e tooltip di
FINAL FANTASY XIV. Questa versione include la Guida alla Traduzione estesa,
correzioni alla barra di lancio, alle etichette dei ruoli e ai tooltip, e
le immagini inglesi di tutorial e attività quando disponibili.

Il pacchetto richiede Windows, Python 3.11 o successivo e la build del gioco
indicata nella pagina di download. Chiudi gioco e launcher, estrai lo ZIP e
segui il README. Dopo l’installazione seleziona **Français** nel launcher per
giocare in italiano. Puoi selezionare **English** lasciando installata la
traduzione. Per ripristinare i file originali usa il backup della stessa build
con lo script **Ripristina** incluso nello ZIP.

Interpresona è una mod gratuita, indipendente e non ufficiale. Square Enix
vieta l’uso di strumenti di terze parti e può applicare sanzioni all’account.
[Posizione ufficiale di Square Enix](https://na.finalfantasyxiv.com/lodestone/topics/detail/36c4d699763603fadd2e61482b0c5d56cb2e4547)

Grazie per aver scaricato la traduzione. Se trovi un errore, indica la build
del gioco, l’area o la missione e allega uno screenshot quando possibile.
[Segnala un problema](https://ffxiv.paolozzi.me/support)

## Checklist per ogni aggiornamento pubblico

1. Definire versione pubblica, data di rilascio, build del gioco verificata e
   modifiche da comunicare.
2. Aggiornare la **Guida alla Traduzione in gioco** prima di generare il
   pacchetto. Mostrare la versione pubblica e la data corrette, aggiornare
   le informazioni cambiate e controllare che il pulsante apra il sito del
   progetto. Verificare testo, spaziatura e pulsanti in gioco.
3. Allineare README pubblico, README nello ZIP, note GitHub e pagine Home,
   Installer, Guida e Stato. Indicare la stessa versione, compatibilità e
   istruzioni di ripristino. Aggiornare l'avanzamento con i dati verificati.
4. Controllare che il pacchetto pubblicato includa la Guida aggiornata e che
   gli ZIP scaricati dal sito e da GitHub abbiano lo stesso SHA-256.

Generare lo ZIP Windows con
[`build_windows_download.py`](../release/r1111/tools/build_windows_download.py).
Il pacchetto include istruzioni, licenza, dati di gioco e dipendenze
necessarie per installazione e ripristino. Sorgenti di sviluppo, script di
pubblicazione, test e note tecniche restano su GitHub. Aggiornare i nomi dei
payload nella lista del generatore insieme ai relativi riferimenti
nello script di installazione quando cambiano.

## Verifiche prima della promozione

- La numerazione pubblica parte da `v1.0`. Usare `v1.0.1` per le
  correzioni, `v1.1` per gli aggiornamenti di contenuto e `v2.0` per
  le nuove versioni principali. L’anteprima attuale è distribuita
  come archivio `r1111.1` e mostra `R1111` nella guida in gioco.

- Il candidato attuale è il pacchetto pubblico `r1111.1` per la build
  `2026.11.03.0000.0000`. L’installazione e il ripristino sono stati
  verificati su copie isolate.
- Dopo gli hotfix del 1º dicembre, controllare `ffxivgame.ver` e la
  compatibilità degli archivi. Se la build cambia, produrre e verificare
  un pacchetto per la nuova build prima di aggiornare i download.
  [Avviso di manutenzione](https://na.finalfantasyxiv.com/lodestone/news/detail/a2369d4b565180cd9cd9abcb33172fa4b3fe6ce8)
- In gioco, controllare leggibilità e pulsanti della Guida estesa alla scala
  abituale e a una scala superiore, poi verificare castbar, un tooltip con
  valori dinamici, interazione con un eterite e cambio lingua.
- Alla promozione, allineare GitHub, Home, Installer, Guida e Stato sulla
  build verificata. Scaricare lo ZIP da entrambi i canali e confrontare gli
  SHA-256. Il canale storico 6.2 conserva il suo contratto API.

SHA-256 del candidato attuale
`e3c6b7f5ca2a08df9f87178706c0889307eefd79ab7fd140655fd60f2207f610`.
