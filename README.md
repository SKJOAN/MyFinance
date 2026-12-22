# MyFinance

Personlig økonomi- og budsjettapp som kjører på din egen server i Docker. Du laster inn
transaksjoner fra nettbanken (CSV), og appen bruker AI til å analysere dem. Du velger
selv om AI-en skal være lokal (Ollama) eller nettbasert (Claude, Gemini eller ChatGPT).

**Status:** Import, kontoer og overføringer (steg 1), AI-kategorisering (steg 2) og
analyse med budsjettforslag, sparetips og varsler (steg 3) er på plass.

## Kom i gang

```bash
git clone https://github.com/SKJOAN/MyFinance.git
cd MyFinance
cp .env.example .env        # sett minst POSTGRES_PASSWORD
docker compose up -d
```

Dette henter ferdig image fra GitHub (krever `docker login ghcr.io`, se under). Vil du
bygge fra kildekoden i stedet:
`docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build`.

Åpne `http://<server>:3002`.

1. Gå til **Innstillinger**, velg AI-leverandør og modell. For Ollama hentes listen over
   modeller fra serveren din. For Claude, Gemini og ChatGPT limer du inn API-nøkkelen,
   og så hentes modellene derfra. Trykk **Lagre og test** for å sjekke at det virker.
2. Gå til **Importer CSV** og last opp eksporten fra nettbanken.

### Ollama

Appen starter ikke egen Ollama, den bruker den du allerede har.

- Ollama kjører direkte på serveren: standardverdien `http://host.docker.internal:11434`
  virker. Ollama må lytte på alle grensesnitt, sett `OLLAMA_HOST=0.0.0.0` i Ollama-tjenesten.
- Ollama kjører i Docker: bruk containernavnet, f.eks. `http://ollama:11434`, og legg
  `app` på samme Docker-nettverk som Ollama.

Adressen kan også endres under Innstillinger i appen.

### Nettbaserte modeller

| Leverandør | Hvor du får API-nøkkel |
|---|---|
| Claude (Anthropic) | console.anthropic.com |
| ChatGPT (OpenAI) | platform.openai.com |
| Gemini (Google) | aistudio.google.com |

Nøklene lagres i appens database på serveren din. Merk at med en nettbasert modell blir
transaksjonstekster og beløp sendt til leverandøren når AI-en brukes.

## CSV fra Sparebank 1

Appen kjenner igjen to formater automatisk: kontoutskrift og kredittkort (`"Kjøpsdato";"Posteringsdato";"Beskrivelse";"Beløp";"Kortholders fornavn"`). Kredittkortfiler legges på en egen kredittkortkonto. Kjøpene på kortet regnes som utgifter, mens innbetalinger til kortet (og betalingen fra bankkontoen) regnes som overføringer.

I nettbanken: velg konto, **Eksporter** og velg CSV. Formatet appen forventer er:

```
Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto
17.12.2026;Butikk AS;17.12.2026;;-419;;
```

Du kan trygt laste opp perioder som overlapper. Transaksjoner som finnes fra før blir
hoppet over. Duplikatsjekken bruker dato, omtale og beløp per konto, og teller like rader
i samme fil, slik at to helt like kjøp samme dag begge blir med. Rentedato er ikke med i
sjekken, så en transaksjon som var ubehandlet ved forrige eksport dobbeltføres ikke.

**Ekte bankfiler skal aldri sjekkes inn i repoet.** `.gitignore` stopper alle `*.csv`
utenom den anonymiserte testfilen i `tests/fixtures/`.

## Kategorisering og analyse

- **Kategorier** lages av AI-en. Transaksjonene grupperes per mottaker, og hver mottaker
  vurderes bare én gang. Svaret lagres som en regel, så nye transaksjoner fra kjente
  mottakere får kategori med en gang. Etter import starter AI-en automatisk i bakgrunnen
  for nye mottakere. Du retter kategori direkte i transaksjonslisten (for mottakeren eller
  bare én post), og rettingene dine overskrives aldri av AI-en.
- **Analyse** viser forbruk per kategori over tid, hvor pengene går, faste utgifter og
  abonnementer (funnet fra mønsteret i trekkene, med varsel om prisøkning), og sparetips
  og varsler for strøm, forsikring, abonnementer, lån/kreditt, gebyrer og kategorier som øker.
  Knappen **Lag AI-vurdering** sender et sammendrag (summer per kategori og faste trekk,
  ikke enkelttransaksjoner) til AI-en for en vurdering av om dere betaler for mye.
- **Budsjett** foreslår et månedsbudsjett per kategori, og viser forbruket denne måneden
  mot budsjettet.

- **Brede kategorier:** AI-en bruker en fast liste med brede kategorier (Dagligvarer,
  Restaurant og takeaway, Butikk og netthandel, Klær og sko, Transport, Bil, Bolig, Strøm,
  Forsikring, Lån og kreditt, Abonnementer osv.). «Gjør kategoriene generelle» under
  Kategorier samler smale kategorier i de brede. Kveldsjobben gjør det samme for nye.
- **Kvalitetssikring:** AI-en kontrollerer kategoriene den har satt på nytt, med hele
  kategorilisten for øye. Feil rettes, usikre mottakere flagges (se «Usikker» under
  Kategorier), og overlappende kategorier slås sammen. Det du har rettet selv, røres aldri.
- **Kveldsjobb:** Hver kveld (standard kl. 23:00 norsk tid, endres under Innstillinger)
  kategoriserer appen nye mottakere, kvalitetssikrer og lager ny AI-vurdering. Hvert steg
  kjøres bare når det er noe nytt, så alt er ferdig om morgenen.

Overføringer mellom egne kontoer er alltid holdt utenfor. Alle grafer viser detaljer ved
hover, og et klikk åpner transaksjonene bak tallet.

## Produksjon og utviklingsmiljø med automatisk oppdatering

GitHub Actions (`.github/workflows/ci.yml`) kjører testene og bygger et Docker-image ved
hver push:

| Branch | Image | Brukes til |
|---|---|---|
| `main` | `ghcr.io/skjoan/myfinance:latest` | produksjon |
| `develop` | `ghcr.io/skjoan/myfinance:dev` | utviklingsmiljø |

En liten `updater`-tjeneste i compose-filen sjekker hvert minutt om det finnes et nytt
image og starter appen på nytt med det. Den slås på med `--profile autoupdate`.
Databasen beholdes ved oppdatering.

### Engangsoppsett på serveren

1. Lag et GitHub-token (classic) med tilgangen `read:packages` på
   github.com/settings/tokens, og logg inn (repoet er privat, derfor trengs dette):
   ```bash
   echo <token> | docker login ghcr.io -u SKJOAN --password-stdin
   ```
2. Utviklingsmiljøet (følger `develop`, port 3003, egen database):
   ```bash
   cp .env.dev.example .env.dev      # sett POSTGRES_PASSWORD
   docker compose -p myfinance-dev --env-file .env.dev --profile autoupdate up -d
   ```
3. Produksjon (følger `main`, port 3002). Sett `IMAGE_TAG=latest` i `.env` og start:
   ```bash
   docker compose --profile autoupdate up -d
   ```
   Vil du heller oppdatere produksjon manuelt, dropp `--profile autoupdate` og kjør
   `docker compose pull && docker compose up -d` når du vil.

Kommandoene må kjøres fra mappen med `docker-compose.yml`.

### Hvilken versjon kjører?

Nederst på hver side står versjonen (commit) og branchen, f.eks. `versjon 1843d7d (develop)`.
Sammenlign med siste commit på branchen i GitHub.

### Feilsøking av automatisk oppdatering

```bash
# Kjører updater-tjenesten? (skal vise myfinance-dev-updater-1)
docker compose -p myfinance-dev --env-file .env.dev --profile autoupdate ps

# Hva gjør den? Feil om innlogging vises her
docker logs --tail 30 myfinance-dev-updater-1

# Oppdater manuelt
docker compose -p myfinance-dev --env-file .env.dev pull app
docker compose -p myfinance-dev --env-file .env.dev up -d app
```

Vanlige feil: `--profile autoupdate` ble ikke tatt med da miljøet ble startet (da finnes
ingen updater), eller `docker login ghcr.io` mangler / ble gjort som en annen bruker enn
den som kjører `docker compose` (f.eks. med og uten `sudo`). Etter en push til `develop`
er dev-miljøet oppdatert etter ca. 3–4 minutter (bygging + inntil ett minutt venting).

## Utvikling lokalt

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest
DATABASE_URL=sqlite:///./dev.db uvicorn app.main:app --reload
```

## Struktur

```
app/
  main.py          nettsider og API
  sparebank1.py    CSV-parser for Sparebank 1
  importer.py      import med duplikatsjekk
  models.py        databasetabeller
  categorize.py    AI-kategorisering, mottakerregler og retting
  analysis.py      forbruk, faste trekk, budsjettforslag og sparetips
  quality.py       kvalitetssikring av AI-kategoriene
  ai_analysis.py   AI-vurdering av økonomien
  nightly.py       kveldsjobben (planlegger i appen, norsk tid)
  jobs.py          bakgrunnsjobber for AI
  ai/              AI-leverandører (Ollama, Claude, Gemini, ChatGPT) og innstillinger
  templates/       HTML-sider
  static/          CSS, Chart.js og grafkode
tests/             tester og anonymisert eksempelfil
```

Databasetabellene opprettes automatisk ved oppstart.
